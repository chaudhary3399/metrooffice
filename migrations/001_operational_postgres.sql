-- MetroOffice operational schema extension.
-- Safe to apply to the existing six-table schema: this migration does not delete rows.
BEGIN;

CREATE TABLE IF NOT EXISTS public.schema_migrations (
    version TEXT PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE public.routes
    ADD COLUMN IF NOT EXISTS cash_price NUMERIC(10,2),
    ADD COLUMN IF NOT EXISTS online_price NUMERIC(10,2),
    ADD COLUMN IF NOT EXISTS total_seats INTEGER,
    ADD COLUMN IF NOT EXISTS service_start_time TIME,
    ADD COLUMN IF NOT EXISTS service_end_time TIME,
    ADD COLUMN IF NOT EXISTS frequency_minutes INTEGER,
    ADD COLUMN IF NOT EXISTS service_times JSONB NOT NULL DEFAULT '[]'::jsonb;
UPDATE public.routes
SET cash_price = COALESCE(cash_price, price),
    online_price = COALESCE(online_price, price);
ALTER TABLE public.routes ALTER COLUMN price TYPE NUMERIC(10,2) USING price::numeric;

CREATE TABLE IF NOT EXISTS public.vehicles (
    id SERIAL PRIMARY KEY,
    vehicle_code TEXT NOT NULL UNIQUE,
    vehicle_type TEXT NOT NULL,
    vehicle_number TEXT NOT NULL UNIQUE,
    total_seats INTEGER NOT NULL CHECK (total_seats > 0),
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    total_trips INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE public.drivers
    ADD COLUMN IF NOT EXISTS driver_code TEXT,
    ADD COLUMN IF NOT EXISTS vehicle_id INTEGER,
    ADD COLUMN IF NOT EXISTS is_active BOOLEAN,
    ADD COLUMN IF NOT EXISTS total_rides INTEGER;
UPDATE public.drivers
SET driver_code = COALESCE(driver_code, 'D' || LPAD(id::text, 3, '0'));
CREATE UNIQUE INDEX IF NOT EXISTS drivers_driver_code_key ON public.drivers (driver_code);
CREATE UNIQUE INDEX IF NOT EXISTS drivers_phone_number_key ON public.drivers (phone_number);
ALTER TABLE public.drivers ALTER COLUMN vehicle_type DROP NOT NULL;
ALTER TABLE public.drivers ALTER COLUMN vehicle_number DROP NOT NULL;

INSERT INTO public.vehicles (vehicle_code, vehicle_type, vehicle_number, total_seats)
SELECT 'V' || LPAD(id::text, 3, '0'), vehicle_type, vehicle_number, 4
FROM public.drivers
WHERE vehicle_type IS NOT NULL AND vehicle_number IS NOT NULL
ON CONFLICT (vehicle_number) DO NOTHING;
UPDATE public.drivers d
SET vehicle_id = v.id
FROM public.vehicles v
WHERE d.vehicle_id IS NULL AND d.vehicle_number = v.vehicle_number;

DO $$ BEGIN
    ALTER TABLE public.drivers
        ADD CONSTRAINT drivers_vehicle_id_fkey
        FOREIGN KEY (vehicle_id) REFERENCES public.vehicles(id);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

ALTER TABLE public.route_services
    ADD COLUMN IF NOT EXISTS vehicle_id INTEGER,
    ADD COLUMN IF NOT EXISTS preride_notification_sent_at TIMESTAMPTZ;
DO $$ BEGIN
    ALTER TABLE public.route_services
        ADD CONSTRAINT route_services_vehicle_id_fkey
        FOREIGN KEY (vehicle_id) REFERENCES public.vehicles(id);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

ALTER TABLE public.bookings
    ADD COLUMN IF NOT EXISTS payment_method TEXT NOT NULL DEFAULT 'cash',
    ADD COLUMN IF NOT EXISTS payment_status TEXT NOT NULL DEFAULT 'cash_due',
    ADD COLUMN IF NOT EXISTS idempotency_key TEXT,
    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT now();
ALTER TABLE public.bookings ALTER COLUMN amount TYPE NUMERIC(10,2) USING amount::numeric;
UPDATE public.bookings
SET payment_status = CASE
    WHEN status IN ('paid', 'paid_online', 'completed') THEN 'paid_online'
    WHEN status = 'cash_collected' THEN 'cash_collected'
    ELSE COALESCE(payment_status, 'cash_due')
END;
ALTER TABLE public.bookings
    DROP CONSTRAINT IF EXISTS bookings_route_service_id_seat_number_key;
CREATE UNIQUE INDEX IF NOT EXISTS bookings_active_seat_key
    ON public.bookings (route_service_id, seat_number)
    WHERE status = 'booked';
CREATE UNIQUE INDEX IF NOT EXISTS bookings_idempotency_key_key
    ON public.bookings (idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS public.admin_notification_recipients (
    phone_number TEXT PRIMARY KEY,
    display_name TEXT NOT NULL DEFAULT 'Admin',
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.notification_outbox (
    id BIGSERIAL PRIMARY KEY,
    route_service_id INTEGER REFERENCES public.route_services(id) ON DELETE CASCADE,
    recipient_phone TEXT NOT NULL,
    recipient_role TEXT NOT NULL CHECK (recipient_role IN ('driver', 'passenger', 'admin')),
    message_type TEXT NOT NULL,
    payload JSONB NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sending', 'sent', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    sent_at TIMESTAMPTZ,
    last_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS notification_outbox_pending_idx
    ON public.notification_outbox (next_attempt_at, id)
    WHERE status IN ('pending', 'failed');
CREATE INDEX IF NOT EXISTS route_services_date_time_idx
    ON public.route_services (service_date, service_time, status);
CREATE INDEX IF NOT EXISTS bookings_customer_date_idx
    ON public.bookings (phone_number, service_date DESC);

INSERT INTO public.schema_migrations (version)
VALUES ('001_operational_postgres')
ON CONFLICT (version) DO NOTHING;

COMMIT;
