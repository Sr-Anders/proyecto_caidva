ALTER TABLE alumno
    ADD COLUMN EsNNA TINYINT(1) NULL DEFAULT NULL AFTER CedAlum;

CREATE TABLE alumno_documentos (
    CedAlum VARCHAR(20) NOT NULL,
    TipoDocumento VARCHAR(50) NOT NULL,
    RutaDocumento VARCHAR(255) NOT NULL,
    PRIMARY KEY (CedAlum, TipoDocumento),
    CONSTRAINT fk_alumno_documentos_alumno
        FOREIGN KEY (CedAlum) REFERENCES alumno (CedAlum)
        ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
