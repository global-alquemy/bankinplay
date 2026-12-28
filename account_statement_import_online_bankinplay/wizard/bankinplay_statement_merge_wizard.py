# 2026 Alquemy
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
from collections import OrderedDict

from odoo import _, api, fields, models
from odoo.exceptions import UserError

STATE_ORDER = {"open": 0, "posted": 1, "confirm": 2}


class BankinplayStatementMergeWizard(models.TransientModel):
    """Unifica en un extracto por diario y mes los extractos seleccionados.

    Para los extractos repetidos de un mismo mes (el del mes se publicó para
    conciliar y la descarga siguiente creó otro con el mismo nombre) y para
    pasar a mensuales los extractos diarios de meses anteriores.
    """
    _name = "bankinplay.statement.merge.wizard"
    _description = "BankInPlay - Unificar extractos por mes"

    def _default_statement_ids(self):
        if self.env.context.get("active_model") == "account.bank.statement":
            return self.env["account.bank.statement"].browse(
                self.env.context.get("active_ids") or [])
        return self.env["account.bank.statement"]

    statement_ids = fields.Many2many(
        "account.bank.statement", string="Extractos", default=_default_statement_ids)
    summary = fields.Text(string="Resumen", compute="_compute_summary")

    def _groups(self):
        """{(diario, primer día del mes): extractos}, solo los que tienen más de uno."""
        groups = OrderedDict()
        for statement in self.statement_ids.sorted(
                lambda st: (st.journal_id.id, st.date, st.id)):
            key = (statement.journal_id, statement.date.replace(day=1))
            groups.setdefault(key, self.env["account.bank.statement"])
            groups[key] |= statement
        return OrderedDict((k, v) for k, v in groups.items() if len(v) > 1)

    @staticmethod
    def _merged_name(journal, month):
        # Mismo nombre y fecha que da OCA al extracto mensual.
        return "%s/%s" % (journal.code, month.strftime("%Y-%m-%d"))

    @api.depends("statement_ids")
    def _compute_summary(self):
        for wizard in self:
            groups = wizard._groups()
            if not groups:
                wizard.summary = _(
                    "No hay nada que unificar: selecciona varios extractos del "
                    "mismo diario y mes.")
                continue
            rows = [_("%(name)s: %(count)d extractos, %(lines)d movimientos") % {
                "name": self._merged_name(journal, month),
                "count": len(statements),
                "lines": len(statements.line_ids),
            } for (journal, month), statements in groups.items()]
            wizard.summary = "\n".join(rows)

    def action_merge(self):
        self.ensure_one()
        groups = self._groups()
        if not groups:
            raise UserError(_(
                "No hay nada que unificar: selecciona varios extractos del mismo "
                "diario y mes."))
        merged = self.env["account.bank.statement"]
        for (journal, month), statements in groups.items():
            merged |= self._merge(journal, month, statements)
        return {
            "type": "ir.actions.act_window",
            "name": _("Extractos unificados"),
            "res_model": "account.bank.statement",
            "view_mode": "tree,form",
            "domain": [("id", "in", merged.ids)],
        }

    def _merge(self, journal, month, statements):
        """Pasa todas las líneas al primer extracto del mes y borra los demás.

        - Si alguno ya está publicado, los que están en "Nuevo" se publican
          antes (sus líneas van a un extracto publicado).
        - El unificado queda validado solo si lo estaban todos; si no, en
          "Procesando" (o en "Nuevo" si no se había publicado ninguno).
        - Saldo final = saldo inicial + movimientos (los importados de
          BankInPlay no traen saldo del banco).
        """
        states = set(statements.mapped("state"))
        if states != {"open"}:
            statements.filtered(lambda st: st.state == "open").button_post()
        target = statements[0]
        others = statements - target
        names = others.mapped("name")
        lines = others.line_ids
        lines.write({"statement_id": target.id})
        self.env["ir.attachment"].search([
            ("res_model", "=", "account.bank.statement"),
            ("res_id", "in", others.ids),
        ]).write({"res_id": target.id})
        # Odoo solo deja borrar extractos en "Nuevo"; ya están vacíos.
        others.write({"state": "open"})
        others.unlink()
        if states == {"confirm"}:
            final_state = "confirm"
        elif states == {"open"}:
            final_state = "open"
        else:
            final_state = "posted"
        target.write({
            "name": self._merged_name(journal, month),
            "date": month,
            "state": final_state,
        })
        for sequence, line in enumerate(
                target.line_ids.sorted(lambda l: (l.date, l.sequence, l.id)), start=1):
            line.sequence = sequence
        target.flush()
        target.balance_end_real = target.balance_start + sum(target.line_ids.mapped("amount"))
        target.message_post(body=_(
            "Unificado con %(count)d extracto(s) del mismo mes: %(names)s.") % {
                "count": len(names), "names": ", ".join(names)})
        return target
