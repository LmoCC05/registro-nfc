CREATE TABLE IF NOT EXISTS public.nfc_usuarios (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    usuario text NOT NULL UNIQUE,
    rol text NOT NULL CHECK (rol IN ('administrador', 'consulta')),
    clave_hash text NOT NULL
);

ALTER TABLE public.personas ADD COLUMN IF NOT EXISTS activa boolean NOT NULL DEFAULT true;

CREATE TABLE IF NOT EXISTS public.nfc_sesiones (
    token_hash text PRIMARY KEY,
    usuario_id bigint NOT NULL REFERENCES public.nfc_usuarios (id) ON DELETE CASCADE,
    expira_en timestamptz NOT NULL
);
