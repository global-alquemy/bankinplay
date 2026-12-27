# 2024 Alquemy - José Antonio Fernández Valls <jafernandez@alquemy.es>
# 2024 Alquemy - Javier de las Heras Gómez <jheras@alquemy.es>
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl.html).
import json
import logging
import re
from datetime import datetime, time, timedelta

import pytz

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import html_escape

_logger = logging.getLogger(__name__)


class OnlineBankStatementProviderBankInPlay(models.Model):
    _inherit = "online.bank.statement.provider"

    def _bp_log(self, message, *args):
        """Log info condicionado al parámetro global 'bankinplay.logging_enabled'."""
        if self.env["bankinplay.interface"]._bankinplay_logging_enabled():
            _logger.info(message, *args)

    bankinplay_import_type = fields.Selection(
        [
            ("intraday", "Intraday"),
            ("close", "Close"),
        ],
        string="BankinPlay Import Type",
        default="close"
    )

    bankinplay_date_field = fields.Selection(
        [
            ("execution_date", "Execution Date"),
            ("value_date", "Value Date"),
        ],
        string="BankinPlay Date Field",
        default="execution_date",
        help="Select the Bankinplay date field that will be used for "
        "the Odoo bank statement line date. If you change this parameter "
        "on a provider that already has transactions, you will have to "
        "purge the BankInPlay buffers.",
    )

    bankinplay_is_card = fields.Boolean(
        string='¿Es tarjeta?',
    )

    bankinplay_card_number = fields.Char(
        string='Número de tarjeta',
    )

    bankinplay_block_days = fields.Integer(
        string='Días por petición',
        default=31,
        help="Cada petición a BankInPlay cubre como máximo estos días; al "
        "recibir la respuesta los movimientos se reparten en extractos según "
        "el modo de creación (diario, semanal...).",
    )

    bankinplay_lookback_days = fields.Integer(
        string='Días hacia atrás',
        default=3,
        help="La descarga programada vuelve a pedir estos días anteriores a la "
        "última descarga, para recuperar días que fallaron o cuyo cierre llegó "
        "tarde. Los movimientos que ya están en Odoo se ignoran.",
    )

    @api.onchange('service')
    def _onchange_service_bankinplay(self):
        """Auto-fill credentials from company when bankinplay is selected."""
        if self.service == 'bankinplay' and self.company_id:
            if not self.username and self.company_id.bankinplay_apikey:
                self.username = self.company_id.bankinplay_apikey
            if not self.password and self.company_id.bankinplay_apisecret:
                self.password = self.company_id.bankinplay_apisecret

    @api.model
    def _get_available_services(self):
        """Each provider model must register its service."""
        return super()._get_available_services() + [
            ("bankinplay", "BankInPlay"),
        ]

    def _obtain_statement_data(self, date_since, date_until):
        """Check wether called for bankinplay servide, otherwise pass the buck."""
        self.ensure_one()
        if self.service != "bankinplay":  # pragma: no cover
            return super()._obtain_statement_data(
                date_since,
                date_until,
            )
        return self._bankinplay_obtain_statement_data(date_since, date_until)

    def _bankinplay_obtain_statement_data(self, date_since, date_until):
        """Translate information from BankInPlay to Odoo bank statement lines."""
        self.ensure_one()
        self._bp_log(
            _("BankInPlay obtain statement data for journal %s from %s to %s"),
            self.journal_id.name,
            date_since,
            date_until,
        )
        self._bankinplay_retrieve_data(date_since, date_until)
        new_transactions = []
        return new_transactions, {}

    def _bankinplay_retrieve_data(self, date_since, date_until):
        self._bankinplay_request(
            self._bankinplay_access_data(), date_since, date_until)

    def _bankinplay_access_data(self):
        """Login y cuenta (o tarjeta) de BankInPlay de este diario."""
        self.ensure_one()
        interface_model = self.env["bankinplay.interface"]
        access_data = interface_model._login(self.username, self.password)

        # Sin cuenta (o sin número de tarjeta) la petición saldría sin filtro y
        # BankInPlay devolvería los movimientos de todas las cuentas, que
        # acabarían en este diario.
        if self.bankinplay_is_card:
            if not self.bankinplay_card_number:
                raise UserError(_(
                    "BankInPlay: journal %s is configured as a card but has no "
                    "card number.") % self.journal_id.display_name)
            access_data = interface_model._set_access_card(
                access_data, self.bankinplay_card_number)
        elif self.account_number:
            access_data = interface_model._set_access_account(
                access_data, self.account_number)
        else:
            raise UserError(_(
                "BankInPlay: journal %s has no bank account. Without it, "
                "BankInPlay would send the movements of all the accounts. Set "
                "the bank account on the journal or remove the BankInPlay "
                "download from it.") % self.journal_id.display_name)
        return access_data

    def _bankinplay_request(self, access_data, date_since, date_until):
        """Una petición a BankInPlay para [date_since, date_until)."""
        self.ensure_one()
        interface_model = self.env["bankinplay.interface"]
        if self.bankinplay_is_card:
            interface_model._get_card_transactions(
                access_data, date_since, date_until, self)
        elif self.bankinplay_import_type == "intraday":
            interface_model._get_transactions(
                access_data, date_since, date_until, self)
        else:
            interface_model._get_closing_transactions(
                access_data, date_since, date_until, self)

    def _pull(self, date_since, date_until):
        """BankInPlay: una petición por bloque de días, no una por día.

        OCA pide un periodo de extracto por llamada (en modo diario, un día por
        cuenta y llamada). BankInPlay responde por webhook y la respuesta ya se
        reparte en extractos por periodo, así que basta con pedir el rango en
        bloques de ``bankinplay_block_days``.
        """
        bankinplay = self.filtered(lambda p: p.service == "bankinplay")
        others = self - bankinplay
        res = []
        if others:
            res = super(OnlineBankStatementProviderBankInPlay, others)._pull(
                date_since, date_until)
        for provider in bankinplay:
            provider._bankinplay_pull(date_since, date_until)
        return res

    def _bankinplay_today(self):
        return datetime.now(pytz.timezone(self.tz or "UTC")).date()

    def _bankinplay_pull_blocks(self, date_since, date_until):
        """Bloques [desde, hasta) de días a pedir a BankInPlay."""
        self.ensure_one()
        start = date_since.date()
        if self.env.context.get("scheduled"):
            # Volver a pedir unos días: recupera los que fallaron o cuyo
            # cierre llegó tarde. Lo ya importado se ignora.
            start -= timedelta(days=max(self.bankinplay_lookback_days, 0))
        end = date_until.date()
        if date_until.time() != time.min:
            end += timedelta(days=1)
        if not self.bankinplay_is_card and self.bankinplay_import_type != "intraday":
            # El cierre del día en curso todavía no existe.
            end = min(end, self._bankinplay_today())
        step = timedelta(days=max(self.bankinplay_block_days, 1))
        blocks = []
        while start < end:
            stop = min(start + step, end)
            blocks.append((datetime.combine(start, time.min),
                           datetime.combine(stop, time.min)))
            start = stop
        return blocks

    def _bankinplay_pull(self, date_since, date_until):
        self.ensure_one()
        is_scheduled = self.env.context.get("scheduled")
        blocks = self._bankinplay_pull_blocks(date_since, date_until)
        if not blocks and not is_scheduled:
            raise UserError(_(
                "BankInPlay: nothing to download for journal %s in that period. "
                "With the 'Close' import type the current day is not requested "
                "because its closing does not exist yet.")
                % self.journal_id.display_name)
        if blocks:
            try:
                access_data = self._bankinplay_access_data()
                for block_since, block_until in blocks:
                    self._bp_log(
                        "BankInPlay: petición de %s del %s al %s",
                        self.journal_id.name, block_since, block_until)
                    self._bankinplay_request(access_data, block_since, block_until)
            except BaseException as exception:
                if not is_scheduled:
                    raise
                self._bankinplay_log_pull_error(exception, blocks[0][0], blocks[-1][1])
        if is_scheduled:
            self._schedule_next_run()

    def _bankinplay_log_pull_error(self, exception, date_since, date_until):
        """Igual que OCA con la descarga programada: log y aviso en el proveedor."""
        if hasattr(self, "_log_provider_exception"):
            return self._log_provider_exception(exception, date_since, date_until)
        _logger.warning(
            'Online Bank Statement Provider "%s" failed to obtain statement '
            "data since %s until %s", self.name, date_since, date_until,
            exc_info=True)
        self.message_post(
            body=_("Failed to obtain statement data for period since %s until "
                   "%s: %s. See server logs for more details.") % (
                date_since, date_until, html_escape(str(exception)) or _("N/A")),
            subject=_("Issue with Online Bank Statement Provider"),
        )

    def _bankinplay_get_transaction_vals(self, transaction, sequence):
        """Translate information from BankInPlay to statement line vals."""

        if self.bankinplay_is_card:
            return self._bankinplay_get_card_transaction_vals(transaction, sequence)

        side = -1 if transaction["signo"] == "Pago" else 1
        date = self._bankinplay_get_transaction_datetime(transaction)
        vals_line = {
            "sequence": sequence,
            "date": date,
            # BankInPlay selecciona por fecha de operación: es la que decide a
            # qué día (extracto) pertenece aunque la línea lleve la fecha valor.
            "_bankinplay_period_date": transaction.get("fechaOperacion") and
            self._bankinplay_datetime_from_string(transaction["fechaOperacion"]),
            "ref": '/',
            "payment_ref": transaction["descripcion"],
            "unique_import_id": str(transaction["id"]),
            "transaction_type": transaction["instrumento"],
            "narration": transaction["notas"],
            "amount": transaction["importeAbsoluto"] * side,
        }
        return vals_line

    def _get_statement_filtered_lines(
        self, unfiltered_lines, statement_values, statement_date_since, statement_date_until
    ):
        """Filtra por día con la hora local que ya calcula el conector.

        OCA trata la fecha de la línea como UTC: filtra por el periodo y la
        convierte a la zona horaria del proveedor. Las de BankInPlay ya vienen
        en hora local (y BankInPlay pide los movimientos por día local), así
        que esa segunda conversión pasaba al día siguiente las operaciones de
        última hora. Además, con "Fecha valor" el periodo se decide por la
        fecha de operación, que es por la que BankInPlay los selecciona.
        """
        if self.service != "bankinplay":
            return super()._get_statement_filtered_lines(
                unfiltered_lines, statement_values,
                statement_date_since, statement_date_until)
        line_dates = {}
        for line in unfiltered_lines:
            line_dates[id(line)] = line["date"]
            period_date = line.pop("_bankinplay_period_date", None)
            if period_date:
                line["date"] = period_date
        lines = super()._get_statement_filtered_lines(
            unfiltered_lines, statement_values,
            statement_date_since, statement_date_until)
        for line in lines:
            line["date"] = line_dates.get(id(line), line["date"])
        return lines

    def _create_or_update_statement(
        self, data, statement_date_since, statement_date_until
    ):
        """BankInPlay (Odoo 15): sin extractos vacíos ni repetidos, publicados al acabar.

        OCA 15 crea el extracto del periodo antes de filtrar las líneas: la
        respuesta de un bloque de días dejaba un extracto vacío en cada día sin
        movimientos, y una respuesta repetida, uno vacío en cada día ya
        importado (el de ese día ya publicado no lo encuentra). Solo se llama a
        OCA si hay líneas nuevas en el periodo.

        OCA solo añade líneas a un extracto en "Nuevo": si el del periodo ya se
        había publicado (para conciliar a mitad de mes), creaba otro con el
        mismo nombre. Ahora las líneas nuevas van al publicado.

        OCA deja el extracto en "Nuevo" con los asientos en borrador y la
        conciliación solo trabaja con extractos en "Procesando". Como hace la
        sincronización bancaria de Odoo, se publica cuando el periodo ha
        terminado (en intradía, el día en curso sigue abierto).
        """
        if self.service != "bankinplay":
            return super()._create_or_update_statement(
                data, statement_date_since, statement_date_until)
        lines_data, statement_values = data or ([], {})
        lines_data = lines_data or []
        statement_values = statement_values or {}
        # El filtro modifica las líneas: cada pasada con sus copias.
        has_lines = bool(self._get_statement_filtered_lines(
            [dict(line) for line in lines_data], dict(statement_values),
            statement_date_since, statement_date_until))
        if has_lines and self._bankinplay_add_to_posted_statement(
                lines_data, statement_values, statement_date_since, statement_date_until):
            pass
        elif self.allow_empty_statements or has_lines:
            super()._create_or_update_statement(
                ([dict(line) for line in lines_data], dict(statement_values)),
                statement_date_since, statement_date_until)
        self._bankinplay_post_statements(statement_date_since, statement_date_until)

    def _bankinplay_add_to_posted_statement(
            self, lines_data, statement_values, date_since, date_until):
        """Añade las líneas nuevas al extracto ya publicado del periodo.

        Solo si el periodo no tiene uno en "Nuevo" (ahí las añade OCA). Odoo 15
        no deja crear líneas en un extracto publicado salvo sin comprobar el
        asiento (``check_move_validity``); se publican sus asientos a
        continuación, como los del resto del extracto. Un extracto validado
        vuelve a "Procesando": le faltaban movimientos. Devuelve True si las
        ha añadido.
        """
        self.ensure_one()
        Statement = self.env["account.bank.statement"]
        domain = [
            ("journal_id", "=", self.journal_id.id),
            ("date", "=", self._get_statement_date(date_since, date_until)),
        ]
        if Statement.search_count(domain + [("state", "=", "open")]):
            return False
        statement = Statement.search(
            domain + [("state", "in", ("posted", "confirm"))], order="id", limit=1)
        if not statement:
            return False
        lines = self._get_statement_filtered_lines(
            [dict(line) for line in lines_data], dict(statement_values),
            date_since, date_until)
        if not lines:
            return True
        if statement.state == "confirm":
            statement.button_reprocess()
        sequence = max(statement.line_ids.mapped("sequence") or [0])
        vals_list = []
        for line in lines:
            sequence += 1
            vals_list.append(dict(line, statement_id=statement.id, sequence=sequence))
        new_lines = self.env["account.bank.statement.line"].with_context(
            check_move_validity=False).create(vals_list)
        moves = self.env["account.move"].browse(new_lines.move_id.ids)
        moves.filtered(lambda move: move.state == "draft")._post(soft=False)
        # Mismo descuadre que tuviera: el saldo final sube con lo añadido.
        statement.balance_end_real += sum(new_lines.mapped("amount"))
        statement.message_post(body=_(
            "BankInPlay: %d movement(s) added to this statement, which was "
            "already posted.") % len(new_lines))
        return True

    def _bankinplay_post_statements(self, date_since, date_until):
        """Publica los extractos importados en "Nuevo" de un periodo terminado."""
        self.ensure_one()
        if date_until.date() > self._bankinplay_today():
            return
        statements = self.env["account.bank.statement"].search([
            ("journal_id", "=", self.journal_id.id),
            ("state", "=", "open"),
            ("date", ">=", date_since.date()),
            ("date", "<", date_until.date()),
            ("line_ids.unique_import_id", "!=", False),
        ])
        for statement in statements:
            try:
                with self.env.cr.savepoint():
                    statement.button_post()
            except Exception as exception:  # noqa: BLE001 - p. ej. fecha de bloqueo
                # Las líneas ya están importadas: no se pierden por no publicar.
                _logger.warning("BankInPlay: no se ha podido publicar el extracto %s: %s",
                                statement.name, exception)
                statement.message_post(body=_(
                    "BankInPlay: the statement could not be posted automatically: %s"
                ) % html_escape(str(exception)))

    def _bankinplay_get_card_transaction_vals(self, transaction, sequence):
        """Translate information from BankInPlay to statement line vals."""
        self._bp_log("BankInPlay get card transaction vals")
        self._bp_log("%s", transaction)
        datetime_str = transaction.get("fecha")
        date = self._bankinplay_datetime_from_string(datetime_str)

        side = -1 if transaction["signo"] == "pago" else 1
        vals_line = {
            "sequence": sequence,
            "date": date,
            "ref": '/',
            "payment_ref": transaction["descripcion"],
            "unique_import_id": str(transaction["id"]),
            "transaction_type": '',
            "narration": transaction["notas"],
            "amount": transaction["importe"] * side,
        }
        return vals_line

    def _bankinplay_get_transaction_datetime(self, transaction):
        """Get execution datetime for a transaction.

        Odoo often names variables containing date and time just xxx_date or
        date_xxx. We try to avoid this misleading naming by using datetime as
        much for variables and fields of type datetime.
        """
        if self.bankinplay_date_field == "value_date":
            datetime_str = transaction.get("fechaValor")
        else:
            datetime_str = transaction.get("fechaOperacion")
        return self._bankinplay_datetime_from_string(datetime_str)

    def _bankinplay_datetime_from_string(self, datetime_str):
        """Dates in BankInPlay are expressed in UTC, so we need to convert them
        to supplied tz for proper classification.
        """
        dt = datetime.strptime(datetime_str, "%Y-%m-%dT%H:%M:%SZ")
        dt = dt.replace(tzinfo=pytz.utc).astimezone(
            pytz.timezone(self.tz or "utc"))
        return dt.replace(tzinfo=None)

    def get_keys_from_company(self):
        self.ensure_one()
        company = self.company_id
        self.username = company.bankinplay_apikey
        self.password = company.bankinplay_apisecret

    @api.model
    def _cron_pull_bankinplay_from_january(self):
        """Scheduled action: pull BankInPlay statements from 2026-01-01 to now."""
        date_since = datetime(2026, 1, 1)
        date_until = datetime.now()
        providers = self.search([
            ("active", "=", True),
            ("service", "=", "bankinplay"),
        ])
        if not providers:
            self._bp_log("No active BankInPlay providers found.")
            return
        self._bp_log(
            "Cron BankInPlay: pulling statements from %s to %s for %d providers",
            date_since, date_until, len(providers),
        )
        for provider in providers:
            try:
                self._bp_log(
                    "Cron BankInPlay: pulling journal '%s'",
                    provider.journal_id.name,
                )
                provider._pull(date_since, date_until)
            except Exception:
                _logger.exception(
                    "Cron BankInPlay: error pulling journal '%s'",
                    provider.journal_id.name,
                )
