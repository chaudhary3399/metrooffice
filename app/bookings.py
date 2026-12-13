"""File-backed route, service, and booking store.

This project intentionally avoids a database dependency. Route definitions live in YAML,
while service seat availability and bookings are stored in JSON under the app data folder.
The file lock ensures two users cannot reserve the same seat at the same time.
"""
import hashlib
import json
import logging
import os
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from pathlib import Path
from threading import Event, Lock, Thread, get_ident
from time import sleep
from typing import Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo
import fcntl
import yaml

from .config import BOOKING_STORAGE, DATA_DIR, ROUTES_FILE, SEAT_DIR, BOOKINGS_FILE, CUSTOMERS_FILE, SERVICE_END_HOUR, SERVICE_START_HOUR, ONLINE_DISCOUNT_PERCENT, ONLINE_FARE_RUPEES
from .data_model import (
    BookingRecord,
    ServiceState,
    CustomerRecord,
    DEFAULT_ROUTES,
    DEFAULT_SERVICE_HOURS,
    DEFAULT_DRIVERS,
    DEFAULT_CONFIG,
)
from .whatsapp import send_text
from .git_utils import commit_routes_change
from .drivers import get_best_available_driver

logger = logging.getLogger(__name__)
BUSINESS_TIMEZONE = ZoneInfo("Asia/Kolkata")

_driver_reminder_thread: Optional[Thread] = None
_driver_reminder_stop_event: Optional[Event] = None
_customer_store_lock = Lock()


def local_now() -> datetime:
    return datetime.now(BUSINESS_TIMEZONE)


def local_today() -> date:
    return local_now().date()


def is_service_upcoming(service_date: date, service_time: time, now: Optional[datetime] = None) -> bool:
    current = now or local_now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=BUSINESS_TIMEZONE)
    departure = datetime.combine(service_date, service_time, tzinfo=BUSINESS_TIMEZONE)
    return departure > current.astimezone(BUSINESS_TIMEZONE)


def _ensure_data_dir() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SEAT_DIR.mkdir(parents=True, exist_ok=True)


def _read_json(path: Path, default):
    if not path.exists():
        return default
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (json.JSONDecodeError, OSError):
        return default


def _write_json_atomic(path: Path, payload) -> None:
    _ensure_data_dir()
    temp_path = path.with_name(f".{path.name}.{os.getpid()}.{get_ident()}.tmp")
    with open(temp_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
    temp_path.replace(path)


def _service_state_path(service_id: int) -> Path:
    return SEAT_DIR / f"service_{service_id}.json"


def _service_lock_path(service_id: int) -> Path:
    return SEAT_DIR / f"service_{service_id}.lock"


@contextmanager
def _service_lock(service_id: int):
    _ensure_data_dir()
    lock_path = _service_lock_path(service_id)
    with open(lock_path, "a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def normalize_phone_number(phone: str) -> str:
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    if not digits:
        return phone or ""
    if len(digits) == 10:
        return f"91{digits}"
    if len(digits) == 11 and digits.startswith("0"):
        return f"91{digits[1:]}"
    if len(digits) > 10 and digits.startswith("91"):
        return digits
    return digits


def _load_default_routes() -> List[Dict]:
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import get_routes as get_postgres_routes
        return get_postgres_routes()
    # Load from routes.yaml (git-persisted source of truth)
    if not ROUTES_FILE.exists():
        routes = DEFAULT_ROUTES
    else:
        with open(ROUTES_FILE, "r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
        routes = data.get("routes", []) if isinstance(data, dict) else []
        if not routes:
            routes = DEFAULT_ROUTES
    normalized = []
    for original in routes:
        if not isinstance(original, dict):
            continue
        route = dict(original)
        route["cash_price"] = route.get("cash_price", route.get("price", 0))
        default_online = ONLINE_FARE_RUPEES or float(route["cash_price"] or 0) * (100 - ONLINE_DISCOUNT_PERCENT) / 100
        route["online_price"] = route.get("online_price", default_online)
        normalized.append(route)
    return normalized


def _save_routes(routes: List[Dict]) -> None:
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import save_routes
        save_routes(routes)
        return
    # Write routes back to routes.yaml (git-persisted)
    output = {"routes": routes}
    temp_path = ROUTES_FILE.with_name(f".{ROUTES_FILE.name}.{os.getpid()}.{get_ident()}.tmp")
    with open(temp_path, "w", encoding="utf-8") as handle:
        yaml.dump(output, handle, default_flow_style=False, sort_keys=False)
    temp_path.replace(ROUTES_FILE)
    # Commit to git for persistence
    commit_routes_change("Update routes via admin API")


def _route_time_bounds(route: Dict) -> tuple[time, time]:
    try:
        start = time.fromisoformat(str(route.get("service_start_time") or "00:00"))
        end = time.fromisoformat(str(route.get("service_end_time") or "23:59"))
    except ValueError:
        start, end = time(0, 0), time(23, 59)
    return start, end


def _time_is_in_route_window(route: Dict, departure: time) -> bool:
    start, end = _route_time_bounds(route)
    return start <= departure <= end


def _service_times_for_route(route: Dict) -> List[time]:
    frequency = route.get("frequency_minutes")
    if frequency not in (None, "", 0, "0"):
        try:
            interval = int(frequency)
        except (TypeError, ValueError) as exc:
            raise ValueError("Departure frequency must be a whole number of minutes") from exc
        if interval < 1 or interval > 1440:
            raise ValueError("Departure frequency must be between 1 and 1440 minutes")
        start, end = _route_time_bounds(route)
        start_minutes = start.hour * 60 + start.minute
        end_minutes = end.hour * 60 + end.minute
        generated = set()
        departure_minutes = start_minutes
        while departure_minutes <= end_minutes:
            generated.add(time(departure_minutes // 60, departure_minutes % 60))
            departure_minutes += interval
        configured_times = route.get("service_times")
        if isinstance(configured_times, list):
            for value in configured_times:
                try:
                    parsed = time.fromisoformat(str(value))
                except ValueError:
                    continue
                if _time_is_in_route_window(route, parsed):
                    generated.add(parsed)
        return sorted(generated)

    configured_times = route.get("service_times")
    if "service_times" in route and isinstance(configured_times, list):
        parsed = set()
        for value in configured_times:
            try:
                parsed.add(time.fromisoformat(str(value)))
            except ValueError:
                continue
        return sorted(value for value in parsed if _time_is_in_route_window(route, value))

    service_entries = route.get("service_hours")
    if isinstance(service_entries, list) and service_entries:
        hours = {
            time(entry["hour"], 0)
            for entry in service_entries
            if isinstance(entry, dict)
            and isinstance(entry.get("hour"), int)
            and 0 <= entry["hour"] <= 23
        }
        if hours:
            return sorted(value for value in hours if _time_is_in_route_window(route, value))

    total_seats = route.get("total_seats")
    if total_seats is None:
        return []
    defaults = [time(entry["hour"], 0) for entry in DEFAULT_SERVICE_HOURS if isinstance(entry, dict) and "hour" in entry]
    if not defaults:
        defaults = [time(hour, 0) for hour in range(SERVICE_START_HOUR, SERVICE_END_HOUR + 1)]
    return sorted(value for value in defaults if _time_is_in_route_window(route, value))


def _service_hours_for_route(route: Dict) -> List[time]:
    return _service_times_for_route(route)


def _service_id_for(route_id: str, service_date: date, service_time: time) -> int:
    key = f"{route_id}|{service_date.isoformat()}|{service_time.strftime('%H:%M:%S')}"
    digest = hashlib.md5(key.encode("utf-8")).hexdigest()
    return int(digest[:12], 16)


def _build_service_snapshot(service_id: int, route_id: str, service_date: date, service_time: time, capacity: int, route_name: str, short_name: str, cash_price: float, online_price: float) -> Dict:
    state = ServiceState(
        id=service_id,
        route_id=route_id,
        service_date=service_date.isoformat(),
        service_time=service_time.strftime("%H:%M:%S"),
        status="active",
        capacity=int(capacity),
        route_name=route_name,
        short_name=short_name,
        price=float(cash_price),
        driver_id=None,
        driver_name=None,
        driver_phone=None,
        last_driver_reminder_at=None,
        bookings=[],
    )
    snapshot = state.to_dict()
    snapshot["cash_price"] = float(cash_price)
    snapshot["online_price"] = float(online_price)
    return snapshot


def _ensure_service_state(
    service_id: int,
    route_id: str,
    service_date: date,
    service_time: time,
    capacity: int,
    route_name: Optional[str] = None,
    short_name: Optional[str] = None,
    price: float = 0,
    online_price: Optional[float] = None,
) -> Dict:
    _ensure_data_dir()
    path = _service_state_path(service_id)
    payload = _read_json(path, None)
    if payload is None:
        payload = _build_service_snapshot(service_id, route_id, service_date, service_time, capacity, route_name or route_id, short_name or route_id, price, online_price if online_price is not None else price)
        _write_json_atomic(path, payload)
        return payload

    payload["route_id"] = route_id
    payload["service_date"] = payload.get("service_date") or service_date.isoformat()
    payload["service_time"] = payload.get("service_time") or service_time.strftime("%H:%M:%S")
    payload["capacity"] = int(payload.get("capacity") or capacity)
    payload["route_name"] = payload.get("route_name") or route_name or route_id
    payload["short_name"] = payload.get("short_name") or short_name or route_id
    payload["price"] = float(payload.get("price") or price)
    payload["cash_price"] = float(payload.get("cash_price", payload.get("price", price)))
    payload["online_price"] = float(payload.get("online_price", online_price if online_price is not None else price))
    payload["status"] = payload.get("status", "active")
    payload["bookings"] = payload.get("bookings", [])
    _write_json_atomic(path, payload)
    return payload


def _load_customer_store() -> Dict:
    data = _read_json(CUSTOMERS_FILE, {})
    if isinstance(data, dict):
        return data
    return {}


def seed_services_for_date(target_date: Optional[date] = None) -> None:
    """Create scheduled service files for a date from the YAML config."""
    target_date = target_date or local_today()
    routes = _load_default_routes()
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import seed_services_for_date as seed_postgres_services
        seed_postgres_services(target_date, routes, _service_hours_for_route)
        return
    for route in routes:
        route_id = route.get("id")
        if not route_id:
            continue
        capacity = route.get("total_seats")
        if capacity is None:
            continue
        route_name = route.get("name") or route_id
        short_name = route.get("short_name") or route_id
        price = route.get("cash_price", route.get("price", 0)) or 0
        online_price = route.get("online_price", price) or 0
        for service_time in _service_hours_for_route(route):
            service_id = _service_id_for(route_id, target_date, service_time)
            _ensure_service_state(service_id, route_id, target_date, service_time, capacity, route_name, short_name, price, online_price)


def seed_today_services() -> None:
    """Create today's route service files from the YAML config."""
    seed_services_for_date(local_today())


def get_routes() -> List[Dict]:
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import get_routes as get_postgres_routes
        return get_postgres_routes()
    routes = _load_default_routes()
    normalized = []
    for route in routes:
        if not isinstance(route, dict):
            continue
        route_id = route.get("route_id") or route.get("id")
        if not route_id:
            continue
        schedule_times = _service_times_for_route(route)
        start_time = route.get("service_start_time") or (schedule_times[0].strftime("%H:%M") if schedule_times else "00:00")
        end_time = route.get("service_end_time") or (schedule_times[-1].strftime("%H:%M") if schedule_times else "23:59")
        normalized.append({
            "route_id": route_id,
            "name": route.get("name") or route.get("short_name") or route_id,
            "short_name": route.get("short_name") or route.get("name") or route_id,
            "price": route.get("cash_price", route.get("price", 0)) or 0,
            "cash_price": route.get("cash_price", route.get("price", 0)) or 0,
            "online_price": route.get("online_price", route.get("price", 0)) or 0,
            "total_seats": route.get("total_seats") or 4,
            "service_start_time": start_time,
            "service_end_time": end_time,
            "frequency_minutes": route.get("frequency_minutes"),
            "service_times": [value.strftime("%H:%M") for value in schedule_times],
        })
    return normalized


def get_route(route_id: str) -> Optional[Dict]:
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import get_route as get_postgres_route
        return get_postgres_route(route_id)
    for route in get_routes():
        if route.get("route_id") == route_id:
            return route
    return None


def get_route_services(route_id: str) -> List[Dict]:
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import get_route_services as get_postgres_route_services
        return get_postgres_route_services(route_id, local_today())
    route = next((item for item in _load_default_routes() if str(item.get("id") or item.get("route_id")) == str(route_id)), None)
    if route is None:
        return []
    allowed_times = set(_service_times_for_route(route))
    services = [
        service for service in list_services_for_date(local_today())
        if str(service["route_id"]) == str(route_id)
    ]
    return [
        service for service in services
        if service["status"] == "active"
        and service["service_time"] in allowed_times
        and is_service_upcoming(service["service_date"], service["service_time"])
    ]


def create_route(route_data: Dict) -> Dict:
    routes = _load_default_routes()
    route_id = str(route_data.get("route_id") or "").strip()
    name = str(route_data.get("name") or "").strip()
    if not route_id or not name:
        raise ValueError("Route ID and route name are required")
    if any(str(route.get("id") or route.get("route_id")) == route_id for route in routes):
        raise ValueError("Route ID already exists")
    route = {
        "id": route_id,
        "name": name,
        "short_name": str(route_data.get("short_name") or name).strip(),
        "total_seats": int(route_data.get("total_seats", 4)),
        "cash_price": float(route_data.get("cash_price", 0)),
        "online_price": float(route_data.get("online_price", 0)),
        "service_start_time": str(route_data.get("service_start_time", "00:00")),
        "service_end_time": str(route_data.get("service_end_time", "23:59")),
        "frequency_minutes": route_data.get("frequency_minutes"),
        "service_times": [],
    }
    if route["total_seats"] < 1:
        raise ValueError("Seat capacity must be positive")
    start, end = _route_time_bounds(route)
    if start > end:
        raise ValueError("Service start time must not be after the end time")
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import create_route as create_postgres_route
        create_postgres_route(route)
    else:
        _save_routes([*routes, route])
    return next(item for item in get_routes() if item["route_id"] == route_id)


def update_route(route_id: str, updates: Dict) -> Dict:
    routes = _load_default_routes()
    route = next((item for item in routes if str(item.get("id") or item.get("route_id")) == str(route_id)), None)
    if route is None:
        raise FileNotFoundError("Route not found")
    allowed = {"name", "short_name", "cash_price", "online_price", "total_seats", "service_start_time", "service_end_time", "frequency_minutes"}
    if set(updates) - allowed:
        raise ValueError("Unsupported route field")
    changed = dict(route)
    for key in ("name", "short_name", "service_start_time", "service_end_time"):
        if key in updates:
            changed[key] = str(updates[key]).strip()
    if "frequency_minutes" in updates:
        raw_frequency = updates["frequency_minutes"]
        if raw_frequency in (None, "", 0, "0"):
            changed.pop("frequency_minutes", None)
        else:
            frequency = int(raw_frequency)
            if frequency < 1 or frequency > 1440:
                raise ValueError("Departure frequency must be between 1 and 1440 minutes")
            changed["frequency_minutes"] = frequency
            changed["service_times"] = []
            changed.pop("service_hours", None)
    for key in ("cash_price", "online_price"):
        if key in updates:
            amount = float(updates[key])
            if amount < 0:
                raise ValueError("Fare cannot be negative")
            changed[key] = amount
    if "total_seats" in updates:
        capacity = int(updates["total_seats"])
        if capacity < 1:
            raise ValueError("Seat capacity must be positive")
        changed["total_seats"] = capacity
    start, end = _route_time_bounds(changed)
    if start > end:
        raise ValueError("Service start time must not be after the end time")
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import update_route as update_postgres_route
        return update_postgres_route(route_id, changed | {"route_id": route_id})
    # Validate the generated recurrence before persisting any route changes.
    generated_times = set(_service_times_for_route(changed))
    requested_capacity = int(changed.get("total_seats") or 4)
    for path in SEAT_DIR.glob("service_*.json"):
        state = _read_json(path, {})
        if str(state.get("route_id")) == str(route_id):
            booked_count = sum(1 for item in state.get("bookings", []) if item.get("status") == "booked")
            if booked_count > requested_capacity:
                raise ValueError("Seat capacity cannot be lower than seats already booked")
    index = routes.index(route)
    routes[index] = changed
    _save_routes(routes)

    cash_price = float(changed.get("cash_price", changed.get("price", 0)))
    online_price = float(changed.get("online_price", changed.get("price", cash_price)))
    _ensure_data_dir()
    for path in SEAT_DIR.glob("service_*.json"):
        state = _read_json(path, {})
        if str(state.get("route_id")) != str(route_id):
            continue
        state["route_name"] = changed.get("name") or route_id
        state["short_name"] = changed.get("short_name") or state["route_name"]
        state["capacity"] = requested_capacity
        state["cash_price"] = cash_price
        state["online_price"] = online_price
        state["price"] = cash_price
        try:
            saved_time = time.fromisoformat(str(state.get("service_time", "00:00")))
        except ValueError:
            saved_time = time(0, 0)
        if state.get("status") == "active" and saved_time not in generated_times:
            state["status"] = "inactive"
        _write_json_atomic(path, state)
    return next(item for item in get_routes() if item["route_id"] == route_id)


def add_route_departure(route_id: str, target_date: date, departure: time) -> Dict:
    routes = _load_default_routes()
    route = next((item for item in routes if str(item.get("id") or item.get("route_id")) == str(route_id)), None)
    if route is None:
        raise FileNotFoundError("Route not found")
    if not _time_is_in_route_window(route, departure):
        raise ValueError("Departure must be within this route's start/end service window")
    configured_times = sorted(set(_service_times_for_route(route) + [departure]))
    route["service_times"] = [value.strftime("%H:%M") for value in configured_times]
    route.pop("service_hours", None)
    if BOOKING_STORAGE == "postgres":
        _save_routes(routes)
        from .postgres_store import add_route_departure as add_postgres_departure
        return add_postgres_departure(route_id, target_date, departure, route, int(route.get("total_seats") or 4))
    _save_routes(routes)
    service_id = _service_id_for(route_id, target_date, departure)
    cash_price = float(route.get("cash_price", route.get("price", 0)))
    online_price = float(route.get("online_price", route.get("price", cash_price)))
    _ensure_service_state(
        service_id, route_id, target_date, departure, int(route.get("total_seats") or 4),
        route.get("name") or route_id, route.get("short_name") or route_id,
        cash_price, online_price,
    )
    return get_service(service_id) or {}


def set_service_status(route_service_id: int, status: str) -> Dict:
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import set_service_status as set_postgres_service_status
        return set_postgres_service_status(route_service_id, status)
    if status not in {"active", "inactive", "cancelled"}:
        raise ValueError("Status must be active, inactive, or cancelled")
    with _service_lock(route_service_id):
        state = _read_service_state(route_service_id)
        if state is None:
            raise FileNotFoundError("Service not found")
        if status == "active":
            service_date = date.fromisoformat(state["service_date"])
            service_time = time.fromisoformat(state["service_time"])
            if not is_service_upcoming(service_date, service_time):
                raise ValueError("Only future rides can be activated")
        state["status"] = status
        _write_json_atomic(_service_state_path(route_service_id), state)
    return get_service(route_service_id) or {}


def list_services_for_date(target_date: date) -> List[Dict]:
    """Return persisted services for one date, including operator-edited rides."""
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import list_services_for_date as list_postgres_services
        return list_postgres_services(target_date)
    _ensure_data_dir()
    services = []
    for path in sorted(SEAT_DIR.glob("service_*.json")):
        try:
            service_id = int(path.stem.removeprefix("service_"))
        except ValueError:
            continue
        service = get_service(service_id)
        if service and service["service_date"] == target_date:
            state = _read_service_state(service_id) or {}
            bookings = [item for item in state.get("bookings", []) if item.get("status") == "booked"]
            service["booked_count"] = len(bookings)
            service["cash_due"] = sum(
                float(item.get("amount", 0)) for item in bookings
                if item.get("payment_status", "unknown") == "cash_due"
            )
            service["cash_collected"] = sum(
                float(item.get("amount", 0)) for item in bookings
                if item.get("payment_status", "unknown") == "cash_collected"
            )
            service["paid_online"] = sum(
                float(item.get("amount", 0)) for item in bookings
                if item.get("payment_status", "unknown") == "paid_online"
            )
            service["passenger_count"] = len({
                (item.get("phone_number") or "", item.get("customer_name") or "")
                for item in bookings
            })
            services.append(service)
    return sorted(services, key=lambda item: (item["service_time"], item["short_name"]))


def get_service(route_service_id: int) -> Optional[Dict]:
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import get_service as get_postgres_service
        return get_postgres_service(route_service_id)
    path = _service_state_path(route_service_id)
    if not path.exists():
        return None

    state = _read_json(path, {})
    if not state:
        return None

    route = get_route(state.get("route_id") or "")
    if route is None:
        route = {
            "route_id": state.get("route_id"),
            "name": state.get("route_name") or state.get("route_id"),
            "short_name": state.get("short_name") or state.get("route_id"),
            "price": state.get("price") or 0,
        }

    service_date = state.get("service_date")
    service_time = state.get("service_time")
    try:
        parsed_date = date.fromisoformat(service_date) if service_date else local_today()
    except ValueError:
        parsed_date = local_today()
    try:
        parsed_time = datetime.strptime(service_time, "%H:%M:%S").time() if service_time else time(0, 0)
    except ValueError:
        parsed_time = time(0, 0)

    return {
        "id": state.get("id") or route_service_id,
        "route_id": state.get("route_id") or route.get("route_id"),
        "service_date": parsed_date,
        "service_time": parsed_time,
        "status": state.get("status", "active"),
        "capacity": state.get("capacity"),
        "driver_id": state.get("driver_id"),
        "driver_name": state.get("driver_name"),
        "driver_phone": state.get("driver_phone"),
        "short_name": state.get("short_name") or route.get("short_name") or route.get("name"),
        "price": state.get("price") or route.get("price") or 0,
        "preride_notification_sent_at": state.get("preride_notification_sent_at"),
        "cash_price": float(state.get("cash_price", state.get("price", route.get("cash_price", route.get("price", 0)))) or 0),
        "online_price": float(state.get("online_price", route.get("online_price", route.get("price", 0))) or 0),
        "name": state.get("route_name") or route.get("name") or route.get("route_id"),
        "last_driver_reminder_at": state.get("last_driver_reminder_at"),
    }


def save_customer(phone_number: str, customer_name: Optional[str] = None) -> None:
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import save_customer as save_postgres_customer
        save_postgres_customer(phone_number, customer_name)
        return
    with _customer_store_lock:
        data = _load_customer_store()
        customer = CustomerRecord(
            phone_number=phone_number,
            customer_name=customer_name or data.get(phone_number, {}).get("customer_name"),
            last_seen=datetime.utcnow().isoformat(),
        )
        data[phone_number] = customer.to_dict()
        _write_json_atomic(CUSTOMERS_FILE, data)


def _read_service_state(service_id: int) -> Optional[Dict]:
    path = _service_state_path(service_id)
    if not path.exists():
        return None
    data = _read_json(path, {})
    if not isinstance(data, dict):
        return None
    data.setdefault("bookings", [])
    return data


def available_seats(route_service_id: int) -> List[int]:
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import available_seats as postgres_available_seats
        return postgres_available_seats(route_service_id)
    service = get_service(route_service_id)
    if not service or service["status"] != "active":
        return []

    state = _read_service_state(route_service_id)
    if state is None:
        return []

    booked = {int(booking["seat_number"]) for booking in state.get("bookings", []) if booking.get("status") != "cancelled"}
    return [n for n in range(1, int(service["capacity"] or 0) + 1) if n not in booked]


def update_booking_passenger_details(
    route_service_id: int,
    seat_numbers: list[int],
    original_phone: str,
    new_phone: str,
    new_name: Optional[str] = None,
) -> bool:
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import update_booking_passenger_details as update_postgres_passenger
        return update_postgres_passenger(route_service_id, seat_numbers, original_phone, new_phone, new_name)
    if not seat_numbers:
        return False

    with _service_lock(route_service_id):
        state = _read_service_state(route_service_id)
        if state is None:
            return False

        updated = False
        for booking in state.get("bookings", []):
            seat = booking.get("seat_number")
            if seat in seat_numbers and booking.get("phone_number") == original_phone:
                booking["phone_number"] = new_phone
                booking["customer_name"] = new_name or booking.get("customer_name")
                updated = True

        if updated:
            _write_json_atomic(_service_state_path(route_service_id), state)
            save_customer(new_phone, new_name)
        return updated


def book_seats(
    route_service_id: int,
    seat_count: int,
    phone_number: str,
    customer_name: Optional[str] = None,
    fare_per_seat: Optional[int] = None,
    payment_method: str = "cash",
) -> tuple[bool, list[int], float]:
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import book_seats as book_postgres_seats
        return book_postgres_seats(route_service_id, seat_count, phone_number, customer_name, fare_per_seat, payment_method)
    service = get_service(route_service_id)
    if not service or service["status"] != "active":
        return False, [], 0
    route = next((item for item in _load_default_routes() if str(item.get("id") or item.get("route_id")) == str(service["route_id"])), None)
    if route is not None and service["service_time"] not in _service_times_for_route(route):
        return False, [], 0

    if seat_count < 1 or seat_count > DEFAULT_CONFIG.get("max_seats_per_booking", 4):
        return False, [], 0

    try:
        if not is_service_upcoming(service["service_date"], service["service_time"]):
            return False, [], 0
    except (KeyError, TypeError, ValueError):
        return False, [], 0

    save_customer(phone_number, customer_name)
    with _service_lock(route_service_id):
        state = _read_service_state(route_service_id)
        if state is None:
            return False, [], 0

        bookings = state.get("bookings", [])
        booked_seats = {int(item["seat_number"]) for item in bookings if item.get("status") != "cancelled"}
        available = [n for n in range(1, int(service["capacity"] or 0) + 1) if n not in booked_seats]
        if len(available) < seat_count:
            return False, [], 0

        selected = available[:seat_count]
        booking_fare = float(fare_per_seat if fare_per_seat is not None else service.get("price") or 0)
        payment_status = "paid_online" if payment_method == "online" else "cash_due"
        for seat in selected:
            booking = BookingRecord(
                seat_number=int(seat),
                phone_number=phone_number,
                customer_name=customer_name,
                status="booked",
                amount=booking_fare,
                payment_method=payment_method,
                payment_status=payment_status,
            )
            bookings.append(booking.to_dict())

        state["bookings"] = bookings
        
        # Auto-assign driver if not already assigned
        if not state.get("driver_id"):
            best_driver = get_best_available_driver()
            if best_driver:
                state["driver_id"] = best_driver.get("driver_id")
                state["driver_name"] = best_driver.get("name")
                state["driver_phone"] = best_driver.get("phone")
                logger.info(f"Auto-assigned driver {best_driver.get('name')} to service {route_service_id}")
        
        _write_json_atomic(_service_state_path(route_service_id), state)

    total_amount = float(fare_per_seat if fare_per_seat is not None else service.get("price") or 0) * len(selected)
    return True, selected, total_amount


def get_service_manifest(route_service_id: int) -> Optional[Dict]:
    """Return passenger and payment rows plus cash totals for an operational manifest."""
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import get_service_manifest as get_postgres_manifest
        return get_postgres_manifest(route_service_id)
    service = get_service(route_service_id)
    state = _read_service_state(route_service_id)
    if service is None or state is None:
        return None
    passengers = []
    for booking in state.get("bookings", []):
        if booking.get("status") != "booked":
            continue
        passengers.append({
            "seat_number": int(booking.get("seat_number", 0)),
            "phone_number": booking.get("phone_number", ""),
            "customer_name": booking.get("customer_name") or "Passenger",
            "amount": float(booking.get("amount", 0)),
            "payment_method": booking.get("payment_method", "unknown"),
            "payment_status": booking.get("payment_status", "unknown"),
        })
    passengers.sort(key=lambda item: item["seat_number"])
    return {
        "service": service,
        "passengers": passengers,
        "cash_due": sum(item["amount"] for item in passengers if item["payment_status"] == "cash_due"),
        "cash_collected": sum(item["amount"] for item in passengers if item["payment_status"] == "cash_collected"),
        "paid_online": sum(item["amount"] for item in passengers if item["payment_status"] == "paid_online"),
    }


def mark_preride_notification_sent(route_service_id: int, sent_at: str) -> bool:
    """Persist a successful pre-ride notification marker to prevent duplicate sends."""
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import mark_preride_notification_sent as mark_postgres_notification
        return mark_postgres_notification(route_service_id, sent_at)
    with _service_lock(route_service_id):
        state = _read_service_state(route_service_id)
        if state is None:
            return False
        state["preride_notification_sent_at"] = sent_at
        _write_json_atomic(_service_state_path(route_service_id), state)
    return True


def update_service(route_service_id: int, updates: Dict) -> Dict:
    """Update an individual ride without changing its stable service ID."""
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import update_service as update_postgres_service
        return update_postgres_service(route_service_id, updates)
    with _service_lock(route_service_id):
        state = _read_service_state(route_service_id)
        if state is None:
            raise FileNotFoundError("Service not found")
        allowed = {"service_date", "service_time", "price", "cash_price", "online_price", "driver_id", "driver_name", "driver_phone"}
        if set(updates) - allowed:
            raise ValueError("Unsupported service field")
        booked_count = sum(1 for item in state.get("bookings", []) if item.get("status") == "booked")
        if "service_date" in updates:
            parsed_date = date.fromisoformat(str(updates["service_date"]))
            state["service_date"] = parsed_date.isoformat()
        if "service_time" in updates:
            parsed_time = time.fromisoformat(str(updates["service_time"]))
            state["service_time"] = parsed_time.strftime("%H:%M:%S")
        current_date = date.fromisoformat(state["service_date"])
        current_time = time.fromisoformat(state["service_time"])
        if not is_service_upcoming(current_date, current_time):
            raise ValueError("Ride must be scheduled in the future")
        for other in list_services_for_date(current_date):
            if (
                other["id"] != route_service_id
                and other["route_id"] == state["route_id"]
                and other["service_time"] == current_time
                and other["status"] == "active"
            ):
                raise ValueError("Another active ride already uses this route and departure time")
        if "price" in updates or "cash_price" in updates:
            price = float(updates.get("cash_price", updates.get("price", state.get("cash_price", state.get("price", 0)))))
            if price < 0:
                raise ValueError("Fare cannot be negative")
            state["cash_price"] = price
            state["price"] = price
        if "online_price" in updates:
            online_price = float(updates["online_price"])
            if online_price < 0:
                raise ValueError("Fare cannot be negative")
            state["online_price"] = online_price
        if "driver_name" in updates:
            state["driver_name"] = str(updates["driver_name"]).strip() or None
        if "driver_phone" in updates:
            state["driver_phone"] = str(updates["driver_phone"]).strip() or None
        if "driver_id" in updates:
            state["driver_id"] = str(updates["driver_id"]).strip() or None
        if "service_time" in updates:
            routes = _load_default_routes()
            route = next((item for item in routes if str(item.get("id") or item.get("route_id")) == str(state["route_id"])), None)
            if route is not None:
                if not _time_is_in_route_window(route, current_time):
                    raise ValueError("Ride time must be within this route's start/end service window")
                scheduled = set(_service_times_for_route(route))
                scheduled.add(current_time)
                route["service_times"] = [value.strftime("%H:%M") for value in sorted(scheduled)]
                route.pop("service_hours", None)
                _save_routes(routes)
        if booked_count > int(state.get("capacity", 0)):
            raise ValueError("Capacity cannot be lower than booked seats")
        _write_json_atomic(_service_state_path(route_service_id), state)
    return get_service(route_service_id) or {}


def cancel_service(route_service_id: int) -> tuple[Dict, List[str]]:
    """Cancel a ride and return unique booked passenger numbers for notification."""
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import cancel_service as cancel_postgres_service
        return cancel_postgres_service(route_service_id)
    with _service_lock(route_service_id):
        state = _read_service_state(route_service_id)
        if state is None:
            raise FileNotFoundError("Service not found")
        state["status"] = "cancelled"
        recipients = sorted({
            str(item.get("phone_number")) for item in state.get("bookings", [])
            if item.get("status") == "booked" and item.get("phone_number")
        })
        _write_json_atomic(_service_state_path(route_service_id), state)
    return get_service(route_service_id) or {}, recipients


def mark_cash_collected(route_service_id: int, seat_number: int) -> bool:
    """Mark a cash fare collected for one booked seat."""
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import mark_cash_collected as mark_postgres_cash
        return mark_postgres_cash(route_service_id, seat_number)
    with _service_lock(route_service_id):
        state = _read_service_state(route_service_id)
        if state is None:
            return False
        for booking in state.get("bookings", []):
            if int(booking.get("seat_number", 0)) != seat_number or booking.get("status") != "booked":
                continue
            if booking.get("payment_method", "unknown") != "cash":
                raise ValueError("Only cash bookings can be marked collected")
            if booking.get("payment_status", "unknown") == "cash_collected":
                return True
            booking["payment_status"] = "cash_collected"
            _write_json_atomic(_service_state_path(route_service_id), state)
            return True
    return False


def book_seat(route_service_id: int, seat: int, phone_number: str, customer_name: Optional[str] = None) -> bool:
    success, _, _ = book_seats(route_service_id, 1, phone_number, customer_name)
    return success


def build_driver_reminder_message(service: Dict, passengers: List[Dict]) -> str:
    route_name = service.get("short_name") or service.get("name") or "Route"
    departure_time = service["service_time"].strftime("%I:%M %p").lstrip("0")
    departure_date = service["service_date"].strftime("%b %d")
    header = f"Reminder: {len(passengers)} passenger(s) for {route_name} on {departure_date} at {departure_time}."
    lines = [header]
    for idx, passenger in enumerate(passengers, start=1):
        name = passenger.get("customer_name") or "Passenger"
        phone = passenger.get("phone_number") or "-"
        lines.append(f"{idx}. {name} - {phone}")
    return "\n".join(lines)


def send_driver_reminder(route_service_id: int) -> bool:
    service = get_service(route_service_id)
    if not service:
        return False

    state = _read_service_state(route_service_id)
    passengers = [
        {"customer_name": item.get("customer_name"), "phone_number": item.get("phone_number")}
        for item in state.get("bookings", []) if item.get("status") == "booked"
    ]
    if not passengers:
        return False

    driver_phone = service.get("driver_phone")
    if not driver_phone:
        return False

    try:
        send_text(normalize_phone_number(driver_phone), build_driver_reminder_message(service, passengers))
    except Exception:
        return False

    state["last_driver_reminder_at"] = datetime.utcnow().isoformat()
    _write_json_atomic(_service_state_path(route_service_id), state)
    return True


def process_driver_reminders(now: Optional[datetime] = None) -> int:
    if now is None:
        now = local_now()
    elif now.tzinfo is None:
        now = now.replace(tzinfo=BUSINESS_TIMEZONE)
    else:
        now = now.astimezone(BUSINESS_TIMEZONE)

    sent = 0
    for route in get_routes():
        for service_row in get_route_services(route["route_id"]):
            service = get_service(service_row["id"])
            if not service or service["status"] != "active":
                continue
            departure_dt = datetime.combine(
                service["service_date"], service["service_time"], tzinfo=BUSINESS_TIMEZONE
            )  # type: ignore[arg-type]
            remind_at = departure_dt - timedelta(minutes=15)
            if remind_at <= now < departure_dt:
                if send_driver_reminder(service["id"]):
                    sent += 1
    return sent


def start_driver_reminder_worker(interval_seconds: int = 60) -> None:
    global _driver_reminder_thread, _driver_reminder_stop_event
    if _driver_reminder_thread is not None and _driver_reminder_thread.is_alive():
        return

    _driver_reminder_stop_event = Event()
    _driver_reminder_thread = Thread(target=_driver_reminder_loop, args=(interval_seconds,), daemon=True)
    _driver_reminder_thread.start()


def stop_driver_reminder_worker() -> None:
    global _driver_reminder_stop_event
    if _driver_reminder_stop_event is not None:
        _driver_reminder_stop_event.set()


def _driver_reminder_loop(interval_seconds: int) -> None:
    while _driver_reminder_stop_event is None or not _driver_reminder_stop_event.is_set():
        process_driver_reminders()
        sleep(interval_seconds)


def database_available() -> bool:
    """The file-backed store is always available while the app is running."""
    return True


def initialize_database() -> None:
    """Compatibility no-op kept for older imports and startup code."""
    seed_today_services()
