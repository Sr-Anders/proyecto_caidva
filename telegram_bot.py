import json
import logging
import mimetypes
import os
import time
import uuid
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import mysql.connector

from app import get_db
from telegram_settings import get_admin_ids, get_bot_token
from workflows import create_whatsapp_url, mark_whatsapp_notified, schedule_review, update_review_status


logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(message)s'
)
LOGGER = logging.getLogger('caidva.telegram')
PROJECT_ROOT = Path(__file__).resolve().parent
UPLOADS_ROOT = (PROJECT_ROOT / 'instance' / 'uploads').resolve()
LEGACY_UPLOADS_ROOT = (PROJECT_ROOT / 'static' / 'uploads').resolve()
MAX_DELIVERY_ATTEMPTS = 5


class TelegramAPIError(Exception):
    pass


class TelegramBot:
    def __init__(self, token, admin_ids, db_factory=get_db):
        self.token = token
        self.admin_ids = set(admin_ids)
        self.db_factory = db_factory

    def api(self, method, fields=None, document_path=None):
        fields = fields or {}
        boundary = f'----Caidva{uuid.uuid4().hex}'
        if document_path:
            body_parts = []
            for name, value in fields.items():
                if value is None:
                    continue
                if isinstance(value, (dict, list)):
                    value = json.dumps(value, ensure_ascii=False)
                body_parts.extend((
                    f'--{boundary}\r\n'.encode(),
                    f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(),
                    str(value).encode('utf-8'),
                    b'\r\n',
                ))

            path = Path(document_path)
            content_type = mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
            body_parts.extend((
                f'--{boundary}\r\n'.encode(),
                (
                    f'Content-Disposition: form-data; name="document"; '
                    f'filename="{path.name}"\r\n'
                ).encode(),
                f'Content-Type: {content_type}\r\n\r\n'.encode(),
                path.read_bytes(),
                b'\r\n',
                f'--{boundary}--\r\n'.encode(),
            ))
            body = b''.join(body_parts)
            headers = {'Content-Type': f'multipart/form-data; boundary={boundary}'}
        else:
            body = json.dumps(fields, ensure_ascii=False).encode('utf-8')
            headers = {'Content-Type': 'application/json'}

        request = Request(
            f'https://api.telegram.org/bot{self.token}/{method}',
            data=body,
            headers=headers,
            method='POST',
        )
        try:
            with urlopen(request, timeout=40) as response:
                result = json.loads(response.read().decode('utf-8'))
        except HTTPError as error:
            try:
                result = json.loads(error.read().decode('utf-8'))
                description = result.get('description', f'HTTP {error.code}')
            except (UnicodeDecodeError, json.JSONDecodeError):
                description = f'HTTP {error.code}'
            raise TelegramAPIError(description) from None
        except (URLError, TimeoutError) as error:
            raise TelegramAPIError(str(error)) from None
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise TelegramAPIError('Telegram returned an invalid response.') from error

        if not result.get('ok'):
            raise TelegramAPIError(result.get('description', 'Telegram API request failed.'))
        return result['result']

    def _db_fetchone(self, query, params=()):
        conn = self.db_factory()
        try:
            cursor = conn.cursor(dictionary=True)
            try:
                cursor.execute(query, params)
                return cursor.fetchone()
            finally:
                cursor.close()
        finally:
            conn.close()

    def _db_fetchall(self, query, params=()):
        conn = self.db_factory()
        try:
            cursor = conn.cursor(dictionary=True)
            try:
                cursor.execute(query, params)
                return cursor.fetchall()
            finally:
                cursor.close()
        finally:
            conn.close()

    def _db_execute(self, query, params=()):
        conn = self.db_factory()
        try:
            cursor = conn.cursor()
            try:
                cursor.execute(query, params)
                changed = cursor.rowcount
                conn.commit()
                return changed
            finally:
                cursor.close()
        finally:
            conn.close()

    def _get_student(self, cedula):
        return self._db_fetchone(
            'SELECT * FROM alumno WHERE CedAlum = %s AND Archivado = 0',
            (cedula,)
        )

    def _notification_keyboard(self, student):
        cedula = student['CedAlum']
        state = (student.get('EstadoAlum') or 'Pendiente').strip().lower()
        if state == 'pendiente':
            buttons = [[{
                'text': 'Agendar cita',
                'callback_data': f'agenda:{cedula}',
            }]]
            return {'inline_keyboard': buttons}

        if state not in ('en revisión', 'en revision'):
            return {'inline_keyboard': []}

        buttons = [
            [
                {'text': 'Aceptar', 'callback_data': f'aceptar:{cedula}'},
                {'text': 'Denegar', 'callback_data': f'denegar:{cedula}'},
            ]
        ]
        whatsapp_url = create_whatsapp_url(student)
        if whatsapp_url:
            buttons.append([{'text': 'Abrir WhatsApp', 'url': whatsapp_url}])
            if student.get('WhatsAppNotificado'):
                fecha = student.get('FechaNotificacionWhatsApp')
                label = 'Notificado'
                if fecha:
                    label = f'Notificado {fecha.strftime("%d/%m %H:%M")}'
                buttons.append([{'text': label, 'callback_data': f'noop:{cedula}'}])
            else:
                buttons.append([{
                    'text': 'Marcar como notificado',
                    'callback_data': f'aviso:{cedula}',
                }])
        return {'inline_keyboard': buttons}

    def _card_text(self, student):
        state = (student.get('EstadoAlum') or 'Pendiente').strip().lower()
        if state == 'pendiente':
            heading = 'NUEVA PREINSCRIPCIÓN · PENDIENTE'
        elif state in ('en revisión', 'en revision'):
            appointment = student.get('FechaCitaRevision')
            heading = 'CITA AGENDADA · EN REVISIÓN'
            if appointment:
                heading += f'\nCita: {appointment.strftime("%d/%m/%Y %H:%M")}'
            if student.get('WhatsAppNotificado'):
                sent_at = student.get('FechaNotificacionWhatsApp')
                if sent_at:
                    heading += f'\nWhatsApp marcado como notificado: {sent_at.strftime("%d/%m/%Y %H:%M")}'
        elif state == 'aprobado':
            heading = 'EXPEDIENTE ACEPTADO'
        elif state == 'denegado':
            heading = 'EXPEDIENTE DENEGADO'
        else:
            heading = f'ESTADO DEL EXPEDIENTE: {student.get("EstadoAlum")}'

        birth_date = student.get('FecNacAlum')
        if hasattr(birth_date, 'strftime'):
            birth_date = birth_date.strftime('%d/%m/%Y')
        is_nna = student.get('EsNNA')
        student_type = 'No indicado' if is_nna is None else ('NNA' if is_nna else 'Mayor de edad')
        details = [
            f'Estudiante: {student.get("NomAlum", "")} {student.get("ApeAlum", "")}',
            f'Cédula: {student.get("CedAlum", "")}',
            f'Fecha de nacimiento: {birth_date or "No indicada"}',
            f'Teléfono: {student.get("NumTelAlum", "")}',
        ]
        attention_line = str(student.get('GradoConAlum') or '').strip()
        if attention_line and attention_line.casefold() != 'no especificada':
            details.append(f'Línea de atención: {attention_line}')
        details.append(f'Tipo de registro: {student_type}')
        return f'{heading}\n\n' + '\n'.join(details)

    def _resolve_document_path(self, stored_path):
        if not stored_path:
            return None

        path = Path(stored_path)
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        path = path.resolve()
        allowed_roots = (UPLOADS_ROOT, LEGACY_UPLOADS_ROOT)
        if not any(
            os.path.commonpath((str(root), str(path))) == str(root)
            for root in allowed_roots
        ):
            raise ValueError('The stored report path is outside the configured uploads folder.')
        if not path.is_file():
            raise FileNotFoundError('The uploaded report file is missing.')
        return path

    def _send_student_notification(self, chat_id, student):
        caption = self._card_text(student)
        fields = {
            'chat_id': chat_id,
            'reply_markup': self._notification_keyboard(student),
        }
        documents = self._db_fetchall(
            """SELECT TipoDocumento, RutaDocumento FROM alumno_documentos
               WHERE CedAlum = %s
               ORDER BY TipoDocumento""",
            (student['CedAlum'],)
        )
        resolved_documents = []
        for document in documents:
            try:
                document_path = self._resolve_document_path(document['RutaDocumento'])
            except FileNotFoundError:
                LOGGER.error('A pre-registration document is missing from the uploads folder.')
                continue
            resolved_documents.append((document.get('TipoDocumento'), document_path))

        if not resolved_documents and student.get('InfMedAlum'):
            try:
                legacy_path = self._resolve_document_path(student.get('InfMedAlum'))
                if legacy_path:
                    resolved_documents.append(('informe_oftalmologico', legacy_path))
            except FileNotFoundError:
                LOGGER.error('A pre-registration report file is missing from the uploads folder.')

        if not resolved_documents:
            fields['text'] = caption + '\n\nADVERTENCIA: no se encontraron documentos adjuntos; revisa el expediente en el sistema.'
            result = self.api('sendMessage', fields)
            return result['message_id'], False

        labels = {
            'foto_alumno': 'Foto reciente del alumno',
            'cedula_alumno': 'Cédula de Identidad del alumno',
            'partida_nacimiento': 'Partida de Nacimiento',
            'informe_oftalmologico': 'Informe oftalmológico',
            'carnet_discapacidad': 'Carné de discapacidad',
            'foto_representante': 'Foto reciente del representante',
            'cedula_representante': 'Cédula de Identidad del representante',
            'autorizacion_consejo': 'Autorización del Consejo de Protección',
        }
        fields['text'] = caption
        result = self.api('sendMessage', fields)
        for document_type, document_path in resolved_documents:
            document_fields = {
                'chat_id': chat_id,
                'caption': f'Documento: {labels.get(document_type, document_type)}',
            }
            self.api('sendDocument', document_fields, document_path=document_path)
        return result['message_id'], False

    def _deliver_pending_notifications(self):
        conn = self.db_factory()
        try:
            cursor = conn.cursor(dictionary=True)
            try:
                cursor.execute(
                    """SELECT t.CedAlum, t.ChatId
                       FROM telegram_preinscripciones AS t
                       INNER JOIN alumno AS a ON a.CedAlum = t.CedAlum
                       WHERE t.EstadoEnvio = 'Pendiente'
                         AND t.ProximoIntento <= NOW()
                         AND a.Archivado = 0
                       ORDER BY t.CreadoEn
                       LIMIT 10"""
                )
                pending = cursor.fetchall()
            finally:
                cursor.close()
        finally:
            conn.close()

        for item in pending:
            student = self._get_student(item['CedAlum'])
            if not student:
                self._mark_delivery_failed(item, 'The pre-registration record no longer exists.')
                continue
            try:
                message_id, message_is_document = self._send_student_notification(item['ChatId'], student)
                self._db_execute(
                    """UPDATE telegram_preinscripciones
                       SET EstadoEnvio = 'Enviado',
                           MessageId = %s,
                           EsDocumento = %s,
                           Intentos = Intentos + 1,
                           UltimoError = NULL,
                           EstadoMostrado = %s,
                           WhatsAppNotificadoMostrado = %s,
                           FechaNotificacionMostrada = %s
                       WHERE CedAlum = %s AND ChatId = %s
                         AND EstadoEnvio = 'Pendiente'""",
                    (
                        message_id,
                        int(message_is_document),
                        student.get('EstadoAlum') or 'Pendiente',
                        int(bool(student.get('WhatsAppNotificado'))),
                        student.get('FechaNotificacionWhatsApp'),
                        item['CedAlum'],
                        item['ChatId'],
                    )
                )
                LOGGER.info('Delivered a pre-registration notification to a configured private chat.')
            except (TelegramAPIError, OSError, ValueError) as error:
                self._mark_delivery_failed(item, str(error))
                LOGGER.error('A queued Telegram notification could not be delivered: %s', error)

    def _mark_delivery_failed(self, item, error_message):
        conn = self.db_factory()
        try:
            cursor = conn.cursor()
            try:
                cursor.execute(
                    """UPDATE telegram_preinscripciones
                       SET EstadoEnvio = IF(Intentos >= %s - 1, 'Fallido', 'Pendiente'),
                           ProximoIntento = DATE_ADD(NOW(), INTERVAL LEAST(POW(2, Intentos + 1), 300) SECOND),
                           Intentos = Intentos + 1,
                           UltimoError = %s
                       WHERE CedAlum = %s AND ChatId = %s""",
                    (
                        MAX_DELIVERY_ATTEMPTS,
                        error_message[:1000],
                        item['CedAlum'],
                        item['ChatId'],
                    )
                )
                conn.commit()
            finally:
                cursor.close()
        finally:
            conn.close()

    def _store_pending_appointment(self, telegram_user_id, chat_id, cedula):
        student = self._get_student(cedula)
        if not student or (student.get('EstadoAlum') or '').strip().lower() != 'pendiente':
            return False
        self._db_execute(
            """INSERT INTO telegram_citas_pendientes (TelegramUserId, ChatId, CedAlum)
               VALUES (%s, %s, %s)
               ON DUPLICATE KEY UPDATE ChatId = VALUES(ChatId),
                                       CedAlum = VALUES(CedAlum),
                                       CreadoEn = CURRENT_TIMESTAMP""",
            (telegram_user_id, chat_id, cedula)
        )
        return True

    def _clear_pending_appointment(self, telegram_user_id):
        self._db_execute(
            'DELETE FROM telegram_citas_pendientes WHERE TelegramUserId = %s',
            (telegram_user_id,)
        )

    def _handle_appointment_reply(self, message):
        user_id = message['from']['id']
        chat_id = message['chat']['id']
        pending = self._db_fetchone(
            """SELECT CedAlum FROM telegram_citas_pendientes
               WHERE TelegramUserId = %s AND ChatId = %s""",
            (user_id, chat_id)
        )
        if not pending:
            return False

        try:
            appointment = datetime.strptime(message.get('text', '').strip(), '%Y-%m-%d %H:%M')
        except ValueError:
            self.api(
                'sendMessage',
                {
                    'chat_id': chat_id,
                    'text': (
                        'Formato no válido. Responde con la fecha y la hora en este formato: '
                        'AAAA-MM-DD HH:MM (por ejemplo, 2026-12-15 10:30).'
                    ),
                }
            )
            return True

        if appointment <= datetime.now():
            self.api(
                'sendMessage',
                {'chat_id': chat_id, 'text': 'La cita debe estar en el futuro. Envía otra fecha y hora.'}
            )
            return True

        updated = schedule_review(self.db_factory, pending['CedAlum'], appointment)
        self._clear_pending_appointment(user_id)
        if not updated:
            self.api(
                'sendMessage',
                {
                    'chat_id': chat_id,
                    'text': 'Ese expediente ya no está pendiente; revisa su estado en el sistema.',
                }
            )
            return True

        self.api(
            'sendMessage',
            {
                'chat_id': chat_id,
                'text': f'Cita agendada para {appointment.strftime("%d/%m/%Y a las %H:%M")}. El expediente pasó a En revisión.',
            }
        )
        self._sync_notifications_for_student(pending['CedAlum'])
        return True

    def _answer_callback(self, callback_id, text):
        self.api('answerCallbackQuery', {'callback_query_id': callback_id, 'text': text})

    def _handle_callback(self, callback):
        callback_id = callback['id']
        sender_id = callback.get('from', {}).get('id')
        message = callback.get('message') or {}
        chat_id = message.get('chat', {}).get('id')
        message_id = message.get('message_id')
        data = callback.get('data', '')

        if sender_id not in self.admin_ids or chat_id != sender_id:
            self._answer_callback(callback_id, 'No tienes autorización para esta acción.')
            return

        parts = data.split(':', 1)
        if len(parts) != 2:
            self._answer_callback(callback_id, 'Acción inválida.')
            return
        action, cedula = parts

        notification = self._db_fetchone(
            """SELECT MessageId FROM telegram_preinscripciones
               WHERE CedAlum = %s AND ChatId = %s AND EstadoEnvio = 'Enviado'""",
            (cedula, chat_id)
        )
        if not notification or notification['MessageId'] != message_id:
            self._answer_callback(callback_id, 'Esta notificación ya no está disponible.')
            return

        student = self._get_student(cedula)
        if not student:
            self._answer_callback(callback_id, 'El expediente ya no existe.')
            return

        if action == 'agenda':
            if self._store_pending_appointment(sender_id, chat_id, cedula):
                self._answer_callback(callback_id, 'Indica la fecha y hora de la cita.')
                self.api(
                    'sendMessage',
                    {
                        'chat_id': chat_id,
                        'text': (
                            f'Escribe la fecha y hora para {student.get("NomAlum", "")} '
                            f'{student.get("ApeAlum", "")} con formato AAAA-MM-DD HH:MM '
                            '(hora local del equipo que ejecuta el sistema).'
                        ),
                    }
                )
            else:
                self._answer_callback(callback_id, 'El expediente ya no está pendiente.')
                self._sync_notifications_for_student(cedula)
            return

        if action == 'aceptar':
            updated = update_review_status(self.db_factory, cedula, 'Aprobado')
            result_text = 'Expediente aprobado.' if updated else 'El expediente ya no está en revisión.'
        elif action == 'denegar':
            updated = update_review_status(self.db_factory, cedula, 'Denegado')
            result_text = 'Expediente denegado.' if updated else 'El expediente ya no está en revisión.'
        elif action == 'aviso':
            updated = mark_whatsapp_notified(self.db_factory, cedula, datetime.now())
            result_text = 'Marcado como notificado.' if updated else 'No se pudo marcar; verifica estado y consentimiento.'
        elif action == 'noop':
            self._answer_callback(callback_id, 'La notificación ya fue marcada.')
            return
        else:
            self._answer_callback(callback_id, 'Acción desconocida.')
            return

        self._answer_callback(callback_id, result_text)
        self._sync_notifications_for_student(cedula)

    def _handle_message(self, message):
        chat = message.get('chat', {})
        sender = message.get('from', {})
        chat_id = chat.get('id')
        user_id = sender.get('id')
        if chat.get('type') != 'private' or chat_id != user_id:
            return

        text = (message.get('text') or '').strip()
        if text.startswith('/start'):
            if user_id in self.admin_ids:
                response = 'Bot de preinscripciones CAIDVA activo. Recibirás los avisos en este chat privado.'
            else:
                response = (
                    f'Tu identificador de Telegram es {user_id}. '
                    'Compártelo únicamente con el administrador del sistema para solicitar acceso.'
                )
            self.api('sendMessage', {'chat_id': chat_id, 'text': response})
            return

        if user_id not in self.admin_ids:
            return
        self._handle_appointment_reply(message)

    def _handle_update(self, update):
        callback = update.get('callback_query')
        if callback:
            self._handle_callback(callback)
            return
        message = update.get('message')
        if message:
            self._handle_message(message)

    def _format_notification(self, student):
        return self._card_text(student), self._notification_keyboard(student)

    def _sync_notifications_for_student(self, cedula):
        conn = self.db_factory()
        try:
            cursor = conn.cursor(dictionary=True)
            try:
                cursor.execute(
                    """SELECT t.ChatId, t.MessageId, t.EsDocumento,
                              t.EstadoMostrado, t.WhatsAppNotificadoMostrado,
                              t.FechaNotificacionMostrada
                       FROM telegram_preinscripciones t
                       WHERE t.CedAlum = %s AND t.EstadoEnvio = 'Enviado'""",
                    (cedula,)
                )
                notifications = cursor.fetchall()
            finally:
                cursor.close()
        finally:
            conn.close()

        student = self._get_student(cedula)
        if not student:
            return

        text, keyboard = self._format_notification(student)
        for notification in notifications:
            new_notified = int(bool(student.get('WhatsAppNotificado')))
            new_date = student.get('FechaNotificacionWhatsApp')
            changed = (
                notification.get('EstadoMostrado') != student.get('EstadoAlum')
                or int(bool(notification.get('WhatsAppNotificadoMostrado'))) != new_notified
                or notification.get('FechaNotificacionMostrada') != new_date
            )
            if not changed:
                continue

            fields = {
                'chat_id': notification['ChatId'],
                'message_id': notification['MessageId'],
                'reply_markup': keyboard,
            }
            method = 'editMessageCaption' if notification['EsDocumento'] else 'editMessageText'
            fields['caption' if notification['EsDocumento'] else 'text'] = text
            try:
                self.api(method, fields)
            except TelegramAPIError as error:
                if 'message is not modified' not in str(error).lower():
                    LOGGER.error('Could not refresh a Telegram notification after a state change: %s', error)
                    continue

            self._db_execute(
                """UPDATE telegram_preinscripciones
                   SET EstadoMostrado = %s,
                       WhatsAppNotificadoMostrado = %s,
                       FechaNotificacionMostrada = %s
                   WHERE CedAlum = %s AND ChatId = %s""",
                (
                    student.get('EstadoAlum'),
                    new_notified,
                    new_date,
                    cedula,
                    notification['ChatId'],
                )
            )

    def _sync_changed_notifications(self):
        conn = self.db_factory()
        try:
            cursor = conn.cursor()
            try:
                cursor.execute(
                    """SELECT DISTINCT CedAlum FROM telegram_preinscripciones
                       WHERE EstadoEnvio = 'Enviado'"""
                )
                cedulas = [row[0] for row in cursor.fetchall()]
            finally:
                cursor.close()
        finally:
            conn.close()

        for cedula in cedulas:
            self._sync_notifications_for_student(cedula)

    def _acquire_single_worker_lock(self):
        self.lock_conn = self.db_factory()
        cursor = self.lock_conn.cursor()
        try:
            cursor.execute("SELECT GET_LOCK('caidva_telegram_bot', 0)")
            result = cursor.fetchone()
            if not result or result[0] != 1:
                self.lock_conn.close()
                self.lock_conn = None
                raise RuntimeError('Another Telegram bot worker is already running.')
        finally:
            cursor.close()

    def _release_single_worker_lock(self):
        if not getattr(self, 'lock_conn', None):
            return
        try:
            cursor = self.lock_conn.cursor()
            try:
                cursor.execute("SELECT RELEASE_LOCK('caidva_telegram_bot')")
                cursor.fetchone()
            finally:
                cursor.close()
        finally:
            self.lock_conn.close()
            self.lock_conn = None

    def run(self):
        self._acquire_single_worker_lock()
        LOGGER.info('Telegram polling worker started.')
        offset = None
        try:
            while True:
                try:
                    self._deliver_pending_notifications()
                    self._sync_changed_notifications()
                    fields = {'timeout': 25, 'allowed_updates': ['message', 'callback_query']}
                    if offset is not None:
                        fields['offset'] = offset
                    updates = self.api('getUpdates', fields)
                    for update in updates:
                        offset = update['update_id'] + 1
                        try:
                            self._handle_update(update)
                        except (TelegramAPIError, mysql.connector.Error, OSError, ValueError, KeyError) as error:
                            LOGGER.error('Could not process a Telegram update: %s', error)
                except (TelegramAPIError, mysql.connector.Error, OSError) as error:
                    LOGGER.error('Telegram worker iteration failed: %s', error)
                    time.sleep(5)
        except KeyboardInterrupt:
            LOGGER.info('Telegram polling worker stopped.')
        finally:
            self._release_single_worker_lock()


def main():
    token = get_bot_token()
    if not token:
        raise SystemExit('TELEGRAM_BOT_TOKEN is missing. Configure it in the local environment or .env file.')

    try:
        admin_ids = get_admin_ids()
    except ValueError as error:
        raise SystemExit(str(error)) from error

    if not admin_ids:
        LOGGER.warning(
            'TELEGRAM_ADMIN_IDS is empty. Start the bot in Telegram to obtain your user ID; '
            'notifications and actions remain disabled until an administrator ID is configured.'
        )

    TelegramBot(token, admin_ids).run()


if __name__ == '__main__':
    main()
