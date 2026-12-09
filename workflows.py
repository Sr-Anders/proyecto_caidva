import re
from urllib.parse import quote


def schedule_review(get_db, cedula, cita):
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
                   WHERE CedAlum = %s
                     AND EstadoAlum = 'Pendiente'
                     AND Archivado = 0""",
                (cita, cedula)
            )
            updated = cursor.rowcount > 0
            conn.commit()
            return updated
        finally:
            cursor.close()
    finally:
        conn.close()


def update_review_status(get_db, cedula, estado):
    if estado not in ('Aprobado', 'Denegado'):
        raise ValueError('Unsupported review status.')

    conn = get_db()
    try:
        cursor = conn.cursor()
        try:
            cursor.execute(
                """UPDATE alumno
                   SET EstadoAlum = %s
                   WHERE CedAlum = %s
                     AND EstadoAlum = 'En Revisión'
                     AND Archivado = 0""",
                (estado, cedula)
            )
            updated = cursor.rowcount > 0
            conn.commit()
            return updated
        finally:
            cursor.close()
    finally:
        conn.close()


def mark_whatsapp_notified(get_db, cedula, fecha_notificacion):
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
                     AND AceptaWhatsApp = 1
                     AND WhatsAppNotificado = 0
                     AND Archivado = 0""",
                (fecha_notificacion, cedula)
            )
            updated = cursor.rowcount > 0
            conn.commit()
            return updated
        finally:
            cursor.close()
    finally:
        conn.close()


def set_student_archived(get_db, cedula, archived):
    conn = get_db()
    try:
        cursor = conn.cursor()
        try:
            cursor.execute(
                """UPDATE alumno
                   SET Archivado = %s
                   WHERE CedAlum = %s AND Archivado = %s""",
                (int(archived), cedula, int(not archived))
            )
            updated = cursor.rowcount > 0
            if updated and archived:
                cursor.execute(
                    """UPDATE telegram_preinscripciones
                       SET EstadoEnvio = 'Cancelado'
                       WHERE CedAlum = %s AND EstadoEnvio = 'Pendiente'""",
                    (cedula,)
                )
            conn.commit()
            return updated
        except Exception:
            conn.rollback()
            raise
        finally:
            cursor.close()
    finally:
        conn.close()


def create_whatsapp_url(alumno):
    if not alumno.get('AceptaWhatsApp') or not alumno.get('FechaCitaRevision'):
        return None

    digits = re.sub(r'\D', '', str(alumno.get('NumTelAlum') or ''))
    if digits.startswith('00'):
        digits = digits[2:]
    if len(digits) == 11 and digits.startswith('0'):
        digits = '58' + digits[1:]
    elif len(digits) == 10:
        digits = '58' + digits

    if not 8 <= len(digits) <= 15:
        return None

    name = ' '.join(filter(None, (alumno.get('NomAlum'), alumno.get('ApeAlum'))))
    appointment = alumno['FechaCitaRevision'].strftime('%d/%m/%Y a las %H:%M')
    message = (
        f'Hola {name}. Le contactamos de CAIDVA Anzoátegui para informarle '
        f'que su cita para formalizar su inscripción fue programada para el {appointment}. '
        'Para concretar la matriculación, debe acudir a la entrevista con una carpeta física '
        'que contenga los documentos originales y las copias de todos los recaudos adjuntados en el formulario. '
        'Si necesita confirmar o cambiar la cita, comuníquese con el centro.'
    )
    return f'https://wa.me/{digits}?text={quote(message, safe="")}'
