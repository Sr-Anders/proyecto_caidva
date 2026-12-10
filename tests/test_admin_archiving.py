import unittest
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

from werkzeug.security import generate_password_hash

import app as app_module


class FakeArchiveCursor:
    def __init__(self, rows=None, rowcount=1):
        self.rows = rows or []
        self.rowcount = rowcount
        self.executions = []

    def execute(self, query, params=()):
        self.executions.append((query, params))

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return {
            'total': 0,
            'total_matriculados': 0,
            'total_p': 0,
            'total_rev': 0,
            'total_den': 0,
            'total_pendientes': 0,
            'total_revision': 0,
            'total_denegados': 0,
            'total_archivados': 0,
            'total_empleados': 0,
        }

    def close(self):
        pass


class FakeArchiveConnection:
    def __init__(self, rows=None, rowcount=1):
        self.fake_cursor = FakeArchiveCursor(rows, rowcount)
        self.committed = False
        self.closed = False

    def cursor(self, dictionary=False):
        return self.fake_cursor

    def commit(self):
        self.committed = True

    def rollback(self):
        pass

    def close(self):
        self.closed = True


class AdminArchivingTests(unittest.TestCase):
    def setUp(self):
        self.client = app_module.app.test_client()

    def login_as_admin(self):
        with self.client.session_transaction() as admin_session:
            admin_session['rol'] = 'administrador'

    def login_as_employee(self):
        with self.client.session_transaction() as employee_session:
            employee_session['rol'] = 'empleado'
            employee_session['correo'] = 'empleado@example.com'

    def test_employee_login_redirects_to_the_admin_dashboard(self):
        cursor = Mock()
        cursor.fetchone.return_value = {
            'id': 12,
            'rol': 'empleado',
            'correo': 'empleado@example.com',
            'password': generate_password_hash('test'),
            'activo': 1,
        }
        connection = Mock()
        connection.cursor.return_value = cursor

        with patch.object(app_module, 'get_db', return_value=connection):
            response = self.client.post(
                '/login',
                data={'correo': 'empleado@example.com', 'password': 'test'},
            )

        self.assertEqual(response.status_code, 302)
        self.assertIn('/dashboard', response.headers['Location'])

    def test_employee_can_read_admin_lists_and_archived_records(self):
        self.login_as_employee()
        for path in (
            '/dashboard',
            '/pre_registros',
            '/en_revision',
            '/denegados',
            '/archivados',
        ):
            with self.subTest(path=path):
                with patch.object(
                    app_module,
                    'get_db',
                    return_value=FakeArchiveConnection(),
                ):
                    response = self.client.get(path)

                self.assertEqual(response.status_code, 200)

    def test_employee_sees_scheduling_and_report_controls_but_not_employee_management(self):
        self.login_as_employee()
        dashboard_connection = FakeArchiveConnection()
        pending_connection = FakeArchiveConnection(rows=[{
            'NomAlum': 'Ana',
            'ApeAlum': 'Pérez',
            'CedAlum': 'V-123',
            'FecNacAlum': None,
            'NumTelAlum': '',
        }])
        with patch.object(app_module, 'get_db', side_effect=[
            dashboard_connection,
            pending_connection,
        ]):
            dashboard_response = self.client.get('/dashboard')
            pending_response = self.client.get('/pre_registros')

        dashboard_page = dashboard_response.get_data(as_text=True)
        pending_page = pending_response.get_data(as_text=True)
        self.assertIn('/generar_pdf', dashboard_page)
        self.assertNotIn('/admin/empleados', dashboard_page)
        self.assertIn('id="review-scheduler"', pending_page)
        self.assertIn('data-action="/preinscripcion/en_revision/V-123"', pending_page)
        self.assertIn('/admin/alumnos/V-123/archivar', pending_page)
        self.assertNotIn('/admin/empleados', pending_page)

    def test_employee_cannot_manage_employee_accounts(self):
        self.login_as_employee()
        with patch.object(
            app_module,
            'get_db',
            side_effect=AssertionError('Database must not be queried'),
        ):
            response = self.client.get('/admin/empleados')
            create_response = self.client.post('/admin/empleados')
            deactivate_response = self.client.post('/admin/empleados/8/desactivar')

        self.assertEqual(response.status_code, 403)
        self.assertEqual(create_response.status_code, 403)
        self.assertEqual(deactivate_response.status_code, 403)

    def test_employee_can_approve_or_deny_reviewed_preinscriptions(self):
        self.login_as_employee()
        for path, expected_status in (
            ('/revision/aprobar/V-123', 'Aprobado'),
            ('/revision/denegar/V-123', 'Denegado'),
        ):
            with self.subTest(expected_status=expected_status):
                connection = FakeArchiveConnection()
                with patch.object(app_module, 'get_db', return_value=connection):
                    response = self.client.post(path)

                self.assertEqual(response.status_code, 302)
                self.assertIn('/en_revision', response.headers['Location'])
                self.assertIn(
                    "SET EstadoAlum = %s",
                    connection.fake_cursor.executions[0][0],
                )
                self.assertEqual(
                    connection.fake_cursor.executions[0][1],
                    (expected_status, 'V-123'),
                )
                self.assertTrue(connection.committed)

    def test_employee_sees_preinscription_management_actions(self):
        self.login_as_employee()
        connection = FakeArchiveConnection(rows=[{
            'NomAlum': 'Ana',
            'ApeAlum': 'Pérez',
            'CedAlum': 'V-123',
            'FecNacAlum': None,
            'NumTelAlum': '04141234567',
            'FechaCitaRevision': datetime.now() + timedelta(days=1),
            'AceptaWhatsApp': 1,
            'WhatsAppNotificado': 0,
        }])

        with patch.object(app_module, 'get_db', return_value=connection):
            response = self.client.get('/en_revision')

        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('/revision/aprobar/V-123', page)
        self.assertIn('/revision/denegar/V-123', page)
        self.assertIn('/admin/alumnos/V-123/archivar', page)
        self.assertIn('/revision/notificacion-whatsapp/V-123', page)
        self.assertNotIn('/admin/empleados', page)
        action_labels = (
            'Ver documentos',
            'Abrir WhatsApp',
            'Aceptar',
            'Denegar',
            'Marcar como notificado',
            'Archivar',
        )
        self.assertEqual(
            [page.index(label) for label in action_labels],
            sorted(page.index(label) for label in action_labels),
        )

    def test_employee_can_schedule_archive_restore_notify_and_export_report(self):
        self.login_as_employee()
        appointment = datetime.now() + timedelta(days=1)
        connection = FakeArchiveConnection()

        with patch.object(app_module, 'get_db', return_value=connection):
            schedule_response = self.client.post(
                '/preinscripcion/en_revision/V-123',
                data={
                    'fecha_cita': appointment.strftime('%Y-%m-%d'),
                    'hora_cita': appointment.strftime('%H:%M'),
                },
            )

        self.assertEqual(schedule_response.status_code, 302)
        self.assertIn("SET EstadoAlum = 'En Revisión'", connection.fake_cursor.executions[0][0])

        for path in (
            '/revision/notificacion-whatsapp/V-123',
            '/admin/alumnos/V-123/archivar',
            '/admin/alumnos/V-123/restaurar',
        ):
            with self.subTest(path=path):
                connection = FakeArchiveConnection()
                with patch.object(app_module, 'get_db', return_value=connection):
                    response = self.client.post(path)
                self.assertEqual(response.status_code, 302)
                self.assertTrue(connection.fake_cursor.executions)

        report_connection = FakeArchiveConnection(rows=[{
            'CedAlum': 'V-123',
            'NomAlum': 'Ana',
            'ApeAlum': 'Pérez',
            'EstadoAlum': 'Aprobado',
            'FechaCitaRevision': None,
        }])
        with patch.object(app_module, 'get_db', return_value=report_connection):
            report_response = self.client.get('/generar_pdf')

        self.assertEqual(report_response.status_code, 200)
        self.assertEqual(report_response.mimetype, 'application/pdf')
        self.assertIn(
            'NomAlum, ApeAlum, CedAlum, EstadoAlum, FechaCitaRevision',
            report_connection.fake_cursor.executions[0][0],
        )
        self.assertIn(
            "WHEN EstadoAlum = 'Pendiente'",
            report_connection.fake_cursor.executions[0][0],
        )
        self.assertNotIn(
            'NumTelAlum',
            report_connection.fake_cursor.executions[0][0],
        )

    def test_archiving_and_restoring_require_login(self):
        with patch.object(
            app_module,
            'get_db',
            side_effect=AssertionError('Database must not be queried'),
        ):
            archive_response = self.client.post('/admin/alumnos/V-123/archivar')
            restore_response = self.client.post('/admin/alumnos/V-123/restaurar')
            page_response = self.client.get('/archivados')

        self.assertEqual(archive_response.status_code, 302)
        self.assertEqual(restore_response.status_code, 302)
        self.assertEqual(page_response.status_code, 302)
        self.assertIn('/login', archive_response.headers['Location'])

    def test_admin_can_archive_and_cancel_pending_telegram_delivery(self):
        self.login_as_admin()
        connection = FakeArchiveConnection()

        with patch.object(app_module, 'get_db', return_value=connection):
            response = self.client.post('/admin/alumnos/V-123/archivar')

        self.assertEqual(response.status_code, 302)
        self.assertIn('/archivados', response.headers['Location'])
        self.assertIn('SET Archivado = %s', connection.fake_cursor.executions[0][0])
        self.assertEqual(connection.fake_cursor.executions[0][1], (1, 'V-123', 0))
        self.assertIn(
            "EstadoEnvio = 'Cancelado'",
            connection.fake_cursor.executions[1][0],
        )
        self.assertTrue(connection.committed)
        self.assertTrue(connection.closed)

    def test_admin_can_restore_an_archived_student(self):
        self.login_as_admin()
        connection = FakeArchiveConnection()

        with patch.object(app_module, 'get_db', return_value=connection):
            response = self.client.post('/admin/alumnos/V-123/restaurar')

        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(connection.fake_cursor.executions), 1)
        self.assertEqual(connection.fake_cursor.executions[0][1], (0, 'V-123', 1))
        self.assertTrue(connection.committed)

    def test_archived_page_lists_only_archived_records(self):
        self.login_as_admin()
        connection = FakeArchiveConnection(rows=[{
            'NomAlum': 'Ana',
            'ApeAlum': 'Pérez',
            'CedAlum': 'V-123',
            'EstadoAlum': 'Aprobado',
        }])

        with patch.object(app_module, 'get_db', return_value=connection):
            response = self.client.get('/archivados')

        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('WHERE Archivado = 1', connection.fake_cursor.executions[0][0])
        self.assertIn('Ana', page)
        self.assertIn('/admin/alumnos/V-123/restaurar', page)

    def test_employee_can_view_and_restore_archived_records(self):
        self.login_as_employee()
        connection = FakeArchiveConnection(rows=[{
            'NomAlum': 'Ana',
            'ApeAlum': 'Pérez',
            'CedAlum': 'V-123',
            'EstadoAlum': 'Aprobado',
        }])

        with patch.object(app_module, 'get_db', return_value=connection):
            response = self.client.get('/archivados')

        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('Ana', page)
        self.assertIn('/admin/alumnos/V-123/documentos', page)
        self.assertIn('/admin/alumnos/V-123/restaurar', page)

    def test_active_admin_lists_exclude_archived_students(self):
        self.login_as_admin()
        for path in ('/dashboard', '/pre_registros', '/en_revision', '/denegados'):
            with self.subTest(path=path):
                connection = FakeArchiveConnection()
                with patch.object(app_module, 'get_db', return_value=connection):
                    response = self.client.get(path)

                self.assertEqual(response.status_code, 200)
                student_queries = [
                    query
                    for query, _ in connection.fake_cursor.executions
                    if 'FROM alumno' in query
                ]
                self.assertTrue(student_queries)
                self.assertTrue(
                    all('Archivado = 0' in query for query in student_queries),
                    student_queries,
                )


if __name__ == '__main__':
    unittest.main()
