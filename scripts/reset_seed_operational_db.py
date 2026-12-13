"""Explicitly reset and seed the MetroOffice operational test database.

Requires ALLOW_TEST_DB_RESET=yes and TEST_DRIVER_PHONE in the environment.
Only run after migrations/001_operational_postgres.sql and a verified backup.
"""
import os
import re
from datetime import date, datetime, time as datetime_time
from zoneinfo import ZoneInfo

import psycopg2
import yaml
from psycopg2.extras import execute_values

from app.config import DATABASE_URL, PROJECT_ROOT

SEED_CONFIG_FILE = PROJECT_ROOT / "config" / "operational_seed.yaml"
BACKUP_SCHEMA_PATTERN = "metrooffice_backup_%"


def normalize_phone(value: str) -> str:
    digits = re.sub(r"\D", "", value or "")
    if len(digits) == 10:
        return "91" + digits
    if len(digits) == 11 and digits.startswith("0"):
        return "91" + digits[1:]
    if digits.startswith("91") and len(digits) > 10:
        return digits
    raise ValueError("TEST_DRIVER_PHONE must be a valid Indian mobile number")


def main() -> None:
    if os.getenv("ALLOW_TEST_DB_RESET") != "yes":
        raise SystemExit("Refusing reset. Set ALLOW_TEST_DB_RESET=yes explicitly.")
    if not DATABASE_URL:
        raise SystemExit("DATABASE_URL is not configured")
    with open(SEED_CONFIG_FILE, "r", encoding="utf-8") as config_file:
        seed_config = yaml.safe_load(config_file) or {}

    timezone = ZoneInfo(seed_config["timezone"])
    configured_date = seed_config.get("service_date", "today")
    service_date = date.today() if configured_date == "today" else date.fromisoformat(str(configured_date))
    if configured_date == "today":
        service_date = datetime.now(timezone).date()

    drivers = seed_config["drivers"]
    vehicles = seed_config["vehicles"]
    routes = seed_config["routes"]
    if not drivers or not vehicles or not routes:
        raise SystemExit("Seed YAML must define at least one route, driver, and vehicle")

    env_keys = {
        driver["phone_env"]
        for driver in drivers
        if driver.get("phone_env")
    }
    if seed_config.get("admin_notification_phone_env"):
        env_keys.add(seed_config["admin_notification_phone_env"])
    resolved_env = {key: os.getenv(key, "") for key in env_keys}
    for key, value in resolved_env.items():
        if not value:
            raise SystemExit(f"Required environment variable {key} is not set")

    for driver in drivers:
        if driver.get("phone_env"):
            driver["phone"] = normalize_phone(resolved_env[driver["phone_env"]])
        else:
            driver["phone"] = normalize_phone(driver["phone"])

    admin_phone = normalize_phone(resolved_env[seed_config["admin_notification_phone_env"]])
    drivers_by_code = {driver["driver_code"]: driver for driver in drivers}
    vehicles_by_code = {vehicle["vehicle_code"]: vehicle for vehicle in vehicles}
    for route in routes:
        driver = drivers_by_code.get(route.get("driver_code"))
        if driver is None or driver.get("vehicle_code") not in vehicles_by_code:
            raise SystemExit(f"Route {route.get('route_id')} must reference a configured driver and vehicle")
        if int(route["frequency_minutes"]) < 1:
            raise SystemExit(f"Route {route.get('route_id')} needs a positive frequency_minutes")
        start_time = datetime_time.fromisoformat(route["service_start_time"])
        end_time = datetime_time.fromisoformat(route["service_end_time"])
        if start_time > end_time:
            raise SystemExit(f"Route {route.get('route_id')} start time must be before end time")

    conn = psycopg2.connect(DATABASE_URL, connect_timeout=10)
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM public.schema_migrations WHERE version='002_configured_operational_defaults'")
                if cur.fetchone() is None:
                    raise RuntimeError("Apply migrations 001 and 002 first")
                cur.execute("SELECT schema_name FROM information_schema.schemata WHERE schema_name LIKE %s ORDER BY schema_name DESC LIMIT 1", (BACKUP_SCHEMA_PATTERN,))
                backup = cur.fetchone()
                if not backup:
                    raise RuntimeError("No verified metrooffice_backup_* schema exists; refusing to clear data")

                cur.execute("""
                    TRUNCATE TABLE
                        public.notification_outbox,
                        public.bookings,
                        public.service_seats,
                        public.route_services,
                        public.admin_notification_recipients,
                        public.customers,
                        public.routes,
                        public.drivers,
                        public.vehicles
                    RESTART IDENTITY CASCADE
                """)
                execute_values(cur, """
                    INSERT INTO public.vehicles
                        (vehicle_code, vehicle_type, vehicle_number, total_seats, is_active, created_at, updated_at)
                    VALUES %s
                """, [
                    (vehicle["vehicle_code"], vehicle["vehicle_type"], vehicle["vehicle_number"], int(vehicle["total_seats"]), bool(vehicle.get("is_active", seed_config["active_flag"])))
                    for vehicle in vehicles
                ], template="(%s,%s,%s,%s,%s,now(),now())")
                execute_values(cur, """
                    INSERT INTO public.drivers
                        (driver_code, driver_name, phone_number, vehicle_id, is_active, total_rides,
                         created_at, updated_at, vehicle_type, vehicle_number)
                    VALUES %s
                """, [
                    (driver["driver_code"], driver["name"], driver["phone"], driver["vehicle_code"], bool(driver.get("is_active", seed_config["active_flag"])))
                    for driver in drivers
                ], template="(%s,%s,%s,(SELECT id FROM public.vehicles WHERE vehicle_code=%s),%s,0,now(),now(),NULL,NULL)")
                execute_values(cur, """
                    INSERT INTO public.routes
                        (route_id, name, short_name, price, cash_price, online_price, active,
                         total_seats, service_start_time, service_end_time, frequency_minutes,
                         service_times, created_at, updated_at)
                    VALUES %s
                """, [
                    (route["route_id"], route["name"], route["short_name"],
                     route["cash_price"], route["cash_price"], route["online_price"], bool(route.get("active", seed_config["active_flag"])),
                     int(route["total_seats"]), route["service_start_time"], route["service_end_time"],
                     int(route["frequency_minutes"]), "[]")
                    for route in routes
                ], template="(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,now(),now())")
                service_count_expected = 0
                seats_expected = 0
                for route in routes:
                    start_time = datetime_time.fromisoformat(route["service_start_time"])
                    end_time = datetime_time.fromisoformat(route["service_end_time"])
                    start_minutes = start_time.hour * 60 + start_time.minute
                    end_minutes = end_time.hour * 60 + end_time.minute
                    count = max(0, (end_minutes - start_minutes) // int(route["frequency_minutes"]) + 1)
                    if not route.get("active", seed_config["active_flag"]):
                        count = 0
                    service_count_expected += count
                    seats_expected += count * int(route["total_seats"])
                    cur.execute("""
                    INSERT INTO public.route_services
                        (route_id, service_date, service_time, status, capacity, driver_id, vehicle_id, created_at, updated_at)
                          SELECT r.route_id, %s::date, departures.departure::time, %s, r.total_seats,
                           d.id, v.id, now(), now()
                    FROM public.routes r
                    JOIN LATERAL generate_series(
                        (%s::date + r.service_start_time)::timestamp,
                        (%s::date + r.service_end_time)::timestamp,
                        make_interval(mins => r.frequency_minutes)
                    ) AS departures(departure) ON TRUE
                    JOIN public.drivers d ON d.driver_code = %s
                    JOIN public.vehicles v ON v.id = d.vehicle_id
                    WHERE r.route_id = %s AND r.active = %s
                    """, (service_date, seed_config["service_status"], service_date, service_date, route["driver_code"], route["route_id"], bool(route.get("active", seed_config["active_flag"]))))
                cur.execute("""
                    INSERT INTO public.service_seats (route_service_id, seat_number, status, updated_at)
                    SELECT rs.id, seat_no, %s, now()
                    FROM public.route_services rs
                    CROSS JOIN LATERAL generate_series(1, rs.capacity) AS seat_no
                    WHERE rs.service_date=%s
                """, (seed_config["available_seat_status"], service_date))
                cur.execute("""
                    INSERT INTO public.admin_notification_recipients (phone_number, display_name, is_active)
                    VALUES (%s, %s, %s)
                """, (admin_phone, seed_config["admin_notification_display_name"], seed_config["active_flag"]))

                cur.execute("SELECT COUNT(*) FROM public.routes")
                routes = cur.fetchone()[0]
                cur.execute("SELECT COUNT(*) FROM public.drivers")
                drivers = cur.fetchone()[0]
                cur.execute("SELECT COUNT(*) FROM public.vehicles")
                vehicles = cur.fetchone()[0]
                cur.execute("SELECT COUNT(*) FROM public.route_services WHERE service_date=%s", (service_date,))
                services = cur.fetchone()[0]
                cur.execute("SELECT COUNT(*) FROM public.service_seats")
                seats = cur.fetchone()[0]
                if (routes, drivers, vehicles, services, seats) != (
                    len(seed_config["routes"]), len(seed_config["drivers"]),
                    len(seed_config["vehicles"]), service_count_expected, seats_expected,
                ):
                    raise RuntimeError("Seed verification failed; transaction rolled back")
                print({"backup_schema": backup[0], "routes": routes, "drivers": drivers,
                       "vehicles": vehicles, "today_services": services, "available_seats": seats,
                       "admin_notification_recipient_count": 1,
                       "service_date": service_date.isoformat()})
    finally:
        conn.close()


if __name__ == "__main__":
    main()
