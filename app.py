from flask import Flask, abort, render_template, request, redirect, url_for, session, flash, send_file
from datetime import date, datetime
import hmac
import mysql.connector
import mimetypes
import os
import io
import re
import secrets
import uuid
from pathlib import Path
from werkzeug.utils import secure_filename
from werkzeug.security import check_password_hash, generate_password_hash
from reportlab.lib.pagesizes import letter
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.enums import TA_CENTER
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
from telegram_settings import get_admin_ids, get_bot_token
from workflows import (
    create_whatsapp_url,
    mark_whatsapp_notified,
    schedule_review,
    set_student_archived,
    update_review_status,
)

app = Flask(__name__)
app.secret_key = os.environ.get('FLASK_SECRET_KEY') or secrets.token_urlsafe(48)
if not os.environ.get('FLASK_SECRET_KEY'):
    app.logger.warning(
        'FLASK_SECRET_KEY is not configured; sessions will expire when the application restarts.'
    )

ADMINISTRATOR_ROLE = 'administrador'
EMPLOYEE_ROLE = 'empleado'
RECORD_VIEW_ROLES = {ADMINISTRATOR_ROLE, EMPLOYEE_ROLE}

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
UPLOAD_FOLDER = os.path.join(app.instance_path, 'uploads')
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
os.makedirs(UPLOAD_FOLDER, exist_ok=True)


def _require_administrator():
    if session.get('rol') == ADMINISTRATOR_ROLE:
        return None
    if 'rol' not in session:
        return redirect(url_for('login'))
    abort(403)


def _require_preinscription_management():
    if session.get('rol') in RECORD_VIEW_ROLES:
        return None
    if 'rol' not in session:
        return redirect(url_for('login'))
    abort(403)


def _employee_management_csrf_token():
    token = session.get('_employee_management_csrf_token')
    if not token:
        token = secrets.token_urlsafe(32)
        session['_employee_management_csrf_token'] = token
    return token


def _validate_employee_management_csrf_token():
    expected = session.get('_employee_management_csrf_token', '')
    submitted = request.form.get('csrf_token', '')
    if not expected or not submitted or not hmac.compare_digest(expected, submitted):
        abort(400)


def _verify_login_password(user, password, cursor, connection):
    stored_password = user.get('password')
    if not isinstance(stored_password, str):
        return False

    if stored_password.startswith(('scrypt:', 'pbkdf2:')):
        return check_password_hash(stored_password, password)

    if not hmac.compare_digest(stored_password.encode('utf-8'), password.encode('utf-8')):
        return False

    cursor.execute(
        'UPDATE usuario SET password = %s WHERE id = %s AND password = %s',
        (generate_password_hash(password), user['id'], stored_password),
    )
    if cursor.rowcount != 1:
        connection.rollback()
        return False
    connection.commit()
    return True


@app.before_request
def enforce_active_employee_session():
    if (
        session.get('rol') != EMPLOYEE_ROLE
        or 'user_id' not in session
        or request.endpoint in {'static', 'logout'}
    ):
        return None

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute(
            'SELECT rol, activo FROM usuario WHERE id = %s',
            (session['user_id'],),
        )
        user = cursor.fetchone()
    finally:
        cursor.close()
        conn.close()

    if (
        not user
        or user.get('rol') != EMPLOYEE_ROLE
        or not bool(user.get('activo', 0))
    ):
        session.clear()
        flash('La cuenta ya no está activa. Contacte al administrador.', 'warning')
        return redirect(url_for('login'))
    return None


DOCUMENT_FIELDS = {
    'foto_alumno': 'Foto reciente del alumno',
    'cedula_alumno': 'Copia de la cédula de identidad del alumno',
    'partida_nacimiento': 'Partida de nacimiento',
    'informe_oftalmologico': 'Copia del informe oftalmológico',
    'carnet_discapacidad': 'Copia del carné de discapacidad',
    'foto_representante': 'Foto reciente del representante',
    'cedula_representante': 'Copia de la cédula de identidad del representante',
    'autorizacion_consejo': 'Autorización del Consejo de Protección',
}
DOCUMENT_FIELD_ORDER = (
    'foto_alumno',
    'cedula_alumno',
    'partida_nacimiento',
    'informe_oftalmologico',
    'carnet_discapacidad',
    'foto_representante',
    'cedula_representante',
    'autorizacion_consejo',
)
PHOTO_FIELDS = {'foto_alumno', 'foto_representante'}
ALLOWED_DOCUMENT_EXTENSIONS = {'.pdf', '.jpg', '.jpeg', '.png'}
MAX_DOCUMENT_SIZE = 5 * 1024 * 1024

db_config = {
    'host': 'localhost',
    'user': 'root',
    'password': '',
    'database': 'caidva_db'
}

def get_db():
    return mysql.connector.connect(**db_config)


def _get_sidebar_counts(cursor):
    cursor.execute(
        """SELECT
               COUNT(CASE WHEN Archivado = 0 AND EstadoAlum = 'Aprobado' THEN 1 END) AS total_matriculados,
               COUNT(CASE WHEN Archivado = 0 AND EstadoAlum = 'Pendiente' THEN 1 END) AS total_pendientes,
               COUNT(CASE WHEN Archivado = 0 AND EstadoAlum IN ('En Revisión', 'En revisión') THEN 1 END) AS total_revision,
               COUNT(CASE WHEN Archivado = 0 AND EstadoAlum = 'Denegado' THEN 1 END) AS total_denegados,
               COUNT(CASE WHEN Archivado = 1 THEN 1 END) AS total_archivados,
               (SELECT COUNT(*) FROM usuario WHERE rol = %s) AS total_empleados
           FROM alumno""",
        (EMPLOYEE_ROLE,),
    )
    counts = cursor.fetchone()
    if counts is None:
        raise RuntimeError('No se pudieron calcular los contadores de navegación.')
    return {
        'total_matriculados': counts['total_matriculados'],
        'total_pendientes': counts['total_pendientes'],
        'total_revision': counts['total_revision'],
        'total_denegados': counts['total_denegados'],
        'total_archivados': counts['total_archivados'],
        'total_empleados': counts['total_empleados'],
    }


def _add_student_ages(students):
    today = date.today()
    for student in students:
        birth_date = student.get('FecNacAlum')
        if isinstance(birth_date, datetime):
            birth_date = birth_date.date()
        if isinstance(birth_date, str):
            try:
                birth_date = datetime.strptime(birth_date, '%Y-%m-%d').date()
            except ValueError:
                birth_date = None
        student['EdadAlum'] = (
            today.year - birth_date.year
            - ((today.month, today.day) < (birth_date.month, birth_date.day))
            if birth_date else None
        )


def _resolve_document_file(stored_path):
    if not stored_path:
        return None

    path = Path(stored_path)
    if not path.is_absolute():
        path = Path(PROJECT_ROOT) / path
    try:
        path = path.resolve()
    except (OSError, RuntimeError):
        app.logger.warning('Refusing to serve a document with an invalid stored path.')
        return None

    allowed_roots = (
        Path(app.config['UPLOAD_FOLDER']).resolve(),
        (Path(PROJECT_ROOT) / 'static' / 'uploads').resolve(),
    )
    is_allowed = False
    for root in allowed_roots:
        try:
            common_path = os.path.commonpath((str(root), str(path)))
        except ValueError:
            continue
        if os.path.normcase(common_path) == os.path.normcase(str(root)):
            is_allowed = True
            break

    if not is_allowed:
        app.logger.warning('Refusing to serve a document outside the configured uploads folders.')
        return None
    if path.suffix.casefold() not in ALLOWED_DOCUMENT_EXTENSIONS:
        app.logger.warning('Refusing to serve a document with an unsupported extension.')
        return None
    if not path.is_file():
        app.logger.warning('Requested uploaded document is missing.')
        return None
    return path

def _telegram_recipient_ids():
    if not get_bot_token():
        app.logger.warning('Telegram notifications are disabled: TELEGRAM_BOT_TOKEN is not configured.')
        return ()

    try:
        admin_ids = get_admin_ids()
    except ValueError:
        app.logger.exception('Telegram notifications are disabled due to invalid TELEGRAM_ADMIN_IDS.')
        return ()

    if not admin_ids:
        app.logger.warning('Telegram notifications are disabled: TELEGRAM_ADMIN_IDS is not configured.')
    return admin_ids

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        correo = request.form.get('correo', '').strip().lower()
        password = request.form.get('password', '')
        
        conn = get_db()
        cursor = conn.cursor(dictionary=True)
        try:
            cursor.execute("SELECT * FROM usuario WHERE correo = %s", (correo,))
            user = cursor.fetchone()
            authenticated = (
                user is not None
                and bool(user.get('activo', 1))
                and _verify_login_password(user, password, cursor, conn)
            )
        finally:
            cursor.close()
            conn.close()
        
        if authenticated:
            session['user_id'] = user['id']
            session['rol'] = user['rol']
            session['correo'] = user['correo']
            if user['rol'] in RECORD_VIEW_ROLES:
                return redirect(url_for('dashboard'))
            else:
                return redirect(url_for('index'))
        else:
            flash('Correo o contraseña incorrectos.', 'danger')
    return render_template('login.html')

@app.route('/admin/empleados', methods=['GET', 'POST'])
def administrar_empleados():
    access_denied = _require_administrator()
    if access_denied is not None:
        return access_denied

    if request.method == 'POST':
        _validate_employee_management_csrf_token()
        nombre = request.form.get('nombre', '').strip()
        correo = request.form.get('correo', '').strip().lower()
        password = request.form.get('password', '')
        confirmar_password = request.form.get('confirmar_password', '')

        if not nombre or len(nombre) > 100:
            flash('Ingrese un nombre de hasta 100 caracteres.', 'warning')
            return redirect(url_for('administrar_empleados'))
        if (
            len(correo) > 100
            or not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', correo)
        ):
            flash('Ingrese un correo electrónico válido.', 'warning')
            return redirect(url_for('administrar_empleados'))
        if not 12 <= len(password) <= 128:
            flash('La contraseña debe tener entre 12 y 128 caracteres.', 'warning')
            return redirect(url_for('administrar_empleados'))
        if password != confirmar_password:
            flash('Las contraseñas no coinciden.', 'warning')
            return redirect(url_for('administrar_empleados'))

        conn = get_db()
        cursor = conn.cursor(dictionary=True)
        try:
            cursor.execute('SELECT id FROM usuario WHERE correo = %s', (correo,))
            if cursor.fetchone():
                flash('Ya existe una cuenta con ese correo electrónico.', 'warning')
                return redirect(url_for('administrar_empleados'))

            cursor.execute(
                """INSERT INTO usuario (nombre, correo, password, rol, activo)
                   VALUES (%s, %s, %s, %s, %s)""",
                (
                    nombre,
                    correo,
                    generate_password_hash(password),
                    EMPLOYEE_ROLE,
                    1,
                )
            )
            conn.commit()
        except mysql.connector.IntegrityError as exc:
            conn.rollback()
            if exc.errno == 1062:
                flash('Ya existe una cuenta con ese correo electrónico.', 'warning')
                return redirect(url_for('administrar_empleados'))
            raise
        finally:
            cursor.close()
            conn.close()

        flash('La cuenta de empleado se creó correctamente.', 'success')
        return redirect(url_for('administrar_empleados'))

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute(
            """SELECT id, COALESCE(nombre, correo) AS nombre, correo, activo
               FROM usuario
               WHERE rol = %s
               ORDER BY activo DESC, nombre, correo""",
            (EMPLOYEE_ROLE,),
        )
        empleados = cursor.fetchall()
        sidebar_counts = _get_sidebar_counts(cursor)
    finally:
        cursor.close()
        conn.close()

    return render_template(
        'empleados.html',
        empleados=empleados,
        csrf_token=_employee_management_csrf_token(),
        sidebar_counts=sidebar_counts,
    )


def _set_employee_active(employee_id, active):
    access_denied = _require_administrator()
    if access_denied is not None:
        return access_denied
    _validate_employee_management_csrf_token()

    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """UPDATE usuario SET activo = %s
               WHERE id = %s AND rol = %s AND activo != %s""",
            (active, employee_id, EMPLOYEE_ROLE, active),
        )
        if cursor.rowcount:
            conn.commit()
            message = 'activó' if active else 'desactivó'
            flash(f'Se {message} la cuenta de empleado.', 'success')
        else:
            conn.rollback()
            flash('No se encontró una cuenta que requiera ese cambio.', 'warning')
    finally:
        cursor.close()
        conn.close()
    return redirect(url_for('administrar_empleados'))


@app.route('/admin/empleados/<int:employee_id>/desactivar', methods=['POST'])
def desactivar_empleado(employee_id):
    return _set_employee_active(employee_id, 0)


@app.route('/admin/empleados/<int:employee_id>/activar', methods=['POST'])
def activar_empleado(employee_id):
    return _set_employee_active(employee_id, 1)


@app.route('/registro', methods=['GET', 'POST'])
def registro():
    if request.method == 'POST':
        es_nna = request.form.get('es_nna')
        familiar_directo = request.form.get('familiar_directo')
        if es_nna not in {'si', 'no'}:
            flash('Indique si el estudiante es Niño, Niña o Adolescente (NNA).', 'warning')
            return render_template('registro.html')
        if es_nna == 'si' and familiar_directo not in {'si', 'no'}:
            flash('Indique si quien registra es familiar con filiación directa.', 'warning')
            return render_template('registro.html')

        estudia_actualmente = request.form.get('estudia_actualmente')
        if estudia_actualmente not in {'si', 'no'}:
            flash('Indique si el estudiante actualmente está estudiando.', 'warning')
            return render_template('registro.html')

        nombre_instituto = None
        telefono_instituto = None
        direccion_instituto = None
        nivel_educativo = None
        if estudia_actualmente == 'si':
            nombre_instituto = request.form.get('nombre_instituto', '').strip()
            telefono_instituto = request.form.get('telefono_instituto', '').strip()
            direccion_instituto = request.form.get('direccion_instituto', '').strip()
            nivel_educativo = request.form.get('nivel_educativo', '').strip()

            for label, value, max_length in (
                ('el nombre del instituto', nombre_instituto, 150),
                ('el teléfono del instituto', telefono_instituto, 50),
                ('la dirección del instituto', direccion_instituto, 255),
            ):
                if not value:
                    flash(f'Ingrese {label}.', 'warning')
                    return render_template('registro.html')
                if len(value) > max_length:
                    flash(
                        f'No exceda el máximo de {max_length} caracteres para {label}.',
                        'warning'
                    )
                    return render_template('registro.html')

            if (
                not re.fullmatch(r'[0-9+() -]+', telefono_instituto)
                or not 7 <= len(re.sub(r'\D', '', telefono_instituto)) <= 15
            ):
                flash('Ingrese un teléfono válido para el instituto.', 'warning')
                return render_template('registro.html')

            if nivel_educativo not in {
                'Educación Inicial',
                'Educación Primaria',
                'Educación Media',
                'Educación Universitaria',
            }:
                flash('Seleccione un nivel educativo válido.', 'warning')
                return render_template('registro.html')

        correo_alum = request.form.get('correo_alum', '').strip()
        if (
            len(correo_alum) > 254
            or not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', correo_alum)
        ):
            flash('Ingrese un correo electrónico válido.', 'warning')
            return render_template('registro.html')

        nombres_alum = request.form.get('nombres_alum', '').strip()
        apellidos_alum = request.form.get('apellidos_alum', '').strip()
        ced_alum = request.form.get('ced_alum', '').strip()
        tel_alum = request.form.get('tel_alum', '').strip()
        direccion_alum = request.form.get('dir_alum', '').strip()

        for label, value, max_length in (
            ('los nombres', nombres_alum, 100),
            ('los apellidos', apellidos_alum, 100),
            ('la cédula del alumno', ced_alum, 20),
            ('el teléfono de contacto', tel_alum, 50),
            ('la dirección de habitación', direccion_alum, 255),
        ):
            if not value:
                flash(f'Ingrese {label}.', 'warning')
                return render_template('registro.html')
            if len(value) > max_length:
                flash(
                    f'No exceda el máximo de {max_length} caracteres para {label}.',
                    'warning'
                )
                return render_template('registro.html')

        if (
            not re.fullmatch(r'[0-9+() -]+', tel_alum)
            or not 7 <= len(re.sub(r'\D', '', tel_alum)) <= 15
        ):
            flash('Ingrese un teléfono válido con entre 7 y 15 dígitos.', 'warning')
            return render_template('registro.html')

        try:
            fec_nac = datetime.strptime(
                request.form.get('fec_nac', ''),
                '%Y-%m-%d'
            ).date()
        except ValueError:
            flash('Ingrese una fecha de nacimiento válida.', 'warning')
            return render_template('registro.html')
        hoy = datetime.now().date()
        if fec_nac > hoy:
            flash('La fecha de nacimiento no puede ser futura.', 'warning')
            return render_template('registro.html')
        edad = hoy.year - fec_nac.year - (
            (hoy.month, hoy.day) < (fec_nac.month, fec_nac.day)
        )
        if (es_nna == 'si') != (edad < 18):
            flash(
                'La fecha de nacimiento no coincide con la opción seleccionada. '
                'Seleccione NNA para personas de hasta 17 años y adulto para personas de 18 años o más.',
                'warning'
            )
            return render_template('registro.html')

        required_documents = {
            'foto_alumno',
            'cedula_alumno',
            'partida_nacimiento',
            'informe_oftalmologico',
        }
        if es_nna == 'si':
            required_documents.update({'foto_representante', 'cedula_representante'})
            if familiar_directo == 'no':
                required_documents.add('autorizacion_consejo')

        optional_documents = {'carnet_discapacidad'}
        if es_nna == 'si' and familiar_directo == 'no':
            optional_documents.add('autorizacion_consejo')
        selected_documents = [
            field for field in DOCUMENT_FIELD_ORDER
            if field in required_documents or field in optional_documents
        ]

        uploaded_documents = {}
        for field in selected_documents:
            uploaded_file = request.files.get(field)
            has_file = uploaded_file and uploaded_file.filename
            if field in required_documents and not has_file:
                flash(f'Adjunte el documento requerido: {DOCUMENT_FIELDS[field]}.', 'warning')
                return render_template('registro.html')
            if has_file:
                extension = os.path.splitext(secure_filename(uploaded_file.filename))[1].lower()
                if extension not in ALLOWED_DOCUMENT_EXTENSIONS:
                    flash('Los documentos deben estar en formato PDF, JPG o PNG.', 'warning')
                    return render_template('registro.html')
                if field in PHOTO_FIELDS and extension not in {'.jpg', '.jpeg', '.png'}:
                    flash('Las fotos deben estar en formato JPG o PNG.', 'warning')
                    return render_template('registro.html')
                file_size = uploaded_file.stream.seek(0, os.SEEK_END)
                uploaded_file.stream.seek(0)
                if file_size > MAX_DOCUMENT_SIZE:
                    flash('Cada documento debe pesar como máximo 5 MB.', 'warning')
                    return render_template('registro.html')
                uploaded_documents[field] = uploaded_file

        acepta_whatsapp = request.form.get('acepta_whatsapp') == 'on'
        telegram_chat_ids = _telegram_recipient_ids()

        conn = None
        cursor = None
        saved_paths = {}
        stored_paths = {}
        try:
            for field, uploaded_file in uploaded_documents.items():
                safe_name = secure_filename(uploaded_file.filename)
                extension = os.path.splitext(safe_name)[1].lower()
                stem = os.path.splitext(safe_name)[0][:80]
                filename = f'{uuid.uuid4().hex}_{stem}{extension}'
                file_path = os.path.join(app.config['UPLOAD_FOLDER'], filename)
                uploaded_file.save(file_path)
                saved_paths[field] = file_path
                stored_paths[field] = os.path.relpath(file_path, PROJECT_ROOT)

            inf_med_path = stored_paths.get('informe_oftalmologico', '')
            conn = get_db()
            cursor = conn.cursor()

            # 1. Crear el usuario para poder iniciar sesión posteriormente
           

            
            grado_con_alum = 'No especificada'
            cod_ins_edu = None

            # 2. Guardar los datos del estudiante
            cursor.execute("""
                INSERT INTO alumno (
                    NomAlum, ApeAlum, CedAlum, EsNNA, CodInsEdu, FecNacAlum,
                    GradoConAlum, InfMedAlum, NumTelAlum, CorreoAlum, DirAlum,
                    AceptaWhatsApp, EstudiaActualmente, NombreInstituto,
                    TelefonoInstituto, DireccionInstituto, NivelEducativo
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (
                nombres_alum, apellidos_alum, ced_alum, es_nna == 'si',
                cod_ins_edu, fec_nac, grado_con_alum, inf_med_path, tel_alum,
                correo_alum, direccion_alum, acepta_whatsapp,
                estudia_actualmente == 'si', nombre_instituto, telefono_instituto,
                direccion_instituto, nivel_educativo,
            ))
            for field, file_path in stored_paths.items():
                cursor.execute(
                    """INSERT INTO alumno_documentos (CedAlum, TipoDocumento, RutaDocumento)
                       VALUES (%s, %s, %s)""",
                    (ced_alum, field, file_path)
                )
            for chat_id in telegram_chat_ids:
                cursor.execute(
                    """INSERT INTO telegram_preinscripciones (CedAlum, ChatId)
                       VALUES (%s, %s)""",
                    (ced_alum, chat_id)
                )
            conn.commit()
            flash(
                'Su preinscripción se envió correctamente. Revisaremos su solicitud y nos comunicaremos con usted.',
                'success'
            )
        except Exception as e:
            if conn:
                conn.rollback()
            for file_path in saved_paths.values():
                if os.path.exists(file_path):
                    os.remove(file_path)
            app.logger.exception('Error crítico al registrar la preinscripción.')
            flash(f'Error en el registro: {e}', 'danger')
        finally:
            if cursor:
                cursor.close()
            if conn:
                conn.close()
            
    return render_template('registro.html')

@app.route('/dashboard')
def dashboard():
    if session.get('rol') in RECORD_VIEW_ROLES:
        conn = get_db()
        cursor = conn.cursor(dictionary=True)

        cursor.execute("SELECT COUNT(*) AS total FROM alumno WHERE Archivado = 0 AND EstadoAlum = 'Aprobado'")
        resultado = cursor.fetchone()

        total_matriculados = resultado['total'] if resultado else 0

        cursor.execute("SELECT COUNT(*) AS total_rev FROM alumno WHERE Archivado = 0 AND EstadoAlum = 'En revisión'")
        res_revision = cursor.fetchone()
        total_revision = res_revision['total_rev'] if res_revision else 0

        cursor.execute(
            """SELECT * FROM alumno
               WHERE Archivado = 0 AND EstadoAlum = 'Aprobado'"""
        )
        alumnos = cursor.fetchall()
        _add_student_ages(alumnos)

        cursor.execute("SELECT COUNT(*) AS total_p FROM alumno WHERE Archivado = 0 AND EstadoAlum = 'Pendiente'")
        res_pendientes = cursor.fetchone()
        total_pendientes = res_pendientes['total_p'] if res_pendientes else 0

        cursor.execute("SELECT COUNT(*) AS total_den FROM alumno WHERE Archivado = 0 AND EstadoAlum = 'Denegado'")
        res_denegados = cursor.fetchone()
        total_denegados = res_denegados['total_den'] if res_denegados else 0

        sidebar_counts = _get_sidebar_counts(cursor)
        cursor.close()
        conn.close()

        return render_template('dashboard.html', alumnos=alumnos, total_matriculados=total_matriculados, total_pendientes=total_pendientes, total_revision=total_revision, total_denegados=total_denegados, sidebar_counts=sidebar_counts)
    
    return redirect(url_for('login'))

@app.route('/pre_registros')
def pre_registros():

    if session.get('rol') in RECORD_VIEW_ROLES:
        conn = get_db()
        cursor = conn.cursor(dictionary=True)

        cursor.execute("SELECT COUNT(*) AS total_p FROM alumno WHERE Archivado = 0 AND EstadoAlum = 'Pendiente'")
        conteo = cursor.fetchone()
        total_pendientes = conteo['total_p'] if conteo else 0

        cursor.execute("SELECT * FROM alumno WHERE Archivado = 0 AND EstadoAlum = 'Pendiente'")
        alumnos_pendientes = cursor.fetchall()
        _add_student_ages(alumnos_pendientes)

        cursor.execute("SELECT COUNT(*) AS total FROM alumno WHERE Archivado = 0 AND EstadoAlum = 'Aprobado'")
        resultado = cursor.fetchone()

        total_matriculados = resultado['total'] if resultado else 0

        cursor.execute("SELECT COUNT(*) AS total_rev FROM alumno WHERE Archivado = 0 AND EstadoAlum = 'En revisión'")
        res_revision = cursor.fetchone()
        total_revision = res_revision['total_rev'] if res_revision else 0

        
        cursor.execute("SELECT COUNT(*) AS total_den FROM alumno WHERE Archivado = 0 AND EstadoAlum = 'Denegado'")
        res_denegados = cursor.fetchone()
        total_denegados = res_denegados['total_den'] if res_denegados else 0

        sidebar_counts = _get_sidebar_counts(cursor)
        cursor.close()
        conn.close()

        return render_template('pre_registros.html', alumnos=alumnos_pendientes, total_pendientes=total_pendientes, total_matriculados=total_matriculados, total_revision=total_revision, total_denegados=total_denegados, sidebar_counts=sidebar_counts)

    return redirect(url_for('login'))

@app.route('/preinscripcion/en_revision/<cedula>', methods=['POST'])
def en_revision_preinscripcion(cedula):
    access_denied = _require_preinscription_management()
    if access_denied is not None:
        return access_denied

    try:
        cita = datetime.strptime(
            f"{request.form.get('fecha_cita', '')} {request.form.get('hora_cita', '')}",
            '%Y-%m-%d %H:%M'
        )
    except ValueError:
        flash('Seleccione una fecha y hora válidas para la cita.', 'warning')
        return redirect(url_for('pre_registros'))

    if cita <= datetime.now():
        flash('La cita debe programarse para una fecha y hora futuras.', 'warning')
        return redirect(url_for('pre_registros'))

    actualizado = schedule_review(get_db, cedula, cita)

    if actualizado:
        flash(f'Cita agendada para el {cita.strftime("%d/%m/%Y a las %H:%M")}.', 'success')
    else:
        flash('El expediente ya no está pendiente o no existe.', 'warning')
    return redirect(url_for('pre_registros'))

def _actualizar_estado_revision(cedula, estado, mensaje, categoria):
    access_denied = _require_preinscription_management()
    if access_denied is not None:
        return access_denied

    actualizado = update_review_status(get_db, cedula, estado)

    if actualizado:
        flash(f'Expediente {cedula} {mensaje}.', categoria)
    else:
        flash('El expediente ya no está en revisión o no existe.', 'warning')
    return redirect(url_for('en_revision'))

@app.route('/revision/aprobar/<cedula>', methods=['POST'])
def aprobar_revision(cedula):
    return _actualizar_estado_revision(cedula, 'Aprobado', 'aprobado', 'success')

@app.route('/revision/denegar/<cedula>', methods=['POST'])
def denegar_revision(cedula):
    return _actualizar_estado_revision(cedula, 'Denegado', 'denegado', 'warning')

@app.route('/revision/notificacion-whatsapp/<cedula>', methods=['POST'])
def marcar_notificado_whatsapp(cedula):
    access_denied = _require_preinscription_management()
    if access_denied is not None:
        return access_denied

    fecha_notificacion = datetime.now()
    actualizado = mark_whatsapp_notified(get_db, cedula, fecha_notificacion)

    if actualizado:
        flash(
            f'Notificación de WhatsApp marcada para {cedula} el '
            f'{fecha_notificacion.strftime("%d/%m/%Y a las %H:%M")}.',
            'success'
        )
    else:
        flash('No se pudo confirmar: el expediente debe estar en revisión, tener cita y autorización de WhatsApp.', 'warning')
    return redirect(url_for('en_revision'))

@app.route('/admin/alumnos/<cedula>/archivar', methods=['POST'])
def archivar_alumno(cedula):
    access_denied = _require_preinscription_management()
    if access_denied is not None:
        return access_denied

    actualizado = set_student_archived(get_db, cedula, True)
    if actualizado:
        flash(f'Expediente {cedula} archivado. Puedes restaurarlo desde Archivados.', 'success')
    else:
        flash('El expediente no existe o ya estaba archivado.', 'warning')
    return redirect(url_for('archivados'))

@app.route('/admin/alumnos/<cedula>/restaurar', methods=['POST'])
def restaurar_alumno(cedula):
    access_denied = _require_preinscription_management()
    if access_denied is not None:
        return access_denied

    actualizado = set_student_archived(get_db, cedula, False)
    if actualizado:
        flash(f'Expediente {cedula} restaurado a las listas activas.', 'success')
    else:
        flash('El expediente no existe o no está archivado.', 'warning')
    return redirect(url_for('archivados'))

@app.route('/archivados')
def archivados():
    if session.get('rol') not in RECORD_VIEW_ROLES:
        return redirect(url_for('login'))

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute(
            """SELECT * FROM alumno
               WHERE Archivado = 1
               ORDER BY ApeAlum, NomAlum"""
        )
        alumnos_archivados = cursor.fetchall()
        _add_student_ages(alumnos_archivados)
        sidebar_counts = _get_sidebar_counts(cursor)
    finally:
        cursor.close()
        conn.close()
    return render_template(
        'archivados.html',
        alumnos=alumnos_archivados,
        sidebar_counts=sidebar_counts,
    )

@app.route('/en_revision')
def en_revision():
    if session.get('rol') in RECORD_VIEW_ROLES:
        conn = get_db()
        cursor = conn.cursor(dictionary=True)

        cursor.execute("SELECT * FROM alumno WHERE Archivado = 0 AND EstadoAlum = 'En Revisión'")
        alumnos_en_revision = cursor.fetchall()
        _add_student_ages(alumnos_en_revision)

        cursor.execute("SELECT COUNT(*) AS total_rev FROM alumno WHERE Archivado = 0 AND EstadoAlum = 'En revisión'")
        res_revision = cursor.fetchone()
        total_revision = res_revision['total_rev'] if res_revision else 0

        cursor.execute("SELECT COUNT(*) AS total_p FROM alumno WHERE Archivado = 0 AND EstadoAlum = 'Pendiente'")
        conteo = cursor.fetchone()
        total_pendientes = conteo['total_p'] if conteo else 0

        cursor.execute("SELECT COUNT(*) AS total FROM alumno WHERE Archivado = 0 AND EstadoAlum = 'Aprobado'")
        resultado = cursor.fetchone()

        total_matriculados = resultado['total'] if resultado else 0     

        cursor.execute("SELECT COUNT(*) AS total_den FROM alumno WHERE Archivado = 0 AND EstadoAlum = 'Denegado'")   
        res_denegados = cursor.fetchone()
        total_denegados = res_denegados['total_den'] if res_denegados else 0

        sidebar_counts = _get_sidebar_counts(cursor)
        cursor.close()
        conn.close()
        for alumno in alumnos_en_revision:
            alumno['WhatsAppUrl'] = create_whatsapp_url(alumno)

        return render_template('en_revision.html', alumnos=alumnos_en_revision, total_revision=total_revision, total_pendientes=total_pendientes, total_matriculados=total_matriculados, total_denegados=total_denegados, sidebar_counts=sidebar_counts)
    return redirect(url_for('login'))

@app.route('/denegados')
def denegados():
    if session.get('rol') in RECORD_VIEW_ROLES:
        conn = get_db()
        cursor = conn.cursor(dictionary=True)

        cursor.execute("SELECT * FROM alumno WHERE Archivado = 0 AND EstadoAlum = 'Denegado'")
        alumnos_denegados = cursor.fetchall()
        _add_student_ages(alumnos_denegados)

        cursor.execute("SELECT COUNT(*) AS total_den FROM alumno WHERE Archivado = 0 AND EstadoAlum = 'Denegado'")
        res_denegados = cursor.fetchone()
        total_denegados = res_denegados['total_den'] if res_denegados else 0

        cursor.execute("SELECT COUNT(*) AS total_p FROM alumno WHERE Archivado = 0 AND EstadoAlum = 'Pendiente'")
        conteo = cursor.fetchone()
        total_pendientes = conteo['total_p'] if conteo else 0

        cursor.execute("SELECT COUNT(*) AS total FROM alumno WHERE Archivado = 0 AND EstadoAlum = 'Aprobado'")
        resultado = cursor.fetchone()

        total_matriculados = resultado['total'] if resultado else 0        

        cursor.execute("SELECT COUNT(*) AS total_rev FROM alumno WHERE Archivado = 0 AND EstadoAlum = 'En revisión'")
        res_revision = cursor.fetchone()
        total_revision = res_revision['total_rev'] if res_revision else 0
        sidebar_counts = _get_sidebar_counts(cursor)
        cursor.close()
        conn.close()
        return render_template('denegados.html', alumnos=alumnos_denegados, total_denegados=total_denegados, total_pendientes=total_pendientes, total_matriculados=total_matriculados, total_revision=total_revision, sidebar_counts=sidebar_counts)
    return redirect(url_for('login'))

@app.route('/admin/alumnos/<cedula>/documentos')
@app.route('/admin/alumnos/<cedula>/perfil', endpoint='perfil_alumno')
def documentos_alumno(cedula):
    if session.get('rol') not in RECORD_VIEW_ROLES:
        return redirect(url_for('login'))

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute(
            "SELECT * FROM alumno WHERE CedAlum = %s",
            (cedula,)
        )
        alumno = cursor.fetchone()
        if not alumno:
            abort(404)
        _add_student_ages([alumno])

        cursor.execute(
            """SELECT TipoDocumento, RutaDocumento
               FROM alumno_documentos WHERE CedAlum = %s""",
            (cedula,)
        )
        filas_documentos = cursor.fetchall()
    finally:
        cursor.close()
        conn.close()

    rutas_por_tipo = {}
    for fila in filas_documentos:
        tipo = fila['TipoDocumento']
        if tipo not in DOCUMENT_FIELDS:
            app.logger.warning('Ignoring an unknown stored document type.')
            continue
        rutas_por_tipo[tipo] = fila['RutaDocumento']

    if not rutas_por_tipo.get('informe_oftalmologico') and alumno.get('InfMedAlum'):
        rutas_por_tipo['informe_oftalmologico'] = alumno['InfMedAlum']

    documentos = []
    for tipo in DOCUMENT_FIELD_ORDER:
        if tipo not in rutas_por_tipo:
            continue
        documentos.append({
            'tipo': tipo,
            'nombre': DOCUMENT_FIELDS[tipo],
            'disponible': _resolve_document_file(rutas_por_tipo[tipo]) is not None,
        })

    return_endpoints = {
        'dashboard': 'dashboard',
        'pre_registros': 'pre_registros',
        'en_revision': 'en_revision',
        'denegados': 'denegados',
        'archivados': 'archivados',
    }
    return_endpoint = return_endpoints.get(request.args.get('volver'), 'dashboard')
    return render_template(
        'perfil_alumno.html',
        alumno=alumno,
        documentos=documentos,
        volver_url=url_for(return_endpoint),
    )

@app.route('/admin/alumnos/<cedula>/documentos/<tipo>')
def ver_documento_alumno(cedula, tipo):
    if session.get('rol') not in RECORD_VIEW_ROLES:
        return redirect(url_for('login'))
    if tipo not in DOCUMENT_FIELDS:
        abort(404)

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute(
            """SELECT a.InfMedAlum, d.RutaDocumento
               FROM alumno AS a
               LEFT JOIN alumno_documentos AS d
                 ON d.CedAlum = a.CedAlum AND d.TipoDocumento = %s
               WHERE a.CedAlum = %s""",
            (tipo, cedula)
        )
        registro_documento = cursor.fetchone()
    finally:
        cursor.close()
        conn.close()

    if not registro_documento:
        abort(404)

    stored_path = registro_documento['RutaDocumento']
    if not stored_path and tipo == 'informe_oftalmologico':
        stored_path = registro_documento['InfMedAlum']
    document_path = _resolve_document_file(stored_path)
    if not document_path:
        abort(404)

    mimetype = mimetypes.guess_type(str(document_path))[0]
    if mimetype not in {'application/pdf', 'image/jpeg', 'image/png'}:
        abort(404)

    response = send_file(
        str(document_path),
        mimetype=mimetype,
        as_attachment=False,
        download_name=document_path.name,
    )
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response

@app.route('/generar_pdf')
def generar_pdf():
    access_denied = _require_preinscription_management()
    if access_denied is not None:
        return access_denied

    buffer = io.BytesIO()
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute(
            """SELECT NomAlum, ApeAlum, CedAlum, EstadoAlum, FechaCitaRevision
               FROM alumno
               WHERE Archivado = 0
               ORDER BY
                   CASE
                       WHEN EstadoAlum = 'Pendiente' THEN 1
                       WHEN EstadoAlum = 'En Revisión' OR EstadoAlum = 'En revisión' THEN 2
                       WHEN EstadoAlum = 'Aprobado' THEN 3
                       WHEN EstadoAlum = 'Denegado' THEN 4
                       ELSE 5
                   END,
                   ApeAlum,
                   NomAlum"""
        )
        alumnos = cursor.fetchall()
    finally:
        cursor.close()
        conn.close()

    estados = {
        'Pendiente': 0,
        'En revisión': 0,
        'Aprobado': 0,
        'Denegado': 0,
    }
    for alumno in alumnos:
        estado = str(alumno.get('EstadoAlum') or '').strip().casefold()
        if estado == 'pendiente':
            estados['Pendiente'] += 1
        elif estado in ('en revisión', 'en revision'):
            estados['En revisión'] += 1
        elif estado == 'aprobado':
            estados['Aprobado'] += 1
        elif estado == 'denegado':
            estados['Denegado'] += 1

    def format_appointment(value):
        if not value:
            return 'Sin cita'
        if isinstance(value, datetime):
            return value.strftime('%d/%m/%Y %H:%M')
        try:
            parsed = datetime.fromisoformat(str(value).strip())
            return parsed.strftime('%d/%m/%Y %H:%M')
        except ValueError:
            return str(value)

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        'ReportTitle',
        parent=styles['Heading1'],
        alignment=TA_CENTER,
        textColor=colors.HexColor('#0F172A'),
        fontSize=16,
        leading=20,
        spaceAfter=6,
    )
    section_style = ParagraphStyle(
        'ReportSection',
        parent=styles['Heading2'],
        textColor=colors.HexColor('#1E293B'),
        fontSize=11,
        leading=14,
        spaceBefore=8,
        spaceAfter=6,
    )
    small_style = ParagraphStyle(
        'ReportSmall',
        parent=styles['BodyText'],
        fontSize=8,
        leading=10,
    )

    def draw_page(canvas, doc):
        width, height = letter
        canvas.saveState()
        canvas.setFillColor(colors.HexColor('#0F172A'))
        canvas.rect(0, height - 56, width, 56, fill=1, stroke=0)
        canvas.setFillColor(colors.white)
        canvas.setFont('Helvetica-Bold', 11)
        canvas.drawString(36, height - 27, 'CAIDVA')
        canvas.setFont('Helvetica', 8)
        canvas.drawString(
            36,
            height - 42,
            'Reporte general de preinscripciones',
        )
        canvas.setFont('Helvetica', 8)
        canvas.drawRightString(
            width - 36,
            height - 42,
            f"Página {doc.page}",
        )
        canvas.setFillColor(colors.HexColor('#64748B'))
        canvas.setFont('Helvetica', 7)
        canvas.drawString(
            36,
            22,
            'CAIDVA - Uso institucional',
        )
        canvas.restoreState()

    document = SimpleDocTemplate(
        buffer,
        pagesize=letter,
        rightMargin=36,
        leftMargin=36,
        topMargin=78,
        bottomMargin=38,
        title='Reporte general de preinscripciones',
        author='CAIDVA',
    )

    story = [
        Paragraph('Reporte general de preinscripciones', title_style),
        Paragraph(
            f"Fecha de generación: {datetime.now().strftime('%d/%m/%Y %H:%M')}",
            ParagraphStyle(
                'ReportDate',
                parent=styles['BodyText'],
                alignment=TA_CENTER,
                textColor=colors.HexColor('#475569'),
                fontSize=9,
                leading=12,
                spaceAfter=10,
            ),
        ),
        Paragraph('Resumen', section_style),
    ]

    summary_data = [[
        'Total',
        'Pendientes',
        'En revisión',
        'Aprobados',
        'Denegados',
    ], [
        str(len(alumnos)),
        str(estados['Pendiente']),
        str(estados['En revisión']),
        str(estados['Aprobado']),
        str(estados['Denegado']),
    ]]
    summary_table = Table(summary_data, colWidths=[108] * 5)
    summary_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#E2E8F0')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.HexColor('#334155')),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTNAME', (0, 1), (-1, 1), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, -1), 8),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#CBD5E1')),
        ('TOPPADDING', (0, 0), (-1, -1), 7),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 7),
        ('BACKGROUND', (0, 1), (-1, 1), colors.white),
    ]))
    story.extend([summary_table, Spacer(1, 10), Paragraph('Expedientes por estado', section_style)])

    def normalize_status(value):
        status = str(value or '').strip().casefold()
        if status == 'pendiente':
            return 'Pendiente'
        if status in ('en revisión', 'en revision'):
            return 'En revisión'
        if status == 'aprobado':
            return 'Aprobado'
        if status == 'denegado':
            return 'Denegado'
        return 'Sin estado'

    grouped_students = {
        'Pendiente': [],
        'En revisión': [],
        'Aprobado': [],
        'Denegado': [],
        'Sin estado': [],
    }
    for alumno in alumnos:
        grouped_students[normalize_status(alumno.get('EstadoAlum'))].append(alumno)

    for status in ('Pendiente', 'En revisión', 'Aprobado', 'Denegado', 'Sin estado'):
        students = grouped_students[status]
        if not students:
            continue

        story.append(Paragraph(f"{status} ({len(students)})", section_style))
        table_data = [['Nombre del alumno', 'Cédula', 'Estado', 'Fecha de cita']]
        for alumno in students:
            nombre = ' '.join(filter(None, (
                str(alumno.get('NomAlum') or '').strip(),
                str(alumno.get('ApeAlum') or '').strip(),
            ))) or 'Sin nombre'
            table_data.append([
                Paragraph(nombre, small_style),
                str(alumno.get('CedAlum') or 'Sin cédula'),
                normalize_status(alumno.get('EstadoAlum')),
                format_appointment(alumno.get('FechaCitaRevision')),
            ])

        students_table = Table(
            table_data,
            colWidths=[205, 95, 110, 130],
            repeatRows=1,
            hAlign='LEFT',
        )
        students_table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1E3A5F')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, -1), 8),
            ('ALIGN', (1, 0), (1, -1), 'CENTER'),
            ('ALIGN', (2, 0), (-1, -1), 'CENTER'),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#CBD5E1')),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [
                colors.white,
                colors.HexColor('#F8FAFC'),
            ]),
            ('TOPPADDING', (0, 0), (-1, -1), 6),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
            ('LEFTPADDING', (0, 0), (-1, -1), 5),
            ('RIGHTPADDING', (0, 0), (-1, -1), 5),
        ]))
        story.extend([students_table, Spacer(1, 8)])

    document.build(story, onFirstPage=draw_page, onLaterPages=draw_page)
    buffer.seek(0)
    return send_file(
        buffer,
        as_attachment=True,
        download_name='reporte_general_preinscripciones.pdf',
        mimetype='application/pdf',
    )

@app.route('/logout')
def logout():
    session.clear()
    flash('La sesión se cerró correctamente.', 'success')
    return redirect(url_for('login'))

if __name__ == '__main__':
    app.run(host="0.0.0.0", port=5000,debug=True)