# 2026 Alquemy
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl.html).
"""Inbox de conciliación de terceros (facturas + anticipos).

Un movimiento bancario -> N documentos (facturas) + N anticipos.
Se concilia por movimiento cuando los documentos cubren el importe del banco,
solos o con la diferencia que indique BankInPlay: un anticipo (sobrepago) o un
asiento de ajuste del mismo movimiento (p. ej. céntimos a la 659).
Ver SPEC_inbox_bankinplay.md §4.2/4.3, §9.1-9.3.
"""
import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import float_compare, float_is_zero
from odoo.tools.misc import formatLang

_logger = logging.getLogger(__name__)


class BankinplayConciliationMovement(models.Model):
    _name = 'bankinplay.conciliation.movement'
    _inherit = 'bankinplay.inbox.mixin'
    _description = 'BankInPlay - Movimiento de conciliación de terceros'

    cuenta_bancaria = fields.Char(string='Cuenta bancaria')
    # Importe del banco: el de la línea de extracto una vez vinculada (el
    # payload de terceros no lo trae). Calculado, así vale también para los
    # registros que ya existían.
    importe_movimiento = fields.Monetary(
        string='Importe movimiento', currency_field='currency_id',
        compute='_compute_importe_movimiento')
    importe_documentos = fields.Monetary(
        string='Importe documentos', currency_field='currency_id',
        compute='_compute_importe_documentos', store=True)
    document_ids = fields.One2many(
        'bankinplay.conciliation.document', 'movement_id', string='Documentos')
    attempt_ids = fields.One2many(
        'bankinplay.conciliation.attempt', 'movement_id', string='Intentos')

    _sql_constraints = [
        ('uniq_company_movimiento',
         'unique(company_id, id_movimiento)',
         'Ya existe un movimiento de conciliación con ese id para la compañía.'),
    ]

    @api.depends('statement_line_id.amount')
    def _compute_importe_movimiento(self):
        for mv in self:
            mv.importe_movimiento = mv.statement_line_id.amount

    @api.depends('document_ids.importe_conciliado', 'document_ids.line_type')
    def _compute_importe_documentos(self):
        for mv in self:
            mv.importe_documentos = sum(
                d.importe_conciliado for d in mv.document_ids
                if d.line_type == 'documento')

    # ------------------------------------------------------------------
    # Readiness (§9.1): los documentos cubren el importe del banco, solos o
    # con la diferencia que manda BankInPlay
    # ------------------------------------------------------------------
    def _is_ready(self):
        self.ensure_one()
        if not self.statement_line_id:
            return False
        # Si el ajuste de BankInPlay no cuadra, a procesar: dará un error que
        # explica el descuadre en vez de quedarse esperando sin decir nada.
        return bool(self._bankinplay_cover_mode() or self._bankinplay_mismatch_message())

    def _bankinplay_cover_mode(self):
        """Cómo cubren los documentos el importe del banco.

        - ``exact``: suman lo mismo que el banco. Los anticipos que haya son
          retenciones que cierran la factura (§9.3).
        - ``overpayment``: documentos + anticipos = banco. Se pagó de más y el
          anticipo queda a cuenta del cliente/proveedor, sin conciliar, para
          aplicarlo a otra factura.
        - ``adjustment``: la diferencia viene en el asiento contable de
          BankInPlay del mismo movimiento (p. ej. la regla de céntimos a la 659).
        - ``False``: no cuadra; el movimiento espera.
        """
        self.ensure_one()
        line = self.statement_line_id
        rounding = line.currency_id.rounding or 0.01
        gap = abs(line.amount) - abs(self.importe_documentos)
        if float_is_zero(gap, precision_rounding=rounding):
            return 'exact'
        anticipos = sum(abs(d.importe) for d in self.document_ids
                        if d.line_type == 'anticipo')
        if anticipos and float_compare(
                gap, anticipos, precision_rounding=rounding) == 0:
            return 'overpayment'
        entry = self._bankinplay_adjustment_entry()
        if entry and entry._bankinplay_adjustment_closing(line, gap) is not None:
            return 'adjustment'
        return False

    def _bankinplay_gap(self):
        """Banco menos documentos, en valor absoluto (>0: el banco es mayor)."""
        self.ensure_one()
        return abs(self.statement_line_id.amount) - abs(self.importe_documentos)

    def _bankinplay_fmt(self, amount):
        return formatLang(self.env, amount, currency_obj=self.currency_id)

    def _bankinplay_mismatch_message(self):
        """Motivo por el que el asiento de ajuste de BankInPlay no cuadra.

        Solo si hay asiento de ajuste del movimiento y, aun así, documentos +
        ajuste no dan el importe del banco. Sin asiento se sigue esperando.
        """
        self.ensure_one()
        line = self.statement_line_id
        entry = self._bankinplay_adjustment_entry()
        if not line or not entry or self._bankinplay_cover_mode():
            return False
        rounding = line.currency_id.rounding or 0.01
        is_cobro = line.amount > 0
        gap = self._bankinplay_gap()
        # Debe - Haber que tendría que llevar el ajuste (>0 gasto, <0 ingreso).
        need = -gap if is_cobro else gap
        have = entry._bankinplay_adjustment_balance(line)
        if float_is_zero(have, precision_rounding=rounding) and \
                not entry._bankinplay_covers_line(line):
            # Asiento solo con la diferencia: su cuenta puede ser a cobrar/pagar.
            have = entry._bankinplay_adjustment_balance(line, with_terms=True)

        def side(balance):
            if float_is_zero(balance, precision_rounding=rounding):
                return _('nada')
            return _('%s al Debe (gasto)') % self._bankinplay_fmt(abs(balance)) if balance > 0 \
                else _('%s al Haber (ingreso)') % self._bankinplay_fmt(abs(balance))

        message = _(
            "No cuadra con el banco: el movimiento es de %(bank)s y los documentos "
            "suman %(docs)s, así que el ajuste tendría que llevar %(need)s. El "
            "asiento de BankInPlay «%(desc)s» lleva %(have)s.") % {
                'bank': self._bankinplay_fmt(abs(line.amount)),
                'docs': self._bankinplay_fmt(abs(self.importe_documentos)),
                'need': side(need), 'have': side(have),
                'desc': entry.descripcion or entry.id_movimiento}
        if not float_is_zero(have, precision_rounding=rounding) and \
                float_compare(have, -need, precision_rounding=rounding) == 0:
            message += ' ' + _(
                "Va en sentido contrario: en BankInPlay se ha aplicado a este "
                "movimiento una regla de ingreso donde hay un gasto, o al revés. "
                "Cambia la regla en BankInPlay o concilia la línea a mano.")
        elif float_is_zero(have, precision_rounding=rounding) and \
                entry._bankinplay_covers_line(line):
            message += ' ' + _(
                "Ese asiento trae el movimiento entero sin ningún apunte para la "
                "diferencia: revisa en BankInPlay los importes conciliados de los "
                "documentos.")
        elif float_is_zero(have, precision_rounding=rounding):
            message += ' ' + _(
                "Quitando la cuenta de banco del diario (%(bank)s), sus apuntes "
                "(%(lines)s) no dejan ninguna diferencia. Si BankInPlay usa otra cuenta "
                "de banco para esta cuenta bancaria, tiene que ser la misma que la del "
                "diario en Odoo.") % {
                    'lines': ', '.join('%s %s %s' % (l.cuenta_contable, l.debe_haber,
                                                     self._bankinplay_fmt(l.importe))
                                       for l in entry.line_ids),
                    'bank': line.journal_id.default_account_id.code or '-'}
        else:
            message += ' ' + _("Revisa en BankInPlay los documentos o la regla aplicada.")
        return message

    def _bankinplay_waiting_reason(self):
        self.ensure_one()
        reason = super()._bankinplay_waiting_reason()
        if reason or self._bankinplay_cover_mode():
            return reason
        if not self.document_ids.filtered(lambda d: d.line_type == 'documento'):
            return _('Sin documentos de terceros.')
        gap = self._bankinplay_gap()
        return _(
            "Los documentos suman %(docs)s y el movimiento es de %(bank)s (diferencia "
            "%(gap)s): espera al asiento de ajuste de BankInPlay del mismo movimiento.") % {
                'docs': self._bankinplay_fmt(abs(self.importe_documentos)),
                'bank': self._bankinplay_fmt(abs(self.statement_line_id.amount)),
                'gap': self._bankinplay_fmt(abs(gap))}

    def _bankinplay_adjustment_entry(self):
        """Asiento de BankInPlay del mismo movimiento que aún no se contabilizó."""
        self.ensure_one()
        return self.env['bankinplay.accounting.entry'].search([
            ('company_id', '=', self.company_id.id),
            ('id_movimiento', '=', self.id_movimiento),
            ('state', 'not in', ('done', 'skipped')),
        ], limit=1)

    def _create_attempt(self, result, message):
        self.env['bankinplay.conciliation.attempt'].create({
            'movement_id': self.id,
            'result': result,
            'message': message or '',
            'log_id': self.log_id.id if self.log_id else False,
        })

    # ------------------------------------------------------------------
    # Cuenta fija de anticipos/retenciones (§9.3)
    # ------------------------------------------------------------------
    def _anticipo_account(self):
        self.ensure_one()
        code = self.env['ir.config_parameter'].sudo().get_param(
            'bankinplay.anticipo_account_code')
        if not code:
            return self.env['account.account']
        return self.env['account.account'].search([
            ('code', '=', code), ('company_id', '=', self.company_id.id),
        ], limit=1)

    # ------------------------------------------------------------------
    # Procesado (§9.2 parciales, §9.3 anticipos, §9.4 coordinación)
    # ------------------------------------------------------------------
    def _process_one(self):
        self.ensure_one()
        statement_line = self.statement_line_id or self._find_statement_line()
        if not statement_line:
            self._set_state('waiting', 'waiting', 'Sin línea de extracto')
            return
        if statement_line != self.statement_line_id:
            self.statement_line_id = statement_line.id
        # Idempotencia / coordinación: si la línea ya está conciliada,
        # otro proceso (o un re-envío previo) ya la resolvió.
        if statement_line.is_reconciled:
            self._set_state(
                'superseded', 'superseded',
                'La línea de extracto ya estaba conciliada')
            return
        mode = self._bankinplay_cover_mode()
        if not mode:
            mismatch = self._bankinplay_mismatch_message()
            if mismatch:
                self._mark_error(mismatch)
            else:
                self._set_state('waiting', 'waiting', self._bankinplay_waiting_reason())
            return
        counterparts, new_aml = self._build_counterparts(mode)
        if not counterparts and mode != 'overpayment':
            self._mark_error('Sin documentos válidos para conciliar')
            return
        entry = self.env['bankinplay.accounting.entry']
        if mode == 'adjustment':
            entry = self._bankinplay_adjustment_entry()
            entry.statement_line_id = statement_line.id
            with_terms = entry._bankinplay_adjustment_closing(
                statement_line, self._bankinplay_gap())
            new_aml += entry._build_apuntes(adjustment_only=True, with_terms=with_terms)
        self._bankinplay_check_balance(statement_line, counterparts, new_aml)
        # Antes de conciliar: el widget saca 'move_line' de los diccionarios.
        transit_note = self._bankinplay_transit_note(counterparts)
        statement_line.process_reconciliation_oca(counterparts, [], new_aml)
        if entry:
            # Banco y cliente/proveedor también quedan contabilizados: los
            # ponen la línea del extracto y los documentos.
            entry.line_ids.write({'state': 'done'})
            entry._set_state('superseded', 'superseded', _(
                'Ajuste contabilizado con la conciliación de terceros'))
        self._mark_done('\n'.join(filter(None, [
            self._bankinplay_done_message(mode, new_aml), transit_note])))

    def _bankinplay_transit_note(self, counterparts):
        """Mensaje con los pagos (remesas) cuya cuenta puente se ha conciliado."""
        payments = self.env['account.payment']
        grouped = self.env['account.move']
        for vals in counterparts:
            payments |= vals['move_line'].payment_id
            move = vals['move_line'].move_id
            if 'grouped_payment_order_id' in move._fields and move.grouped_payment_order_id:
                grouped |= move
        if not payments and not grouped:
            return ''
        names = []
        for payment in payments:
            order = payment.payment_order_id.name \
                if 'payment_order_id' in payment._fields and payment.payment_order_id else ''
            names.append('%s (%s)' % (payment.name, order) if order else payment.name)
        for move in grouped:
            names.append('%s (%s)' % (move.name, move.grouped_payment_order_id.name))
        return _('Contra la cuenta puente de: %s') % ', '.join(names)

    def _bankinplay_check_balance(self, statement_line, counterparts, new_aml):
        """Para con un motivo claro si el asiento no cuadra con el banco."""
        rounding = statement_line.currency_id.rounding or 0.01
        diff = statement_line.amount + sum(
            v.get('debit', 0.0) - v.get('credit', 0.0)
            for v in list(counterparts) + list(new_aml))
        if not float_is_zero(diff, precision_rounding=rounding):
            raise UserError(_(
                "La conciliación del movimiento %(mov)s no cuadra con el banco: "
                "faltan %(diff).2f.") % {'mov': self.id_movimiento, 'diff': diff})

    def _bankinplay_done_message(self, mode, new_aml):
        if mode == 'overpayment':
            return _('Pagado de más: %.2f queda a cuenta del tercero') % sum(
                abs(d.importe) for d in self.document_ids
                if d.line_type == 'anticipo')
        if mode == 'adjustment':
            return _('Con el ajuste del asiento de BankInPlay')
        return ''

    def _build_counterparts(self, mode='exact'):
        """Contrapartidas 430/400 (conciliadas) + línea de anticipo (write-off).

        El lado (debe/haber) se toma del **saldo real del apunte de la factura**
        (``move_line.balance``), no del signo del movimiento bancario: factura con
        saldo deudor (>0) -> contrapartida al Haber; rectificativa/abono o factura
        de compra compensada (saldo acreedor <0) -> al Debe. Así un movimiento con
        documentos de distinto signo (compensación) cuadra el asiento.
        """
        self.ensure_one()
        payable = self.env.ref('account.data_account_type_payable')
        receivable = self.env.ref('account.data_account_type_receivable')
        anticipo_account = self._anticipo_account()

        documentos = self.document_ids.filtered(lambda d: d.line_type == 'documento')
        anticipos = self.document_ids.filtered(lambda d: d.line_type == 'anticipo')

        counterparts = []
        new_aml = []
        used = {}  # cuenta puente ya asignada en este movimiento
        for doc in documentos:
            move_line = doc._resolve_move_line()
            if (not move_line or move_line.parent_state != 'posted'
                    or move_line.account_id.user_type_id not in (payable, receivable)):
                doc.write({
                    'state': 'invalid',
                    'error_message': _('Apunte %s no válido (inexistente, de otra '
                                       'compañía, no contabilizado o cuenta no de '
                                       'cliente/proveedor)')
                    % (doc.id_documento_erp or ''),
                })
                continue
            doc.move_line_id = move_line.id
            # anticipos ligados por conciliacion_id (retención que cierra
            # factura). En un sobrepago no: van a cuenta del tercero (abajo).
            ant = anticipos.filtered(
                lambda a: mode != 'overpayment' and a.conciliacion_id
                and a.conciliacion_id == doc.conciliacion_id)
            ant_total = sum(abs(a.importe) for a in ant)
            if ant_total and not anticipo_account:
                raise UserError(_(
                    "Hay anticipo/retención en el movimiento %s pero no está "
                    "configurada la cuenta 'bankinplay.anticipo_account_code'.")
                    % self.id_movimiento)
            amount = abs(doc.importe_conciliado) + ant_total
            # Signo por el SALDO del apunte (debit-credit), robusto a apuntes con
            # débito/crédito negativo: factura = saldo deudor (>0) -> contrapartida
            # al Haber; rectificativa/abono o compra compensada = saldo acreedor
            # (<0) -> al Debe. (fix del descuadre en compensaciones, cf. v16)
            is_factura = move_line.balance > 0
            for target, part in self._bankinplay_doc_targets(
                    doc, move_line, amount, used):
                # Contra un pago pendiente de banco el lado lo da su propia
                # línea de la cuenta puente (mismo sentido que la factura).
                credit = target.balance > 0 if target != move_line else is_factura
                counterparts.append({
                    'move_line': target,
                    # Concepto en la 572; nº de factura en la 430 (§Fase 0 C)
                    'name': (move_line.move_id.name or move_line.name) if target == move_line
                    else '%s - %s' % (target.move_id.name, move_line.move_id.name),
                    'debit': 0.0 if credit else part,
                    'credit': part if credit else 0.0,
                })
            doc.state = 'done'
            if ant_total:
                # el anticipo/retención va al lado opuesto de la contrapartida
                new_aml.append({
                    'name': _('Anticipo/retención %s') % (doc.no_documento or ''),
                    'debit': ant_total if is_factura else 0.0,
                    'credit': 0.0 if is_factura else ant_total,
                    'account_id': anticipo_account.id,
                })
                ant.write({'state': 'done'})
        if mode == 'overpayment':
            new_aml += self._build_overpayment(anticipos, documentos)
        return counterparts, new_aml

    def _bankinplay_transit_lines(self, move_line):
        """Líneas de cuenta puente que siguen abiertas de los pagos de la factura.

        Son los pagos del mismo diario que el extracto ya conciliados con el
        apunte de la factura (una remesa de la OCA o un pago registrado a mano
        en ese banco): la factura está cerrada y lo que falta por conciliar con
        el banco es la línea de la cuenta puente (cobros/pagos pendientes,
        efectos en gestión de cobro...). Si la orden juntó sus pagos en un
        asiento agrupado, es la línea del total de ese asiento.
        """
        journal = self.statement_line_id.journal_id
        payments = self._bankinplay_matched_lines(move_line).mapped('payment_id').filtered(
            lambda p: p.state == 'posted' and p.journal_id == journal)
        lines = self.env['account.move.line']
        for payment in payments:
            liquidity = payment._seek_for_lines()[0].filtered(
                lambda l: l.account_id.reconcile
                and l.account_id != journal.default_account_id)
            lines |= liquidity.filtered(lambda l: not l.reconciled)
            for line in liquidity.filtered('reconciled'):
                lines |= self._bankinplay_grouped_lines(line)
        return lines.sorted(lambda l: (l.date, l.id))

    def _bankinplay_grouped_lines(self, line):
        """Línea abierta del asiento agrupado de una orden de pago.

        Con account_payment_order_grouped_output, al subir una orden con varios
        pagos se crea un asiento que concilia la cuenta puente de cada pago y
        deja una sola línea por el total en esa misma cuenta: la que espera al
        banco.
        """
        moves = self._bankinplay_matched_lines(line).mapped('move_id')
        if 'grouped_payment_order_id' not in moves._fields:
            return self.env['account.move.line']
        return moves.filtered('grouped_payment_order_id').mapped('line_ids').filtered(
            lambda l: l.account_id == line.account_id and not l.reconciled
            and l.parent_state == 'posted' and l.balance * line.balance > 0)

    def _bankinplay_doc_targets(self, doc, move_line, amount, used):
        """Dónde se concilia el importe de un documento: ``[(apunte, importe)]``.

        Primero la cuenta puente de los pagos de la factura que el banco aún
        no ha conciliado (la remesa: la factura ya está cerrada con el pago de
        la orden), después la propia factura. ``used`` lleva lo ya asignado a
        cada línea puente en este movimiento, porque un pago de remesa agrupa
        varias facturas del mismo cliente.
        """
        rounding = self.currency_id.rounding or 0.01
        targets = []
        for transit in self._bankinplay_transit_lines(move_line):
            if float_is_zero(amount, precision_rounding=rounding):
                break
            available = abs(transit.amount_residual) - used.get(transit.id, 0.0)
            if float_compare(available, 0.0, precision_rounding=rounding) <= 0:
                continue
            part = min(amount, available)
            used[transit.id] = used.get(transit.id, 0.0) + part
            targets.append((transit, part))
            amount -= part
        if float_is_zero(amount, precision_rounding=rounding):
            return targets
        if move_line.reconciled:
            payments = self._bankinplay_matched_lines(move_line).mapped('move_id.name')
            raise UserError(_(
                "El documento %(doc)s ya está conciliado en Odoo%(with)s y no "
                "queda ningún pago del diario %(journal)s pendiente de conciliar "
                "con el banco al que llevar %(amount)s. Concilia la línea del "
                "extracto a mano o quita el pago de la factura y reprocesa.") % {
                'doc': doc.no_documento or move_line.move_id.name,
                'with': _(' (con %s)') % ', '.join(payments) if payments else '',
                'journal': self.statement_line_id.journal_id.display_name,
                'amount': self._bankinplay_fmt(amount),
            })
        targets.append((move_line, amount))
        return targets

    def _bankinplay_matched_lines(self, move_line):
        """Apuntes con los que está conciliado (total o parcialmente) el apunte."""
        partials = move_line.matched_debit_ids | move_line.matched_credit_ids
        return (partials.mapped('debit_move_id')
                | partials.mapped('credit_move_id')) - move_line

    def _build_overpayment(self, anticipos, documentos):
        """El sobrepago queda en la cuenta del cliente/proveedor sin conciliar.

        Así Odoo lo ofrece como saldo a favor en sus otras facturas. Va al lado
        contrario del banco: cobro de más -> Haber de la 430; pago de más ->
        Debe de la 400.
        """
        is_cobro = self.statement_line_id.amount > 0
        new_aml = []
        for ant in anticipos:
            partner, account = self._bankinplay_overpayment_target(
                ant, documentos, is_cobro)
            amount = abs(ant.importe)
            new_aml.append({
                'name': _('A cuenta %s') % (self.descripcion or self.id_movimiento),
                'debit': 0.0 if is_cobro else amount,
                'credit': amount if is_cobro else 0.0,
                'account_id': account.id,
                'partner_id': partner.id,
            })
            ant.state = 'done'
        return new_aml

    def _bankinplay_overpayment_target(self, ant, documentos, is_cobro):
        """Tercero y cuenta del sobrepago: los de su factura, si va ligado a una."""
        doc = documentos.filtered(
            lambda d: d.move_line_id and d.conciliacion_id == ant.conciliacion_id)[:1] \
            or documentos.filtered('move_line_id')[:1]
        if doc and doc.move_line_id.partner_id:
            return doc.move_line_id.partner_id, doc.move_line_id.account_id
        partner = self.env['res.partner']
        code = (ant.codigo_erp_tercero or '').strip()
        if code.isdigit():
            partner = partner.browse(int(code)).exists()
        partner = partner or self.statement_line_id.partner_id
        if not partner:
            raise UserError(_(
                "El anticipo del movimiento %s no trae tercero: no se sabe a "
                "cuenta de quién dejarlo.") % self.id_movimiento)
        partner = partner.with_company(self.company_id)
        account = partner.property_account_receivable_id if is_cobro \
            else partner.property_account_payable_id
        return partner, account

    # ------------------------------------------------------------------
    # Upsert desde el callback (§Fase 2)
    # ------------------------------------------------------------------
    @api.model
    def _upsert_from_payload(self, data, company, log_entry=False):
        """Registra/actualiza movimientos y sus documentos/anticipos."""
        sociedades = (data or {}).get('sociedades') or []
        if not sociedades:
            return self.browse()
        documentos = sociedades[0].get('documentos') or []
        anticipos = sociedades[0].get('anticipos') or []

        grouped = {}
        for d in documentos:
            grouped.setdefault(str(d.get('id_movimiento')), {'doc': [], 'ant': []})['doc'].append(d)
        for a in anticipos:
            grouped.setdefault(str(a.get('id_movimiento')), {'doc': [], 'ant': []})['ant'].append(a)

        movements = self.browse()
        for id_mov, groups in grouped.items():
            if not id_mov or id_mov == 'None':
                continue
            movement = self.search([
                ('company_id', '=', company.id),
                ('id_movimiento', '=', id_mov),
            ], limit=1)
            head_vals = {
                'company_id': company.id,
                'id_movimiento': id_mov,
                'log_id': log_entry.id if log_entry else False,
            }
            sample = (groups['doc'] or groups['ant'])[0]
            head_vals['descripcion'] = sample.get('descripcion_movimiento')
            head_vals['cuenta_bancaria'] = sample.get('cuenta_bancaria') \
                or (sample.get('info_cuenta_bancaria') or {}).get('cuenta_completa')
            if movement:
                if movement.state not in ('done',):
                    movement.write(head_vals)
            else:
                movement = self.create(head_vals)
            movement._upsert_lines(groups['doc'], groups['ant'], log_entry)
            movement._recompute_state()
            movements |= movement
        return movements

    def _upsert_lines(self, documentos, anticipos, log_entry=False):
        self.ensure_one()
        Doc = self.env['bankinplay.conciliation.document']
        for d in documentos:
            self._upsert_one_line(Doc, 'documento', d, log_entry)
        for a in anticipos:
            self._upsert_one_line(Doc, 'anticipo', a, log_entry)

    def _upsert_one_line(self, Doc, line_type, payload, log_entry=False):
        self.ensure_one()
        vals = {
            'movement_id': self.id,
            'line_type': line_type,
            'id_documento_erp': str(payload.get('id_documento_erp') or ''),
            'conciliacion_id': str(payload.get('conciliacion_id') or ''),
            'no_documento': payload.get('no_documento'),
            'importe': payload.get('importe') or 0.0,
            'importe_conciliado': payload.get('importe_conciliado') or 0.0,
            'importe_pendiente': payload.get('importe_pendiente') or 0.0,
            'importe_retencion': payload.get('importe_retencion') or 0.0,
            'signo': payload.get('signo_movimiento'),
            'nif_tercero': payload.get('nif_tercero'),
            'razon_social_tercero': payload.get('razon_social_tercero'),
            'codigo_erp_tercero': payload.get('codigo_erp_tercero'),
            'log_id': log_entry.id if log_entry else False,
        }
        existing = Doc.search([
            ('movement_id', '=', self.id),
            ('line_type', '=', line_type),
            ('conciliacion_id', '=', vals['conciliacion_id']),
            ('id_documento_erp', '=', vals['id_documento_erp']),
        ], limit=1)
        if existing:
            if existing.state != 'done':
                existing.write(vals)
        else:
            Doc.create(vals)


class BankinplayConciliationDocument(models.Model):
    _name = 'bankinplay.conciliation.document'
    _description = 'BankInPlay - Documento/anticipo de conciliación'

    movement_id = fields.Many2one(
        'bankinplay.conciliation.movement', required=True,
        ondelete='cascade', index=True)
    company_id = fields.Many2one(
        related='movement_id.company_id', store=True)
    currency_id = fields.Many2one(related='movement_id.currency_id')
    line_type = fields.Selection(
        [('documento', 'Documento'), ('anticipo', 'Anticipo')],
        string='Tipo', required=True, default='documento')
    id_documento_erp = fields.Char(string='ID apunte Odoo')
    conciliacion_id = fields.Char(string='ID conciliación BankInPlay', index=True)
    no_documento = fields.Char(string='Nº documento')
    importe = fields.Monetary(currency_field='currency_id')
    importe_conciliado = fields.Monetary(currency_field='currency_id')
    importe_pendiente = fields.Monetary(currency_field='currency_id')
    importe_retencion = fields.Monetary(currency_field='currency_id')
    signo = fields.Char()
    nif_tercero = fields.Char()
    razon_social_tercero = fields.Char()
    codigo_erp_tercero = fields.Char()
    move_line_id = fields.Many2one('account.move.line', string='Factura (apunte)')
    state = fields.Selection(
        [('pending', 'Pendiente'), ('valid', 'Válido'),
         ('invalid', 'No válido'), ('done', 'Conciliado')],
        default='pending')
    error_message = fields.Text()
    log_id = fields.Many2one('bankinplay.log', ondelete='set null')

    _sql_constraints = [
        ('uniq_doc',
         'unique(movement_id, line_type, conciliacion_id, id_documento_erp)',
         'Documento duplicado en el movimiento.'),
    ]

    def _resolve_move_line(self):
        self.ensure_one()
        if not self.id_documento_erp or not self.id_documento_erp.isdigit():
            return self.env['account.move.line']
        move_line = self.env['account.move.line'].browse(int(self.id_documento_erp)).exists()
        # Solo apuntes de la compañía del movimiento: el id viene de BankInPlay.
        if move_line.company_id != self.company_id:
            return self.env['account.move.line']
        return move_line


class BankinplayConciliationAttempt(models.Model):
    _name = 'bankinplay.conciliation.attempt'
    _description = 'BankInPlay - Intento de conciliación'
    _order = 'date desc'

    movement_id = fields.Many2one(
        'bankinplay.conciliation.movement', required=True,
        ondelete='cascade', index=True)
    date = fields.Datetime(default=fields.Datetime.now, readonly=True)
    result = fields.Selection(
        [('success', 'OK'), ('error', 'Error'), ('skipped', 'Omitido'),
         ('waiting', 'En espera'), ('superseded', 'Sustituido'),
         ('conflict', 'Conflicto'), ('undone', 'Deshecho')])
    message = fields.Text()
    document_id = fields.Many2one(
        'bankinplay.conciliation.document', ondelete='set null')
    log_id = fields.Many2one('bankinplay.log', ondelete='set null')
    user_id = fields.Many2one('res.users', default=lambda self: self.env.user)
