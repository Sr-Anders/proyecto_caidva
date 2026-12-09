# Configuración local del bot de Telegram

1. Copia `.env.example` a `.env` y completa `TELEGRAM_BOT_TOKEN`. En PowerShell:

   ```powershell
   Copy-Item .env.example .env
   notepad .env
   ```

   Genera una clave de sesión con `.\caidva_env\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(48))"` y guárdala en `FLASK_SECRET_KEY` dentro de `.env`. No subas `.env` al repositorio ni compartas el token o la clave.
2. Deja `TELEGRAM_ADMIN_IDS` vacío inicialmente y aplica las migraciones pendientes en orden. En una base nueva de la nube, aplica todas las migraciones `001` a `009`.
3. Ejecuta Flask y, en otra terminal, inicia el bot:

   ```powershell
   .\caidva_env\Scripts\python.exe telegram_bot.py
   ```

4. Abre el bot en Telegram y envíale `/start`. El bot responderá con tu identificador de usuario.
5. Detén el proceso, coloca ese número en `TELEGRAM_ADMIN_IDS` en `.env` y vuelve a iniciar el bot. Para más de un encargado, separa los identificadores por comas. Usa chats privados, no grupos.
6. Mantén Flask, MySQL y el proceso del bot activos. El bot consulta Telegram mediante *long polling* y usa la misma base de datos que la aplicación.

Las preinscripciones nuevas se encolan en la misma transacción que guarda el expediente. El bot reintenta los envíos fallidos hasta cinco veces. Los expedientes con estado «Pendiente» muestran «Agendar cita»; después de guardar una fecha y hora futuras, el bot ofrece las acciones de revisión. Si se ejecuta una acción desde Flask, el bot sincroniza sus botones con el estado de la base de datos.

La conversación para agendar cita espera el formato `AAAA-MM-DD HH:MM` usando la hora local del equipo que ejecuta la aplicación. Las acciones del bot solo se aceptan desde los identificadores incluidos en `TELEGRAM_ADMIN_IDS` y desde chats privados.

El formulario solicita los recaudos del alumno y, para NNA, también los del representante; la autorización del Consejo de Protección se exige si quien registra no tiene filiación directa. Los archivos se guardan fuera de la carpeta pública; el bot envía primero el resumen de datos con los botones y, debajo, cada documento consecutivamente al chat privado autorizado. Verifica las autorizaciones y el manejo de estos documentos sensibles antes de usar datos reales.

Los administradores pueden crear y desactivar cuentas de empleados desde la sección «Empleados» del panel. Los empleados pueden gestionar las preinscripciones: consultar expedientes y documentos, agendar citas, aprobar o denegar, archivar o restaurar, marcar notificaciones de WhatsApp y generar el PDF. La gestión de cuentas de empleados sigue reservada al administrador. Los expedientes existentes permanecen activos al aplicar la migración `009`. Las contraseñas nuevas se guardan con hash y las contraseñas heredadas se actualizan con hash al iniciar sesión correctamente.
