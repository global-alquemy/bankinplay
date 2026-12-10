import logging
import json

import psycopg2

from odoo import http
from odoo.http import request
from odoo.service.model import PG_CONCURRENCY_ERRORS_TO_RETRY

_logger = logging.getLogger(__name__)


class CallbackController(http.Controller):

    @http.route('/webhook/estado', auth='public', methods=['POST'], type='json')
    def callback_estado(self, **kw):
        if request.env["bankinplay.interface"].sudo()._bankinplay_logging_enabled():
            _logger.info("Callback estado: %s", kw)
        return {}

    @http.route('/webhook/lectura_cierre', auth='public', methods=['POST'], type='json')
    def callback_lectura_cierre(self, **kw):
        return self._bankinplay_statement_callback(
            'lectura_cierre', 'manage_lectura_cierre_callback')

    @http.route('/webhook/lectura_intradia', auth='public', methods=['POST'], type='json')
    def callback_lectura_intradia(self, **kw):
        return self._bankinplay_statement_callback(
            'lectura_intradia', 'manage_lectura_intradia_callback')

    @http.route('/webhook/lectura_tarjeta', auth='public', methods=['POST'], type='json')
    def callback_lectura_tarjeta(self, **kw):
        return self._bankinplay_statement_callback(
            'lectura_tarjeta', 'manage_lectura_tarjeta_callback')

    def _bankinplay_statement_callback(self, triggered_event, handler):
        """Respuesta de una lectura de extracto (cierre, intradía o tarjeta)."""
        data = json.loads(
            request.httprequest.data.decode(
                request.httprequest.charset or "utf-8")
        )
        interface_model = request.env["bankinplay.interface"].sudo()
        log_entry, desencrypt_data, request_id = interface_model.manage_generic_callback(
            data, triggered_event=triggered_event)

        if not request_id or not request_id.event_data:
            return {"status": "error", "message": "No se encontró petición original"}
        event_data = json.loads(request_id.event_data)

        if not desencrypt_data or not desencrypt_data.get('results'):
            self._bankinplay_set_status(request_id, log_entry, 'sin_datos')
            return {"status": "success", "message": "Datos recibidos correctamente (vacío)"}

        try:
            # Si la importación falla se deshace solo ella: la petición y la
            # respuesta quedan en error con el motivo. Sin esto Odoo deshacía
            # toda la petición HTTP y la petición se quedaba pendiente sin
            # rastro de la respuesta.
            with request.env.cr.savepoint():
                response = getattr(interface_model, handler)(
                    desencrypt_data, event_data)
        except Exception as e:
            if isinstance(e, psycopg2.OperationalError) \
                    and e.pgcode in PG_CONCURRENCY_ERRORS_TO_RETRY:
                raise  # Odoo reintenta la petición entera
            # Sin event_data entero: las peticiones antiguas llevan las claves.
            _logger.exception(
                "BankInPlay: error al importar la respuesta %s "
                "(%s, proveedor %s, %s - %s)",
                log_entry.response_id, triggered_event,
                event_data.get('provider_id'), event_data.get('date_since'),
                event_data.get('date_until'))
            response = "Error al importar los movimientos: %s" % (e,)

        if response is True:
            self._bankinplay_set_status(request_id, log_entry, 'success')
        elif response:
            # No importado (diario sin cuenta, error...): el motivo queda en el log.
            self._bankinplay_set_status(request_id, log_entry, 'error', response)

        return {"status": "success", "message": "Datos recibidos correctamente"}

    def _bankinplay_set_status(self, request_id, log_entry, status, notes=None):
        request_id.write({
            'status': status,
            'related_log_id': log_entry.id,
        })
        vals = {
            'status': status,
            'related_log_id': request_id.id,
        }
        if notes:
            vals['notes'] = notes
        log_entry.write(vals)
