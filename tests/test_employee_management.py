import unittest
from unittest.mock import patch

from werkzeug.security import check_password_hash, generate_password_hash

import app as app_module


class FakeEmployeeCursor:
    def __init__(self, employees=None, existing_user=None, user=None, update_rowcount=1):
        self.employees = employees or []
        self.existing_user = existing_user
        self.user = user
        self.update_rowcount = update_rowcount
        self.current_row = None
        self.executions = []
        self.insert_params = None
        self.rowcount = 0
        self.closed = False

    def execute(self, query, params=()):
        self.executions.append((query, params))
        if 'SELECT rol, activo FROM usuario WHERE id' in query:
            self.current_row = self.user
        elif 'SELECT * FROM usuario WHERE correo' in query:
            self.current_row = self.user
        elif 'SELECT id FROM usuario WHERE correo' in query:
            self.current_row = self.existing_user
        elif 'SELECT id, COALESCE(nombre, correo) AS nombre' in query:
            self.current_row = None
        elif 'COUNT(CASE WHEN Archivado' in query:
            self.current_row = {
                'total_matriculados': 0,
                'total_pendientes': 0,
                'total_revision': 0,
                'total_denegados': 0,
                'total_archivados': 0,
                'total_empleados': 0,
            }
        elif 'INSERT INTO usuario' in query:
            self.insert_params = params
            self.rowcount = 1
        elif 'UPDATE usuario SET password' in query:
            self.rowcount = self.update_rowcount
        elif 'UPDATE usuario SET activo' in query:
            self.rowcount = self.update_rowcount
        else:
            raise AssertionError(f'Unexpected query: {query}')

    def fetchone(self):
        return self.current_row

    def fetchall(self):
        return self.employees

    def close(self):
        self.closed = True


class FakeEmployeeConnection:
    def __init__(self, **cursor_data):
        self.fake_cursor = FakeEmployeeCursor(**cursor_data)
        self.committed = False
        self.rolled_back = False
        self.closed = False

    def cursor(self, dictionary=False):
        return self.fake_cursor

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


class EmployeeManagementTests(unittest.TestCase):
    def setUp(self):
        self.client = app_module.app.test_client()

    def login_as_admin(self, csrf_token='employee-form-token'):
        with self.client.session_transaction() as user_session:
            user_session['rol'] = 'administrador'
            user_session['_employee_management_csrf_token'] = csrf_token

    def login_as_employee(self):
        with self.client.session_transaction() as user_session:
            user_session['rol'] = 'empleado'

    def test_employee_management_is_admin_only(self):
        with patch.object(
            app_module,
            'get_db',
            side_effect=AssertionError('Database must not be queried'),
        ):
            anonymous_response = self.client.get('/admin/empleados')
            self.login_as_employee()
            employee_response = self.client.get('/admin/empleados')
            employee_post_response = self.client.post('/admin/empleados')
            deactivate_response = self.client.post(
                '/admin/empleados/8/desactivar'
            )

        self.assertEqual(anonymous_response.status_code, 302)
        self.assertEqual(employee_response.status_code, 403)
        self.assertEqual(employee_post_response.status_code, 403)
        self.assertEqual(deactivate_response.status_code, 403)

    def test_admin_can_view_employee_accounts(self):
        self.login_as_admin()
        connection = FakeEmployeeConnection(employees=[{
            'id': 8,
            'nombre': 'Ana Pérez',
            'correo': 'ana@example.com',
            'activo': 1,
        }])

        with patch.object(app_module, 'get_db', return_value=connection):
            response = self.client.get('/admin/empleados')

        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('Crear cuenta de empleado', page)
        self.assertIn('Ana Pérez', page)
        self.assertIn('ana@example.com', page)
        self.assertIn('name="csrf_token"', page)
        self.assertNotIn('password_hash', page)

    def test_admin_can_create_employee_with_a_hashed_password(self):
        self.login_as_admin()
        connection = FakeEmployeeConnection()

        with patch.object(app_module, 'get_db', return_value=connection):
            response = self.client.post(
                '/admin/empleados',
                data={
                    'csrf_token': 'employee-form-token',
                    'nombre': 'Ana Pérez',
                    'correo': 'ANA@example.com',
                    'password': 'UnaClaveSegura123',
                    'confirmar_password': 'UnaClaveSegura123',
                },
            )

        self.assertEqual(response.status_code, 302)
        self.assertIn('/admin/empleados', response.headers['Location'])
        self.assertEqual(len(connection.fake_cursor.executions), 2)
        name, email, password_hash, role, active = connection.fake_cursor.insert_params
        self.assertEqual((name, email, role, active), ('Ana Pérez', 'ana@example.com', 'empleado', 1))
        self.assertTrue(check_password_hash(password_hash, 'UnaClaveSegura123'))
        self.assertTrue(connection.committed)
        self.assertTrue(connection.closed)

    def test_employee_creation_rejects_duplicate_email_and_short_password(self):
        self.login_as_admin()
        duplicate_connection = FakeEmployeeConnection(
            existing_user={'id': 5},
        )

        with patch.object(app_module, 'get_db', return_value=duplicate_connection):
            duplicate_response = self.client.post(
                '/admin/empleados',
                data={
                    'csrf_token': 'employee-form-token',
                    'nombre': 'Ana Pérez',
                    'correo': 'ana@example.com',
                    'password': 'UnaClaveSegura123',
                    'confirmar_password': 'UnaClaveSegura123',
                },
            )

        self.assertEqual(duplicate_response.status_code, 302)
        self.assertEqual(len(duplicate_connection.fake_cursor.executions), 1)

        with patch.object(
            app_module,
            'get_db',
            side_effect=AssertionError('Invalid data must not reach the database'),
        ):
            short_password_response = self.client.post(
                '/admin/empleados',
                data={
                    'csrf_token': 'employee-form-token',
                    'nombre': 'Ana Pérez',
                    'correo': 'ana@example.com',
                    'password': 'short',
                    'confirmar_password': 'short',
                },
            )

        self.assertEqual(short_password_response.status_code, 302)

    def test_employee_management_posts_require_a_csrf_token(self):
        self.login_as_admin()

        with patch.object(
            app_module,
            'get_db',
            side_effect=AssertionError('Invalid CSRF token must not reach the database'),
        ):
            response = self.client.post(
                '/admin/empleados',
                data={
                    'nombre': 'Ana Pérez',
                    'correo': 'ana@example.com',
                    'password': 'UnaClaveSegura123',
                    'confirmar_password': 'UnaClaveSegura123',
                },
            )

        self.assertEqual(response.status_code, 400)

    def test_employee_can_login_with_legacy_password_and_it_is_upgraded(self):
        connection = FakeEmployeeConnection(
            user={
                'id': 8,
                'correo': 'empleado@example.com',
                'password': 'LegacyPass123',
                'rol': 'empleado',
                'activo': 1,
            }
        )

        with patch.object(app_module, 'get_db', return_value=connection):
            response = self.client.post(
                '/login',
                data={
                    'correo': 'empleado@example.com',
                    'password': 'LegacyPass123',
                },
            )

        self.assertEqual(response.status_code, 302)
        self.assertIn('/dashboard', response.headers['Location'])
        password_update = connection.fake_cursor.executions[1]
        self.assertIn('UPDATE usuario SET password', password_update[0])
        self.assertTrue(check_password_hash(password_update[1][0], 'LegacyPass123'))
        self.assertTrue(connection.committed)

    def test_inactive_employee_cannot_login(self):
        connection = FakeEmployeeConnection(
            user={
                'id': 8,
                'correo': 'empleado@example.com',
                'password': generate_password_hash('UnaClaveSegura123'),
                'rol': 'empleado',
                'activo': 0,
            }
        )

        with patch.object(app_module, 'get_db', return_value=connection):
            response = self.client.post(
                '/login',
                data={
                    'correo': 'empleado@example.com',
                    'password': 'UnaClaveSegura123',
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn('/dashboard', response.headers.get('Location', ''))
        self.assertEqual(len(connection.fake_cursor.executions), 1)

    def test_deactivated_employee_session_is_revoked_on_next_request(self):
        with self.client.session_transaction() as employee_session:
            employee_session['user_id'] = 8
            employee_session['rol'] = 'empleado'
        connection = FakeEmployeeConnection(
            user={'rol': 'empleado', 'activo': 0},
        )

        with patch.object(app_module, 'get_db', return_value=connection):
            response = self.client.get('/dashboard')

        self.assertEqual(response.status_code, 302)
        self.assertIn('/login', response.headers['Location'])
        self.assertEqual(
            connection.fake_cursor.executions[0][1],
            (8,),
        )
        with self.client.session_transaction() as employee_session:
            self.assertNotIn('rol', employee_session)

    def test_admin_can_deactivate_an_employee_account(self):
        self.login_as_admin()
        connection = FakeEmployeeConnection()

        with patch.object(app_module, 'get_db', return_value=connection):
            response = self.client.post(
                '/admin/empleados/8/desactivar',
                data={'csrf_token': 'employee-form-token'},
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            connection.fake_cursor.executions[0][1],
            (0, 8, 'empleado', 0),
        )
        self.assertTrue(connection.committed)


if __name__ == '__main__':
    unittest.main()
