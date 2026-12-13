"""Background scheduler for notifications and archival."""
import logging
from datetime import datetime, time, date
from threading import Thread, Event
from time import sleep
from zoneinfo import ZoneInfo

from .config import ADMIN_USERNAME, BOOKING_STORAGE, SERVICE_END_HOUR
from .notifications import check_and_send_preride_notifications
from .archival import archive_bookings, initialize_archive_tables
from .bookings import list_services_for_date

logger = logging.getLogger(__name__)
BUSINESS_TIMEZONE = ZoneInfo("Asia/Kolkata")

_scheduler_thread: Thread = None
_scheduler_stop_event: Event = None
_last_archival_date: date = None  # Track last archival to run only once per day


def start_notification_scheduler(admin_phones: list = None):
    """Start background scheduler for pre-ride notifications."""
    global _scheduler_thread, _scheduler_stop_event
    
    if _scheduler_thread and _scheduler_thread.is_alive():
        logger.info("Scheduler already running")
        return
    
    if not admin_phones:
        admin_phones = []
    
    _scheduler_stop_event = Event()
    _scheduler_thread = Thread(
        target=_notification_loop,
        args=(admin_phones,),
        daemon=True,
        name="NotificationScheduler"
    )
    _scheduler_thread.start()
    logger.info("Notification scheduler started")


def _notification_loop(admin_phones: list):
    """Background loop that runs every 5 minutes."""
    global _last_archival_date
    
    while not _scheduler_stop_event.is_set():
        try:
            now = datetime.now(BUSINESS_TIMEZONE)
            
            # Check every 5 minutes for upcoming rides
            check_and_send_preride_notifications(admin_phones)
            
            # Check if it's time for end-of-day archival (after SERVICE_END_HOUR)
            # Run only once per day to avoid duplicates
            if BOOKING_STORAGE != "postgres" and now.hour >= SERVICE_END_HOUR and _last_archival_date != now.date():
                logger.info(f"Running end-of-day archival for {now.date()}")
                run_daily_archival()
                _last_archival_date = now.date()
        
        except Exception as e:
            logger.error(f"Error in notification loop: {e}")
        
        # Sleep for 5 minutes
        _scheduler_stop_event.wait(timeout=300)  # 5 minutes


def run_daily_archival():
    """Archive completed bookings at end of day (async task)."""
    try:
        # Initialize tables if needed
        initialize_archive_tables()
        
        # Get today's completed bookings
        today = datetime.now(BUSINESS_TIMEZONE).date()
        services = list_services_for_date(today)
        
        # Collect all completed bookings
        all_bookings = []
        for service in services:
            if service.get("status") not in ["completed", "cancelled"]:
                continue
            
            bookings = service.get("bookings", [])
            for booking in bookings:
                if booking.get("status") == "booked":
                    booking["service_id"] = service.get("service_id")
                    booking["route_id"] = service.get("route_id")
                    all_bookings.append(booking)
        
        if all_bookings:
            archive_bookings(all_bookings, today)
            logger.info(f"Archived {len(all_bookings)} bookings for {today}")
        else:
            logger.info(f"No bookings to archive for {today}")
    
    except Exception as e:
        logger.error(f"Error during daily archival: {e}")


def stop_scheduler():
    """Stop the background scheduler."""
    global _scheduler_thread, _scheduler_stop_event
    
    if _scheduler_stop_event:
        _scheduler_stop_event.set()
    
    if _scheduler_thread and _scheduler_thread.is_alive():
        _scheduler_thread.join(timeout=5)
        logger.info("Scheduler stopped")
