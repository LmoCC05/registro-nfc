CREATE TABLE IF NOT EXISTS public.nfc_usuarios (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    usuario text NOT NULL UNIQUE,
    rol text NOT NULL CHECK (rol IN ('administrador', 'consulta')),
    clave_hash text NOT NULL
);

ALTER TABLE public.personas ADD COLUMN IF NOT EXISTS activa boolean NOT NULL DEFAULT true;
ALTER TABLE public.personas ADD COLUMN IF NOT EXISTS apellido text NOT NULL DEFAULT '';
ALTER TABLE public.personas ADD COLUMN IF NOT EXISTS rut text NOT NULL DEFAULT '';
ALTER TABLE public.personas ADD COLUMN IF NOT EXISTS departamento text NOT NULL DEFAULT '';
ALTER TABLE public.personas ADD COLUMN IF NOT EXISTS tipo text NOT NULL DEFAULT 'residente'
    CHECK (tipo IN ('residente', 'visitante'));
CREATE UNIQUE INDEX IF NOT EXISTS personas_rut_idx ON public.personas (rut) WHERE rut <> '';
ALTER TABLE public.tarjetas ADD COLUMN IF NOT EXISTS ultimo_uso timestamptz;

CREATE TABLE IF NOT EXISTS public.nfc_sesiones (
    token_hash text PRIMARY KEY,
    usuario_id bigint NOT NULL REFERENCES public.nfc_usuarios (id) ON DELETE CASCADE,
    expira_en timestamptz NOT NULL
);
