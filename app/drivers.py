"""Driver management and assignment."""
import json
import logging
from pathlib import Path
from typing import Dict, List, Optional
from .config import BOOKING_STORAGE, DATA_DIR

logger = logging.getLogger(__name__)

DRIVERS_FILE = DATA_DIR / "drivers.json"


def _ensure_drivers_file() -> None:
    """Ensure drivers.json exists."""
    if not DRIVERS_FILE.exists():
        with open(DRIVERS_FILE, "w") as f:
            json.dump({}, f, indent=2)


def get_all_drivers() -> List[Dict]:
    """Get all drivers."""
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import get_all_drivers as get_postgres_drivers
        return get_postgres_drivers()
    _ensure_drivers_file()
    with open(DRIVERS_FILE, "r") as f:
        drivers_dict = json.load(f)
    return list(drivers_dict.values())


def get_driver(driver_id: str) -> Optional[Dict]:
    """Get driver by ID."""
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import get_driver as get_postgres_driver
        return get_postgres_driver(driver_id)
    _ensure_drivers_file()
    with open(DRIVERS_FILE, "r") as f:
        drivers_dict = json.load(f)
    return drivers_dict.get(driver_id)


def add_driver(driver_id: str, name: str, phone: str, vehicle_id: Optional[str] = None) -> Dict:
    """Add a new driver."""
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import add_driver as add_postgres_driver
        return add_postgres_driver(driver_id, name, phone, vehicle_id)
    _ensure_drivers_file()
    with open(DRIVERS_FILE, "r") as f:
        drivers_dict = json.load(f)
    
    driver = {
        "driver_id": driver_id,
        "name": name,
        "phone": phone,
        "vehicle_id": vehicle_id,
        "is_active": True,
        "total_rides": 0,
        "created_at": str(__import__('datetime').datetime.now()), 
    }
    drivers_dict[driver_id] = driver
    
    with open(DRIVERS_FILE, "w") as f:
        json.dump(drivers_dict, f, indent=2)
    
    logger.info(f"Added driver: {driver_id} - {name}")
    return driver


def update_driver(driver_id: str, **updates) -> Optional[Dict]:
    """Update driver details."""
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import update_driver as update_postgres_driver
        return update_postgres_driver(driver_id, **updates)
    _ensure_drivers_file()
    with open(DRIVERS_FILE, "r") as f:
        drivers_dict = json.load(f)
    
    if driver_id not in drivers_dict:
        raise ValueError(f"Driver {driver_id} not found")
    
    drivers_dict[driver_id].update(updates)
    
    with open(DRIVERS_FILE, "w") as f:
        json.dump(drivers_dict, f, indent=2)
    
    logger.info(f"Updated driver: {driver_id}")
    return drivers_dict[driver_id]


def assign_vehicle_to_driver(driver_id: str, vehicle_id: str) -> Dict:
    """Assign vehicle to driver."""
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import assign_vehicle_to_driver as assign_postgres_vehicle
        return assign_postgres_vehicle(driver_id, vehicle_id)
    return update_driver(driver_id, vehicle_id=vehicle_id)


def get_drivers_for_route(route_id: str) -> List[Dict]:
    """Get all active drivers assigned to a route."""
    drivers = get_all_drivers()
    # In real setup, could have route_id in driver data
    return [d for d in drivers if d.get("is_active")]


def get_best_available_driver() -> Optional[Dict]:
    """Get the best available active driver (least rides assigned).
    
    This is used for auto-assignment when a booking is made.
    Returns the active driver with the fewest total_rides.
    """
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import get_best_available_driver as get_postgres_driver
        return get_postgres_driver()
    drivers = get_all_drivers()
    active_drivers = [d for d in drivers if d.get("is_active") and d.get("vehicle_id")]
    
    if not active_drivers:
        return None
    
    # Sort by total_rides (ascending) and return the first one
    best_driver = min(active_drivers, key=lambda d: d.get("total_rides", 0))
    logger.info(f"Selected driver for auto-assignment: {best_driver.get('name')} (ID: {best_driver.get('driver_id')})")
    return best_driver
