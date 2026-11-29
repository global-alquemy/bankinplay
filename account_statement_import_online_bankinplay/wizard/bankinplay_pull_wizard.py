# 2026 Alquemy
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
from datetime import datetime, time, timedelta

from odoo import _, fields, models
from odoo.exceptions import UserError


class BankinplayPullWizard(models.TransientModel):
    """Descarga de extractos de BankInPlay de varios diarios desde una fecha.

    Pensado para la carga inicial: cada diario pide el rango en bloques
    (``bankinplay_block_days``), no un día por llamada.
    """
    _name = "bankinplay.pull.wizard"
    _description = "BankInPlay - Descargar extractos desde una fecha"

    def _default_provider_ids(self):
        return self.env["online.bank.statement.provider"].search([
            ("service", "=", "bankinplay"),
            ("active", "=", True),
            ("journal_id.company_id", "in", self.env.companies.ids),
        ])

    date_since = fields.Date(
        string="Desde", required=True,
        default=lambda self: fields.Date.context_today(self) - timedelta(days=7))
    date_until = fields.Date(
        string="Hasta", required=True, default=fields.Date.context_today,
        help="Incluido. Con el tipo 'Cierre' el día en curso no se pide: su "
        "cierre todavía no existe.")
    provider_ids = fields.Many2many(
        "online.bank.statement.provider", string="Diarios",
        domain="[('service', '=', 'bankinplay'), ('active', '=', True)]",
        default=_default_provider_ids)

    def action_pull(self):
        self.ensure_one()
        if self.date_since > self.date_until:
            raise UserError(_("La fecha 'Desde' es posterior a 'Hasta'."))
        if not self.provider_ids:
            raise UserError(_("No hay diarios de BankInPlay seleccionados."))
        since = datetime.combine(self.date_since, time.min)
        until = datetime.combine(self.date_until + timedelta(days=1), time.min)
        requests_count, done, errors = 0, 0, []
        for provider in self.provider_ids:
            # Sin savepoint: si un diario falla a mitad, las peticiones que ya
            # se mandaron a BankInPlay tienen que quedar registradas.
            try:
                blocks = provider._bankinplay_pull_blocks(since, until)
                provider._pull(since, until)
                requests_count += len(blocks)
                done += 1
            except Exception as e:  # noqa: BLE001 - se informa por diario
                errors.append("%s: %s" % (provider.journal_id.display_name, e))
        message = _("%(done)d diario(s), %(requests)d petición(es) a BankInPlay. "
                    "Los extractos llegarán según BankInPlay las vaya procesando.") % {
            'done': done, 'requests': requests_count}
        if errors:
            message += "\n" + _("Con error:") + "\n" + "\n".join("- " + e for e in errors)
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('BankInPlay'),
                'message': message,
                'type': 'warning' if errors else 'success',
                'sticky': bool(errors),
            }
        }
