# 2026 Alquemy
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl.html).
"""Lo que concilió BankInPlay solo se deshace desde su registro de la bandeja.

Si se deshiciera en Odoo (quitar el pago de la factura, deshacer la
conciliación del extracto, pasar a borrador, rectificar anulando...), Odoo
diría que la factura está pendiente y BankInPlay que está cobrada y
conciliada. El botón "Deshacer conciliación" del registro de la bandeja lo
hace a propósito y deja constancia de quién y cuándo. Las herramientas que lo
deshacen a propósito pasan ``bankinplay_allow_unreconcile`` en el contexto.
"""
from odoo import _, models
from odoo.exceptions import UserError

BANKINPLAY_INBOX_MODELS = (
    ("bankinplay.conciliation.movement", "BankInPlay → Bandeja: conciliación terceros"),
    ("bankinplay.accounting.entry", "BankInPlay → Bandeja: asientos contables"),
)


class AccountBankStatementLine(models.Model):
    _inherit = "account.bank.statement.line"

    def _bankinplay_check_unreconcile(self):
        """Para si alguna de estas líneas la concilió BankInPlay."""
        if not self or self.env.context.get("bankinplay_allow_unreconcile"):
            return
        for model, menu in BANKINPLAY_INBOX_MODELS:
            record = self.env[model].sudo().search([
                ("statement_line_id", "in", self.ids),
                ("state", "=", "done"),
            ], limit=1)
            if record:
                raise UserError(_(
                    "La línea del extracto «%(line)s» la concilió BankInPlay "
                    "(movimiento %(mov)s). Deshacerla aquí dejaría Odoo y "
                    "BankInPlay descuadrados. Si hay que deshacerla, hazlo "
                    "desde %(menu)s, en ese movimiento, con el botón «Deshacer "
                    "conciliación».") % {
                        "line": record.statement_line_id.display_name,
                        "mov": record.id_movimiento,
                        "menu": menu,
                    })

    def action_undo_reconciliation(self):
        # También es la que usa account_reconcile_oca al deshacer desde su
        # pantalla (modo editar).
        self._bankinplay_check_unreconcile()
        return super().action_undo_reconciliation()

    def _bankinplay_undo_reconciliation(self):
        """Deshace la conciliación (botón de la bandeja)."""
        for line in self.with_context(bankinplay_allow_unreconcile=True):
            if "reconcile_data_info" in line._fields and hasattr(line, "_default_reconcile_data"):
                # Como hace account_reconcile_oca al deshacer desde su pantalla.
                line.reconcile_data_info = line._default_reconcile_data(from_unreconcile=True)
            # Tolerante a asientos descuadrados (el del núcleo falla con ellos).
            line._bankinplay_reset_move()


class AccountMove(models.Model):
    _inherit = "account.move"

    def _bankinplay_statement_lines(self):
        """Líneas de extracto de estos asientos y de los conciliados con ellos."""
        lines = self.mapped("line_ids")
        lines |= lines.mapped("matched_debit_ids.debit_move_id") | lines.mapped(
            "matched_credit_ids.credit_move_id")
        return lines.mapped("move_id.statement_line_id")

    def button_draft(self):
        # El asiento del banco o una factura que cobró BankInPlay.
        self._bankinplay_statement_lines()._bankinplay_check_unreconcile()
        return super().button_draft()

    def _reverse_moves(self, default_values_list=None, cancel=False):
        # Rectificar anulando (account_reconcile_oca lo hace al deshacer en
        # modo "mantener"): deja la factura sin el cobro de BankInPlay.
        if cancel:
            self._bankinplay_statement_lines()._bankinplay_check_unreconcile()
        return super()._reverse_moves(default_values_list, cancel)
