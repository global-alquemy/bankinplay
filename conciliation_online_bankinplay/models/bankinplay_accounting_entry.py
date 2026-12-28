# 2026 Alquemy
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl.html).
"""Inbox de asientos contables.

Un movimiento -> un asiento completo y cuadrado (banco + contrapartidas).
Contabiliza sin conciliar. Coordina con terceros: si la contrapartida es de
cliente/proveedor, cede a terceros (con gracia + fallback). Ver SPEC §4.4/4.5, §9.4.
"""
import logging
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import float_compare, float_is_zero

_logger = logging.getLogger(__name__)

DEFAULT_GRACE_DAYS = 5
# odoo16: tipos de cuenta de cliente/proveedor (antes internal_type)
RECEIVABLE_PAYABLE = ('asset_receivable', 'liability_payable')
# Tipos de cuenta de banco/caja (antes internal_type 'liquidity')
LIQUIDITY = ('asset_cash', 'liability_credit_card')


class BankinplayAccountingEntry(models.Model):
    _name = 'bankinplay.accounting.entry'
    _inherit = 'bankinplay.inbox.mixin'
    _description = 'BankInPlay - Asiento contable'

    cuenta_bancaria = fields.Char(string='Cuenta bancaria')
    banco = fields.Char(string='Banco (BIC)')
    no_asiento = fields.Integer(string='Nº asiento (lote)')
    divisa = fields.Char(string='Divisa BankInPlay')
    pdf_bancario = fields.Char(string='PDF bancario')
    hold_until = fields.Datetime(string='En gracia hasta')
    line_ids = fields.One2many(
        'bankinplay.accounting.entry.line', 'entry_id', string='Apuntes')
    attempt_ids = fields.One2many(
        'bankinplay.accounting.entry.attempt', 'entry_id', string='Intentos')

    _sql_constraints = [
        ('uniq_company_movimiento',
         'unique(company_id, id_movimiento)',
         'Ya existe un asiento con ese id de movimiento para la compañía.'),
    ]

    def _create_attempt(self, result, message):
        self.env['bankinplay.accounting.entry.attempt'].create({
            'entry_id': self.id,
            'result': result,
            'message': message or '',
            'log_id': self.log_id.id if self.log_id else False,
        })

    # ------------------------------------------------------------------
    # Clasificación cliente/proveedor (§9.4)
    # ------------------------------------------------------------------
    def _is_tercero_type(self):
        """True si alguna contrapartida (no banco) es de cliente/proveedor."""
        self.ensure_one()
        excludes = (self.env['ir.config_parameter'].sudo().get_param(
            'bankinplay.asiento_hold_account_excludes') or '')
        excludes = [c.strip() for c in excludes.split(',') if c.strip()]
        bank_code = self.statement_line_id.journal_id.default_account_id.code \
            if self.statement_line_id else None
        for line in self.line_ids:
            if bank_code and line.cuenta_contable == bank_code:
                continue
            if line.cuenta_contable in excludes:
                continue
            account = self.env['account.account'].search([
                ('code', '=', line.cuenta_contable),
                ('company_id', '=', self.company_id.id),
            ], limit=1)
            if account and account.account_type in RECEIVABLE_PAYABLE:
                return True
        return False

    # ------------------------------------------------------------------
    # Asientos de ajuste: BankInPlay manda solo la diferencia del movimiento
    # (p. ej. 572 Haber 0,01 / 659 Debe 0,01) y la conciliación de terceros
    # pone el resto. Solos no cuadran con la línea de extracto.
    # ------------------------------------------------------------------
    @staticmethod
    def _bankinplay_line_balance(line):
        return line.importe if line.debe_haber == 'D' else -line.importe

    def _bankinplay_bank_codes(self, statement_line):
        """Códigos de banco del movimiento, como en ``_build_apuntes``."""
        liquidity, _susp, _other = statement_line._seek_for_lines()
        accounts = liquidity.account_id | statement_line.journal_id.default_account_id
        return set(filter(None, accounts.mapped('code')))

    def _bankinplay_covers_line(self, statement_line):
        """True si el asiento trae el movimiento entero (se contabiliza solo).

        Su apunte de banco es el importe del extracto: en la cuenta del diario
        o, si no viene en ella (histórico de póliza), en otra por importe y lado.
        """
        self.ensure_one()
        rounding = statement_line.currency_id.rounding or 0.01
        amount = abs(statement_line.amount)
        side = 'H' if statement_line.amount < 0 else 'D'
        bank_codes = self._bankinplay_bank_codes(statement_line)
        by_code = self.line_ids.filtered(lambda l: l.cuenta_contable in bank_codes)
        return any(
            line.debe_haber == side
            and float_is_zero(line.importe - amount, precision_rounding=rounding)
            for line in (by_code or self.line_ids))

    def _bankinplay_account(self, code):
        return self.env['account.account'].search([
            ('code', '=', code),
            ('company_id', '=', self.company_id.id),
        ], limit=1)

    def _bankinplay_adjustment_lines(self, statement_line, with_terms=False):
        """Apuntes de ajuste: los que no son de banco.

        Sin ``with_terms`` tampoco los de cliente/proveedor: en un asiento
        completo (banco + 430 + diferencia) la 430 ya la ponen los documentos
        de terceros. Con ``with_terms`` sí: la cuenta del ajuste puede ser de
        tipo a cobrar/pagar (p. ej. una cuenta puente para cerrarla a mano).
        """
        self.ensure_one()
        bank_codes = self._bankinplay_bank_codes(statement_line)
        skip_types = LIQUIDITY if with_terms else LIQUIDITY + RECEIVABLE_PAYABLE
        lines = self.env['bankinplay.accounting.entry.line']
        for line in self.line_ids:
            if line.cuenta_contable in bank_codes:
                continue
            account = self._bankinplay_account(line.cuenta_contable)
            if account and account.account_type in skip_types:
                continue
            lines |= line
        return lines

    def _bankinplay_adjustment_balance(self, statement_line, with_terms=False):
        """Debe - Haber de los apuntes de ajuste (>0 gasto, <0 ingreso)."""
        return sum(self._bankinplay_line_balance(line) for line in
                   self._bankinplay_adjustment_lines(statement_line, with_terms))

    def _bankinplay_adjustment_gap(self, statement_line, with_terms=False):
        """Lo que el ajuste suma al banco sobre los documentos de terceros.

        En el sentido del movimiento: una pérdida de 0,01 en un cobro hace que
        entre 0,01 menos que la factura (-0,01); en un pago, que salga 0,01 más.
        """
        balance = self._bankinplay_adjustment_balance(statement_line, with_terms)
        return -balance if statement_line.amount > 0 else balance

    def _bankinplay_adjustment_closing(self, statement_line, gap):
        """Con qué apuntes cierra el ajuste la diferencia ``gap``.

        Devuelve ``False`` (sin los de cliente/proveedor), ``True`` (con ellos)
        o ``None`` si no la cierra de ninguna forma.
        """
        self.ensure_one()
        rounding = statement_line.currency_id.rounding or 0.01
        for with_terms in (False, True):
            lines = self._bankinplay_adjustment_lines(statement_line, with_terms)
            if lines and float_compare(
                    gap, self._bankinplay_adjustment_gap(statement_line, with_terms),
                    precision_rounding=rounding) == 0:
                return with_terms
        return None

    def _bankinplay_in_grace(self):
        self.ensure_one()
        return bool(self.hold_until and fields.Datetime.now() < self.hold_until)

    def _is_ready(self):
        self.ensure_one()
        if not self.statement_line_id:
            return False
        # Un ajuste espera a su conciliación de terceros sin gastar intentos.
        if not self._bankinplay_covers_line(self.statement_line_id):
            return not (self._terceros_movement() or self._bankinplay_in_grace())
        return True

    def _bankinplay_waiting_reason(self):
        self.ensure_one()
        reason = super()._bankinplay_waiting_reason()
        if reason:
            return reason
        if not self._bankinplay_covers_line(self.statement_line_id):
            if self._terceros_movement():
                return _('Solo trae la diferencia del movimiento: se contabiliza '
                         'con su conciliación de terceros.')
            until = self.hold_until and fields.Datetime.context_timestamp(
                self, self.hold_until).strftime('%d/%m/%Y %H:%M')
            return _('Solo trae la diferencia del movimiento: espera a la '
                     'conciliación de terceros hasta %s.') % (until or '-')
        return False

    def _terceros_movement(self):
        self.ensure_one()
        return self.env['bankinplay.conciliation.movement'].search([
            ('company_id', '=', self.company_id.id),
            ('id_movimiento', '=', self.id_movimiento),
        ], limit=1)

    # ------------------------------------------------------------------
    # Procesado (§9.4 coordinación)
    # ------------------------------------------------------------------
    def _process_one(self):
        self.ensure_one()
        statement_line = self.statement_line_id or self._find_statement_line()
        if not statement_line:
            self._set_state('waiting', 'waiting', 'Sin línea de extracto')
            return
        if statement_line != self.statement_line_id:
            self.statement_line_id = statement_line.id

        # Coordinación: si es de cliente/proveedor, terceros tiene precedencia.
        if self._is_tercero_type():
            terceros = self._terceros_movement()
            if terceros and terceros.state == 'done':
                self._set_state('superseded', 'superseded',
                                'Contabilizado por terceros')
                return
            if terceros and terceros.state in ('waiting', 'ready', 'error'):
                self._set_state('superseded', 'superseded',
                                'En manos de terceros')
                return
            # No hay terceros todavía: esperar la gracia.
            if self.hold_until and fields.Datetime.now() < self.hold_until:
                self._set_state('waiting', 'waiting',
                                'En gracia esperando documentos de terceros')
                return
            # Gracia expirada -> fallback genérico (se contabiliza igual, marcado).

        if statement_line.is_reconciled:
            self._set_state('superseded', 'superseded',
                            'La línea de extracto ya estaba conciliada')
            return

        if not self._bankinplay_covers_line(statement_line):
            if self._terceros_movement() or self._bankinplay_in_grace():
                self._set_state('waiting', 'waiting', _(
                    'Solo trae la diferencia del movimiento: se contabiliza '
                    'con su conciliación de terceros'))
                return
            self._mark_error(_(
                'El asiento solo trae la diferencia del movimiento, no el '
                'importe entero, y no ha llegado la conciliación de terceros '
                'que lo completa.'))
            return

        new_aml, replace_bank_line = self._build_apuntes()
        if not new_aml:
            self._mark_error('Sin apuntes válidos para contabilizar')
            return
        statement_line._bankinplay_apply_reconciliation(
            [], new_aml, replace_bank_line=replace_bank_line)
        statement_line.write({'bankinplay_conciliation': True})
        fallback = self._is_tercero_type()
        self._mark_done(
            _('Contabilizado en genérico por falta de documentos') if fallback else '')

    def _build_apuntes(self, adjustment_only=False, with_terms=False):
        """Construye los apuntes (new_aml) y decide cómo tratar la pata de banco.
        Devuelve ``(new_aml, replace_bank_line)``.

        El apunte de banco se localiza primero por CÓDIGO de cuenta (la de liquidez
        del asiento del extracto o la del diario). Si BankInPlay lo manda en una
        cuenta distinta —p.ej. los movimientos históricos de una póliza de crédito
        van en la 5201... y no en la cuenta corriente del diario (572...)— se
        localiza por IMPORTE + LADO respecto al movimiento del extracto.

        Dos modos según dónde contabilice BankInPlay el banco:

        * **Coincide con el diario** (caso normal, p.ej. movimientos actuales): se
          SALTA la pata de banco; el asiento del extracto ya aporta su línea de
          liquidez en la cuenta del diario. ``replace_bank_line=False``.
        * **Cuenta distinta a la del diario** (histórico de línea de crédito): se
          RESPETA la cuenta de BankInPlay. La pata de banco se contabiliza en ESA
          cuenta (5201...) y se elimina la línea de liquidez del diario. Odoo la
          acepta como línea de banco (fallback de ``_seek_for_lines``) si la cuenta
          es de tipo 'Banco y efectivo' o 'Tarjeta de crédito' —lo propio de una
          póliza de crédito—. Así el histórico queda en la cuenta antigua, que es
          lo contablemente correcto. ``replace_bank_line=True``.
        """
        self.ensure_one()
        AA = self.env['account.account']
        sl = self.statement_line_id
        liquidity, _susp, _other = sl._seek_for_lines()
        journal_account = sl.journal_id.default_account_id
        bank_codes = set(filter(None, liquidity.mapped('account_id.code')))
        if journal_account.code:
            bank_codes.add(journal_account.code)
        bank_side = 'H' if sl.amount < 0 else 'D'  # pago -> haber, cobro -> debe

        # Localizar el apunte de banco: primero por código (== cuenta del diario);
        # si no casa, por importe + lado (BankInPlay lo manda en otra cuenta).
        bank_line = None
        matched_by_code = False
        resto = []
        for line in self.line_ids:
            if bank_line is None and line.cuenta_contable in bank_codes:
                bank_line = line
                matched_by_code = True
                continue
            resto.append(line)
        if bank_line is None:
            for i, line in enumerate(resto):
                if line.debe_haber == bank_side and abs((line.importe or 0.0) - abs(sl.amount)) < 0.005:
                    bank_line = resto.pop(i)
                    break

        # Decidir modo. Solo cuando el banco NO casó por código puede ir en cuenta
        # distinta a la del diario (histórico de línea de crédito).
        replace_bank_line = False
        lines_to_post = resto
        if bank_line is not None and not matched_by_code:
            bank_account = AA.search([
                ('code', '=', bank_line.cuenta_contable),
                ('company_id', '=', self.company_id.id),
            ], limit=1)
            if bank_account and bank_account == journal_account:
                # Misma cuenta con distinto formato de código: modo normal (saltar).
                pass
            elif not bank_account:
                raise UserError(_(
                    "La cuenta de banco %s que envía BankInPlay para el movimiento "
                    "%s no existe en Odoo.")
                    % (bank_line.cuenta_contable, self.id_movimiento))
            elif bank_account.account_type not in ('asset_cash', 'liability_credit_card'):
                raise UserError(_(
                    "El movimiento %(mov)s contabiliza el banco en la cuenta %(cta)s, "
                    "distinta de la del diario del extracto (%(diario)s). Para conciliar "
                    "el extracto contra ella, la cuenta %(cta)s debe ser de tipo "
                    "'Banco y efectivo' o 'Tarjeta de crédito' (es una línea de "
                    "crédito). Cambia el tipo de la cuenta y reprocesa.") % {
                        'mov': self.id_movimiento,
                        'cta': bank_account.code,
                        'diario': journal_account.code or '-',
                    })
            else:
                # Respetar a BankInPlay: la pata de banco va a su cuenta (5201...) y
                # se elimina la línea de liquidez del diario en el helper.
                replace_bank_line = True
                lines_to_post = [bank_line] + resto

        skip_types = LIQUIDITY if with_terms else LIQUIDITY + RECEIVABLE_PAYABLE
        # La pata de banco que no se contabiliza la pone la propia línea del
        # extracto: queda contabilizada con ella.
        if bank_line is not None and bank_line not in lines_to_post:
            bank_line.state = 'done'
        new_aml = []
        for line in lines_to_post:
            account = AA.search([
                ('code', '=', line.cuenta_contable),
                ('company_id', '=', self.company_id.id),
            ], limit=1)
            if not account:
                line.write({
                    'state': 'invalid',
                    'error_message': _('Cuenta %s no encontrada') % line.cuenta_contable,
                })
                raise UserError(_(
                    "Cuenta contable %s no encontrada para el movimiento %s")
                    % (line.cuenta_contable, self.id_movimiento))
            # Con adjustment_only, solo los de ajuste para sumarlos a la
            # conciliación de terceros: los de cliente/proveedor ya los ponen
            # los documentos (salvo with_terms, ver _bankinplay_adjustment_lines).
            if adjustment_only and account.account_type in skip_types:
                line.state = 'done'
                continue
            analytic = line._resolve_analytic()
            debit = line.importe if line.debe_haber == 'D' else 0.0
            credit = line.importe if line.debe_haber == 'H' else 0.0
            new_aml.append({
                'name': self.descripcion or line.cuenta_contable,
                'debit': debit,
                'credit': credit,
                'account_id': account.id,
                # odoo16: analítica por distribución (no analytic_account_id)
                'analytic_distribution': {str(analytic.id): 100.0} if analytic else False,
                'partner_id': self.statement_line_id.partner_id.id
                if self.statement_line_id.partner_id else False,
            })
            line.state = 'done'
        return new_aml, replace_bank_line

    # ------------------------------------------------------------------
    # Upsert desde el callback
    # ------------------------------------------------------------------
    @api.model
    def _upsert_from_payload(self, data, company, log_entry=False):
        results = (data or {}).get('results') or {}
        asientos = results.get('asientos') or []
        grace_days = self._get_param_int('bankinplay.asiento_grace_days', DEFAULT_GRACE_DAYS)
        hold_until = fields.Datetime.now() + timedelta(days=grace_days)
        entries = self.browse()
        for asiento in asientos:
            id_mov = str(asiento.get('movimiento_id') or '')
            if not id_mov or id_mov == 'None':
                continue
            entry = self.search([
                ('company_id', '=', company.id),
                ('id_movimiento', '=', id_mov),
            ], limit=1)
            head_vals = {
                'company_id': company.id,
                'id_movimiento': id_mov,
                'cuenta_bancaria': asiento.get('cuenta_bancaria'),
                'banco': asiento.get('banco'),
                'no_asiento': asiento.get('no_asiento') or 0,
                'divisa': asiento.get('divisa'),
                'descripcion': asiento.get('descripcion'),
                'pdf_bancario': asiento.get('pdfBancario'),
                'log_id': log_entry.id if log_entry else False,
            }
            if entry:
                if entry.state != 'done':
                    entry.write(head_vals)
            else:
                head_vals['hold_until'] = hold_until
                entry = self.create(head_vals)
            entry._upsert_apuntes(asiento.get('apuntes') or [], log_entry)
            entry._recompute_state()
            entries |= entry
        return entries

    def _upsert_apuntes(self, apuntes, log_entry=False):
        self.ensure_one()
        Line = self.env['bankinplay.accounting.entry.line']
        for ap in apuntes:
            codigo_analitico = False
            for analitica in (ap.get('analitica') or []):
                for desglose in (analitica.get('desglose') or []):
                    codigo_analitico = desglose.get('codigo_analitico')
            vals = {
                'entry_id': self.id,
                'no_apunte': ap.get('no_apunte') or 0,
                'cuenta_contable': str(ap.get('cuenta_contable') or ''),
                'debe_haber': ap.get('debe_haber'),
                'importe': ap.get('importe') or 0.0,
                'codigo_analitico': codigo_analitico,
                'log_id': log_entry.id if log_entry else False,
            }
            existing = Line.search([
                ('entry_id', '=', self.id),
                ('no_apunte', '=', vals['no_apunte']),
                ('cuenta_contable', '=', vals['cuenta_contable']),
            ], limit=1)
            if existing:
                if existing.state != 'done':
                    existing.write(vals)
            else:
                Line.create(vals)


class BankinplayAccountingEntryLine(models.Model):
    _name = 'bankinplay.accounting.entry.line'
    _description = 'BankInPlay - Apunte de asiento contable'
    _order = 'no_apunte'

    entry_id = fields.Many2one(
        'bankinplay.accounting.entry', required=True,
        ondelete='cascade', index=True)
    company_id = fields.Many2one(related='entry_id.company_id', store=True)
    currency_id = fields.Many2one(related='entry_id.currency_id')
    no_apunte = fields.Integer(string='Nº apunte')
    cuenta_contable = fields.Char(string='Cuenta contable')
    debe_haber = fields.Selection([('D', 'Debe'), ('H', 'Haber')])
    importe = fields.Monetary(currency_field='currency_id')
    account_id = fields.Many2one('account.account', string='Cuenta')
    codigo_analitico = fields.Char(string='Código analítico')
    analytic_account_id = fields.Many2one(
        'account.analytic.account', string='Cuenta analítica')
    state = fields.Selection(
        [('pending', 'Pendiente'), ('invalid', 'No válido'),
         ('done', 'Contabilizado')], default='pending')
    error_message = fields.Text()
    log_id = fields.Many2one('bankinplay.log', ondelete='set null')

    def _resolve_analytic(self):
        self.ensure_one()
        if not self.codigo_analitico:
            return self.env['account.analytic.account']
        Analytic = self.env['account.analytic.account']
        account = Analytic.search([
            ('code', '=', self.codigo_analitico),
            ('company_id', '=', self.company_id.id),
        ], limit=1)
        if not account:
            account = Analytic.search([
                ('name', 'ilike', self.codigo_analitico),
                ('company_id', '=', self.company_id.id),
            ], limit=1)
        if account:
            self.analytic_account_id = account.id
        return account


class BankinplayAccountingEntryAttempt(models.Model):
    _name = 'bankinplay.accounting.entry.attempt'
    _description = 'BankInPlay - Intento de asiento contable'
    _order = 'date desc'

    entry_id = fields.Many2one(
        'bankinplay.accounting.entry', required=True,
        ondelete='cascade', index=True)
    date = fields.Datetime(default=fields.Datetime.now, readonly=True)
    result = fields.Selection(
        [('success', 'OK'), ('error', 'Error'), ('skipped', 'Omitido'),
         ('waiting', 'En espera'), ('superseded', 'Sustituido'),
         ('conflict', 'Conflicto'), ('undone', 'Deshecho')])
    message = fields.Text()
    line_id = fields.Many2one(
        'bankinplay.accounting.entry.line', ondelete='set null')
    log_id = fields.Many2one('bankinplay.log', ondelete='set null')
    user_id = fields.Many2one('res.users', default=lambda self: self.env.user)
