import unittest
from datetime import datetime, timedelta
from io import BytesIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlparse
from unittest.mock import patch

import app as app_module
import telegram_bot as telegram_bot_module
from telegram_bot import TelegramBot
from workflows import (
    create_whatsapp_url,
    mark_whatsapp_notified,
    schedule_review,
    set_student_archived,
    update_review_status,
)


class FakeCursor:
    def __init__(self, rowcount=1):
        self.rowcount = rowcount
        self.query = None
        self.params = None
        self.closed = False
        self.executions = []

    def execute(self, query, params=()):
        self.query = query
        self.params = params
        self.executions.append((query, params))

    def close(self):
        self.closed = True


class FakeConnection:
    def __init__(self, rowcount=1):
        self.fake_cursor = FakeCursor(rowcount)
        self.committed = False
        self.closed = False

    def cursor(self, dictionary=False):
        return self.fake_cursor

    def commit(self):
        self.committed = True

    def close(self):
        self.closed = True


class FakeHTTPResponse:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def read(self):
        return b'{"ok":true,"result":{"message_id":7}}'


class TelegramWorkflowTests(unittest.TestCase):
    @staticmethod
    def adult_birth_date():
        return (datetime.now().date() - timedelta(days=18 * 365 + 5)).isoformat()

    @staticmethod
    def nna_birth_date():
        return (datetime.now().date() - timedelta(days=17 * 365)).isoformat()

    def test_registration_rejects_invalid_basic_student_data_before_database_access(self):
        valid_data = {
            'es_nna': 'no',
            'estudia_actualmente': 'no',
            'familiar_directo': 'si',
            'nombres_alum': 'Ana',
            'apellidos_alum': 'Pérez',
            'ced_alum': 'V-123',
            'fec_nac': self.adult_birth_date(),
            'tel_alum': '0414-1234567',
            'correo_alum': 'ana@example.com',
            'dir_alum': 'Calle Principal, Barcelona',
        }
        invalid_cases = (
            ('nombres_alum', '   ', 'Ingrese los nombres.'),
            ('nombres_alum', 'A' * 101, 'No exceda el máximo de 100 caracteres para los nombres.'),
            ('ced_alum', 'V' * 21, 'No exceda el máximo de 20 caracteres para la cédula del alumno.'),
            ('fec_nac', 'fecha-invalida', 'Ingrese una fecha de nacimiento válida.'),
            ('fec_nac', '2999-01-01', 'La fecha de nacimiento no puede ser futura.'),
            ('tel_alum', '123', 'Ingrese un teléfono válido con entre 7 y 15 dígitos.'),
            ('tel_alum', '0414-123-ABCD', 'Ingrese un teléfono válido con entre 7 y 15 dígitos.'),
            ('dir_alum', '   ', 'Ingrese la dirección de habitación.'),
        )
        previous_get_db = app_module.get_db
        app_module.get_db = lambda: self.fail('Database should not be opened for invalid student data')
        try:
            for field, value, expected_message in invalid_cases:
                with self.subTest(field=field, value=value):
                    form_data = {**valid_data, field: value}
                    response = app_module.app.test_client().post('/registro', data=form_data)
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(expected_message, response.get_data(as_text=True))
        finally:
            app_module.get_db = previous_get_db

    def test_registration_rejects_mismatch_between_birth_date_and_nna_selection(self):
        valid_data = {
            'es_nna': 'no',
            'estudia_actualmente': 'no',
            'familiar_directo': 'si',
            'nombres_alum': 'Ana',
            'apellidos_alum': 'Pérez',
            'ced_alum': 'V-123',
            'fec_nac': self.adult_birth_date(),
            'tel_alum': '0414-1234567',
            'correo_alum': 'ana@example.com',
            'dir_alum': 'Calle Principal, Barcelona',
        }
        mismatched_data = (
            {'es_nna': 'si'},
            {'es_nna': 'no', 'fec_nac': self.nna_birth_date()},
        )
        expected_message = (
            'La fecha de nacimiento no coincide con la opción seleccionada. '
            'Seleccione NNA para personas de hasta 17 años y adulto para personas de 18 años o más.'
        )

        with patch.object(
            app_module,
            'get_db',
            side_effect=AssertionError('Database must not be opened for age mismatch'),
        ):
            for overrides in mismatched_data:
                with self.subTest(overrides=overrides):
                    response = app_module.app.test_client().post(
                        '/registro',
                        data={**valid_data, **overrides},
                    )

                    self.assertEqual(response.status_code, 200)
                    self.assertIn(expected_message, response.get_data(as_text=True))

    def test_registration_rejects_missing_or_invalid_email_before_database_access(self):
        previous_get_db = app_module.get_db
        app_module.get_db = lambda: self.fail('Database should not be opened for invalid email')
        try:
            for email in ('', 'correo-invalido', f'{"a" * 250}@example.com'):
                with self.subTest(email=email):
                    response = app_module.app.test_client().post(
                        '/registro',
                        data={
                            'es_nna': 'no',
                            'estudia_actualmente': 'no',
                            'correo_alum': email,
                        },
                    )
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(
                        'Ingrese un correo electrónico válido.',
                        response.get_data(as_text=True),
                    )
        finally:
            app_module.get_db = previous_get_db

    def test_registration_requires_study_status_and_institute_details(self):
        cases = (
            ({'estudia_actualmente': ''}, 'Indique si el estudiante actualmente está estudiando.'),
            ({'estudia_actualmente': 'tal vez'}, 'Indique si el estudiante actualmente está estudiando.'),
            ({'estudia_actualmente': 'si'}, 'Ingrese el nombre del instituto.'),
        )
        previous_get_db = app_module.get_db
        app_module.get_db = lambda: self.fail('Database should not be opened for incomplete school details')
        try:
            for overrides, expected_message in cases:
                with self.subTest(overrides=overrides):
                    response = app_module.app.test_client().post(
                        '/registro',
                        data={
                            'es_nna': 'no',
                            'familiar_directo': 'si',
                            **overrides,
                        },
                    )
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(expected_message, response.get_data(as_text=True))
        finally:
            app_module.get_db = previous_get_db

    def test_registration_rejects_invalid_institute_phone_and_level(self):
        valid_school_data = {
            'es_nna': 'no',
            'estudia_actualmente': 'si',
            'nombre_instituto': 'Escuela Básica',
            'telefono_instituto': '0281-1234567',
            'direccion_instituto': 'Barcelona, Anzoátegui',
            'nivel_educativo': 'Educación Primaria',
        }
        invalid_cases = (
            (
                {'telefono_instituto': '0281-ABC'},
                'Ingrese un teléfono válido para el instituto.',
            ),
            (
                {'nivel_educativo': 'Posgrado'},
                'Seleccione un nivel educativo válido.',
            ),
        )
        previous_get_db = app_module.get_db
        app_module.get_db = lambda: self.fail('Database should not be opened for invalid school details')
        try:
            for overrides, expected_message in invalid_cases:
                with self.subTest(overrides=overrides):
                    response = app_module.app.test_client().post(
                        '/registro',
                        data={**valid_school_data, **overrides},
                    )
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(expected_message, response.get_data(as_text=True))
        finally:
            app_module.get_db = previous_get_db

    def test_registration_queues_private_telegram_notifications_in_same_transaction(self):
        connection = FakeConnection()
        connection.fake_cursor.lastrowid = 0
        previous_upload_folder = app_module.app.config['UPLOAD_FOLDER']
        previous_get_db = app_module.get_db
        app_module.get_db = lambda: connection
        try:
            with TemporaryDirectory() as upload_folder:
                app_module.app.config['UPLOAD_FOLDER'] = upload_folder
                client = app_module.app.test_client()
                with patch.dict(os.environ, {
                    'TELEGRAM_BOT_TOKEN': 'test-token',
                    'TELEGRAM_ADMIN_IDS': '123,456',
                }):
                    response = client.post(
                        '/registro',
                        data={
                            'es_nna': 'no',
                            'estudia_actualmente': 'no',
                            'nombres_alum': 'Ana',
                            'apellidos_alum': 'Pérez',
                            'ced_alum': 'V-123',
                            'fec_nac': self.adult_birth_date(),
                            'tel_alum': '0414-1234567',
                            'correo_alum': 'ana@example.com',
                            'dir_alum': 'Calle Principal, Barcelona',
                            'foto_alumno': (BytesIO(b'test photo'), 'foto.jpg'),
                            'cedula_alumno': (BytesIO(b'test id'), 'cedula.pdf'),
                            'partida_nacimiento': (BytesIO(b'test birth certificate'), 'partida.pdf'),
                            'informe_oftalmologico': (BytesIO(b'test report'), 'informe.pdf'),
                        },
                        content_type='multipart/form-data',
                    )

            self.assertEqual(response.status_code, 200)
            queued = [
                params
                for query, params in connection.fake_cursor.executions
                if 'INSERT INTO telegram_preinscripciones' in query
            ]
            self.assertEqual(set(queued), {('V-123', 123), ('V-123', 456)})
            attachments = [
                params
                for query, params in connection.fake_cursor.executions
                if 'INSERT INTO alumno_documentos' in query
            ]
            self.assertEqual(len(attachments), 4)
            student_params = next(
                params
                for query, params in connection.fake_cursor.executions
                if 'INSERT INTO alumno (' in query
            )
            self.assertEqual(student_params[3], 0)
            self.assertEqual(student_params[6], 'No especificada')
            self.assertEqual(student_params[9], 'ana@example.com')
            self.assertEqual(student_params[10], 'Calle Principal, Barcelona')
            self.assertEqual(student_params[12:], (False, None, None, None, None))
            self.assertTrue(connection.committed)
        finally:
            app_module.app.config['UPLOAD_FOLDER'] = previous_upload_folder
            app_module.get_db = previous_get_db

    def test_registration_persists_institute_details_when_student_is_studying(self):
        connection = FakeConnection()
        previous_upload_folder = app_module.app.config['UPLOAD_FOLDER']
        previous_get_db = app_module.get_db
        app_module.get_db = lambda: connection
        try:
            with TemporaryDirectory() as upload_folder:
                app_module.app.config['UPLOAD_FOLDER'] = upload_folder
                response = app_module.app.test_client().post(
                    '/registro',
                    data={
                        'es_nna': 'no',
                        'estudia_actualmente': 'si',
                        'nombre_instituto': 'Escuela Básica',
                        'telefono_instituto': '0281-1234567',
                        'direccion_instituto': 'Barcelona, Anzoátegui',
                        'nivel_educativo': 'Educación Primaria',
                        'nombres_alum': 'Ana',
                        'apellidos_alum': 'Pérez',
                        'ced_alum': 'V-124',
                        'fec_nac': self.adult_birth_date(),
                        'tel_alum': '0414-1234567',
                        'correo_alum': 'ana@example.com',
                        'dir_alum': 'Calle Principal, Barcelona',
                        'foto_alumno': (BytesIO(b'test photo'), 'foto.jpg'),
                        'cedula_alumno': (BytesIO(b'test id'), 'cedula.pdf'),
                        'partida_nacimiento': (BytesIO(b'test birth certificate'), 'partida.pdf'),
                        'informe_oftalmologico': (BytesIO(b'test report'), 'informe.pdf'),
                    },
                    content_type='multipart/form-data',
                )

            self.assertEqual(response.status_code, 200)
            student_params = next(
                params
                for query, params in connection.fake_cursor.executions
                if 'INSERT INTO alumno (' in query
            )
            self.assertEqual(
                student_params[12:],
                (
                    True,
                    'Escuela Básica',
                    '0281-1234567',
                    'Barcelona, Anzoátegui',
                    'Educación Primaria',
                ),
            )
            self.assertTrue(connection.committed)
        finally:
            app_module.app.config['UPLOAD_FOLDER'] = previous_upload_folder
            app_module.get_db = previous_get_db

    def test_registration_requires_protection_authorization_for_non_direct_registrant(self):
        previous_get_db = app_module.get_db
        app_module.get_db = lambda: self.fail('Database should not be opened for invalid documents')
        try:
            response = app_module.app.test_client().post(
                '/registro',
                data={
                    'es_nna': 'si',
                    'estudia_actualmente': 'no',
                    'familiar_directo': 'no',
                    'nombres_alum': 'Ana',
                    'apellidos_alum': 'Pérez',
                    'ced_alum': 'V-123',
                    'fec_nac': self.nna_birth_date(),
                    'tel_alum': '0414-1234567',
                    'correo_alum': 'ana@example.com',
                    'dir_alum': 'Calle Principal, Barcelona',
                    'foto_alumno': (BytesIO(b'test photo'), 'foto.jpg'),
                    'cedula_alumno': (BytesIO(b'test id'), 'cedula.pdf'),
                    'partida_nacimiento': (BytesIO(b'test birth certificate'), 'partida.pdf'),
                    'informe_oftalmologico': (BytesIO(b'test report'), 'informe.pdf'),
                    'foto_representante': (BytesIO(b'representative photo'), 'representante.jpg'),
                    'cedula_representante': (BytesIO(b'representative id'), 'cedula-representante.pdf'),
                },
                content_type='multipart/form-data',
            )
            self.assertEqual(response.status_code, 200)
            self.assertIn('Autorización del Consejo de Protección', response.get_data(as_text=True))
        finally:
            app_module.get_db = previous_get_db

    def test_registration_rejects_documents_over_the_per_file_limit(self):
        previous_get_db = app_module.get_db
        app_module.get_db = lambda: self.fail('Database should not be opened for an oversized document')
        try:
            with patch.object(app_module, 'MAX_DOCUMENT_SIZE', 5):
                response = app_module.app.test_client().post(
                    '/registro',
                    data={
                        'es_nna': 'no',
                        'estudia_actualmente': 'no',
                        'nombres_alum': 'Ana',
                        'apellidos_alum': 'Pérez',
                        'ced_alum': 'V-123',
                        'fec_nac': self.adult_birth_date(),
                        'tel_alum': '0414-1234567',
                        'correo_alum': 'ana@example.com',
                        'dir_alum': 'Calle Principal, Barcelona',
                        'foto_alumno': (BytesIO(b'photo too large'), 'foto.jpg'),
                    },
                    content_type='multipart/form-data',
                )
            self.assertEqual(response.status_code, 200)
            self.assertIn('Cada documento debe pesar como máximo 5 MB.', response.get_data(as_text=True))
        finally:
            app_module.get_db = previous_get_db

    def test_scheduling_uses_shared_pending_to_review_transition(self):
        connection = FakeConnection()
        appointment = datetime(2026, 12, 15, 10, 30)

        updated = schedule_review(lambda: connection, '123', appointment)

        self.assertTrue(updated)
        self.assertIn("EstadoAlum = 'En Revisión'", connection.fake_cursor.query)
        self.assertIn("EstadoAlum = 'Pendiente'", connection.fake_cursor.query)
        self.assertIn('Archivado = 0', connection.fake_cursor.query)
        self.assertEqual(connection.fake_cursor.params, (appointment, '123'))
        self.assertTrue(connection.committed)
        self.assertTrue(connection.closed)

    def test_review_status_only_allows_approved_or_denied(self):
        connection = FakeConnection()
        with self.assertRaises(ValueError):
            update_review_status(lambda: connection, '123', 'Pendiente')
        self.assertIsNone(connection.fake_cursor.query)

        self.assertTrue(update_review_status(lambda: connection, '123', 'Aprobado'))
        self.assertEqual(connection.fake_cursor.params, ('Aprobado', '123'))
        self.assertIn('Archivado = 0', connection.fake_cursor.query)

    def test_archiving_hides_student_and_cancels_pending_telegram_delivery(self):
        connection = FakeConnection()

        updated = set_student_archived(lambda: connection, 'V-123', True)

        self.assertTrue(updated)
        self.assertEqual(len(connection.fake_cursor.executions), 2)
        archive_query, archive_params = connection.fake_cursor.executions[0]
        cancel_query, cancel_params = connection.fake_cursor.executions[1]
        self.assertIn('SET Archivado = %s', archive_query)
        self.assertIn('Archivado = %s', archive_query)
        self.assertEqual(archive_params, (1, 'V-123', 0))
        self.assertIn("EstadoEnvio = 'Cancelado'", cancel_query)
        self.assertEqual(cancel_params, ('V-123',))
        self.assertTrue(connection.committed)

    def test_restoring_only_updates_archived_student(self):
        connection = FakeConnection()

        updated = set_student_archived(lambda: connection, 'V-123', False)

        self.assertTrue(updated)
        self.assertEqual(len(connection.fake_cursor.executions), 1)
        query, params = connection.fake_cursor.executions[0]
        self.assertIn('SET Archivado = %s', query)
        self.assertEqual(params, (0, 'V-123', 1))
        self.assertTrue(connection.committed)

    def test_whatsapp_confirmation_requires_existing_review_consent(self):
        connection = FakeConnection(rowcount=0)

        updated = mark_whatsapp_notified(
            lambda: connection,
            '123',
            datetime(2026, 12, 10, 9, 0)
        )

        self.assertFalse(updated)
        self.assertIn('AceptaWhatsApp = 1', connection.fake_cursor.query)
        self.assertIn('WhatsAppNotificado = 0', connection.fake_cursor.query)
        self.assertTrue(connection.committed)

    def test_whatsapp_link_formats_venezuela_number_and_appointment(self):
        appointment = datetime(2026, 12, 15, 10, 30)
        url = create_whatsapp_url({
            'AceptaWhatsApp': 1,
            'FechaCitaRevision': appointment,
            'NomAlum': 'Ana',
            'ApeAlum': 'Pérez',
            'NumTelAlum': '0414-1234567',
        })

        parsed = urlparse(url)
        self.assertEqual(parsed.path, '/584141234567')
        self.assertIn('%20', parsed.query)
        self.assertNotIn('+', parsed.query)
        message = parse_qs(parsed.query)['text'][0]
        self.assertIn('Ana Pérez', message)
        self.assertIn('15/12/2026 a las 10:30', message)
        self.assertIn('carpeta física', message)
        self.assertIn('documentos originales', message)
        self.assertIn('copias de todos los recaudos adjuntados en el formulario', message)

    def test_bot_keyboard_changes_when_appointment_is_scheduled(self):
        bot = TelegramBot('test-token', [123], db_factory=lambda: None)
        pending = bot._notification_keyboard({
            'CedAlum': '123',
            'EstadoAlum': 'Pendiente',
        })
        self.assertEqual(
            pending['inline_keyboard'][0][0]['callback_data'],
            'agenda:123'
        )

        review = bot._notification_keyboard({
            'CedAlum': '123',
            'EstadoAlum': 'En Revisión',
            'AceptaWhatsApp': 0,
            'FechaCitaRevision': datetime(2026, 12, 15, 10, 30),
        })
        callbacks = [
            button.get('callback_data')
            for row in review['inline_keyboard']
            for button in row
        ]
        self.assertIn('aceptar:123', callbacks)
        self.assertIn('denegar:123', callbacks)
        self.assertFalse(any('aviso:' in (data or '') for data in callbacks))

    def test_review_keyboard_has_manual_whatsapp_confirmation(self):
        bot = TelegramBot('test-token', [123], db_factory=lambda: None)
        markup = bot._notification_keyboard({
            'CedAlum': '123',
            'EstadoAlum': 'En Revisión',
            'AceptaWhatsApp': 1,
            'FechaCitaRevision': datetime(2026, 12, 15, 10, 30),
            'WhatsAppNotificado': 0,
            'NumTelAlum': '0414-1234567',
            'NomAlum': 'Ana',
            'ApeAlum': 'Pérez',
        })
        buttons = [
            button
            for row in markup['inline_keyboard']
            for button in row
        ]
        self.assertTrue(any(button.get('url', '').startswith('https://wa.me/') for button in buttons))
        self.assertTrue(any(button.get('callback_data') == 'aviso:123' for button in buttons))

    def test_bot_summary_omits_unspecified_attention_line(self):
        bot = TelegramBot('test-token', [123], db_factory=lambda: None)
        student = {
            'CedAlum': 'V-123',
            'NomAlum': 'Ana',
            'ApeAlum': 'Pérez',
            'GradoConAlum': 'No especificada',
            'EsNNA': 0,
            'EstadoAlum': 'En Revisión',
        }

        message = bot._card_text(student)

        self.assertNotIn('Línea de atención:', message)
        student['GradoConAlum'] = 'Atención Directa'
        self.assertIn('Línea de atención: Atención Directa', bot._card_text(student))

    def test_bot_uploads_document_as_multipart_to_telegram(self):
        bot = TelegramBot('test-token', [123], db_factory=lambda: None)
        with TemporaryDirectory() as temp_dir:
            report_path = Path(temp_dir) / 'report.pdf'
            report_path.write_bytes(b'test report')
            with patch.object(telegram_bot_module, 'urlopen', return_value=FakeHTTPResponse()) as open_url:
                result = bot.api(
                    'sendDocument',
                    {
                        'chat_id': 123,
                        'caption': 'Nueva preinscripción',
                        'reply_markup': {'inline_keyboard': []},
                    },
                    document_path=report_path,
                )

        request = open_url.call_args.args[0]
        self.assertEqual(result['message_id'], 7)
        self.assertIn('multipart/form-data', request.get_header('Content-type'))
        self.assertIn(b'test report', request.data)
        self.assertIn(b'"inline_keyboard": []', request.data)

    def test_bot_sends_summary_before_documents_with_actions(self):
        bot = TelegramBot('test-token', [123], db_factory=lambda: None)
        student = {
            'CedAlum': 'V-123',
            'NomAlum': 'Ana',
            'ApeAlum': 'Pérez',
            'FecNacAlum': datetime(2012, 1, 1),
            'NumTelAlum': '0414-1234567',
            'GradoConAlum': 'Atención Directa',
            'EstadoAlum': 'Pendiente',
            'EsNNA': 1,
        }
        with TemporaryDirectory() as temp_dir:
            photo = Path(temp_dir) / 'photo.jpg'
            report = Path(temp_dir) / 'report.pdf'
            photo.write_bytes(b'photo')
            report.write_bytes(b'report')
            with patch.object(bot, '_db_fetchall', return_value=[
                {'TipoDocumento': 'foto_alumno', 'RutaDocumento': str(photo)},
                {'TipoDocumento': 'informe_oftalmologico', 'RutaDocumento': str(report)},
            ]), patch.object(bot, '_resolve_document_path', side_effect=[photo, report]), patch.object(bot, 'api', side_effect=[
                {'message_id': 7},
                {'message_id': 8},
                {'message_id': 9},
            ]) as api:
                message_id, message_is_document = bot._send_student_notification(123, student)

        self.assertEqual((message_id, message_is_document), (7, False))
        self.assertEqual(api.call_count, 3)
        summary_call = api.call_args_list[0]
        document_calls = api.call_args_list[1:]
        self.assertEqual(summary_call.args[0], 'sendMessage')
        self.assertIn('reply_markup', summary_call.args[1])
        self.assertIn('Estudiante: Ana Pérez', summary_call.args[1]['text'])
        self.assertEqual([call.args[0] for call in document_calls], ['sendDocument', 'sendDocument'])
        self.assertEqual(document_calls[0].args[1]['caption'], 'Documento: Foto reciente del alumno')
        self.assertEqual(document_calls[1].args[1]['caption'], 'Documento: Informe oftalmológico')


if __name__ == '__main__':
    unittest.main()
