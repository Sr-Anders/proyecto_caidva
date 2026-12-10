ALTER TABLE alumno
    ADD COLUMN EstudiaActualmente TINYINT(1) NULL DEFAULT NULL AFTER AceptaWhatsApp,
    ADD COLUMN NombreInstituto VARCHAR(150) NULL DEFAULT NULL AFTER EstudiaActualmente,
    ADD COLUMN TelefonoInstituto VARCHAR(50) NULL DEFAULT NULL AFTER NombreInstituto,
    ADD COLUMN DireccionInstituto VARCHAR(255) NULL DEFAULT NULL AFTER TelefonoInstituto,
    ADD COLUMN NivelEducativo VARCHAR(40) NULL DEFAULT NULL AFTER DireccionInstituto;
