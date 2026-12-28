# 2026 Alquemy
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl.html).
"""El último error se quedaba en los registros que habían vuelto a esperar o
estaban sustituidos (p. ej. «asiento no balanceado» de antes del arreglo de ajustes).
El motivo de la espera lo rellena el cron en su siguiente pasada."""


def migrate(cr, version):
    for table in ('bankinplay_conciliation_movement', 'bankinplay_accounting_entry'):
        cr.execute(
            "UPDATE %s SET last_error = NULL "
            "WHERE state != 'error' AND last_error IS NOT NULL" % table)
