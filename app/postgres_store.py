"""PostgreSQL-backed operational repository.

This repository is enabled only after migration 001 is applied and
BOOKING_STORAGE=postgres is explicitly configured.
"""
from datetime import date, datetime, time
from typing import Dict, List, Optional

from psycopg2.extras import RealDictCursor, execute_values

from .db import connection
from .bookings import is_service_upcoming, normalize_phone_number


def _route(row: dict) -> dict:
    times = row.get("service_times") or []
    start = row.get("service_start_time")
    end = row.get("service_end_time")
    capacity = row.get("total_seats")
    if start is None or end is None or capacity is None:
        raise RuntimeError(f"Route {row.get('route_id')} is missing schedule/capacity configuration")
    return {
        "route_id": row["route_id"],
        "id": row["route_id"],
        "name": row["name"],
        "short_name": row["short_name"],
        "price": float(row.get("cash_price") if row.get("cash_price") is not None else row["price"]),
        "cash_price": float(row.get("cash_price") if row.get("cash_price") is not None else row["price"]),
        "online_price": float(row.get("online_price") if row.get("online_price") is not None else row["price"]),
        "total_seats": int(capacity),
        "service_start_time": start.strftime("%H:%M"),
        "service_end_time": end.strftime("%H:%M"),
        "frequency_minutes": row.get("frequency_minutes"),
        "service_times": [str(value)[:5] for value in times],
        "active": bool(row.get("active", True)),
    }


def get_routes() -> List[Dict]:
    with connection() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("SELECT * FROM public.routes WHERE active = TRUE ORDER BY route_id")
        return [_route(dict(row)) for row in cur.fetchall()]


def get_route(route_id: str) -> Optional[Dict]:
    with connection() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("SELECT * FROM public.routes WHERE route_id = %s", (str(route_id),))
        row = cur.fetchone()
        return _route(dict(row)) if row else None


def save_routes(routes: List[Dict]) -> None:
    """Upsert route configuration and deactivate removed/disabled routes."""
    active_ids = []
    with connection() as conn, conn.cursor() as cur:
        for route in routes:
            route_id = str(route.get("route_id") or route.get("id") or "").strip()
            if not route_id:
                continue
            active_ids.append(route_id)
            start = route.get("service_start_time", "07:00")
            end = route.get("service_end_time", "21:00")
            cash = float(route.get("cash_price", route.get("price", 0)) or 0)
            online = float(route.get("online_price", cash) or 0)
            times = route.get("service_times") or []
            import json
            cur.execute("""
                INSERT INTO public.routes
                    (route_id, name, short_name, price, cash_price, online_price, active,
                     total_seats, service_start_time, service_end_time, frequency_minutes,
                     service_times, created_at, updated_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,now(),now())
                ON CONFLICT (route_id) DO UPDATE SET
                    name=EXCLUDED.name, short_name=EXCLUDED.short_name,
                    price=EXCLUDED.price, cash_price=EXCLUDED.cash_price,
                    online_price=EXCLUDED.online_price, active=EXCLUDED.active,
                    total_seats=EXCLUDED.total_seats,
                    service_start_time=EXCLUDED.service_start_time,
                    service_end_time=EXCLUDED.service_end_time,
                    frequency_minutes=EXCLUDED.frequency_minutes,
                    service_times=EXCLUDED.service_times, updated_at=now()
            """, (route_id, route.get("name") or route_id,
                  route.get("short_name") or route.get("name") or route_id,
                  cash, cash, online, bool(route.get("active", True)),
                  int(route.get("total_seats", 4)), start, end,
                  route.get("frequency_minutes"), json.dumps(times)))
            cur.execute("UPDATE public.route_services SET capacity=%s, updated_at=now() WHERE route_id=%s", (int(route.get("total_seats", 4)), route_id))
        if active_ids:
            cur.execute("UPDATE public.routes SET active=FALSE, updated_at=now() WHERE NOT (route_id = ANY(%s))", (active_ids,))
        else:
            cur.execute("UPDATE public.routes SET active=FALSE, updated_at=now()")


def _service_query(where_sql: str) -> str:
    return f"""
        SELECT rs.id, rs.route_id, rs.service_date, rs.service_time, rs.status,
               rs.capacity, rs.driver_id, rs.vehicle_id, rs.last_driver_reminder_at,
               rs.preride_notification_sent_at,
               r.name, r.short_name, r.cash_price, r.online_price, r.price,
               d.driver_code, d.driver_name, d.phone_number AS driver_phone,
               v.vehicle_code, v.vehicle_type, v.vehicle_number, v.total_seats AS vehicle_seats,
               COUNT(b.id) FILTER (WHERE b.status = 'booked') AS booked_count,
               COALESCE(SUM(b.amount) FILTER (WHERE b.status = 'booked' AND b.payment_status = 'cash_due'), 0) AS cash_due,
               COALESCE(SUM(b.amount) FILTER (WHERE b.status = 'booked' AND b.payment_status = 'cash_collected'), 0) AS cash_collected,
               COALESCE(SUM(b.amount) FILTER (WHERE b.status = 'booked' AND b.payment_status = 'paid_online'), 0) AS paid_online,
               COUNT(DISTINCT b.phone_number) FILTER (WHERE b.status = 'booked') AS passenger_count
        FROM public.route_services rs
        JOIN public.routes r ON r.route_id = rs.route_id
        LEFT JOIN public.drivers d ON d.id = rs.driver_id
        LEFT JOIN public.vehicles v ON v.id = rs.vehicle_id
        LEFT JOIN public.bookings b ON b.route_service_id = rs.id
        {where_sql}
        GROUP BY rs.id, r.route_id, d.id, v.id
    """


def _service(row: dict) -> dict:
    return {
        "id": row["id"],
        "service_id": row["id"],
        "route_id": row["route_id"],
        "service_date": row["service_date"],
        "service_time": row["service_time"],
        "status": row["status"],
        "capacity": row["capacity"],
        "driver_id": row.get("driver_code"),
        "driver_name": row.get("driver_name"),
        "driver_phone": row.get("driver_phone"),
        "vehicle_id": row.get("vehicle_code"),
        "vehicle_type": row.get("vehicle_type"),
        "vehicle_number": row.get("vehicle_number"),
        "short_name": row["short_name"],
        "name": row["name"],
        "price": float(row.get("cash_price") if row.get("cash_price") is not None else row["price"]),
        "cash_price": float(row.get("cash_price") if row.get("cash_price") is not None else row["price"]),
        "online_price": float(row.get("online_price") if row.get("online_price") is not None else row["price"]),
        "last_driver_reminder_at": row.get("last_driver_reminder_at"),
        "preride_notification_sent_at": row.get("preride_notification_sent_at"),
        "booked_count": int(row.get("booked_count") or 0),
        "cash_due": float(row.get("cash_due") or 0),
        "cash_collected": float(row.get("cash_collected") or 0),
        "paid_online": float(row.get("paid_online") or 0),
        "passenger_count": int(row.get("passenger_count") or 0),
    }


def get_service(service_id: int) -> Optional[Dict]:
    with connection() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(_service_query("WHERE rs.id = %s"), (service_id,))
        row = cur.fetchone()
        return _service(dict(row)) if row else None


def list_services_for_date(target_date: date) -> List[Dict]:
    query = _service_query("WHERE rs.service_date = %s") + " ORDER BY rs.service_time, r.short_name"
    with connection() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(query, (target_date,))
        return [_service(dict(row)) for row in cur.fetchall()]


def get_route_services(route_id: str, target_date: Optional[date] = None) -> List[Dict]:
    target_date = target_date or date.today()
    return [s for s in list_services_for_date(target_date) if str(s["route_id"]) == str(route_id) and s["status"] == "active" and is_service_upcoming(s["service_date"], s["service_time"])]


def save_customer(phone_number: str, customer_name: Optional[str] = None) -> None:
    phone = normalize_phone_number(phone_number)
    with connection() as conn, conn.cursor() as cur:
        cur.execute("""
            INSERT INTO public.customers (phone_number, customer_name, last_seen, created_at)
            VALUES (%s, %s, now(), now())
            ON CONFLICT (phone_number) DO UPDATE
            SET customer_name = COALESCE(EXCLUDED.customer_name, public.customers.customer_name),
                last_seen = now()
        """, (phone, customer_name))


def seed_services_for_date(target_date: date, routes: List[Dict], time_provider) -> None:
    with connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, vehicle_id FROM public.drivers WHERE is_active=TRUE AND vehicle_id IS NOT NULL ORDER BY id")
        fleet = cur.fetchall()
        active_routes = [route for route in routes if route.get("active", True)]
        for route_index, route in enumerate(active_routes):
            route_id = route["route_id"]
            assigned_driver, assigned_vehicle = fleet[route_index % len(fleet)] if fleet else (None, None)
            for departure in time_provider(route):
                cur.execute("""
                    INSERT INTO public.route_services
                        (route_id, service_date, service_time, status, capacity, driver_id, vehicle_id)
                    VALUES (%s, %s, %s, 'active', %s, %s, %s)
                    ON CONFLICT (route_id, service_date, service_time) DO UPDATE
                    SET capacity=EXCLUDED.capacity,
                        driver_id=COALESCE(route_services.driver_id, EXCLUDED.driver_id),
                        vehicle_id=COALESCE(route_services.vehicle_id, EXCLUDED.vehicle_id),
                        updated_at=now()
                    RETURNING id
                """, (route_id, target_date, departure, route["total_seats"], assigned_driver, assigned_vehicle))
                inserted = cur.fetchone()
                if inserted:
                    service_id = inserted[0]
                else:
                    cur.execute("SELECT id FROM public.route_services WHERE route_id=%s AND service_date=%s AND service_time=%s", (route_id, target_date, departure))
                    service_id = cur.fetchone()[0]
                cur.execute("""
                    INSERT INTO public.service_seats (route_service_id, seat_number, status, updated_at)
                    SELECT %s, seat_no, 'available', now()
                    FROM generate_series(1, %s) AS seat_no
                    ON CONFLICT (route_service_id, seat_number) DO NOTHING
                """, (service_id, route["total_seats"]))


def create_route(route: Dict) -> Dict:
    save_routes([*get_routes(), route])
    return get_route(route["route_id"])


def update_route(route_id: str, updates: Dict) -> Dict:
    current = get_route(route_id)
    if current is None:
        raise FileNotFoundError("Route not found")
    allowed = {"name", "short_name", "cash_price", "online_price", "total_seats", "service_start_time", "service_end_time", "frequency_minutes", "service_times"}
    if set(updates) - allowed:
        raise ValueError("Unsupported route field")
    changed = dict(current)
    changed.update(updates)
    if "price" in changed and "cash_price" not in updates:
        changed["cash_price"] = changed["price"]
    if not updates:
        raise ValueError("Provide at least one route setting")
    start = time.fromisoformat(str(changed.get("service_start_time", "07:00")))
    end = time.fromisoformat(str(changed.get("service_end_time", "21:00")))
    if start > end:
        raise ValueError("Service start time must not be after the end time")
    capacity = int(changed.get("total_seats", 4))
    if capacity < 1:
        raise ValueError("Seat capacity must be positive")
    with connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT total_seats FROM public.routes WHERE route_id=%s FOR UPDATE", (str(route_id),))
        if cur.fetchone() is None:
            raise FileNotFoundError("Route not found")
        cur.execute("SELECT COALESCE(MAX(booked_count), 0) FROM (SELECT COUNT(*) AS booked_count FROM public.bookings b JOIN public.route_services rs ON rs.id=b.route_service_id WHERE rs.route_id=%s AND b.status='booked' GROUP BY rs.id) counts", (str(route_id),))
        if capacity < int(cur.fetchone()[0]):
            raise ValueError("Seat capacity cannot be lower than seats already booked")
    changed["route_id"] = str(route_id)
    save_routes([changed if r["route_id"] == str(route_id) else r for r in get_routes()])
    with connection() as conn, conn.cursor() as cur:
        cur.execute("UPDATE public.route_services SET capacity=%s, updated_at=now() WHERE route_id=%s", (capacity, str(route_id)))
        cur.execute("""
            INSERT INTO public.service_seats (route_service_id, seat_number, status, updated_at)
            SELECT rs.id, seat_no, 'available', now()
            FROM public.route_services rs
            CROSS JOIN LATERAL generate_series(1, %s) AS seat_no
            WHERE rs.route_id=%s
            ON CONFLICT (route_service_id, seat_number) DO NOTHING
        """, (capacity, str(route_id)))
    return get_route(route_id)


def add_route_departure(route_id: str, target_date: date, departure: time, route: Dict, capacity: int) -> Dict:
    with connection() as conn, conn.cursor() as cur:
        cur.execute("""
            INSERT INTO public.route_services (route_id, service_date, service_time, status, capacity)
            VALUES (%s, %s, %s, 'active', %s)
            ON CONFLICT (route_id, service_date, service_time) DO UPDATE SET updated_at=now()
            RETURNING id
        """, (str(route_id), target_date, departure, capacity))
        service_id = cur.fetchone()[0]
        cur.execute("""
            INSERT INTO public.service_seats (route_service_id, seat_number, status, updated_at)
            SELECT %s, seat_no, 'available', now() FROM generate_series(1, %s) AS seat_no
            ON CONFLICT (route_service_id, seat_number) DO NOTHING
        """, (service_id, capacity))
    return get_service(service_id) or {}


def set_service_status(service_id: int, status: str) -> Dict:
    if status not in {"active", "inactive", "cancelled"}:
        raise ValueError("Status must be active, inactive, or cancelled")
    with connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT service_date, service_time FROM public.route_services WHERE id=%s FOR UPDATE", (service_id,))
        row = cur.fetchone()
        if not row:
            raise FileNotFoundError("Service not found")
        if status == "active" and not is_service_upcoming(row[0], row[1]):
            raise ValueError("Only future rides can be activated")
        cur.execute("UPDATE public.route_services SET status=%s, updated_at=now() WHERE id=%s", (status, service_id))
    return get_service(service_id) or {}


def available_seats(service_id: int) -> List[int]:
    with connection() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT ss.seat_number FROM public.service_seats ss
            JOIN public.route_services rs ON rs.id=ss.route_service_id
            WHERE ss.route_service_id=%s AND ss.status='available' AND rs.status='active'
            ORDER BY ss.seat_number
        """, (service_id,))
        return [row[0] for row in cur.fetchall()]


def _upsert_customer(cur, phone: str, name: Optional[str]) -> None:
    cur.execute("""
        INSERT INTO public.customers (phone_number, customer_name, last_seen, created_at)
        VALUES (%s, %s, now(), now())
        ON CONFLICT (phone_number) DO UPDATE
        SET customer_name=COALESCE(EXCLUDED.customer_name, public.customers.customer_name), last_seen=now()
    """, (phone, name))


def book_seats(service_id: int, seat_count: int, phone_number: str, customer_name: Optional[str], fare_per_seat: Optional[float], payment_method: str):
    phone = normalize_phone_number(phone_number)
    if seat_count < 1 or seat_count > 4:
        return False, [], 0
    pay_status = "paid_online" if payment_method == "online" else "cash_due"
    with connection() as conn, conn.cursor() as cur:
        cur.execute("""
            WITH service AS MATERIALIZED (
                SELECT rs.id, rs.route_id, rs.service_date, rs.service_time,
                       rs.driver_id, rs.vehicle_id,
                       CASE WHEN %s='online' THEN r.online_price ELSE r.cash_price END AS fare
                FROM public.route_services rs
                JOIN public.routes r ON r.route_id=rs.route_id
                WHERE rs.id=%s AND rs.status='active'
                  AND ((rs.service_date + rs.service_time) AT TIME ZONE 'Asia/Kolkata') > now()
                FOR UPDATE OF rs
            ), candidates AS MATERIALIZED (
                SELECT ss.id, ss.seat_number
                FROM public.service_seats ss
                JOIN service s ON s.id=ss.route_service_id
                WHERE ss.status='available'
                ORDER BY ss.seat_number
                LIMIT %s
                FOR UPDATE OF ss SKIP LOCKED
            ), enough AS MATERIALIZED (
                SELECT COUNT(*)=%s AS ok FROM candidates
            ), customer AS (
                INSERT INTO public.customers (phone_number, customer_name, last_seen, created_at)
                SELECT %s, %s, now(), now() FROM enough WHERE ok
                ON CONFLICT (phone_number) DO UPDATE
                SET customer_name=COALESCE(EXCLUDED.customer_name, public.customers.customer_name),
                    last_seen=now()
                RETURNING phone_number
            ), claimed AS (
                UPDATE public.service_seats ss
                SET status='booked', updated_at=now()
                FROM candidates c, enough e
                WHERE e.ok AND ss.id=c.id
                RETURNING ss.seat_number
            ), driver_choice AS MATERIALIZED (
                SELECT d.id, d.vehicle_id
                FROM public.drivers d
                JOIN public.vehicles v ON v.id=d.vehicle_id
                WHERE d.is_active=TRUE AND v.is_active=TRUE
                  AND EXISTS (SELECT 1 FROM claimed)
                ORDER BY d.total_rides, d.id
                LIMIT 1
            ), assigned_service AS (
                UPDATE public.route_services rs
                SET driver_id=COALESCE(rs.driver_id, dc.id),
                    vehicle_id=COALESCE(rs.vehicle_id, dc.vehicle_id),
                    updated_at=now()
                FROM service s
                LEFT JOIN driver_choice dc ON TRUE
                WHERE rs.id=s.id
                RETURNING rs.id, rs.driver_id
            ), inserted AS (
                INSERT INTO public.bookings
                    (route_id, route_service_id, service_date, service_time, seat_number,
                     phone_number, customer_name, amount, status, payment_ref, booked_at,
                     driver_id, payment_method, payment_status, updated_at)
                SELECT s.route_id, s.id, s.service_date, s.service_time, c.seat_number,
                       customer.phone_number, %s,
                       COALESCE(%s::numeric, s.fare), 'booked', NULL, now(),
                       assigned_service.driver_id, %s, %s, now()
                FROM claimed c
                CROSS JOIN service s
                CROSS JOIN customer
                CROSS JOIN assigned_service
                RETURNING seat_number, amount
            )
            SELECT seat_number, amount FROM inserted ORDER BY seat_number
        """, (
            payment_method, service_id, seat_count, seat_count, phone, customer_name,
            customer_name, fare_per_seat, payment_method, pay_status,
        ))
        rows = cur.fetchall()
        if len(rows) != seat_count:
            return False, [], 0
        seats = [int(row[0]) for row in rows]
        total_amount = sum(float(row[1]) for row in rows)
        return True, seats, total_amount


def get_service_manifest(service_id: int) -> Optional[Dict]:
    service = get_service(service_id)
    if not service:
        return None
    with connection() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("""
            SELECT seat_number, phone_number, customer_name, amount, payment_method, payment_status
            FROM public.bookings WHERE route_service_id=%s AND status='booked' ORDER BY seat_number
        """, (service_id,))
        passengers = [dict(row) for row in cur.fetchall()]
    for passenger in passengers:
        passenger["amount"] = float(passenger["amount"] or 0)
        passenger["customer_name"] = passenger["customer_name"] or "Passenger"
    return {
        "service": service,
        "passengers": passengers,
        "cash_due": sum(p["amount"] for p in passengers if p["payment_status"] == "cash_due"),
        "cash_collected": sum(p["amount"] for p in passengers if p["payment_status"] == "cash_collected"),
        "paid_online": sum(p["amount"] for p in passengers if p["payment_status"] == "paid_online"),
    }


def update_booking_passenger_details(service_id: int, seat_numbers: list[int], original_phone: str, new_phone: str, new_name: Optional[str] = None) -> bool:
    if not seat_numbers:
        return False
    old_phone, phone = normalize_phone_number(original_phone), normalize_phone_number(new_phone)
    with connection() as conn, conn.cursor() as cur:
        cur.execute("UPDATE public.bookings SET phone_number=%s, customer_name=COALESCE(%s, customer_name), updated_at=now() WHERE route_service_id=%s AND seat_number=ANY(%s) AND phone_number=%s AND status='booked'", (phone, new_name, service_id, seat_numbers, old_phone))
        changed = cur.rowcount > 0
        if changed:
            _upsert_customer(cur, phone, new_name)
        return changed


def mark_preride_notification_sent(service_id: int, sent_at: str) -> bool:
    with connection() as conn, conn.cursor() as cur:
        cur.execute("UPDATE public.route_services SET preride_notification_sent_at=%s, updated_at=now() WHERE id=%s", (sent_at, service_id))
        return cur.rowcount > 0


def update_service(service_id: int, updates: Dict) -> Dict:
    allowed = {"service_date", "service_time", "price", "cash_price", "online_price", "driver_id", "driver_name", "driver_phone", "vehicle_id"}
    if set(updates) - allowed:
        raise ValueError("Unsupported service field")
    with connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT route_id, service_date, service_time, capacity FROM public.route_services WHERE id=%s FOR UPDATE", (service_id,))
        row = cur.fetchone()
        if not row:
            raise FileNotFoundError("Service not found")
        route_id = row[0]
        new_date = date.fromisoformat(str(updates.get("service_date", row[1])))
        new_time = time.fromisoformat(str(updates.get("service_time", row[2])))
        if not is_service_upcoming(new_date, new_time):
            raise ValueError("Ride must be scheduled in the future")
        cur.execute("SELECT 1 FROM public.route_services WHERE route_id=%s AND service_date=%s AND service_time=%s AND status='active' AND id<>%s", (route_id, new_date, new_time, service_id))
        if cur.fetchone():
            raise ValueError("Another active ride already uses this route and departure time")
        capacity = int(updates.get("capacity", row[3]))
        cur.execute("SELECT COUNT(*) FROM public.bookings WHERE route_service_id=%s AND status='booked'", (service_id,))
        if capacity < cur.fetchone()[0]:
            raise ValueError("Capacity cannot be lower than seats already booked")
        fields, params = [], []
        if "service_date" in updates:
            fields.append("service_date=%s"); params.append(new_date)
        if "service_time" in updates:
            fields.append("service_time=%s"); params.append(new_time)
        if "capacity" in updates:
            fields.append("capacity=%s"); params.append(capacity)
        if "cash_price" in updates or "price" in updates:
            cash = float(updates.get("cash_price", updates.get("price")))
            if cash < 0: raise ValueError("Fare cannot be negative")
            cur.execute("UPDATE public.routes SET cash_price=%s, price=%s, updated_at=now() WHERE route_id=%s", (cash, cash, route_id))
        if "online_price" in updates:
            online = float(updates["online_price"])
            if online < 0: raise ValueError("Fare cannot be negative")
            cur.execute("UPDATE public.routes SET online_price=%s, updated_at=now() WHERE route_id=%s", (online, route_id))
        if "driver_id" in updates:
            if updates["driver_id"] in (None, ""):
                fields.extend(["driver_id=NULL", "vehicle_id=NULL"])
            else:
                cur.execute("SELECT id, vehicle_id FROM public.drivers WHERE driver_code=%s OR id::text=%s LIMIT 1", (str(updates["driver_id"]), str(updates["driver_id"])))
                driver = cur.fetchone()
                if not driver:
                    raise ValueError("Assigned driver was not found")
                fields.extend(["driver_id=%s", "vehicle_id=%s"])
                params.extend([driver[0], driver[1]])
        elif "driver_phone" in updates or "driver_name" in updates:
            phone = normalize_phone_number(str(updates.get("driver_phone") or ""))
            name = str(updates.get("driver_name") or "").strip()
            if not phone and not name:
                fields.extend(["driver_id=NULL", "vehicle_id=NULL"])
            else:
                cur.execute("SELECT id, vehicle_id FROM public.drivers WHERE (%s <> '' AND phone_number=%s) OR (%s = '' AND driver_name=%s) ORDER BY id LIMIT 1", (phone, phone, phone, name))
                driver = cur.fetchone()
                if not driver:
                    raise ValueError("No registered driver matches the supplied name/phone")
                fields.extend(["driver_id=%s", "vehicle_id=%s"])
                params.extend([driver[0], driver[1]])
        if "vehicle_id" in updates:
            fields.append("vehicle_id=(SELECT id FROM public.vehicles WHERE vehicle_code=%s OR id::text=%s LIMIT 1)")
            params.extend([str(updates["vehicle_id"]), str(updates["vehicle_id"])])
        if fields:
            fields.append("updated_at=now()")
            params.append(service_id)
            cur.execute(f"UPDATE public.route_services SET {', '.join(fields)} WHERE id=%s", params)
        cur.execute("INSERT INTO public.service_seats (route_service_id, seat_number, status, updated_at) SELECT %s, n, 'available', now() FROM generate_series(1,%s) n ON CONFLICT (route_service_id, seat_number) DO NOTHING", (service_id, capacity))
    return get_service(service_id) or {}


def cancel_service(service_id: int):
    with connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT status FROM public.route_services WHERE id=%s FOR UPDATE", (service_id,))
        if not cur.fetchone():
            raise FileNotFoundError("Service not found")
        cur.execute("SELECT DISTINCT phone_number FROM public.bookings WHERE route_service_id=%s AND status='booked' AND phone_number IS NOT NULL ORDER BY phone_number", (service_id,))
        recipients = [row[0] for row in cur.fetchall()]
        cur.execute("UPDATE public.route_services SET status='cancelled', updated_at=now() WHERE id=%s", (service_id,))
        cur.execute("UPDATE public.bookings SET status='cancelled', updated_at=now() WHERE route_service_id=%s AND status='booked'", (service_id,))
        cur.execute("UPDATE public.service_seats SET status='available', updated_at=now() WHERE route_service_id=%s", (service_id,))
    return get_service(service_id) or {}, recipients


def mark_cash_collected(service_id: int, seat_number: int) -> bool:
    with connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT payment_method, payment_status FROM public.bookings WHERE route_service_id=%s AND seat_number=%s AND status='booked' FOR UPDATE", (service_id, seat_number))
        row = cur.fetchone()
        if not row:
            return False
        if row[0] != "cash":
            raise ValueError("Only cash bookings can be marked collected")
        if row[1] == "cash_collected":
            return True
        cur.execute("UPDATE public.bookings SET payment_status='cash_collected', updated_at=now() WHERE route_service_id=%s AND seat_number=%s", (service_id, seat_number))
        return True


def get_booking_history(phone_number: str, limit: int = 10) -> List[Dict]:
    phone = normalize_phone_number(phone_number)
    with connection() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("""
            SELECT b.id AS booking_id, b.route_service_id AS service_id, b.route_id,
                   b.service_date, b.service_time, b.seat_number, b.customer_name,
                   b.phone_number, b.amount, b.payment_method, b.payment_status,
                   b.status, b.booked_at, r.short_name AS route
            FROM public.bookings b
            JOIN public.routes r ON r.route_id=b.route_id
            WHERE b.phone_number=%s
            ORDER BY b.service_date DESC, b.service_time DESC, b.id DESC
            LIMIT %s
        """, (phone, max(1, min(int(limit), 100))))
        return [dict(row) for row in cur.fetchall()]


def get_customer_stats(phone_number: str) -> Optional[Dict]:
    phone = normalize_phone_number(phone_number)
    with connection() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT COUNT(*), COALESCE(SUM(amount),0), MAX(booked_at)
            FROM public.bookings WHERE phone_number=%s AND status='booked'
        """, (phone,))
        total, spent, last = cur.fetchone()
        if not total:
            return None
        return {"total_bookings": total, "total_spent": float(spent), "last_booking": last.isoformat() if last else None}


def get_admin_notification_phones() -> List[str]:
    with connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT phone_number FROM public.admin_notification_recipients WHERE is_active=TRUE ORDER BY phone_number")
        return [row[0] for row in cur.fetchall()]


def get_all_drivers() -> List[Dict]:
    with connection() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("SELECT d.*, v.vehicle_code, v.vehicle_number, v.vehicle_type AS assigned_vehicle_type, v.total_seats FROM public.drivers d LEFT JOIN public.vehicles v ON v.id=d.vehicle_id ORDER BY d.id")
        rows = cur.fetchall()
    return [_driver(dict(row)) for row in rows]


def _driver(row: dict) -> dict:
    return {"driver_id": row.get("driver_code") or str(row["id"]), "name": row.get("driver_name"), "phone": row.get("phone_number"), "vehicle_id": row.get("vehicle_code"), "is_active": row.get("is_active", True), "total_rides": row.get("total_rides", 0), "created_at": row.get("created_at")}


def get_driver(driver_id: str) -> Optional[Dict]:
    with connection() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("SELECT d.*, v.vehicle_code FROM public.drivers d LEFT JOIN public.vehicles v ON v.id=d.vehicle_id WHERE d.driver_code=%s OR d.id::text=%s LIMIT 1", (str(driver_id), str(driver_id)))
        row = cur.fetchone()
        return _driver(dict(row)) if row else None


def add_driver(driver_id: str, name: str, phone: str, vehicle_id: Optional[str] = None) -> Dict:
    with connection() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO public.drivers (driver_code, driver_name, phone_number, vehicle_type, vehicle_number, is_active, total_rides, created_at, updated_at) VALUES (%s,%s,%s,NULL,NULL,TRUE,0,now(),now()) RETURNING id", (driver_id, name, normalize_phone_number(phone)))
        driver_pk = cur.fetchone()[0]
        if vehicle_id:
            cur.execute("UPDATE public.drivers SET vehicle_id=(SELECT id FROM public.vehicles WHERE vehicle_code=%s OR id::text=%s LIMIT 1) WHERE id=%s", (str(vehicle_id), str(vehicle_id), driver_pk))
    return get_driver(driver_id) or {}


def update_driver(driver_id: str, **updates) -> Optional[Dict]:
    fields, values = [], []
    mapping = {"name": "driver_name", "phone": "phone_number", "is_active": "is_active", "total_rides": "total_rides"}
    for key, value in updates.items():
        if key == "vehicle_id":
            fields.append("vehicle_id=(SELECT id FROM public.vehicles WHERE vehicle_code=%s OR id::text=%s LIMIT 1)")
            values.extend([str(value), str(value)])
        elif key in mapping:
            fields.append(f"{mapping[key]}=%s")
            values.append(normalize_phone_number(value) if key == "phone" else value)
        else:
            raise ValueError(f"Unsupported driver field: {key}")
    if not fields:
        return get_driver(driver_id)
    fields.append("updated_at=now()")
    values.extend([str(driver_id), str(driver_id)])
    with connection() as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE public.drivers SET {', '.join(fields)} WHERE driver_code=%s OR id::text=%s", values)
        if not cur.rowcount:
            raise ValueError(f"Driver {driver_id} not found")
    return get_driver(driver_id)


def get_all_vehicles() -> List[Dict]:
    with connection() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("SELECT v.*, d.driver_code FROM public.vehicles v LEFT JOIN public.drivers d ON d.vehicle_id=v.id ORDER BY v.id")
        rows = cur.fetchall()
    return [_vehicle(dict(row)) for row in rows]


def _vehicle(row: dict) -> dict:
    return {"vehicle_id": row.get("vehicle_code") or str(row["id"]), "number_plate": row.get("vehicle_number"), "vehicle_type": row.get("vehicle_type"), "total_seats": row.get("total_seats"), "is_active": row.get("is_active", True), "current_driver_id": row.get("driver_code"), "total_trips": row.get("total_trips", 0), "created_at": row.get("created_at")}


def get_vehicle(vehicle_id: str) -> Optional[Dict]:
    with connection() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("SELECT v.*, d.driver_code FROM public.vehicles v LEFT JOIN public.drivers d ON d.vehicle_id=v.id WHERE v.vehicle_code=%s OR v.id::text=%s LIMIT 1", (str(vehicle_id), str(vehicle_id)))
        row = cur.fetchone()
        return _vehicle(dict(row)) if row else None


def add_vehicle(vehicle_id: str, number_plate: str, vehicle_type: str, total_seats: int) -> Dict:
    with connection() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO public.vehicles (vehicle_code, vehicle_number, vehicle_type, total_seats, is_active, created_at, updated_at) VALUES (%s,%s,%s,%s,TRUE,now(),now())", (vehicle_id, number_plate.upper(), vehicle_type, total_seats))
    return get_vehicle(vehicle_id) or {}


def update_vehicle(vehicle_id: str, **updates) -> Optional[Dict]:
    mapping = {"number_plate": "vehicle_number", "vehicle_type": "vehicle_type", "total_seats": "total_seats", "is_active": "is_active", "total_trips": "total_trips"}
    fields, values = [], []
    for key, value in updates.items():
        if key not in mapping:
            raise ValueError(f"Unsupported vehicle field: {key}")
        fields.append(f"{mapping[key]}=%s")
        values.append(value.upper() if key == "number_plate" else value)
    if not fields:
        return get_vehicle(vehicle_id)
    fields.append("updated_at=now()")
    values.extend([str(vehicle_id), str(vehicle_id)])
    with connection() as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE public.vehicles SET {', '.join(fields)} WHERE vehicle_code=%s OR id::text=%s", values)
        if not cur.rowcount:
            raise ValueError(f"Vehicle {vehicle_id} not found")
    return get_vehicle(vehicle_id)


def assign_vehicle_to_driver(driver_id: str, vehicle_id: str) -> Dict:
    result = update_driver(driver_id, vehicle_id=vehicle_id)
    if result is None:
        raise ValueError(f"Driver {driver_id} not found")
    return result


def get_best_available_driver() -> Optional[Dict]:
    with connection() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("SELECT d.*, v.vehicle_code FROM public.drivers d JOIN public.vehicles v ON v.id=d.vehicle_id WHERE d.is_active AND v.is_active ORDER BY d.total_rides, d.id LIMIT 1")
        row = cur.fetchone()
        return _driver(dict(row)) if row else None
