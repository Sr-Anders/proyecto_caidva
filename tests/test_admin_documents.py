import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app as app_module


class FakeDocumentCursor:
    def __init__(self, student=None, documents=None, requested_document=None):
        self.student = student
        self.documents = documents or []
        self.requested_document = requested_document
        self.result = None
        self.results = []

    def execute(self, query, params=()):
        if 'FROM alumno AS a' in query:
            self.result = self.requested_document
        elif 'SELECT * FROM alumno WHERE CedAlum' in query:
            self.result = self.student
        elif 'FROM alumno_documentos' in query:
            self.results = self.documents
        else:
            raise AssertionError(f'Unexpected query: {query}')

    def fetchone(self):
        return self.result

    def fetchall(self):
        return self.results

    def close(self):
        pass


class FakeDocumentConnection:
    def __init__(self, **cursor_data):
        self.cursor_data = cursor_data

    def cursor(self, dictionary=False):
        return FakeDocumentCursor(**self.cursor_data)

    def close(self):
        pass


class AdminDocumentTests(unittest.TestCase):
    def setUp(self):
        self.client = app_module.app.test_client()
        self.previous_upload_folder = app_module.app.config['UPLOAD_FOLDER']

    def tearDown(self):
        app_module.app.config['UPLOAD_FOLDER'] = self.previous_upload_folder

    def login_as_admin(self):
        with self.client.session_transaction() as admin_session:
            admin_session['rol'] = 'administrador'

    def login_as_employee(self):
        with self.client.session_transaction() as employee_session:
            employee_session['rol'] = 'empleado'

    def test_document_views_redirect_non_admins_without_querying_database(self):
        with patch.object(app_module, 'get_db', side_effect=AssertionError('Database must not be queried')):
            profile_response = self.client.get('/admin/alumnos/V-123/perfil')
            response = self.client.get('/admin/alumnos/V-123/documentos')
            file_response = self.client.get(
                '/admin/alumnos/V-123/documentos/foto_alumno'
            )

        self.assertEqual(profile_response.status_code, 302)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(file_response.status_code, 302)
        self.assertIn('/login', response.headers['Location'])

    def test_admin_can_view_a_document_from_the_upload_folder(self):
        with tempfile.TemporaryDirectory() as upload_folder:
            self.login_as_admin()
            app_module.app.config['UPLOAD_FOLDER'] = upload_folder
            document_path = Path(upload_folder) / 'photo.jpg'
            document_path.write_bytes(b'photo-content')
            connection = FakeDocumentConnection(
                requested_document={
                    'InfMedAlum': None,
                    'RutaDocumento': str(document_path),
                }
            )

            with patch.object(app_module, 'get_db', return_value=connection):
                response = self.client.get(
                    '/admin/alumnos/V-123/documentos/foto_alumno'
                )
            response_body = response.get_data()
            response.close()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response_body, b'photo-content')
        self.assertEqual(response.mimetype, 'image/jpeg')
        self.assertTrue(response.headers['Content-Disposition'].startswith('inline;'))
        self.assertEqual(response.headers['Cache-Control'], 'private, no-store')
        self.assertEqual(response.headers['X-Content-Type-Options'], 'nosniff')

    def test_admin_document_page_lists_current_and_legacy_report_files(self):
        with tempfile.TemporaryDirectory() as upload_folder:
            self.login_as_admin()
            app_module.app.config['UPLOAD_FOLDER'] = upload_folder
            photo_path = Path(upload_folder) / 'photo.jpg'
            report_path = Path(upload_folder) / 'report.pdf'
            photo_path.write_bytes(b'photo-content')
            report_path.write_bytes(b'report-content')
            connection = FakeDocumentConnection(
                student={
                    'CedAlum': 'V-123',
                    'NomAlum': 'Ana',
                    'ApeAlum': 'Pérez',
                    'InfMedAlum': str(report_path),
                    'FecNacAlum': None,
                    'EsNNA': 0,
                    'NumTelAlum': '0414-1234567',
                    'CorreoAlum': 'ana@example.com',
                    'DirAlum': 'Barcelona',
                    'AceptaWhatsApp': 1,
                    'EstudiaActualmente': 1,
                    'NombreInstituto': 'Escuela CAIDVA',
                    'TelefonoInstituto': '0281-1234567',
                    'DireccionInstituto': 'Barcelona, Anzoátegui',
                    'NivelEducativo': 'Educación Primaria',
                    'EstadoAlum': 'Pendiente',
                    'Archivado': 0,
                },
                documents=[{
                    'TipoDocumento': 'foto_alumno',
                    'RutaDocumento': str(photo_path),
                }],
            )

            with patch.object(app_module, 'get_db', return_value=connection):
                response = self.client.get(
                    '/admin/alumnos/V-123/perfil?volver=pre_registros'
                )

            legacy_page_connection = FakeDocumentConnection(
                student={
                    'CedAlum': 'V-123',
                    'NomAlum': 'Ana',
                    'ApeAlum': 'Pérez',
                    'InfMedAlum': None,
                    'EsNNA': 0,
                    'EstadoAlum': 'Aprobado',
                },
            )
            with patch.object(app_module, 'get_db', return_value=legacy_page_connection):
                legacy_page_response = self.client.get('/admin/alumnos/V-123/documentos')

            legacy_connection = FakeDocumentConnection(
                requested_document={
                    'InfMedAlum': str(report_path),
                    'RutaDocumento': None,
                }
            )
            with patch.object(app_module, 'get_db', return_value=legacy_connection):
                legacy_response = self.client.get(
                    '/admin/alumnos/V-123/documentos/informe_oftalmologico'
                )
            legacy_body = legacy_response.get_data()
            legacy_response.close()

        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('Foto reciente del alumno', page)
        self.assertIn('Copia del informe oftalmológico', page)
        self.assertIn('Perfil del estudiante', page)
        self.assertIn('Escuela CAIDVA', page)
        self.assertIn('Educación Primaria', page)
        self.assertIn('/admin/alumnos/V-123/documentos/foto_alumno', page)
        self.assertIn('/admin/alumnos/V-123/documentos/informe_oftalmologico', page)
        self.assertIn('href="/pre_registros"', page)
        self.assertEqual(legacy_page_response.status_code, 200)
        self.assertEqual(legacy_response.status_code, 200)
        self.assertEqual(legacy_body, b'report-content')

    def test_employee_can_view_student_documents(self):
        with tempfile.TemporaryDirectory() as upload_folder:
            self.login_as_employee()
            app_module.app.config['UPLOAD_FOLDER'] = upload_folder
            photo_path = Path(upload_folder) / 'photo.jpg'
            photo_path.write_bytes(b'photo-content')
            student = {
                'CedAlum': 'V-123',
                'NomAlum': 'Ana',
                'ApeAlum': 'Pérez',
                'InfMedAlum': None,
                'FecNacAlum': None,
                'EsNNA': 0,
                'EstadoAlum': 'Aprobado',
                'Archivado': 0,
            }
            documents = [{
                'TipoDocumento': 'foto_alumno',
                'RutaDocumento': str(photo_path),
            }]

            with patch.object(
                app_module,
                'get_db',
                return_value=FakeDocumentConnection(student=student, documents=documents),
            ):
                page_response = self.client.get('/admin/alumnos/V-123/perfil')

            with patch.object(
                app_module,
                'get_db',
                return_value=FakeDocumentConnection(
                    requested_document={
                        'InfMedAlum': None,
                        'RutaDocumento': str(photo_path),
                    }
                ),
            ):
                file_response = self.client.get(
                    '/admin/alumnos/V-123/documentos/foto_alumno'
                )
            file_body = file_response.get_data()
            file_response.close()

        self.assertEqual(page_response.status_code, 200)
        self.assertIn('Foto reciente del alumno', page_response.get_data(as_text=True))
        self.assertEqual(file_response.status_code, 200)
        self.assertEqual(file_body, b'photo-content')

    def test_admin_cannot_view_a_file_outside_allowed_upload_folders(self):
        with tempfile.TemporaryDirectory() as upload_folder, tempfile.TemporaryDirectory() as outside_folder:
            self.login_as_admin()
            app_module.app.config['UPLOAD_FOLDER'] = upload_folder
            outside_path = Path(outside_folder) / 'private.pdf'
            outside_path.write_bytes(b'private-content')
            connection = FakeDocumentConnection(
                requested_document={
                    'InfMedAlum': None,
                    'RutaDocumento': os.fspath(outside_path),
                }
            )

            with patch.object(app_module, 'get_db', return_value=connection):
                response = self.client.get(
                    '/admin/alumnos/V-123/documentos/cedula_alumno'
                )

        self.assertEqual(response.status_code, 404)


if __name__ == '__main__':
    unittest.main()
