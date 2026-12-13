"""
WhatsApp webhook for the Metro-to-Office booking bot.
Step 1: verify webhook, receive messages, reply to any text with the route list,
and acknowledge a tapped route.
"""
import hashlib
import hmac
import json
import logging
import secrets
import time
from datetime import date, time as datetime_time
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles

from .bookings import (
    available_seats,
    add_route_departure,
    book_seats,
    cancel_service,
    create_route,
    get_service_manifest,
    get_route,
    get_route_services,
    get_routes,
    get_service,
    is_service_upcoming,
    list_services_for_date,
    local_today,
    mark_cash_collected,
    save_customer,
    seed_today_services,
    seed_services_for_date,
    set_service_status,
    update_booking_passenger_details,
    update_route,
    update_service,
)
from .config import (
    ADMIN_PASSWORD,
    ADMIN_USERNAME,
    ADMIN_NOTIFICATION_PHONES,
    BOOKING_STORAGE,
    BUSINESS_NAME,
    CASH_FARE_RUPEES,
    ONLINE_DISCOUNT_PERCENT,
    ONLINE_FARE_RUPEES,
    PAYMENT_PROVIDER,
    ROUTES_FILE,
    SUPPORT_EMAIL,
    VERIFY_TOKEN,
    WHATSAPP_CONTACT_NUMBER,
)
from . import phonepe as phonepe_provider
from . import razorpay as razorpay_provider
import yaml
from .whatsapp import (
    send_route_list,
    send_route_time_list,
    send_service_list,
    send_text,
    send_button_message,
    send_quick_template,
    send_welcome_menu,
    check_whatsapp_token,
)
from .git_utils import pull_latest_routes
from .scheduler import start_notification_scheduler, run_daily_archival
from .drivers import add_driver, get_all_drivers, update_driver, get_driver
from .vehicles import add_vehicle, get_all_vehicles, update_vehicle, get_vehicle
from .archival import initialize_archive_tables, get_customer_stats, get_booking_history, get_daily_passengers, get_daily_passengers_summary

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
logger = logging.getLogger("metrooffice")

app = FastAPI(title="ShuttleSeva WhatsApp Bot")
SITE_FILE = ROUTES_FILE.parent.parent / "site" / "index.html"
ADMIN_FILE = ROUTES_FILE.parent.parent / "site" / "admin.html"
app.mount("/site", StaticFiles(directory=SITE_FILE.parent), name="site")
admin_security = HTTPBasic(auto_error=False)


@app.middleware("http")
async def hide_admin_static_alias(request: Request, call_next):
    if request.url.path == "/site/admin.html":
        return Response(content="Not found", status_code=404)
    return await call_next(request)


def require_admin(
    request: Request,
    credentials: Optional[HTTPBasicCredentials] = Depends(admin_security),
) -> str:
    """Require an explicitly configured admin account for operational endpoints."""
    if not ADMIN_USERNAME or not ADMIN_PASSWORD:
        raise HTTPException(status_code=503, detail="Admin access is not configured")
    if credentials is None or not (
        secrets.compare_digest(credentials.username, ADMIN_USERNAME)
        and secrets.compare_digest(credentials.password, ADMIN_PASSWORD)
    ):
        raise HTTPException(
            status_code=401,
            detail="Invalid admin credentials",
            headers={"WWW-Authenticate": "Basic"},
        )
    origin = request.headers.get("origin")
    if request.method not in {"GET", "HEAD", "OPTIONS"} and origin:
        expected_origin = f"{request.url.scheme}://{request.url.netloc}"
        if not secrets.compare_digest(origin.rstrip("/"), expected_origin.rstrip("/")):
            raise HTTPException(status_code=403, detail="Cross-origin admin request rejected")
    return credentials.username

@app.on_event("startup")
async def startup_event() -> None:
    """Initialize routes, today's services, archival, and notification scheduling."""
    if BOOKING_STORAGE != "postgres":
        try:
            pull_latest_routes()
        except Exception:
            logger.exception("Could not pull latest route configuration")

    if BOOKING_STORAGE == "postgres":
        from .db import connection
        with connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT 1 FROM public.schema_migrations WHERE version='002_configured_operational_defaults'")
            if cur.fetchone() is None:
                raise RuntimeError("PostgreSQL operational migrations 001 and 002 have not been applied")
    seed_today_services()
    try:
        initialize_archive_tables()
    except Exception:
        logger.exception("Could not initialize archival tables")

    admin_phones = list(ADMIN_NOTIFICATION_PHONES)
    if not admin_phones and WHATSAPP_CONTACT_NUMBER:
        admin_phones = [WHATSAPP_CONTACT_NUMBER]
    if BOOKING_STORAGE == "postgres":
        try:
            from .postgres_store import get_admin_notification_phones
            admin_phones = get_admin_notification_phones() or admin_phones
        except Exception:
            logger.exception("Could not load PostgreSQL admin notification recipients")
    start_notification_scheduler(admin_phones)
    logger.info("Startup complete. Operational storage mode: %s", BOOKING_STORAGE)


@app.on_event("shutdown")
async def shutdown_event() -> None:
    from .db import close_pool
    close_pool()

latest_event = {}
debug_info = {
    "webhook_calls": 0,
    "verification_calls": 0,
    "last_verify": {},
    "last_event": {},
}

# In-memory pending conversation actions keyed by requestor phone number.
# Example: { "+911234...": {"action": "collect_other", "stage": "name", "name": None, "target_phone": None, "booking_for": "other"} }
pending_actions = {}
prompted_numbers = set()
processed_message_ids = set()
processed_message_times = {}
pending_payments = {}
pending_payments_by_transaction = {}


def _remember_message_id(message_id: str) -> bool:
    """Return True only for a new message id; ignore duplicate webhook retries immediately."""
    if not message_id:
        return True

    now = time.time()
    expired = [mid for mid, ts in processed_message_times.items() if now - ts > 3600]
    for mid in expired:
        processed_message_times.pop(mid, None)
        processed_message_ids.discard(mid)

    if message_id in processed_message_ids:
        return False

    processed_message_ids.add(message_id)
    processed_message_times[message_id] = now
    return True

@app.get("/debug/last-event", dependencies=[Depends(require_admin)])
async def debug_last_event():
    """Return the last webhook payload received by the bot."""
    return {"last_event": latest_event}

@app.get("/debug/info", dependencies=[Depends(require_admin)])
async def debug_info_route():
    """Return debug stats about webhook and verification activity."""
    return debug_info

@app.post("/admin/seed-services", dependencies=[Depends(require_admin)])
async def admin_seed_services():
    """Seed today’s routes and hourly services from the default route config."""
    try:
        seed_today_services()
        return {"status": "ok", "message": "Today’s services seeded."}
    except Exception as exc:
        logger.error("failed to seed today\'s services: %s", exc, exc_info=True)
        return {"status": "error", "error": str(exc)}


@app.get("/admin", dependencies=[Depends(require_admin)])
async def admin_dashboard():
    """Serve the protected ride operations dashboard."""
    return FileResponse(ADMIN_FILE)


@app.get("/admin/api/routes", dependencies=[Depends(require_admin)])
async def admin_routes():
    return {"routes": get_routes()}


@app.post("/admin/api/routes", dependencies=[Depends(require_admin)])
async def admin_create_route(request: Request):
    try:
        payload = await request.json()
        payload = dict(payload)
        service_date = date.fromisoformat(str(payload.pop("service_date"))) if payload.get("service_date") else local_today()
        route = create_route(payload)
        seed_services_for_date(service_date)
        return {"status": "created", "route": route, "service_date": service_date}
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.patch("/admin/api/routes/{route_id}", dependencies=[Depends(require_admin)])
async def admin_update_route(route_id: str, request: Request):
    try:
        payload = await request.json()
        if not isinstance(payload, dict) or not payload:
            raise ValueError("Provide at least one route setting")
        payload = dict(payload)
        service_date = date.fromisoformat(str(payload.pop("service_date"))) if payload.get("service_date") else local_today()
        route = update_route(route_id, payload)
        seed_services_for_date(service_date)
        return {"status": "updated", "route": route, "service_date": service_date}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/admin/api/routes/{route_id}/departures", dependencies=[Depends(require_admin)])
async def admin_add_route_departure(route_id: str, request: Request):
    try:
        payload = await request.json()
        target_date = date.fromisoformat(str(payload["service_date"]))
        departure = datetime_time.fromisoformat(str(payload["service_time"]))
        service = add_route_departure(route_id, target_date, departure)
        return {"status": "created", "service": service}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/admin/api/services", dependencies=[Depends(require_admin)])
async def admin_services(service_date: Optional[date] = None):
    target_date = service_date or local_today()
    return {"services": list_services_for_date(target_date), "service_date": target_date}


@app.post("/admin/api/services/seed", dependencies=[Depends(require_admin)])
async def admin_seed_date(service_date: date):
    seed_services_for_date(service_date)
    return {"status": "ok", "service_date": service_date, "services": len(list_services_for_date(service_date))}


@app.get("/admin/api/services/{service_id}/manifest", dependencies=[Depends(require_admin)])
async def admin_service_manifest(service_id: int):
    manifest = get_service_manifest(service_id)
    if manifest is None:
        raise HTTPException(status_code=404, detail="Ride not found")
    return manifest


@app.patch("/admin/api/services/{service_id}/status", dependencies=[Depends(require_admin)])
async def admin_set_service_status(service_id: int, request: Request):
    try:
        payload = await request.json()
        service = set_service_status(service_id, str(payload.get("status", "")))
        return {"status": "updated", "service": service}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.patch("/admin/api/services/{service_id}", dependencies=[Depends(require_admin)])
async def admin_update_service(service_id: int, request: Request, background_tasks: BackgroundTasks):
    try:
        updates = await request.json()
        if not isinstance(updates, dict) or not updates:
            raise ValueError("Provide at least one ride field to update")
        previous_manifest = get_service_manifest(service_id)
        service = update_service(service_id, updates)
        notified = 0
        if previous_manifest and (
            previous_manifest["service"]["service_date"] != service["service_date"]
            or previous_manifest["service"]["service_time"] != service["service_time"]
        ):
            recipients = sorted({
                row["phone_number"] for row in previous_manifest["passengers"]
                if row.get("phone_number")
            })
            for phone in recipients:
                background_tasks.add_task(_send_reschedule_notice, phone, service)
            notified = len(recipients)
        logger.info("admin updated ride id=%s fields=%s", service_id, sorted(updates))
        return {"status": "ok", "service": service, "passenger_notifications_queued": notified}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _send_reschedule_notice(to: str, service: dict) -> None:
    date_text = service["service_date"].strftime("%a, %d %b")
    time_text = service["service_time"].strftime("%I:%M %p").lstrip("0")
    message = (
        f"Ride update: your {service['short_name']} shuttle is now scheduled for "
        f"{date_text} at {time_text}. Please contact support if this no longer works for you."
    )
    try:
        send_text(to, message)
    except Exception:
        logger.exception("failed to send ride reschedule message to %s", to)


def _send_cancellation_notice(to: str, service: dict) -> None:
    date_text = service["service_date"].strftime("%a, %d %b")
    time_text = service["service_time"].strftime("%I:%M %p").lstrip("0")
    message = (
        f"Important: your {service['short_name']} shuttle on {date_text} at {time_text} "
        "has been cancelled. Please contact support to arrange another ride or discuss your payment."
    )
    try:
        send_text(to, message)
    except Exception:
        logger.exception("failed to send ride cancellation message to %s", to)


@app.post("/admin/api/services/{service_id}/cancel", dependencies=[Depends(require_admin)])
async def admin_cancel_service(service_id: int, background_tasks: BackgroundTasks):
    try:
        service, recipients = cancel_service(service_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    for phone in recipients:
        background_tasks.add_task(_send_cancellation_notice, phone, service)
    logger.warning("admin cancelled ride id=%s passenger_recipients=%d", service_id, len(recipients))
    return {
        "status": "cancelled",
        "passenger_notifications_queued": len(recipients),
        "note": "WhatsApp may require an approved template if the customer-service window has expired.",
    }


@app.post("/admin/api/services/{service_id}/seats/{seat_number}/cash-collected", dependencies=[Depends(require_admin)])
async def admin_mark_cash_collected(service_id: int, seat_number: int):
    try:
        updated = mark_cash_collected(service_id, seat_number)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail="Booked seat not found")
    return {"status": "cash_collected", "seat_number": seat_number}


# ============ Driver Management Endpoints ============

@app.get("/admin/api/drivers", dependencies=[Depends(require_admin)])
async def admin_list_drivers():
    """Get all drivers."""
    drivers = get_all_drivers()
    return {"drivers": drivers, "total": len(drivers)}


@app.post("/admin/api/drivers", dependencies=[Depends(require_admin)])
async def admin_add_driver(request: Request):
    """Add a new driver."""
    try:
        payload = await request.json()
        driver_id = payload.get("driver_id") or f"D{len(get_all_drivers())+1:03d}"
        name = payload.get("name", "").strip()
        phone = payload.get("phone", "").strip()
        vehicle_id = payload.get("vehicle_id")
        
        if not name or not phone:
            raise ValueError("Driver name and phone are required")
        
        driver = add_driver(driver_id, name, phone, vehicle_id)
        return {"status": "added", "driver": driver}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.put("/admin/api/drivers/{driver_id}", dependencies=[Depends(require_admin)])
async def admin_update_driver(driver_id: str, request: Request):
    """Update driver details."""
    try:
        payload = await request.json()
        driver = update_driver(driver_id, **payload)
        return {"status": "updated", "driver": driver}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


# ============ Vehicle Management Endpoints ============

@app.get("/admin/api/vehicles", dependencies=[Depends(require_admin)])
async def admin_list_vehicles():
    """Get all vehicles."""
    vehicles = get_all_vehicles()
    return {"vehicles": vehicles, "total": len(vehicles)}


@app.post("/admin/api/vehicles", dependencies=[Depends(require_admin)])
async def admin_add_vehicle(request: Request):
    """Add a new vehicle."""
    try:
        payload = await request.json()
        vehicle_id = payload.get("vehicle_id") or f"V{len(get_all_vehicles())+1:03d}"
        number_plate = payload.get("number_plate", "").strip()
        vehicle_type = payload.get("vehicle_type", "").strip()
        total_seats = int(payload.get("total_seats", 4))
        
        if not number_plate or not vehicle_type:
            raise ValueError("Number plate and vehicle type are required")
        
        vehicle = add_vehicle(vehicle_id, number_plate, vehicle_type, total_seats)
        return {"status": "added", "vehicle": vehicle}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.put("/admin/api/vehicles/{vehicle_id}", dependencies=[Depends(require_admin)])
async def admin_update_vehicle(vehicle_id: str, request: Request):
    """Update vehicle details."""
    try:
        payload = await request.json()
        vehicle = update_vehicle(vehicle_id, **payload)
        return {"status": "updated", "vehicle": vehicle}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


# ============ Customer Stats Endpoints ============

@app.get("/admin/api/customers/{phone_number}/stats", dependencies=[Depends(require_admin)])
async def admin_customer_stats(phone_number: str):
    """Get customer statistics."""
    stats = get_customer_stats(phone_number)
    if not stats:
        raise HTTPException(status_code=404, detail="No booking history found")
    return {"phone_number": phone_number, "stats": stats}


@app.get("/admin/api/customers/{phone_number}/bookings", dependencies=[Depends(require_admin)])
async def admin_customer_bookings(phone_number: str, limit: int = 10):
    """Get customer booking history."""
    bookings = get_booking_history(phone_number, limit)
    return {"phone_number": phone_number, "bookings": bookings, "count": len(bookings)}


# ============ Database & Archival Endpoints ============

@app.post("/admin/api/archival/trigger", dependencies=[Depends(require_admin)])
async def admin_trigger_archival():
    """Manually trigger end-of-day archival (normally runs automatically)."""
    from .scheduler import run_daily_archival
    try:
        run_daily_archival()
        return {"status": "archival_triggered", "message": "End-of-day archival started"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Archival failed: {str(e)}")


@app.get("/admin/api/database/health", dependencies=[Depends(require_admin)])
async def admin_database_health():
    """Check PostgreSQL database connection and schema."""
    from .archival import get_db_connection, initialize_archive_tables
    
    try:
        conn = get_db_connection()
        if not conn:
            return {
                "status": "not_configured",
                "message": "DATABASE_URL not set. Archival disabled.",
                "archival_enabled": False
            }
        
        # Test connection
        cur = conn.cursor()
        cur.execute("SELECT version();")
        db_version = cur.fetchone()[0]
        cur.close()
        conn.close()
        
        # Initialize tables
        initialize_archive_tables()
        
        return {
            "status": "connected",
            "database_version": db_version,
            "archival_enabled": True,
            "message": "PostgreSQL connected and ready for archival"
        }
    except Exception as e:
        return {
            "status": "error",
            "message": str(e),
            "archival_enabled": False
        }


@app.get("/admin/api/daily-passengers", dependencies=[Depends(require_admin)])
async def admin_daily_passengers(date: Optional[str] = None):
    """Get current bookings from live service files, or archived passengers for past dates."""
    from datetime import datetime as dt
    
    try:
        if date:
            target_date = dt.fromisoformat(date).date()
        else:
            target_date = local_today()

        if target_date >= local_today():
            services = list_services_for_date(target_date)
            passengers = []
            for service in services:
                manifest = get_service_manifest(service["id"])
                if not manifest:
                    continue
                for passenger in manifest["passengers"]:
                    passengers.append({
                        "customer_name": passenger["customer_name"],
                        "phone_number": passenger["phone_number"],
                        "service_id": service["id"],
                        "route": service["short_name"],
                        "service_time": service["service_time"].isoformat(),
                        "seat_number": passenger["seat_number"],
                        "payment_method": passenger["payment_method"],
                        "payment_status": passenger["payment_status"],
                        "amount": passenger["amount"],
                    })
            summary = {
                "total_bookings": len(passengers),
                "unique_passengers": len({p["phone_number"] for p in passengers}),
                "total_revenue": sum(p["amount"] for p in passengers),
                "source": "live_services",
            }
        else:
            passengers = get_daily_passengers(target_date)
            summary = get_daily_passengers_summary(target_date)
        
        return {
            "date": target_date.isoformat(),
            "passengers": passengers,
            "summary": summary
        }
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/admin/api/daily-passengers/csv", dependencies=[Depends(require_admin)])
async def admin_daily_passengers_csv(date: Optional[str] = None):
    """Download daily passengers as CSV."""
    from datetime import datetime as dt
    from fastapi.responses import StreamingResponse
    import csv
    import io
    
    try:
        if date:
            target_date = dt.fromisoformat(date).date()
        else:
            target_date = dt.now().date()
        
        passengers = get_daily_passengers(target_date)
        
        # Create CSV
        output = io.StringIO()
        writer = csv.DictWriter(output, fieldnames=['Name', 'Phone Number'])
        writer.writeheader()
        for p in passengers:
            writer.writerow({
                'Name': p['customer_name'],
                'Phone Number': p['phone_number']
            })
        
        # Return as file download
        output.seek(0)
        return StreamingResponse(
            iter([output.getvalue()]),
            media_type="text/csv",
            headers={"Content-Disposition": f"attachment; filename=passengers_{target_date}.csv"}
        )
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/webhook")
async def verify_webhook(request: Request):
    """Meta calls this once to confirm the webhook URL is yours."""
    global debug_info
    params = request.query_params
    mode = params.get("hub.mode")
    token = params.get("hub.verify_token")
    challenge = params.get("hub.challenge")
    debug_info["verification_calls"] += 1
    debug_info["last_verify"] = {
        "mode": mode,
        "token": token,
        "challenge": challenge,
    }
    logger.info("webhook verify request: hub.mode=%s hub.verify_token=%s hub.challenge=%s", mode, token, challenge)
    if mode == "subscribe" and token == VERIFY_TOKEN:
        logger.info("webhook verification succeeded")
        return Response(content=challenge, media_type="text/plain")
    logger.warning("webhook verification failed")
    return Response(content="Verification failed", status_code=403)


@app.get("/phonepe/return")
async def phonepe_return():
    """Landing page after PhonePe sends the customer back from checkout."""
    return HTMLResponse(
        "<h2>Payment status is being confirmed.</h2>"
        "<p>Please return to WhatsApp for your booking confirmation.</p>"
    )


@app.get("/razorpay/return")
async def razorpay_return(request: Request):
    """Landing page Razorpay redirects to after a Payment Link finishes."""
    link_status = request.query_params.get("razorpay_payment_link_status", "").lower()
    if link_status == "paid":
        heading = "Payment submitted"
        message = "Your payment is being verified. Your booking confirmation will arrive in WhatsApp."
    else:
        heading = "Payment page closed"
        message = "If you completed payment, check WhatsApp for confirmation. Otherwise, return to WhatsApp to try again."
    return HTMLResponse(
        "<!doctype html><html lang='en'><meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>ShuttleSeva payment</title><body style='font:16px system-ui;max-width:540px;margin:12vh auto;padding:24px'>"
        f"<h2>{heading}</h2><p>{message}</p>"
        "<p>Tap below to switch back to WhatsApp. Your browser may keep this tab open.</p>"
        "<a href='whatsapp://send' onclick='try{window.close()}catch(e){}' "
        "style='display:inline-block;padding:14px 20px;background:#128C7E;color:white;"
        "border-radius:8px;text-decoration:none;font-weight:600'>Return to WhatsApp</a>"
        "<p style='color:#666'>If WhatsApp does not open, switch back to it using your phone's app switcher.</p>"
        "</body></html>"
    )

def _get_available_services_for_selection() -> list:
    services = []
    for route in get_routes():
        for service_info in get_route_services(route["route_id"]):
            service = get_service(service_info["id"])
            if not service:
                continue
            if available_seats(service["id"]):
                services.append(service)
    return services


def _send_route_selection_prompt(from_number: str, customer_name: Optional[str] = None, background_tasks: Optional[BackgroundTasks] = None) -> None:
    prompted_numbers.add(from_number)
    routes = []
    try:
        routes = get_routes()
    except Exception as e:
        logger.error("Failed to get routes: %s", e, exc_info=True)
        routes = []

    if not routes:
        error_msg = "Sorry, there are no routes available right now."
        if background_tasks:
            background_tasks.add_task(send_text, from_number, error_msg)
        else:
            send_text(from_number, error_msg)
        return

    if background_tasks:
        background_tasks.add_task(send_route_list, from_number, routes, customer_name)
    else:
        send_route_list(from_number, routes, display_name=customer_name)


def _active_payment_provider():
    return razorpay_provider if PAYMENT_PROVIDER == "razorpay" else phonepe_provider


def _online_fare_per_seat(cash_fare: Optional[Decimal] = None) -> Decimal:
    if ONLINE_FARE_RUPEES:
        return Decimal(ONLINE_FARE_RUPEES).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    base_fare = cash_fare if cash_fare is not None else Decimal(CASH_FARE_RUPEES)
    fare = base_fare * Decimal(100 - ONLINE_DISCOUNT_PERCENT) / Decimal(100)
    return fare.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _money_text(amount) -> str:
    amount = Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{amount:.2f}" if amount != amount.to_integral_value() else f"{int(amount)}"


def _payment_message(amount) -> str:
    provider_label = "Razorpay" if PAYMENT_PROVIDER == "razorpay" else "PhonePe"
    return (
        f"🚌 *You’re almost ready to ride!*\n\n"
        f"🔒 Pay *₹{_money_text(amount)}* with {provider_label} to secure your shuttle seat.\n\n"
        "👇 Tap your secure payment link:\n{payment_url}\n\n"
        "✅ Once payment is successful, we’ll confirm your booking right here on WhatsApp."
    )


def _prompt_payment_choice(
    from_number: str,
    route_service_id: int,
    seat_count: int,
    phone_to_book: str,
    passenger_name: Optional[str],
    service: dict,
    background_tasks: BackgroundTasks,
) -> None:
    cash_fare = Decimal(str(service.get("cash_price", service.get("price", CASH_FARE_RUPEES))))
    online_fare = Decimal(str(service.get("online_price", _online_fare_per_seat(cash_fare))))
    total_cash = cash_fare * seat_count
    total_online = online_fare * seat_count
    pending_actions[from_number] = {
        "action": "choose_payment",
        "route_service_id": route_service_id,
        "seat_count": seat_count,
        "phone_to_book": phone_to_book,
        "passenger_name": passenger_name,
        "service": service,
        "cash_fare_per_seat": cash_fare,
        "online_fare_per_seat": online_fare,
    }
    online_label = "test fare" if ONLINE_FARE_RUPEES else f"{ONLINE_DISCOUNT_PERCENT}% off"
    body = (
        f"🚌 *{service['short_name']}*\n"
        f"🕒 {service['service_time'].strftime('%I:%M %p').lstrip('0')} · {service['service_date'].strftime('%a, %d %b')}\n"
        f"💺 {seat_count} seat(s)\n\n"
        f"Choose how you’d like to pay:\n"
        f"⚡ Online: ₹{_money_text(total_online)} ({online_label})\n"
        f"💵 Cash in cab: ₹{_money_text(total_cash)}"
    )
    background_tasks.add_task(
        send_button_message,
        from_number,
        body,
        [
            {"id": "payment_online", "title": f"Online ₹{_money_text(total_online)}"},
            {"id": "payment_cash", "title": f"Cash ₹{_money_text(total_cash)}"},
        ],
    )


def _queue_payment(
    from_number: str,
    route_service_id: int,
    seat_count: int,
    phone_to_book: str,
    passenger_name: Optional[str],
    service: dict,
    background_tasks: BackgroundTasks,
    fare_per_seat: Optional[Decimal] = None,
) -> None:
    provider = _active_payment_provider()
    if not provider.is_configured():
        logger.error("Payment provider %s is not fully configured", PAYMENT_PROVIDER)
        background_tasks.add_task(send_text, from_number, "⚠️ Online payment is temporarily unavailable. Please try again shortly or choose cash in the cab.")
        return
    fare_per_seat = fare_per_seat if fare_per_seat is not None else Decimal(int(service.get("price") or 0))
    amount = fare_per_seat * seat_count
    try:
        payment = provider.create_payment(amount, from_number)
    except Exception as exc:
        logger.error("%s payment creation failed: %s", PAYMENT_PROVIDER, exc, exc_info=True)
        background_tasks.add_task(send_text, from_number, "⚠️ We couldn’t start the online payment. Please try again shortly or choose cash in the cab.")
        return
    pending = {
        "route_service_id": route_service_id, "seat_count": seat_count,
        "phone_to_book": phone_to_book, "passenger_name": passenger_name,
        "amount": amount, "fare_per_seat": fare_per_seat, "payment_method": "online",
    }
    pending_payments[from_number] = pending
    pending_payments_by_transaction[payment["merchant_order_id"]] = {"phone": from_number, **pending}
    logger.info("%s payment requested from=%s order=%s amount=%s", PAYMENT_PROVIDER, from_number, payment["merchant_order_id"], _money_text(amount))
    background_tasks.add_task(send_text, from_number, _payment_message(amount).replace("{payment_url}", payment["payment_url"]))


async def _book_cash(
    from_number: str,
    pending: dict,
    background_tasks: BackgroundTasks,
) -> None:
    service = get_service(pending["route_service_id"])
    if not service:
        background_tasks.add_task(send_text, from_number, "😕 Sorry, that departure is no longer available. Please choose another time.")
        return
    success, booked_seats, total = book_seats(
        pending["route_service_id"], pending["seat_count"],
        pending["phone_to_book"], pending["passenger_name"],
        fare_per_seat=pending["cash_fare_per_seat"],
        payment_method="cash",
    )
    if not success:
        background_tasks.add_task(send_text, from_number, "😕 Those seats are no longer available. Please choose another departure time.")
        return
    when = service["service_time"].strftime("%I:%M %p").lstrip("0")
    seats_text = ", ".join(str(seat) for seat in booked_seats)
    background_tasks.add_task(
        send_text, from_number,
        f"✅ *Your shuttle is booked!*\n\n🚌 Route: {service['short_name']}\n"
        f"💺 Seat(s): {seats_text}\n🕒 Departure: {when} · {service['service_date'].strftime('%a, %d %b')}\n\n"
        f"💵 Please pay *₹{_money_text(total)}* to the driver in the cab. Have a comfortable ride!",
    )


async def _complete_paid_booking(phone: str, background_tasks: BackgroundTasks) -> None:
    pending = pending_payments.pop(phone, None)
    if not pending:
        logger.warning("paid PhonePe callback has no pending booking for phone=%s", phone)
        return
    service = get_service(pending["route_service_id"])
    if not service:
        background_tasks.add_task(send_text, phone, "⚠️ Payment received, but this departure is no longer available. Please contact support so we can help with your payment.")
        return
    success, booked_seats, total_amount = book_seats(
        pending["route_service_id"], pending["seat_count"],
        pending["phone_to_book"], pending["passenger_name"],
        fare_per_seat=pending.get("fare_per_seat"),
        payment_method="online",
    )
    if not success:
        background_tasks.add_task(send_text, phone, "⚠️ Payment received, but the shuttle filled up before confirmation. Please contact support for a refund.")
        return
    when = service["service_time"].strftime("%I:%M %p").lstrip("0")
    seats_text = ", ".join(str(seat) for seat in booked_seats)
    background_tasks.add_task(
        send_text, phone,
        f"✅ *Payment received — your shuttle is booked!*\n\n🚌 Route: {service['short_name']}\n"
        f"💺 Seat(s): {seats_text}\n🕒 Departure: {when} · {service['service_date'].strftime('%a, %d %b')}\n"
        f"💳 Paid: *₹{_money_text(pending.get('amount', total_amount))}*\n\nThanks for booking with ShuttleSeva. Have a comfortable ride!",
    )


@app.post("/webhooks/phonepe")
async def phonepe_webhook(request: Request, background_tasks: BackgroundTasks):
    """Confirm a booking from an authenticated PhonePe v2 webhook."""
    body = await request.body()
    payload = phonepe_provider.verify_callback(body.decode("utf-8"), request.headers.get("Authorization"))
    if not payload:
        logger.warning("rejected PhonePe webhook with invalid Authorization header")
        return Response(content="Invalid Authorization", status_code=400)
    event = payload.get("event")
    order = payload.get("payload", {})
    order_id = order.get("merchantOrderId")
    state = order.get("state")
    pending = pending_payments_by_transaction.pop(order_id, None) if order_id else None
    if event == "checkout.order.completed" and state == "COMPLETED" and pending:
        pending_payments[pending["phone"]] = pending
        await _complete_paid_booking(pending["phone"], background_tasks)
    elif pending:
        logger.info("PhonePe order not completed: order=%s event=%s state=%s", order_id, event, state)
    else:
        logger.warning("PhonePe webhook has no pending order: %s", order_id)
    return {"status": "ok"}


@app.post("/webhooks/razorpay")
async def razorpay_webhook(request: Request, background_tasks: BackgroundTasks):
    """Confirm a booking from an authenticated Razorpay webhook."""
    body = await request.body()
    payload = razorpay_provider.verify_callback(body.decode("utf-8"), request.headers.get("X-Razorpay-Signature"))
    if not payload:
        logger.warning("rejected Razorpay webhook with invalid signature")
        return Response(content="Invalid signature", status_code=400)
    event = payload.get("event")
    payment_link = payload.get("payload", {}).get("payment_link", {}).get("entity", {})
    order_id = payment_link.get("reference_id")
    status = payment_link.get("status")
    pending = pending_payments_by_transaction.pop(order_id, None) if order_id else None
    if event == "payment_link.paid" and status == "paid" and pending:
        pending_payments[pending["phone"]] = pending
        await _complete_paid_booking(pending["phone"], background_tasks)
    elif pending:
        logger.info("Razorpay payment link not paid: order=%s event=%s status=%s", order_id, event, status)
    else:
        logger.warning("Razorpay webhook has no pending order: %s", order_id)
    return {"status": "ok"}


@app.post("/webhook")
async def receive_message(request: Request, background_tasks: BackgroundTasks):
    """Meta sends every incoming WhatsApp message here."""
    global latest_event, debug_info
    body = await request.json()
    latest_event = body
    debug_info["webhook_calls"] += 1
    debug_info["last_event"] = body
    logger.info("incoming webhook event: %s", body)
    try:
        value = body["entry"][0]["changes"][0]["value"]
        messages = value.get("messages")
        if not messages:
            logger.info("no messages found in incoming event")
            return {"status": "ignored"}

        message = messages[0]
        message_id = message.get("id")
        if not _remember_message_id(message_id):
            logger.info("duplicate webhook delivery ignored: %s", message_id)
            return {"status": "ignored"}

        from_number = message.get("from")
        if not from_number:
            logger.warning("Webhook message missing from_number: %s", message)
            return {"status": "ignored"}

        from_number = message["from"]
        customer_name = None
        contacts = value.get("contacts") or []
        if contacts:
            customer_name = contacts[0].get("profile", {}).get("name")

        try:
            save_customer(from_number, customer_name)
        except Exception as save_exc:
            logger.error("failed to save customer info: %s", save_exc, exc_info=True)

        msg_type = message["type"]
        logger.info("message from=%s type=%s name=%s", from_number, msg_type, customer_name)

        if msg_type == "interactive":
            reply = message["interactive"]
            selected_id = None
            if "list_reply" in reply:
                selected_id = reply["list_reply"].get("id")
            elif "button_reply" in reply:
                selected_id = reply["button_reply"].get("id")
            logger.info("interactive reply received: %s", selected_id)

            if not selected_id:
                logger.warning("interactive reply missing id: %s", reply)
                background_tasks.add_task(
                    send_button_message,
                    from_number,
                    "Sorry, I couldn't process that selection. Please try again.",
                    [
                        {"id": "route_help", "title": "Show routes again"},
                    ],
                )
                return {"status": "ok"}

            # Quick navigation and booking-for choices
            if selected_id == "book_self":
                # Clear any pending other-collection state and proceed to routes
                pending_actions.pop(from_number, None)
                _send_route_selection_prompt(from_number, customer_name, background_tasks)
                return {"status": "ok"}

            if selected_id == "book_other":
                # Start collecting other passenger details in one response.
                pending_actions[from_number] = {"action": "collect_other", "stage": "entry"}
                background_tasks.add_task(
                    send_text,
                    from_number,
                    "Please reply with the passenger's name and 10-digit phone number in one message, for example:\nRavi Chaudhary, 9876543210",
                )
                return {"status": "ok"}

            if selected_id == "book_for_other":
                pending_actions[from_number] = {
                    "action": "collect_other",
                    "stage": "entry",
                }
                background_tasks.add_task(
                    send_text,
                    from_number,
                    "Please reply with the passenger's name and 10-digit phone number in one message, for example:\nRavi Chaudhary, 9876543210",
                )
                return {"status": "ok"}

            if selected_id == "view_routes":
                pending_actions.pop(from_number, None)
                _send_route_selection_prompt(from_number, customer_name, background_tasks)
                return {"status": "ok"}

            if selected_id == "main_menu":
                pending_actions.pop(from_number, None)
                _send_route_selection_prompt(from_number, customer_name, background_tasks)
                return {"status": "ok"}

            if selected_id == "view_all_routes":
                pending_actions.pop(from_number, None)
                _send_route_selection_prompt(from_number, customer_name, background_tasks)
                return {"status": "ok"}

            if selected_id == "back_to_route":
                pending_actions.pop(from_number, None)
                _send_route_selection_prompt(from_number, customer_name, background_tasks)
                return {"status": "ok"}

            if selected_id in ("refresh_seats", "refresh_services"):
                # simple fallback: send route list to restart selection
                pending_actions.pop(from_number, None)
                _send_route_selection_prompt(from_number, customer_name, background_tasks)
                return {"status": "ok"}

            if selected_id in ("route_more", "route_help"):
                pending_actions.pop(from_number, None)
                _send_route_selection_prompt(from_number, customer_name, background_tasks)
                return {"status": "ok"}

            if selected_id in ("payment_online", "payment_cash"):
                choice = pending_actions.pop(from_number, None)
                if not choice or choice.get("action") != "choose_payment":
                    background_tasks.add_task(send_text, from_number, "That payment choice has expired. Please select your route and time again.")
                    return {"status": "ok"}
                if selected_id == "payment_cash":
                    await _book_cash(from_number, choice, background_tasks)
                else:
                    _queue_payment(
                        from_number,
                        choice["route_service_id"],
                        choice["seat_count"],
                        choice["phone_to_book"],
                        choice["passenger_name"],
                        choice["service"],
                        background_tasks,
                        fare_per_seat=choice["online_fare_per_seat"],
                    )
                return {"status": "ok"}

            if selected_id.startswith("seat_count_"):
                parts = selected_id.split("_")
                route_service_id = int(parts[2])
                seat_count = int(parts[3])
                service = get_service(route_service_id)
                if service and (service["status"] != "active" or not is_service_upcoming(service["service_date"], service["service_time"])):
                    background_tasks.add_task(
                        send_button_message,
                        from_number,
                        "⌛ That departure has already left. Please refresh the list and choose a future time.",
                        [
                            {"id": "refresh_services", "title": "Refresh times"},
                            {"id": "route_more", "title": "Choose route"},
                        ],
                    )
                    return {"status": "ok"}
                pending = pending_actions.get(from_number, {})
                phone_to_book = pending.get("target_phone") or from_number
                passenger_name_for_booking = pending.get("name") or customer_name

                if service:
                    if pending.get("action") == "choose_seat_count":
                        if pending.get("route_service_id") != route_service_id:
                            background_tasks.add_task(send_text, from_number, "That seat selection expired. Please choose a departure again.")
                            pending_actions.pop(from_number, None)
                            return {"status": "ok"}
                        _prompt_payment_choice(
                            from_number,
                            route_service_id,
                            seat_count,
                            pending.get("phone_to_book") or from_number,
                            pending.get("passenger_name") or customer_name,
                            service,
                            background_tasks,
                        )
                        return {"status": "ok"}
                    _prompt_payment_choice(
                        from_number, route_service_id, seat_count, phone_to_book,
                        passenger_name_for_booking, service, background_tasks,
                    )
                else:
                    background_tasks.add_task(
                        send_button_message,
                        from_number,
                        "Sorry, that service is no longer available.",
                        [
                            {"id": "route_more", "title": "Try another route"},
                        ],
                    )
            elif selected_id.startswith("service_"):
                route_service_id = int(selected_id.split("_", 1)[1])
                service = get_service(route_service_id)
                if service and (service["status"] != "active" or not is_service_upcoming(service["service_date"], service["service_time"])):
                    background_tasks.add_task(
                        send_button_message,
                        from_number,
                        "⌛ Sorry, that departure time has passed. Please refresh and choose a future departure.",
                        [
                            {"id": "refresh_services", "title": "Refresh times"},
                            {"id": "route_more", "title": "Choose route"},
                        ],
                    )
                    return {"status": "ok"}
                if service:
                    seats = available_seats(route_service_id)
                    if seats:
                        pending = pending_actions.get(from_number, {})
                        _prompt_payment_choice(
                            from_number,
                            route_service_id,
                            1,
                            pending.get("target_phone") or from_number,
                            pending.get("name") or customer_name,
                            service,
                            background_tasks,
                        )
                    else:
                        background_tasks.add_task(
                            send_button_message,
                            from_number,
                            "Sorry, this service has no seats available.",
                            [
                                {"id": "route_more", "title": "Choose another route"},
                            ],
                        )
                else:
                    background_tasks.add_task(
                        send_button_message,
                        from_number,
                        "Sorry, that service is no longer available.",
                        [
                            {"id": "route_more", "title": "Show routes"},
                        ],
                    )
            elif selected_id.startswith("route_"):
                route_id = selected_id.split("_", 1)[1]
                logger.info("route selected: %s by %s", route_id, from_number)
                route = get_route(route_id)
                if route:
                    try:
                        services = get_route_services(route_id)
                        for service_item in services:
                            service_item["available_seats"] = len(available_seats(service_item["id"]))
                        if services:
                            logger.info("sending %d services for route %s", len(services), route_id)
                            background_tasks.add_task(send_service_list, from_number, route, services)
                        else:
                            logger.info("no active services found for route %s", route_id)
                            background_tasks.add_task(
                                send_button_message,
                                from_number,
                                "Sorry, this route has no active services at the moment.",
                                [
                                    {"id": "route_more", "title": "Try another route"},
                                ],
                            )
                    except Exception as e:
                        logger.error("error getting services for route %s: %s", route_id, e, exc_info=True)
                        background_tasks.add_task(
                            send_button_message,
                            from_number,
                            "Sorry, error loading services. Please try again.",
                            [
                                {"id": "route_more", "title": "Try another route"},
                            ],
                        )
                else:
                    logger.warning("route not found: %s", route_id)
                    background_tasks.add_task(
                        send_button_message,
                        from_number,
                        "Sorry, that route is not available.",
                        [
                            {"id": "route_more", "title": "Show routes"},
                        ],
                    )
            else:
                background_tasks.add_task(
                    send_button_message,
                    from_number,
                    "Sorry, I could not understand that selection. Please try again.",
                    [
                        {"id": "route_help", "title": "Show routes again"},
                    ],
                )
        else:
            # Handle non-interactive messages (e.g., plain text).
            # If we're collecting an 'other' passenger's details, process those steps.
            pending = pending_actions.get(from_number)
            if msg_type == "text" and pending and pending.get("action") == "collect_other":
                body_text = message.get("text", {}).get("body", "").strip()
                if pending.get("stage") == "entry":
                    # Expect a single message like "Ravi Chaudhary, 9876543210"
                    parts = [part.strip() for part in body_text.replace(';', ',').split(',') if part.strip()]
                    if len(parts) < 2:
                        background_tasks.add_task(
                            send_text,
                            from_number,
                            "Please send both the passenger's name and a 10-digit Indian phone number separated by a comma.\nExample: Ravi Chaudhary, 9876543210",
                        )
                        return {"status": "ok"}

                    name = parts[0]
                    phone = parts[-1]
                    phone_digits = ''.join(ch for ch in phone if ch.isdigit())
                    if len(phone_digits) != 10 or not phone_digits.isdigit():
                        background_tasks.add_task(
                            send_text,
                            from_number,
                            "Please provide a valid 10-digit Indian phone number. Example: 9876543210",
                        )
                        return {"status": "ok"}

                    phone = f"91{phone_digits}"
                    booking_context = pending.get("booking_context") or {}
                    success = update_booking_passenger_details(
                        booking_context.get("route_service_id"),
                        booking_context.get("seat_numbers", []),
                        booking_context.get("original_phone") or from_number,
                        phone,
                        name,
                    )
                    pending_actions.pop(from_number, None)
                    if success:
                        # After updating passenger details for an 'other' booking,
                        # send a full booking confirmation including driver and vehicle info.
                        route_service_id = booking_context.get("route_service_id")
                        seat_numbers = booking_context.get("seat_numbers", [])
                        service = None
                        try:
                            service = get_service(route_service_id)
                        except Exception:
                            service = None

                        if service:
                            when = service["service_time"].strftime("%I:%M %p").lstrip("0")
                            seats_text = ", ".join(str(s) for s in seat_numbers)
                            price = service.get("price") or 0
                            total_amount = price * max(1, len(seat_numbers))
                            driver_lines = []
                            if service.get("driver_name"):
                                driver_lines.append(f"Driver: {service['driver_name']}")
                            if service.get("vehicle_type") and service.get("vehicle_number"):
                                driver_lines.append(f"Vehicle: {service['vehicle_type']} ({service['vehicle_number']})")
                            if service.get("driver_phone"):
                                driver_lines.append(f"Driver phone: {service['driver_phone']}")
                            driver_text = "\n".join(driver_lines)

                            status_text = (
                                f"🎉 Congratulations {name} | your {len(seat_numbers)} seat{'s' if len(seat_numbers)>1 else ''} is booked.\n"
                                f"\n🚍 Route: {service.get('short_name')}\n"
                                f"🪑 Seats: {seats_text}\n"
                                f"🕒 Departure: {when} on {service['service_date']}\n"
                                f"💰 Amount: Rs {total_amount}"
                            )
                            if driver_text:
                                status_text += f"\n\n{driver_text}"
                            status_text += "\n\n✨ Have a safe and pleasant ride!"
                            # Send final confirmation
                            background_tasks.add_task(send_text, from_number, status_text)
                        else:
                            background_tasks.add_task(
                                send_text,
                                from_number,
                                f"Booking details updated for {name} on {phone}.",
                            )
                    else:
                        background_tasks.add_task(
                            send_text,
                            from_number,
                            "I couldn't update the booking details yet. Please try again.",
                        )
                    return {"status": "ok"}

            # If the user has a completed booking and types "other", switch to collecting passenger details.
            if msg_type == "text" and pending and pending.get("action") == "await_other_post_booking":
                body_text = message.get("text", {}).get("body", "").strip().lower()
                if body_text == "other":
                    pending_actions[from_number] = {
                        "action": "collect_other",
                        "stage": "entry",
                        "booking_context": pending.get("booking_context", {}),
                    }
                    background_tasks.add_task(
                        send_text,
                        from_number,
                        "Please reply with the passenger's name and a 10-digit Indian phone number in one message, for example:\nRavi Chaudhary, 9876543210",
                    )
                    return {"status": "ok"}
                pending_actions.pop(from_number, None)

            # Otherwise, this is a fresh conversation: start with route selection.
            if msg_type == "text":
                logger.info("sending initial route selection to %s (customer: %s)", from_number, customer_name)
                try:
                    _send_route_selection_prompt(from_number, customer_name, background_tasks)
                except Exception as exc:
                    logger.error("failed to send route selection: %s", exc, exc_info=True)
                    background_tasks.add_task(
                        send_button_message,
                        from_number,
                        "Sorry, I couldn't load routes right now. Please try again later.",
                        [
                            {"id": "route_help", "title": "Retry"},
                        ],
                    )
                return {"status": "ok"}

            # fallback: send route list
            logger.info("sending route list to %s", from_number)
            try:
                _send_route_selection_prompt(from_number, customer_name, background_tasks)
            except Exception as send_exc:
                logger.error("failed to send route list: %s", send_exc, exc_info=True)
                background_tasks.add_task(
                    send_button_message,
                    from_number,
                    "Sorry, I couldn't load routes right now. Please try again later.",
                    [
                        {"id": "route_help", "title": "Retry"},
                    ],
                )
    except (KeyError, IndexError, ValueError) as exc:
        logger.warning("failed to parse webhook event: %s", exc)
        return {"status": "ignored"}
    except Exception as exc:
        logger.error("unexpected error in webhook handler: %s", exc, exc_info=True)
        return {"status": "error", "error": str(exc)}
    return {"status": "ok"}


@app.get("/")
async def website():
    return FileResponse(SITE_FILE)


@app.get("/api/routes")
async def public_routes():
    return {
        "business_name": BUSINESS_NAME,
        "whatsapp_number": WHATSAPP_CONTACT_NUMBER,
        "support_email": SUPPORT_EMAIL,
        "routes": get_routes(),
    }


@app.get("/health")
async def health():
    return {"status": "running", "service": "metrotoffice-whatsapp-bot"}


@app.get("/admin/check-whatsapp", dependencies=[Depends(require_admin)])
async def admin_check_whatsapp():
    """Admin endpoint to validate the configured WhatsApp token and phone id.

    Returns the Graph API response (status + body). Useful to debug 401 errors.
    """
    try:
        result = check_whatsapp_token()
        return {"status": "ok", "result": result}
    except Exception as exc:
        logger.error("admin/check-whatsapp failed: %s", exc, exc_info=True)
        return {"status": "error", "error": str(exc)}


# ============ Service & Driver Assignment Endpoints ============

@app.put("/admin/api/services/{service_id}/assign-driver/{driver_id}", dependencies=[Depends(require_admin)])
async def admin_assign_driver_to_service(service_id: int, driver_id: str):
    """Manually assign a driver to a service."""
    try:
        # Get the service and driver
        service = get_service(service_id)
        if not service:
            raise HTTPException(status_code=404, detail=f"Service {service_id} not found")
        
        driver = get_driver(driver_id)
        if not driver:
            raise HTTPException(status_code=404, detail=f"Driver {driver_id} not found")
        
        # Update the service with driver info
        updates = {
            "driver_id": driver_id,
            "driver_name": driver.get("name"),
            "driver_phone": driver.get("phone"),
        }
        updated_service = update_service(service_id, updates)
        
        logger.info(f"Assigned driver {driver_id} ({driver.get('name')}) to service {service_id}")
        return {"status": "assigned", "service": updated_service, "driver": driver}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to assign driver to service: {e}")
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/admin/api/services/{service_id}/view", dependencies=[Depends(require_admin)])
async def admin_view_service(service_id: int):
    """View details of a specific service with all bookings."""
    try:
        service = get_service(service_id)
        if not service:
            raise HTTPException(status_code=404, detail=f"Service {service_id} not found")
        
        manifest = get_service_manifest(service_id)
        return {
            "service_id": service_id,
            "service": service,
            "manifest": manifest,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

### END ###
