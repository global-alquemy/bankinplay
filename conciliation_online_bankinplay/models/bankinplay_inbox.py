# 2026 Alquemy
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl.html).
"""Base común del inbox durable de BankInPlay.

Patrón bandeja de entrada: el webhook solo registra (upsert) y un cron
procesa de forma idempotente, con estado, reintentos e histórico.
Ver SPEC_inbox_bankinplay.md.
"""
import logging
import re
from datetime import timedelta

from odoo import _, api, fields, models

_logger = logging.getLogger(__name__)

INBOX_STATES = [
    ('waiting', 'En espera'),
    ('ready', 'Listo'),
    ('done', 'Contabilizado'),
    ('error', 'Error'),
    ('skipped', 'Omitido'),
    ('superseded', 'Sustituido'),
    ('conflict', 'Conflicto'),
    ('undone', 'Deshecho'),
]

DEFAULT_BATCH = 10
DEFAULT_RETRY_MINUTES = 60


class BankinplayInboxMixin(models.AbstractModel):
    _name = 'bankinplay.inbox.mixin'
    _description = 'BankInPlay Inbox - base común'
    _order = 'create_date desc'

    company_id = fields.Many2one(
        'res.company', string='Compañía', required=True, index=True)
    id_movimiento = fields.Char(
        string='ID movimiento BankInPlay', required=True, index=True)
    statement_line_id = fields.Many2one(
        'account.bank.statement.line', string='Línea de extracto')
    currency_id = fields.Many2one(
        'res.currency', string='Divisa',
        default=lambda self: self.env.company.currency_id)
    fecha = fields.Date(string='Fecha')
    descripcion = fields.Char(string='Descripción')
    state = fields.Selection(
        INBOX_STATES, string='Estado', default='waiting',
        required=True, index=True, copy=False)
    attempts = fields.Integer(string='Nº de intentos', default=0, copy=False)
    last_attempt = fields.Datetime(string='Último intento', copy=False)
    last_error = fields.Text(string='Último error', copy=False)
    waiting_reason = fields.Char(string='Motivo de la espera', copy=False)
    log_id = fields.Many2one(
        'bankinplay.log', string='Log origen', ondelete='set null')

    # ------------------------------------------------------------------
    # Configuración
    # ------------------------------------------------------------------
    @api.model
    def _get_param_int(self, key, default):
        val = self.env['ir.config_parameter'].sudo().get_param(key, default)
        try:
            return int(val)
        except (TypeError, ValueError):
            return default

    # ------------------------------------------------------------------
    # Resolución de línea de extracto (§5.1)
    # ------------------------------------------------------------------
    def _find_statement_line(self):
        """Resuelve la línea de extracto por unique_import_id.

        El importador lo guarda como ``<cuenta>-<diario>-<id_movimiento>``. Se
        busca por SUFIJO EXACTO: un ``like`` ("contiene") casaba también líneas
        cuyo id de movimiento o IBAN contienen este id, y vinculaba la línea
        equivocada. Si hay varias, desempata por la cuenta bancaria del payload
        (como el handler antiguo); si sigue habiendo duda, no vincula ninguna.
        """
        lines = self._bankinplay_candidate_lines()
        return lines if len(lines) == 1 else lines.browse()

    @staticmethod
    def _bankinplay_sanitize_account(number):
        """Como OCA al montar el unique_import_id: sin espacios ni símbolos."""
        return re.sub(r'\W+', '', number or '').upper()

    def _bankinplay_candidate_lines(self):
        """Líneas de extracto que pueden ser este movimiento (0, 1 o varias)."""
        self.ensure_one()
        StLine = self.env['account.bank.statement.line']
        id_mov = (self.id_movimiento or '').strip()
        if not id_mov.isdigit():
            return StLine
        lines = StLine.search([
            ('company_id', '=', self.company_id.id),
            ('unique_import_id', '=like', '%-' + id_mov),
        ])
        if len(lines) > 1 and self.cuenta_bancaria:
            prefix = self._bankinplay_sanitize_account(self.cuenta_bancaria) + '-'
            lines = lines.filtered(
                lambda line: line.unique_import_id.upper().startswith(prefix))
        if len(lines) > 1:
            # Los diarios sin cuenta bancaria recibieron en noviembre los
            # movimientos de todas las cuentas: su copia no lleva IBAN delante
            # (``<diario>-<id>``) y no es la buena.
            with_account = lines.filtered(
                lambda line: line.unique_import_id.count('-') >= 2)
            if with_account:
                lines = with_account
        return lines

    def _bankinplay_line_reason(self):
        """Por qué no hay línea de extracto vinculada."""
        self.ensure_one()
        lines = self._bankinplay_candidate_lines()
        if not lines:
            return _('No hay ninguna línea de extracto con el movimiento %s: '
                     'falta descargar el extracto de esa cuenta y fecha.') % self.id_movimiento
        return _('Hay %(n)d líneas de extracto con el movimiento %(mov)s '
                 '(%(where)s) y no se sabe cuál es.') % {
            'n': len(lines), 'mov': self.id_movimiento,
            'where': ', '.join(lines.mapped(
                lambda line: '%s %s' % (line.journal_id.code or '',
                                        line.statement_id.name or line.date)))}

    def _bankinplay_waiting_reason(self):
        """Motivo de la espera, para que se vea en la bandeja. Lo amplía cada flujo."""
        self.ensure_one()
        if not self.statement_line_id:
            return self._bankinplay_line_reason()
        return False

    def _bankinplay_account_by_code(self, code):
        """Cuenta de la compañía del registro con ese código.

        En Odoo 18 una cuenta puede ser de varias compañías (``company_ids``) y
        su código depende de la compañía activa: se busca con la del registro.
        """
        self.ensure_one()
        Account = self.env['account.account'].with_company(self.company_id)
        return Account.search([
            *Account._check_company_domain(self.company_id),
            ('code', '=', code),
        ], limit=1)

    def _is_ready(self):
        """Readiness específico del flujo. Por defecto, con línea de extracto basta."""
        self.ensure_one()
        return bool(self.statement_line_id)

    def _recompute_state(self):
        """Recalcula waiting/ready (y el motivo de la espera). No toca estados terminales."""
        self.ensure_one()
        if self.state not in ('waiting', 'ready'):
            return
        if not self.statement_line_id:
            line = self._find_statement_line()
            if line:
                self.statement_line_id = line.id
        state = 'ready' if (self.statement_line_id and self._is_ready()) else 'waiting'
        vals = {
            'state': state,
            'waiting_reason': self._bankinplay_waiting_reason() if state == 'waiting' else False,
        }
        # El cron pasa por todos los que esperan: solo escribe si algo cambia.
        vals = {k: v for k, v in vals.items() if (self[k] or False) != v}
        if vals:
            self.write(vals)

    # ------------------------------------------------------------------
    # Procesado por lotes (cron) (§8)
    # ------------------------------------------------------------------
    @api.model
    def _process_pending(self):
        """Punto de entrada del cron. Re-evalúa waiting y procesa un lote."""
        # 1) re-evaluar waiting (solo lectura, sin gastar cupo)
        self._reevaluate_waiting()
        # 2) coger lote de ready/error (con backoff en error)
        batch = self._get_param_int('bankinplay.conciliation_batch_size', DEFAULT_BATCH)
        retry_minutes = self._get_param_int('bankinplay.error_retry_minutes', DEFAULT_RETRY_MINUTES)
        cutoff = fields.Datetime.now() - timedelta(minutes=retry_minutes)
        domain = [
            '|', ('state', '=', 'ready'),
            '&', ('state', '=', 'error'),
            '|', ('last_attempt', '=', False), ('last_attempt', '<', cutoff),
        ]
        records = self.search(
            domain, order='state desc, last_attempt asc, id asc', limit=batch)
        for rec in records:
            try:
                with self.env.cr.savepoint():
                    rec._process_one()
                self.env.cr.commit()
            except Exception as e:  # noqa: BLE001 - aislamos por registro
                _logger.exception(
                    "BankInPlay inbox: error procesando %s %s",
                    self._name, rec.id_movimiento)
                rec._mark_error(str(e))
                self.env.cr.commit()

    @api.model
    def _reevaluate_waiting(self):
        """Resuelve línea y readiness de los waiting; promociona a ready."""
        for rec in self.search([('state', '=', 'waiting')]):
            try:
                rec._recompute_state()
            except Exception:  # noqa: BLE001
                _logger.exception(
                    "BankInPlay inbox: error re-evaluando %s %s",
                    self._name, rec.id_movimiento)

    def _process_one(self):
        """Contabiliza un movimiento. A implementar por cada flujo."""
        raise NotImplementedError

    # ------------------------------------------------------------------
    # Transiciones de estado + histórico de intentos
    # ------------------------------------------------------------------
    def _set_state(self, state, result, message=''):
        self.ensure_one()
        vals = {
            'state': state,
            'last_attempt': fields.Datetime.now(),
            # El error anterior ya no vale cuando cambia de estado (si no, un
            # registro en espera seguía enseñando un error de hace días).
            'last_error': message if state == 'error' else False,
            'waiting_reason': message if state == 'waiting' else False,
        }
        if state in ('error', 'done'):
            vals['attempts'] = self.attempts + 1
        self.write(vals)
        self._create_attempt(result, message)

    def _mark_done(self, message=''):
        self._set_state('done', 'success', message)

    def _mark_error(self, message):
        self._set_state('error', 'error', message)

    def _create_attempt(self, result, message):
        """Crea el registro de histórico. A implementar por cada flujo."""
        raise NotImplementedError

    # ------------------------------------------------------------------
    # Deshacer la conciliación de BankInPlay (botón)
    # ------------------------------------------------------------------
    def action_undo_bankinplay_reconciliation(self):
        """Deshace en Odoo la conciliación que hizo BankInPlay.

        Desde la factura o el extracto está bloqueado (ver
        bankinplay_unreconcile.py) para que Odoo y BankInPlay no queden
        descuadrados sin querer. Las facturas vuelven a quedar pendientes y se
        reenvían a BankInPlay; con "Reprocesar" se puede volver a aplicar.
        """
        for rec in self.filtered(lambda r: r.state == 'done'):
            if rec.statement_line_id:
                rec.statement_line_id._bankinplay_undo_reconciliation()
            for fname in ('document_ids', 'line_ids'):
                if fname in rec._fields:
                    rec[fname].filtered(lambda l: l.state == 'done').write(
                        {'state': 'pending'})
            rec._set_state('undone', 'undone', _(
                'Conciliación deshecha en Odoo por %s.') % self.env.user.name)
        return True

    # ------------------------------------------------------------------
    # Reproceso manual (botón)
    # ------------------------------------------------------------------
    def action_reprocess(self):
        """Fuerza el reproceso: error/superseded/conflict/undone -> ready y procesa."""
        reprocessable = self.filtered(
            lambda r: r.state in ('error', 'superseded', 'conflict', 'ready', 'undone'))
        reprocessable.write({'state': 'ready', 'last_attempt': False})
        for rec in reprocessable:
            try:
                with self.env.cr.savepoint():
                    rec._process_one()
            except Exception as e:  # noqa: BLE001
                rec._mark_error(str(e))
        return True
