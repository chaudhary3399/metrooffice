-- Operational settings are supplied by YAML/admin configuration, not schema literals.
-- Existing rows keep their currently stored values; new rows must receive configured values.
BEGIN;
ALTER TABLE public.routes ALTER COLUMN total_seats DROP DEFAULT;
ALTER TABLE public.routes ALTER COLUMN service_start_time DROP DEFAULT;
ALTER TABLE public.routes ALTER COLUMN service_end_time DROP DEFAULT;
INSERT INTO public.schema_migrations (version)
VALUES ('002_configured_operational_defaults')
ON CONFLICT (version) DO NOTHING;
COMMIT;
