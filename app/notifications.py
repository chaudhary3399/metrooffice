"""Pre-ride notifications (10 min before departure)."""
import logging
from datetime import datetime, timedelta, time as datetime_time
from typing import Dict, List
from zoneinfo import ZoneInfo

from .bookings import (
    get_route,
    get_service_manifest,
    list_services_for_date,
    mark_preride_notification_sent,
)
from .drivers import get_driver
from .vehicles import get_vehicle
from .whatsapp import send_text

logger = logging.getLogger(__name__)
BUSINESS_TIMEZONE = ZoneInfo("Asia/Kolkata")


def _format_time_12hr(time_str: str) -> str:
    """Convert HH:MM to 12-hour format (e.g., '07:30' -> '7:30 AM')."""
    try:
        h, m = map(int, time_str.split(":"))
        ampm = "AM" if h < 12 else "PM"
        h = h if h <= 12 else h - 12
        h = 12 if h == 0 else h
        return f"{h}:{m:02d} {ampm}"
    except:
        return time_str


def send_driver_notification(driver_phone: str, driver_name: str, passengers: List[Dict], payment_type: str) -> bool:
    """Send notification to driver with passenger details and payment type."""
    try:
        passenger_list = "\n".join([
            f"• {p['customer_name']} ({p['phone_number']})"
            for p in passengers
        ])
        
        message = f"""
*Ride Briefing - {driver_name}*

📋 *Passengers ({len(passengers)}):*
{passenger_list}

💰 *Payment Type:* {payment_type.upper()}
{'⚠️ COLLECT CASH on completion' if payment_type == 'cash' else '✅ Payment handled online'}

Please confirm receipt. Safe ride! 🚗
"""
        send_text(driver_phone, message)
        logger.info(f"Driver notification sent to {driver_name} ({driver_phone})")
        return True
    except Exception as e:
        logger.error(f"Failed to send driver notification: {e}")
        return False


def send_user_notification(user_phone: str, user_name: str, pickup_point: str, 
                          vehicle_info: str, driver_name: str, driver_phone: str,
                          departure_time: str) -> bool:
    """Send notification to user with ride details."""
    try:
        time_12hr = _format_time_12hr(departure_time)
        
        message = f"""
*Your Ride is Ready! 🚗*

Hi {user_name},

Your ride departs in 10 minutes at *{time_12hr}*

📍 *Pickup Point:* {pickup_point}

🚗 *Vehicle:* {vehicle_info}

👨‍💼 *Driver:* {driver_name}
📞 *Contact:* {driver_phone}

Be ready at pickup point. Thank you for choosing us! 🙏
"""
        send_text(user_phone, message)
        logger.info(f"User notification sent to {user_name} ({user_phone})")
        return True
    except Exception as e:
        logger.error(f"Failed to send user notification: {e}")
        return False


def send_admin_notification(admin_phones: List[str], route_name: str, 
                           departure_time: str, vehicle_info: str, 
                           driver_name: str, passenger_count: int) -> bool:
    """Send notification to admin(s) about upcoming ride."""
    try:
        time_12hr = _format_time_12hr(departure_time)
        
        message = f"""
*Admin Alert: Ride Departing Soon ⏰*

📍 *Route:* {route_name}
🕐 *Departure:* {time_12hr}
🚗 *Vehicle:* {vehicle_info}
👨‍💼 *Driver:* {driver_name}
👥 *Passengers:* {passenger_count}

Please monitor this ride. 📋
"""
        for admin_phone in admin_phones:
            send_text(admin_phone, message)
        
        logger.info(f"Admin notifications sent to {len(admin_phones)} admin(s)")
        return True
    except Exception as e:
        logger.error(f"Failed to send admin notification: {e}")
        return False


def check_and_send_preride_notifications(admin_phones: List[str]) -> None:
    """
    Check for rides departing in ~10 minutes and send notifications.
    Should be called every 5 minutes by a background scheduler.
    """
    try:
        now = datetime.now(BUSINESS_TIMEZONE)
        # The scheduler runs every five minutes. A one-minute window around T-10
        # can be missed entirely, so send on the first check within T-10 through
        # departure, and persist a marker to avoid duplicate messages.
        due_before = now + timedelta(minutes=10)
        
        logger.info("Checking for rides departing between now and %s", due_before)
        
        # Get today's services
        services = list_services_for_date(now.date())
        
        for service in services:
            if service.get("status") not in ["active", "confirmed"]:
                continue
            
            # Service time is in HH:MM:SS format
            service_time_value = service.get("service_time")
            if not service_time_value:
                logger.debug(f"Service {service.get('id')} missing service_time")
                continue
            
            try:
                service_time = (
                    service_time_value
                    if isinstance(service_time_value, datetime_time)
                    else datetime_time.fromisoformat(str(service_time_value))
                )
                service_datetime = datetime.combine(
                    now.date(), service_time, tzinfo=BUSINESS_TIMEZONE
                )
            except (ValueError, TypeError) as e:
                logger.debug("Could not parse service_time %r: %s", service_time_value, e)
                continue
            
            if not (now <= service_datetime <= due_before):
                continue

            manifest = get_service_manifest(service["id"])
            if not manifest or manifest["service"].get("preride_notification_sent_at"):
                continue
            
            logger.info(
                "Found ride within 10 minutes: %s at %s",
                service.get("short_name"),
                service_time.isoformat(timespec="minutes"),
            )
            
            # Get route and vehicle info
            route_id = service.get("route_id")
            route = get_route(route_id)
            if not route:
                logger.debug(f"Route {route_id} not found")
                continue
            
            driver_id = service.get("driver_id")
            if not driver_id:
                logger.warning(f"Service {service.get('id')} has no driver assigned yet")
                continue
                
            driver = get_driver(driver_id)
            if not driver:
                logger.warning(f"Driver {driver_id} not found")
                continue
            
            vehicle_id = driver.get("vehicle_id")
            vehicle = get_vehicle(vehicle_id) if vehicle_id else None
            
            if not vehicle:
                logger.warning(f"Vehicle {vehicle_id} not found for driver {driver_id}")
                continue
            
            passengers = manifest["passengers"]
            
            if not passengers:
                logger.debug(f"Service {service.get('id')} has no booked passengers")
                continue
            
            # Determine payment type (mixed or single) based on payment_method
            payment_methods = {p.get("payment_method", "cash") for p in passengers}
            payment_type = "mixed" if len(payment_methods) > 1 else list(payment_methods)[0] if payment_methods else "cash"
            logger.info(f"Payment methods for service: {payment_methods} -> {payment_type}")
            
            vehicle_info = f"{vehicle.get('vehicle_type', 'Car')} - {vehicle.get('number_plate')}"
            pickup_point = route.get("short_name", route.get("name", "Pickup"))
            
            # Send driver notification
            sends_succeeded = send_driver_notification(
                driver_phone=driver.get("phone"),
                driver_name=driver.get("name"),
                passengers=passengers,
                payment_type=payment_type
            )
            
            # Send user notifications
            for passenger in passengers:
                sends_succeeded = send_user_notification(
                    user_phone=passenger.get("phone_number"),
                    user_name=passenger.get("customer_name"),
                    pickup_point=pickup_point,
                    vehicle_info=vehicle_info,
                    driver_name=driver.get("name"),
                    driver_phone=driver.get("phone"),
                    departure_time=service_time.isoformat(timespec="minutes")
                ) and sends_succeeded
            
            # Send admin notification
            if admin_phones:
                sends_succeeded = send_admin_notification(
                    admin_phones=admin_phones,
                    route_name=route.get("name", route_id),
                    departure_time=service_time.isoformat(timespec="minutes"),
                    vehicle_info=vehicle_info,
                    driver_name=driver.get("name"),
                    passenger_count=len(passengers)
                ) and sends_succeeded
            
            if sends_succeeded:
                mark_preride_notification_sent(service["id"], now.isoformat())
                logger.info("Pre-ride notifications sent for service %s", service["id"])
    
    except Exception as e:
        logger.error(f"Error checking pre-ride notifications: {e}")
