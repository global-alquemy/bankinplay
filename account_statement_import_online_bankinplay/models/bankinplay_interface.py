# 2024 Alquemy - José Antonio Fernández Valls <jafernandez@alquemy.es>
# 2024 Alquemy - Javier de las Heras Gómez <jheras@alquemy.es>
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl.html).

import base64
import json
import logging
import time

import requests
from dateutil.relativedelta import relativedelta
from datetime import datetime, date

from odoo import _, fields, models
from odoo.exceptions import UserError

from odoo.addons.base.models.res_bank import sanitize_account_number

from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad
import base64

_logger = logging.getLogger(__name__)

BANKINPLAY_ENDPOINT = "https://app.bankinplay.com/intradia-core"
BANKINPLAY_ENDPOINT_V1 = BANKINPLAY_ENDPOINT + "/api/v1"
BANKINPLAY_ENDPOINT_V2 = BANKINPLAY_ENDPOINT + "/api/v2"

# Eventos de lectura de extractos: su respuesta descifrada (desencrypt_data)
# trae todas las transacciones del periodo y puede ser enorme, por lo que NO se
# persiste en bankinplay.log (sí en conciliación/asientos, donde es pequeña).
STATEMENT_TRIGGERED_EVENTS = (
    "lectura_intradia",
    "lectura_cierre",
    "lectura_tarjeta",
)


class BankinPlayInterface(models.AbstractModel):
    _name = "bankinplay.interface"
    _description = "Interface to all interactions with Bankinplay API"

    def _bankinplay_logging_enabled(self):
        """Indica si el volcado al log de Odoo está activado (parámetro global)."""
        return self.env["ir.config_parameter"].sudo().get_param(
            "bankinplay.logging_enabled", "False"
        ) == "True"

    def _log_info(self, message, *args):
        """Escribe en el log de Odoo a nivel info sólo si está activado por
        el parámetro global 'bankinplay.logging_enabled'. Evita que el archivo
        de log crezca en exceso cuando no se necesita la traza detallada."""
        if self._bankinplay_logging_enabled():
            _logger.info(message, *args)

    def _get_companies(self, access_data):
        """Get companies from bankingplay."""
        url = BANKINPLAY_ENDPOINT_V2 + "/entidad/sociedades"

        data = self._get_request(access_data, url, {})
        return data

    def _login(self, username, password):
        """BankInPlay login returns an access dictionary for further requests."""
        url = BANKINPLAY_ENDPOINT + "/clienteApi/jwt_token"
        if not (username and password):
            raise UserError(_("Please fill login and key."))
        login_params = {
            'user': username,
            'pass': password
        }
        login_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json"
        }
        self._log_info(_("POST request on %s"), url)
        response = requests.post(
            url,
            params=login_params,
            headers=login_headers,
        )
        data = self._get_response_data(response)
        access_token = data.get("access_token", False)
        if not access_token:
            raise UserError(_("BankInPlay : no token"))
        return {
            "access_token": access_token,
            "user": username,
            "pass": password
        }

    def _get_request_headers(self, access_data):
        """Get headers with authorization for further bankinplay requests."""
        return {
            "Accept": "application/json",
            "Authorization": "Bearer %s" % access_data["access_token"],
            "Content-Type": "application/json"
        }

    def _get_pending_async_request(self, access_data, data, params=[]):
        
        self._log_info(
            _("`POST` response data %s"), data
        )

        log_entry = self.env['bankinplay.log'].sudo().create({
            'operation_type': 'response',
            # response_data NO se persiste (payload pesado, no se lee en ningún flujo)
            'status': 'success',
        })

        responseId = data.get('responseId', '')
        if not responseId:
            raise UserError('La petición no ha sido aceptada por BankInPlay')

        url = BANKINPLAY_ENDPOINT_V1 + "/statement/status/" + responseId
        data = self._get_request(access_data, url, params)

        while data['estado'] != 'procesado' and data['estado'] != 'terminado':
            time.sleep(5)
            data = self._get_request(access_data, url, params)
            estado = data.get('estado', '')
            if estado == 'erroneo' or estado == 'anulado':
                raise UserError('Error en la solicitud de transacciones')

        url = (
            BANKINPLAY_ENDPOINT_V1
            + "/respuestaAsincronaApi/recogida?responseId="
            + responseId
        )
        data = self._get_request(access_data, url, params)
        return data

    def _set_access_account(self, access_data, account_number):
        """Set bankinplay account for bank account in access_data."""
        url = BANKINPLAY_ENDPOINT_V2 + "/entidad/cuentaBancaria"
        self._log_info(_("GET request on %s"), url)
        response = requests.get(
            url, params={}, headers=self._get_request_headers(access_data)
        )
        data = self._get_response_data(response, access_data)
        for bankinplay_account in data:
            bankinplay_iban = sanitize_account_number(
                bankinplay_account.get("cuentaCompleta", {})
            )
            if bankinplay_iban == account_number:
                access_data["bankinplay_account"] = bankinplay_account.get(
                    "id")
                return access_data
        # If we get here, we did not find Ponto account for bank account.
        raise UserError(
            _("BankInPlay : wrong configuration, account %s not found in %s")
            % (account_number, data)
        )

    def _set_access_card(self, access_data, account_number):
        """Set bankinplay account for bank card in access_data."""
        url = BANKINPLAY_ENDPOINT_V2 + "/entidad/tarjeta"
        self._log_info(_("GET request on %s"), url)
        response = requests.get(
            url, params={}, headers=self._get_request_headers(access_data)
        )
        data = self._get_response_data(response, access_data)
        for bankinplay_account in data:
            bankinplay_card_number = sanitize_account_number(
                bankinplay_account.get("num_tarjeta", {})
            )
            check_company = False
            # el número puede venir con espacios en cualquiera de los dos lados
            if bankinplay_card_number and bankinplay_card_number == sanitize_account_number(account_number):
                get_companies = self._get_companies(access_data)
                for company in get_companies:
                    if company['nif'] == bankinplay_account.get("cif_sociedad", ''):
                        check_company = True
                        access_data["bankinplay_company_card"] = company.get(
                            "id")
                        break

                if not check_company:
                    raise UserError(
                        _("BankInPlay : wrong configuration, company %s not found in %s")
                        % (bankinplay_account.get("cif_sociedad", ''), get_companies)
                    )

                return access_data
        # If we get here, we did not find Ponto account for bank account.
        raise UserError(
            _("BankInPlay : wrong configuration, account %s not found in %s")
            % (account_number, data)
        )

    def _get_transactions_from_data(self, data, event_data):
        """Get all transactions that are in the ponto response data."""
        provider_id = self.env["online.bank.statement.provider"].browse(
            event_data.get("provider_id")
        )
        trans = []
        trans = data.get("results", [])
        if not trans:
            self._log_info(
                _("No transactions where found in data %s"),
                data,
            )
        elif isinstance(trans, dict):
            movimientos = trans.get("movimientos", [])
            card_number = sanitize_account_number(provider_id.bankinplay_card_number or '') or None
            if movimientos:
                trans = []
                for movimiento in movimientos:
                    if sanitize_account_number(movimiento.get('num_tarjeta') or '') == card_number:
                        trans.append(movimiento)

        self._log_info(
            _("%d transactions present in response data"),
            len(trans),
        )
        for transaction in trans:
            self._log_info(
                _("Transaction %s"),
                transaction,
            )
        return trans

    def _get_request(self, access_data, url, params):
        """Interact with Ponto to get next page of data."""
        headers = self._get_request_headers(access_data)
        self._log_info(
            _("GET request to %s with headers %s and params %s"), url, headers, params
        )
        response = requests.get(url, params=params, headers=headers)
        return self._get_response_data(response, access_data)

    def _simple_post_request(self, access_data, url, params, data=None):
        """Interact with Ponto to get next page of data."""
        headers = self._get_request_headers(access_data)

        self._log_info(
            _("`POST` request to %s with headers %s and params %s"), url, headers, params
        )
        response = requests.post(
            url, params=params, headers=headers, data=data)
        data = json.loads(response.text)
        return data

    def _post_request(self, access_data, url, params, data=None):
        """Interact with Ponto to get next page of data."""
        headers = self._get_request_headers(access_data)

        self._log_info(
            _("`POST` request to %s with headers %s and params %s and data %s"), url, headers, params, data
        )

        log_entry = self.env['bankinplay.log'].sudo().create({
            'operation_type': 'request',
            'request_data': json.dumps(data),
            #'response_data': json.dumps(data),
            'status': 'success',
            # sin la cabecera Authorization: el token no se guarda en el log
            'notes': json.dumps({k: v for k, v in headers.items() if k != 'Authorization'}),
            # 'response_id': data.get('responseId', ''),
            # 'signature': data.get('signature', ''),
            #'event_data': json.dumps(event_data),
            'triggered_event': str(url)
        })

        response = requests.post(
            url, params=params, headers=headers, data=data)
        return self._get_response_data(response, access_data)

    def _put_request(self, access_data, url, params, data=None):
        """Interact with Ponto to get next page of data."""
        headers = self._get_request_headers(access_data)

        self._log_info(
            _("`POST` request to %s with headers %s and params %s"), url, headers, params
        )
        response = requests.put(url, params=params, headers=headers, data=data)
        return self._get_response_data(response, access_data)

    def _delete_request(self, access_data, url, params, data=None):
        """Interact with Ponto to get next page of data."""
        headers = self._get_request_headers(access_data)

        self._log_info(
            _("`POST` request to %s with headers %s and params %s"), url, headers, params
        )
        response = requests.delete(
            url, params=params, headers=headers, data=data)
        return self._get_response_data(response, access_data)

    def _get_response_data(self, response, access_data=False):
        """Get response data for GET or POST request."""
        self._log_info(_("HTTP answer code %s from BankInPlay"),
                     response.status_code)
        
        
        if response.status_code not in (200, 201):
            raise UserError(
                _("Server returned status code %s: %s")
                % (response.status_code, response.text)
            )
        data = json.loads(response.text)
        return self._desencrypt_data(data, access_data)

    def _desencrypt_data(self, data, access_data=False):

        if data.get('data', False) and data.get('signature', False):
            data = data.get('data', False)
            if not isinstance(data, str):
                if data.get('resultados', False):
                    data = data.get('resultados')
                elif data.get('planes_contables', False):
                    data = data.get('planes_contables')
                elif data.get('documento_tercero_id', False):
                    data = data.get('documento_tercero_id')
                else:
                    return data
            key = access_data["user"].ljust(16, '$')[:16]
            iv = access_data["pass"].ljust(16, '$')[:16]

            encrypted_bytes = base64.b64decode(data)
            cipher = AES.new(key.encode('utf-8'),
                             AES.MODE_CBC, iv.encode('utf-8'))
            decrypted_bytes = unpad(cipher.decrypt(
                encrypted_bytes), AES.block_size)
            
            log_entry = self.env['bankinplay.log'].sudo().create({
                'operation_type': 'response',
                # response_data NO se persiste (payload pesado, no se lee nunca)
                'status': 'success',
            })

            return json.loads(decrypted_bytes.decode('utf-8'))
        else:
            log_entry = self.env['bankinplay.log'].sudo().create({
                'operation_type': 'response',
                # response_data NO se persiste (payload pesado, no se lee nunca)
                'status': 'success',
            })
            return data

    def _get_transactions(self, access_data, date_since, date_until, provider_id):
        """Get transactions from bankingplay, using last_identifier as pointer.

        Note that Ponto has the transactions in descending order. The first
        transaction, retrieved by not passing an identifier, is the latest
        present in Ponto. If you read transactions 'after' a certain identifier
        (Ponto id), you will get transactions with an earlier date.
        """
        url = BANKINPLAY_ENDPOINT_V1 + "/statement/lectura_intradia"

        params = {
            "exportados": True,
            "deshabilitar_callback": False,
            "fechaDesdeOperacion": date_since.strftime("%d/%m/%Y"),
            "fechaHastaOperacion": date_until.strftime("%d/%m/%Y"),
            "cuentasBancarias": [access_data.get("bankinplay_account")] if access_data.get("bankinplay_account", False) else []
        }

        data = self._simple_post_request(access_data, url, params)

        event_data = {
            "event": "lectura_intradia",
            "date_since": date_since.strftime("%Y/%m/%d"),
            "date_until": date_until.strftime("%Y/%m/%d"),
            "provider_id": provider_id.id
        }

        log_entry = self._bankinplay_log_request({
            'operation_type': 'request',
            'request_data': json.dumps(params),
            'status': 'pending',
            'notes': 'Petición de transacciones enviada a BankInPlay',
            'response_id': data.get('responseId', ''),
            'signature': data.get('signature', ''),
            'event_data': json.dumps(event_data),
            'triggered_event': 'lectura_intradia'
        })

    def _get_closing_transactions(self, access_data, date_since, date_until, provider_id):
        """Get closing transactions from bankingplay."""
        url = BANKINPLAY_ENDPOINT_V1 + "/statement/lectura_cierre"

        params = {
            "exportados": True,
            "deshabilitar_callback": False,
            "fechaDesdeOperacion": date_since.strftime("%d/%m/%Y"),
            "fechaHastaOperacion": date_until.strftime("%d/%m/%Y"),
            "cuentasBancarias": [access_data.get("bankinplay_account")] if access_data.get("bankinplay_account", False) else []
        }

        data = self._simple_post_request(access_data, url, params)

        event_data = {
            "event": "lectura_cierre",
            "date_since": date_since.strftime("%Y/%m/%d"),
            "date_until": date_until.strftime("%Y/%m/%d"),
            "provider_id": provider_id.id
        }

        log_entry = self._bankinplay_log_request({
            'operation_type': 'request',
            'request_data': json.dumps(params),
            'status': 'pending',
            'notes': 'Petición de transacciones enviada a BankInPlay',
            'response_id': data.get('responseId', ''),
            'signature': data.get('signature', ''),
            'event_data': json.dumps(event_data),
            'triggered_event': 'lectura_cierre'
        })

    def _get_card_transactions(self, access_data, date_since, date_until, provider_id):
        """Get transactions from bankingplay, using last_identifier as pointer.

        Note that Ponto has the transactions in descending order. The first
        transaction, retrieved by not passing an identifier, is the latest
        present in Ponto. If you read transactions 'after' a certain identifier
        (Ponto id), you will get transactions with an earlier date.
        """
        url = BANKINPLAY_ENDPOINT_V1 + "/movimientoTarjetaApi/lectura_tarjeta"

        params = {
            "exportados": True,
            "deshabilitar_callback": False,
            "fechaDesde": date_since.strftime("%d/%m/%Y"),
            "fechaHasta": date_until.strftime("%d/%m/%Y"),
            "sociedades": [access_data.get("bankinplay_company_card")] if access_data.get("bankinplay_company_card", False) else []
        }

        data = self._simple_post_request(access_data, url, params)

        event_data = {
            "event": "lectura_tarjeta",
            "date_since": date_since.strftime("%Y/%m/%d"),
            "date_until": date_until.strftime("%Y/%m/%d"),
            "provider_id": provider_id.id
        }

        log_entry = self._bankinplay_log_request({
            'operation_type': 'request',
            'request_data': json.dumps(params),
            'status': 'pending',
            'notes': 'Petición de transacciones enviada a BankInPlay',
            'response_id': data.get('responseId', ''),
            'signature': data.get('signature', ''),
            'event_data': json.dumps(event_data),
            'triggered_event': 'lectura_tarjeta'
        })

    def _bankinplay_log_request(self, vals):
        """Guarda una petición de lectura en su propia transacción.

        BankInPlay puede responder por webhook antes de que termine la
        transacción que hizo la petición (una descarga de varios bloques o
        diarios tarda). Si el registro aún no estuviera confirmado, el webhook
        no encontraría la petición y esa respuesta se perdería.
        """
        with self.env.registry.cursor() as cr:
            log_id = self.env(cr=cr)['bankinplay.log'].sudo().create(vals).id
        return self.env['bankinplay.log'].sudo().browse(log_id)

    def manage_lectura_callback(self, transactions, event_data):
        """Manage the callback for intraday transactions.

        Devuelve True si se importa o un texto con el motivo si no.
        """
        provider_id = self.env["online.bank.statement.provider"].browse(
            event_data.get("provider_id")
        ).exists()

        # Un diario sin cuenta (o tarjeta sin número) no puede recibir
        # movimientos: su petición salió sin filtro y BankInPlay ha mandado los
        # de todas las cuentas. Puede llegar la respuesta de una petición hecha
        # antes de bloquear la descarga en esos diarios.
        if not provider_id or not (
                provider_id.bankinplay_card_number if provider_id.bankinplay_is_card
                else provider_id.account_number):
            reason = (
                "Movimientos no importados: el diario %s no tiene cuenta "
                "bancaria (o número de tarjeta), así que la petición no filtraba "
                "por cuenta." % (provider_id.journal_id.display_name or
                                 event_data.get("provider_id")))
            _logger.warning("BankInPlay: %s", reason)
            return reason

        # El webhook entra como usuario público, cuyas compañías no tienen por
        # qué incluir la del diario: sin esto Odoo deja los asientos sin
        # compañía y rechaza toda la importación ("Empresas incompatibles").
        provider_id = provider_id.with_company(provider_id.journal_id.company_id)

        lines = []
        lines.extend(transactions)

        new_transactions = []
        sequence = 0
        for transaction in lines:
            sequence += 1
            vals_line = provider_id._bankinplay_get_transaction_vals(
                transaction, sequence)
            new_transactions.append(vals_line)

        statement_date_since = datetime.strptime(
            event_data.get("date_since"), "%Y/%m/%d")
        statement_date_until = datetime.strptime(
            event_data.get("date_until"), "%Y/%m/%d")

        # La petición puede cubrir varios días (se pide por bloques): un
        # extracto por periodo, como si se hubiera pedido periodo a periodo.
        # Cada periodo filtra sus líneas y las modifica, por eso va con copias.
        # Los periodos empiezan a medianoche en la zona horaria del proveedor y,
        # como en OCA 18, se pasan en UTC.
        period_since = provider_id._get_statement_date_since(statement_date_since)
        while period_since < statement_date_until:
            period_until = period_since + provider_id._get_statement_date_step()
            provider_id._create_or_update_statement(
                ([dict(line) for line in new_transactions], {}),
                provider_id._provider_tz_to_utc(period_since),
                provider_id._provider_tz_to_utc(period_until))
            period_since = period_until

        return True

    def manage_lectura_cierre_callback(self, data, event_data):
        """Manage the callback for intraday transactions."""
        transactions = self._get_transactions_from_data(data, event_data)
        return self.manage_lectura_callback(transactions, event_data)

    def manage_lectura_intradia_callback(self, data, event_data):
        """Manage the callback for intraday transactions."""
        transactions = self._get_transactions_from_data(data, event_data)
        return self.manage_lectura_callback(transactions, event_data)

    def manage_lectura_tarjeta_callback(self, data, event_data):
        """Manage the callback for intraday transactions."""
        transactions = self._get_transactions_from_data(data, event_data)
        return self.manage_lectura_callback(transactions, event_data)

    def _register_callback(self, access_data, event, target):
        """Registra un callback en BankInPlay para un evento."""
        url = BANKINPLAY_ENDPOINT_V1 + "/callback"
        params = {
            "event": event,
            "target": target
        }
        return self._post_request(access_data, url, {}, json.dumps(params))

    def _get_callbacks(self, access_data):
        """Obtiene los callbacks registrados en BankInPlay."""
        url = BANKINPLAY_ENDPOINT_V1 + "/callback"
        headers = self._get_request_headers(access_data)
        response = requests.get(url, headers=headers)
        if response.status_code not in (200, 201):
            raise UserError(
                _("Error al obtener callbacks: %s %s")
                % (response.status_code, response.text)
            )
        return json.loads(response.text)

    def _bankinplay_callback_keys(self, event_data):
        """Claves para descifrar el callback de una petición.

        Las peticiones no guardan las credenciales en el registro: se leen del
        proveedor (extractos, que entra con sus propias claves) o de la
        compañía (terceros y asientos). Las peticiones anteriores a este cambio
        aún las traen en ``access_data``.
        """
        if event_data.get('access_data'):
            return event_data['access_data']
        if event_data.get('provider_id'):
            provider = self.env['online.bank.statement.provider'].sudo().browse(
                event_data['provider_id']).exists()
            if provider:
                return {'user': provider.username, 'pass': provider.password}
        if event_data.get('company_id'):
            company = self.env['res.company'].sudo().browse(
                event_data['company_id']).exists()
            if company:
                return {'user': company.bankinplay_apikey,
                        'pass': company.bankinplay_apisecret}
        return {}

    def manage_generic_callback(self, data, triggered_event=False):
        signature = data.get('signature')
        response_id = data.get('responseId')

        # Solo la petición original: la respuesta de un callback anterior lleva
        # el mismo responseId/signature y, si BankInPlay reenvía el callback,
        # aparecerían dos registros.
        request_id = self.env['bankinplay.log'].sudo().search(
            [('response_id', '=', response_id),
             ('signature', '=', signature),
             ('operation_type', '=', 'request')], order='id', limit=1)

        if not request_id or not request_id.event_data:
            _logger.warning(
                'No se encontró la petición original para el callback '
                'con responseId: %s y signature: %s',
                response_id, signature,
            )
            log_entry = self.env['bankinplay.log'].sudo().create({
                'operation_type': 'response',
                'request_data': '',
                # response_data NO se persiste (payload cifrado, no se lee nunca)
                'status': 'error',
                'notes': 'No se encontró petición original con event_data',
                'response_id': response_id,
                'signature': signature,
                'triggered_event': triggered_event,
            })
            return log_entry, {}, request_id

        event_data = json.loads(request_id.event_data)
        access_data = self._bankinplay_callback_keys(event_data)

        desencrypt_data = self._desencrypt_data(
            data, access_data)

        evt = triggered_event or request_id.triggered_event
        # response_data (cifrado) NO se persiste. desencrypt_data (descifrado
        # legible) se guarda salvo en lecturas de extracto, donde trae todas las
        # transacciones y resulta demasiado voluminoso.
        store_desencrypt = evt not in STATEMENT_TRIGGERED_EVENTS

        log_entry = self.env['bankinplay.log'].sudo().create({
            'operation_type': 'response',
            'request_data': '',
            'desencrypt_data': desencrypt_data if store_desencrypt else False,
            'status': 'pending',
            'notes': '',
            'response_id': response_id,
            'signature': signature,
            'triggered_event': evt,
            'company_id': request_id.company_id.id if request_id.company_id else False,
        })

        return log_entry, desencrypt_data, request_id