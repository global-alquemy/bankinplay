import logging
import json

from odoo import _, http
from odoo.http import request

_logger = logging.getLogger(__name__)


class CallbackController(http.Controller):

    @http.route('/webhook/estado', auth='public', methods=['POST'], type='json')
    def callback_estado(self, **kw):
        if request.env["bankinplay.interface"].sudo()._bankinplay_logging_enabled():
            _logger.info("Callback estado: %s", kw)
        return {}

    @http.route('/webhook/lectura_cierre', auth='public', methods=['POST'], type='json')
    def callback_lectura_cierre(self, **kw):
        data = json.loads(
            request.httprequest.data.decode(
                request.httprequest.charset or "utf-8")
        )
        interface_model = request.env["bankinplay.interface"].sudo()
        log_entry, desencrypt_data, request_id = interface_model.manage_generic_callback(
            data, triggered_event='lectura_cierre')

        # Obtener los datos del cuerpo de la solicitud
        if not request_id or not request_id.event_data:
            return {"status": "error", "message": "No se encontró petición original"}
        event_data = json.loads(request_id.event_data)

        if not desencrypt_data or not desencrypt_data.get('results'):
            request_id.write({
                'status': 'sin_datos',
                'related_log_id': log_entry.id,
            })
            log_entry.write({
                'status': 'sin_datos',
                'related_log_id': request_id.id,
            })

            return {"status": "success", "message": "Datos recibidos correctamente (vacío)"}

        response = interface_model.sudo().manage_lectura_cierre_callback(
            desencrypt_data, event_data
        )

        if response is True:
            request_id.write({
                'status': 'success',
                'related_log_id': log_entry.id,
            })
            log_entry.write({
                'status': 'success',
                'related_log_id': request_id.id,
            })
        elif response:
            # No importado (p. ej. diario sin cuenta): queda el motivo en el log.
            request_id.write({
                'status': 'error',
                'related_log_id': log_entry.id,
            })
            log_entry.write({
                'status': 'error',
                'related_log_id': request_id.id,
                'notes': response,
            })

        return {"status": "success", "message": "Datos recibidos correctamente"}

    @http.route('/webhook/lectura_intradia', auth='public', methods=['POST'], type='json')
    def callback_lectura_intradia(self, **kw):
        data = json.loads(
            request.httprequest.data.decode(
                request.httprequest.charset or "utf-8")
        )
        interface_model = request.env["bankinplay.interface"].sudo()
        log_entry, desencrypt_data, request_id = interface_model.manage_generic_callback(
            data, triggered_event='lectura_intradia')
        # Obtener los datos del cuerpo de la solicitud
        if not request_id or not request_id.event_data:
            return {"status": "error", "message": "No se encontró petición original"}
        event_data = json.loads(request_id.event_data)

        if not desencrypt_data or not desencrypt_data.get('results'):
            request_id.write({
                'status': 'sin_datos',
                'related_log_id': log_entry.id,
            })
            log_entry.write({
                'status': 'sin_datos',
                'related_log_id': request_id.id,
            })

            return {"status": "success", "message": "Datos recibidos correctamente (vacío)"}

        response = interface_model.sudo().manage_lectura_intradia_callback(
            desencrypt_data, event_data
        )

        if response is True:
            request_id.write({
                'status': 'success',
                'related_log_id': log_entry.id,
            })
            log_entry.write({
                'status': 'success',
                'related_log_id': request_id.id,
            })
        elif response:
            # No importado (p. ej. diario sin cuenta): queda el motivo en el log.
            request_id.write({
                'status': 'error',
                'related_log_id': log_entry.id,
            })
            log_entry.write({
                'status': 'error',
                'related_log_id': request_id.id,
                'notes': response,
            })

        # Responder al cliente
        return {"status": "success", "message": "Datos recibidos correctamente"}

    @http.route('/webhook/lectura_tarjeta', auth='public', methods=['POST'], type='json')
    def callback_lectura_tarjeta(self, **kw):
        data = json.loads(
            request.httprequest.data.decode(
                request.httprequest.charset or "utf-8")
        )
        interface_model = request.env["bankinplay.interface"].sudo()
        log_entry, desencrypt_data, request_id = interface_model.manage_generic_callback(
            data, triggered_event='lectura_tarjeta')
        # Obtener los datos del cuerpo de la solicitud
        if not request_id or not request_id.event_data:
            return {"status": "error", "message": "No se encontró petición original"}
        event_data = json.loads(request_id.event_data)

        if not desencrypt_data or not desencrypt_data.get('results'):
            request_id.write({
                'status': 'sin_datos',
                'related_log_id': log_entry.id,
            })
            log_entry.write({
                'status': 'sin_datos',
                'related_log_id': request_id.id,
            })

            return {"status": "success", "message": "Datos recibidos correctamente (vacío)"}

        response = interface_model.sudo().manage_lectura_tarjeta_callback(
            desencrypt_data, event_data
        )

        if response is True:
            request_id.write({
                'status': 'success',
                'related_log_id': log_entry.id,
            })
            log_entry.write({
                'status': 'success',
                'related_log_id': request_id.id,
            })
        elif response:
            # No importado (p. ej. diario sin cuenta): queda el motivo en el log.
            request_id.write({
                'status': 'error',
                'related_log_id': log_entry.id,
            })
            log_entry.write({
                'status': 'error',
                'related_log_id': request_id.id,
                'notes': response,
            })

        # Responder al cliente
        return {"status": "success", "message": "Datos recibidos correctamente"}