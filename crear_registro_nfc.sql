\set ON_ERROR_STOP on

SELECT 'CREATE DATABASE registro_nfc'
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'registro_nfc')
\gexec

\connect registro_nfc

BEGIN;

CREATE TABLE IF NOT EXISTS public.personas (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    nombre text NOT NULL CHECK (btrim(nombre) <> ''),
    activa boolean NOT NULL DEFAULT true
);

CREATE TABLE IF NOT EXISTS public.tarjetas (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    identificador_nfc text NOT NULL UNIQUE CHECK (btrim(identificador_nfc) <> ''),
    persona_id bigint REFERENCES public.personas (id),
    activa boolean NOT NULL DEFAULT true
);

CREATE TABLE IF NOT EXISTS public.registros (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    persona_id bigint NOT NULL REFERENCES public.personas (id),
    tarjeta_id bigint NOT NULL REFERENCES public.tarjetas (id),
    tipo text NOT NULL CHECK (tipo IN ('entrada', 'salida')),
    ocurrido_en timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    lector_id text NOT NULL CHECK (btrim(lector_id) <> ''),
    evento_id uuid UNIQUE
);

CREATE INDEX IF NOT EXISTS registros_persona_fecha_idx
    ON public.registros (persona_id, ocurrido_en DESC);

COMMIT;

SELECT table_name AS tabla_creada
FROM information_schema.tables
WHERE table_schema = 'public'
  AND table_name IN ('personas', 'tarjetas', 'registros')
ORDER BY table_name;
