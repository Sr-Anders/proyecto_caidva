from flask import Flask, render_template, request, redirect, url_for, session, flash, send_file
from datetime import datetime
import mysql.connector
import os
import io
import re
from urllib.parse import urlencode
from werkzeug.utils import secure_filename
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import letter

app = Flask(__name__)
app.secret_key = 'your_secret_key' 

UPLOAD_FOLDER = 'static/uploads'
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

db_config = {
    'host': 'localhost',
    'user': 'root',
    'password': '',
    'database': 'caidva_db'
}

def get_db():
    return mysql.connector.connect(**db_config)

def _crear_enlace_whatsapp(alumno):
    if not alumno.get('AceptaWhatsApp') or not alumno.get('FechaCitaRevision'):
        return None

    digitos = re.sub(r'\D', '', str(alumno.get('NumTelAlum') or ''))
    if digitos.startswith('00'):
        digitos = digitos[2:]
    if len(digitos) == 11 and digitos.startswith('0'):
        digitos = '58' + digitos[1:]
    elif len(digitos) == 10:
        digitos = '58' + digitos

    if not 8 <= len(digitos) <= 15:
        return None

    nombre = ' '.join(filter(None, (alumno.get('NomAlum'), alumno.get('ApeAlum'))))
    fecha = alumno['FechaCitaRevision'].strftime('%d/%m/%Y a las %H:%M')
    mensaje = (
        f'Hola {nombre}. Le contactamos de CAIDVA Anzoátegui para informarle '
        f'que su cita de revisión está programada para el {fecha}. '
        'Si necesita confirmar o cambiar la cita, comuníquese con el centro.'
    )
    return f"https://wa.me/{digitos}?{urlencode({'text': mensaje})}"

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
        nombres_alum = request.form['nombres_alum']
        apellidos_alum = request.form['apellidos_alum']
        ced_alum = request.form['ced_alum']
        fec_nac = request.form['fec_nac']
        linea_atencion = request.form['linea_atencion']
        tel_alum = request.form['tel_alum']
        acepta_whatsapp = request.form.get('acepta_whatsapp') == 'on'

        
        # Manejo del archivo del informe médico
        file = request.files.get('informe_medico')
        inf_med_path = ""
        
        if file and file.filename != '':
            filename = secure_filename(file.filename)
            file_path = os.path.join(app.config['UPLOAD_FOLDER'], filename)
            file.save(file_path)
            inf_med_path = file_path
        
        conn = get_db()
        cursor = conn.cursor()
        try:
            # 1. Crear el usuario para poder iniciar sesión posteriormente
           

            
            grado_con_alum = linea_atencion
            cod_ins_edu = None

            # 2. Si seleccionó Integración Escolar, guardamos los datos del instituto
            if linea_atencion == "Integración Escolar":
                nom_ins = request.form['nom_ins']
                rif_ins = request.form['rif_ins']
                grado_escolar = request.form['grado_escolar']
                grado_con_alum = f"Integración: {grado_escolar}"

                cursor.execute("""
                    INSERT INTO instituto (NomInsEdu, RifInsEdu, NumTellInsEdu) 
                    VALUES (%s, %s, %s)
                """, (nom_ins, rif_ins, tel_alum))
                cod_ins_edu = cursor.lastrowid

            # 3. Guardar los datos del estudiante
            cursor.execute("""
                INSERT INTO alumno (NomAlum, ApeAlum, CedAlum, CodInsEdu, FecNacAlum, GradoConAlum, InfMedAlum, NumTelAlum, AceptaWhatsApp)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (nombres_alum, apellidos_alum, ced_alum, cod_ins_edu, fec_nac, grado_con_alum, inf_med_path, tel_alum, acepta_whatsapp))
            conn.commit()
            flash('¡Registro completado con éxito! Ahora puede iniciar sesión con su correo y contraseña.', 'success')
        except Exception as e:
            conn.rollback()
            print(f"ERROR CRÍTICO EN BD: {str(e)}")
            flash(f'Error en el registro: {e}', 'danger')
        finally:
            cursor.close()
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

    conn = get_db()
    try:
        cursor = conn.cursor()
        try:
            cursor.execute(
                """UPDATE alumno
                   SET EstadoAlum = 'En Revisión',
                       FechaCitaRevision = %s,
                       WhatsAppNotificado = 0,
                       FechaNotificacionWhatsApp = NULL
                   WHERE CedAlum = %s AND EstadoAlum = 'Pendiente'""",
                (cita, cedula)
            )
            actualizado = cursor.rowcount
            conn.commit()
        finally:
            cursor.close()
    finally:
        conn.close()

    if actualizado:
        flash(f'Cita agendada para el {cita.strftime("%d/%m/%Y a las %H:%M")}.', 'success')
    else:
        flash('El expediente ya no está pendiente o no existe.', 'warning')
    return redirect(url_for('pre_registros'))

def _actualizar_estado_revision(cedula, estado, mensaje, categoria):
    if session.get('rol') != 'administrador':
        return redirect(url_for('login'))

    conn = get_db()
    try:
        cursor = conn.cursor()
        try:
            cursor.execute(
                "UPDATE alumno SET EstadoAlum = %s WHERE CedAlum = %s AND EstadoAlum = %s",
                (estado, cedula, 'En Revisión')
            )
            actualizado = cursor.rowcount
            conn.commit()
        finally:
            cursor.close()
    finally:
        conn.close()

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
    conn = get_db()
    try:
        cursor = conn.cursor()
        try:
            cursor.execute(
                """UPDATE alumno
                   SET WhatsAppNotificado = 1, FechaNotificacionWhatsApp = %s
                   WHERE CedAlum = %s
                     AND EstadoAlum = 'En Revisión'
                     AND FechaCitaRevision IS NOT NULL
                     AND AceptaWhatsApp = 1""",
                (fecha_notificacion, cedula)
            )
            actualizado = cursor.rowcount
            conn.commit()
        finally:
            cursor.close()
    finally:
        conn.close()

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
            alumno['WhatsAppUrl'] = _crear_enlace_whatsapp(alumno)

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