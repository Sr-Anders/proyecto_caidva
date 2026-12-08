from flask import Flask, abort, render_template, request, redirect, url_for, session, flash, send_file
from datetime import datetime
import mysql.connector
import mimetypes
import os
import io
import uuid
from pathlib import Path
from werkzeug.utils import secure_filename
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import letter
from telegram_settings import get_admin_ids, get_bot_token
from workflows import create_whatsapp_url, mark_whatsapp_notified, schedule_review, update_review_status

app = Flask(__name__)
app.secret_key = 'your_secret_key' 

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
UPLOAD_FOLDER = os.path.join(app.instance_path, 'uploads')
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

DOCUMENT_FIELDS = {
    'foto_alumno': 'Foto reciente del alumno',
    'cedula_alumno': 'Copia de la Cédula de Identidad del alumno',
    'partida_nacimiento': 'Partida de Nacimiento',
    'informe_oftalmologico': 'Copia del informe Oftalmológico',
    'carnet_discapacidad': 'Copia del Carnet de Discapacidad',
    'foto_representante': 'Foto reciente del representante',
    'cedula_representante': 'Copia de la Cédula de Identidad del representante',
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
        correo = request.form['correo']
        password = request.form['password']
        
        conn = get_db()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT * FROM usuario WHERE correo = %s AND password = %s", (correo, password))
        user = cursor.fetchone()
        cursor.close()
        conn.close()
        
        if user:
            session['user_id'] = user['id']
            session['rol'] = user['rol']
            session['correo'] = user['correo']
            if user['rol'] == 'administrador':
                return redirect(url_for('dashboard'))
            else:
                return redirect(url_for('index'))
        else:
            flash('Correo o contraseña incorrectos.', 'danger')
    return render_template('login.html')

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

        nombres_alum = request.form['nombres_alum']
        apellidos_alum = request.form['apellidos_alum']
        ced_alum = request.form['ced_alum']
        fec_nac = request.form['fec_nac']
        tel_alum = request.form['tel_alum']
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
                INSERT INTO alumno (NomAlum, ApeAlum, CedAlum, EsNNA, CodInsEdu, FecNacAlum, GradoConAlum, InfMedAlum, NumTelAlum, AceptaWhatsApp)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (nombres_alum, apellidos_alum, ced_alum, es_nna == 'si', cod_ins_edu, fec_nac, grado_con_alum, inf_med_path, tel_alum, acepta_whatsapp))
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
            flash('Nueva preinscripcion pendiente.', 'success')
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
    if 'rol' in session and session['rol'] == 'administrador':
        conn = get_db()
        cursor = conn.cursor(dictionary=True)

        cursor.execute("SELECT COUNT(*) AS total FROM alumno WHERE EstadoAlum = 'Aprobado'")
        resultado = cursor.fetchone()

        total_matriculados = resultado['total'] if resultado else 0

        cursor.execute("SELECT COUNT(*) AS total_rev FROM alumno WHERE EstadoAlum = 'En revisión'")
        res_revision = cursor.fetchone()
        total_revision = res_revision['total_rev'] if res_revision else 0

        cursor.execute("SELECT NomAlum, ApeAlum, CedAlum, FecNacAlum, NumTelAlum FROM alumno WHERE EstadoAlum = 'Aprobado'")
        alumnos = cursor.fetchall()

        cursor.execute("SELECT COUNT(*) AS total_p FROM alumno WHERE EstadoAlum = 'Pendiente'")
        res_pendientes = cursor.fetchone()
        total_pendientes = res_pendientes['total_p'] if res_pendientes else 0

        cursor.execute("SELECT COUNT(*) AS total_den FROM alumno WHERE EstadoAlum = 'Denegado'")
        res_denegados = cursor.fetchone()
        total_denegados = res_denegados['total_den'] if res_denegados else 0

        cursor.close()
        conn.close()

        return render_template('dashboard.html', alumnos=alumnos, total_matriculados=total_matriculados, total_pendientes=total_pendientes, total_revision=total_revision, total_denegados=total_denegados)
    
    return redirect(url_for('login'))

@app.route('/pre_registros')
def pre_registros():

    if 'rol' in session and session['rol'] == 'administrador':
        conn = get_db()
        cursor = conn.cursor(dictionary=True)

        cursor.execute("SELECT COUNT(*) AS total_p FROM alumno WHERE EstadoAlum = 'Pendiente'")
        conteo = cursor.fetchone()
        total_pendientes = conteo['total_p'] if conteo else 0

        cursor.execute("SELECT * FROM alumno WHERE EstadoAlum = 'Pendiente'")
        alumnos_pendientes = cursor.fetchall()

        cursor.execute("SELECT COUNT(*) AS total FROM alumno WHERE EstadoAlum = 'Aprobado'")
        resultado = cursor.fetchone()

        total_matriculados = resultado['total'] if resultado else 0

        cursor.execute("SELECT COUNT(*) AS total_rev FROM alumno WHERE EstadoAlum = 'En revisión'")
        res_revision = cursor.fetchone()
        total_revision = res_revision['total_rev'] if res_revision else 0

        
        cursor.execute("SELECT COUNT(*) AS total_den FROM alumno WHERE EstadoAlum = 'Denegado'")
        res_denegados = cursor.fetchone()
        total_denegados = res_denegados['total_den'] if res_denegados else 0

        cursor.close()
        conn.close()

        return render_template('pre_registros.html', alumnos=alumnos_pendientes, total_pendientes=total_pendientes, total_matriculados=total_matriculados, total_revision=total_revision, total_denegados=total_denegados)

    return redirect(url_for('login'))

@app.route('/preinscripcion/en_revision/<cedula>', methods=['POST'])
def en_revision_preinscripcion(cedula):
    if session.get('rol') != 'administrador':
        return redirect(url_for('login'))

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
    if session.get('rol') != 'administrador':
        return redirect(url_for('login'))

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
    if session.get('rol') != 'administrador':
        return redirect(url_for('login'))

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

@app.route('/en_revision')
def en_revision():
    if 'rol' in session and session['rol'] == 'administrador':
        conn = get_db()
        cursor = conn.cursor(dictionary=True)

        cursor.execute("SELECT * FROM alumno WHERE EstadoAlum = 'En Revisión'")
        alumnos_en_revision = cursor.fetchall()

        cursor.execute("SELECT COUNT(*) AS total_rev FROM alumno WHERE EstadoAlum = 'En revisión'")
        res_revision = cursor.fetchone()
        total_revision = res_revision['total_rev'] if res_revision else 0

        cursor.execute("SELECT COUNT(*) AS total_p FROM alumno WHERE EstadoAlum = 'Pendiente'")
        conteo = cursor.fetchone()
        total_pendientes = conteo['total_p'] if conteo else 0

        cursor.execute("SELECT COUNT(*) AS total FROM alumno WHERE EstadoAlum = 'Aprobado'")
        resultado = cursor.fetchone()

        total_matriculados = resultado['total'] if resultado else 0     

        cursor.execute("SELECT COUNT(*) AS total_den FROM alumno WHERE EstadoAlum = 'Denegado'")   
        res_denegados = cursor.fetchone()
        total_denegados = res_denegados['total_den'] if res_denegados else 0

        cursor.close()
        conn.close()
        for alumno in alumnos_en_revision:
            alumno['WhatsAppUrl'] = create_whatsapp_url(alumno)

        return render_template('en_revision.html', alumnos=alumnos_en_revision, total_revision=total_revision, total_pendientes=total_pendientes, total_matriculados=total_matriculados, total_denegados=total_denegados)
    return redirect(url_for('login'))

@app.route('/denegados')
def denegados():
    if 'rol' in session and session['rol'] == 'administrador':
        conn = get_db()
        cursor = conn.cursor(dictionary=True)

        cursor.execute("SELECT * FROM alumno WHERE EstadoAlum = 'Denegado'")
        alumnos_denegados = cursor.fetchall()

        cursor.execute("SELECT COUNT(*) AS total_den FROM alumno WHERE EstadoAlum = 'Denegado'")
        res_denegados = cursor.fetchone()
        total_denegados = res_denegados['total_den'] if res_denegados else 0

        cursor.execute("SELECT COUNT(*) AS total_p FROM alumno WHERE EstadoAlum = 'Pendiente'")
        conteo = cursor.fetchone()
        total_pendientes = conteo['total_p'] if conteo else 0

        cursor.execute("SELECT COUNT(*) AS total FROM alumno WHERE EstadoAlum = 'Aprobado'")
        resultado = cursor.fetchone()

        total_matriculados = resultado['total'] if resultado else 0        

        cursor.execute("SELECT COUNT(*) AS total_rev FROM alumno WHERE EstadoAlum = 'En revisión'")
        res_revision = cursor.fetchone()
        total_revision = res_revision['total_rev'] if res_revision else 0
        cursor.close()
        conn.close()
        return render_template('denegados.html', alumnos=alumnos_denegados, total_denegados=total_denegados, total_pendientes=total_pendientes, total_matriculados=total_matriculados, total_revision=total_revision)
    return redirect(url_for('login'))

@app.route('/admin/alumnos/<cedula>/documentos')
def documentos_alumno(cedula):
    if session.get('rol') != 'administrador':
        return redirect(url_for('login'))

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute(
            """SELECT CedAlum, NomAlum, ApeAlum, InfMedAlum
               FROM alumno WHERE CedAlum = %s""",
            (cedula,)
        )
        alumno = cursor.fetchone()
        if not alumno:
            abort(404)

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
    }
    return_endpoint = return_endpoints.get(request.args.get('volver'), 'dashboard')
    return render_template(
        'documentos_alumno.html',
        alumno=alumno,
        documentos=documentos,
        volver_url=url_for(return_endpoint),
    )

@app.route('/admin/alumnos/<cedula>/documentos/<tipo>')
def ver_documento_alumno(cedula, tipo):
    if session.get('rol') != 'administrador':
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
    if 'rol' in session and session['rol'] == 'administrador':
        buffer = io.BytesIO()
        p = canvas.Canvas(buffer, pagesize=letter)
        
        p.drawString(100, 750, "REPÚBLICA BOLIVARIANA DE VENEZUELA")
        p.drawString(100, 735, "CENTRO DE ATENCIÓN INTEGRAL DE DEFICIENCIAS VISUALES ANZOÁTEGUI (CAIDVA)")
        p.drawString(100, 710, "REPORTE OFICIAL DE MATRÍCULA Y ESTUDIANTES")
        
        conn = get_db()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT * FROM alumno")
        alumnos = cursor.fetchall()
        cursor.close()
        conn.close()
        
        y = 670
        for alum in alumnos:
            p.drawString(100, y, f"Cédula: {alum['CedAlum']} - Grado/Línea: {alum['GradoConAlum']} - Tel: {alum['NumTelAlum']}")
            y -= 25
            if y < 50:
                p.showPage()
                y = 750
                
        p.save()
        buffer.seek(0)
        return send_file(buffer, as_attachment=True, download_name="reporte_caidva.pdf", mimetype='application/pdf')
    return redirect(url_for('login'))

@app.route('/logout')
def logout():
    session.clear()
    flash('Sesión cerrada exitosamente.', 'success')    
    return redirect(url_for('login'))

if __name__ == '__main__':
    app.run(host="0.0.0.0", port=5000,debug=True)