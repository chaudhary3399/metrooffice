"""Pre-ride notifications (10 min before departure)."""
import logging
from datetime import datetime, timedelta
from typing import Dict, List
from zoneinfo import ZoneInfo

from .bookings import get_routes, list_services_for_date, get_service, get_route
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
        ten_min_later = now + timedelta(minutes=10)
        ten_min_window_start = now + timedelta(minutes=9, seconds=30)
        ten_min_window_end = now + timedelta(minutes=10, seconds=30)
        
        logger.info(f"Checking for rides in 10-min window: {ten_min_window_start} to {ten_min_window_end}")
        
        # Get today's services
        services = list_services_for_date(now.date())
        
        for service in services:
            if service.get("status") not in ["active", "confirmed"]:
                continue
            
            # Service time is in HH:MM:SS format
            service_time_str = service.get("service_time", "")
            if not service_time_str:
                logger.debug(f"Service {service.get('id')} missing service_time")
                continue
            
            # Parse service time (handle both HH:MM:SS and HH:MM formats)
            try:
                parts = service_time_str.split(":")
                h = int(parts[0])
                m = int(parts[1])
                service_datetime = now.replace(hour=h, minute=m, second=0, microsecond=0)
            except (ValueError, IndexError) as e:
                logger.debug(f"Could not parse service_time '{service_time_str}': {e}")
                continue
            
            # Check if service is in the 10-min window
            if not (ten_min_window_start <= service_datetime <= ten_min_window_end):
                continue
            
            logger.info(f"Found ride in 10-min window: {service.get('short_name')} at {service_time_str}")
            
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
            
            # Get passengers
            bookings = service.get("bookings", [])
            passengers = [
                {
                    "customer_name": b.get("customer_name"),
                    "phone_number": b.get("phone_number")
                }
                for b in bookings if b.get("status") == "booked"
            ]
            
            if not passengers:
                logger.debug(f"Service {service.get('id')} has no booked passengers")
                continue
            
            # Determine payment type (mixed or single) based on payment_method
            payment_methods = set(b.get("payment_method", "cash") for b in bookings if b.get("status") == "booked")
            payment_type = "mixed" if len(payment_methods) > 1 else list(payment_methods)[0] if payment_methods else "cash"
            logger.info(f"Payment methods for service: {payment_methods} -> {payment_type}")
            
            vehicle_info = f"{vehicle.get('vehicle_type', 'Car')} - {vehicle.get('number_plate')}"
            pickup_point = route.get("short_name", route.get("name", "Pickup"))
            
            # Send driver notification
            send_driver_notification(
                driver_phone=driver.get("phone"),
                driver_name=driver.get("name"),
                passengers=passengers,
                payment_type=payment_type
            )
            
            # Send user notifications
            for booking in bookings:
                if booking.get("status") == "booked":
                    send_user_notification(
                        user_phone=booking.get("phone_number"),
                        user_name=booking.get("customer_name"),
                        pickup_point=pickup_point,
                        vehicle_info=vehicle_info,
                        driver_name=driver.get("name"),
                        driver_phone=driver.get("phone"),
                        departure_time=service_time_str
                    )
            
            # Send admin notification
            if admin_phones:
                send_admin_notification(
                    admin_phones=admin_phones,
                    route_name=route.get("name", route_id),
                    departure_time=service_time_str,
                    vehicle_info=vehicle_info,
                    driver_name=driver.get("name"),
                    passenger_count=len(passengers)
                )
            
            logger.info(f"Pre-ride notifications sent for service {service.get('service_id')}")
    
    except Exception as e:
        logger.error(f"Error checking pre-ride notifications: {e}")
