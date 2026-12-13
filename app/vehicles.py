"""Vehicle management."""
import json
import logging
from pathlib import Path
from typing import Dict, List, Optional
from .config import BOOKING_STORAGE, DATA_DIR

logger = logging.getLogger(__name__)

VEHICLES_FILE = DATA_DIR / "vehicles.json"


def _ensure_vehicles_file() -> None:
    """Ensure vehicles.json exists."""
    if not VEHICLES_FILE.exists():
        with open(VEHICLES_FILE, "w") as f:
            json.dump({}, f, indent=2)


def get_all_vehicles() -> List[Dict]:
    """Get all vehicles."""
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import get_all_vehicles as get_postgres_vehicles
        return get_postgres_vehicles()
    _ensure_vehicles_file()
    with open(VEHICLES_FILE, "r") as f:
        vehicles_dict = json.load(f)
    return list(vehicles_dict.values())


def get_vehicle(vehicle_id: str) -> Optional[Dict]:
    """Get vehicle by ID."""
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import get_vehicle as get_postgres_vehicle
        return get_postgres_vehicle(vehicle_id)
    _ensure_vehicles_file()
    with open(VEHICLES_FILE, "r") as f:
        vehicles_dict = json.load(f)
    return vehicles_dict.get(vehicle_id)


def add_vehicle(vehicle_id: str, number_plate: str, vehicle_type: str, total_seats: int) -> Dict:
    """Add a new vehicle."""
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import add_vehicle as add_postgres_vehicle
        return add_postgres_vehicle(vehicle_id, number_plate, vehicle_type, total_seats)
    _ensure_vehicles_file()
    with open(VEHICLES_FILE, "r") as f:
        vehicles_dict = json.load(f)
    
    vehicle = {
        "vehicle_id": vehicle_id,
        "number_plate": number_plate,
        "vehicle_type": vehicle_type,  # e.g., "sedan", "suv", "van"
        "total_seats": total_seats,
        "is_active": True,
        "current_driver_id": None,
        "total_trips": 0,
        "created_at": str(__import__('datetime').datetime.now()),
    }
    vehicles_dict[vehicle_id] = vehicle
    
    with open(VEHICLES_FILE, "w") as f:
        json.dump(vehicles_dict, f, indent=2)
    
    logger.info(f"Added vehicle: {vehicle_id} - {number_plate}")
    return vehicle


def update_vehicle(vehicle_id: str, **updates) -> Optional[Dict]:
    """Update vehicle details."""
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import update_vehicle as update_postgres_vehicle
        return update_postgres_vehicle(vehicle_id, **updates)
    _ensure_vehicles_file()
    with open(VEHICLES_FILE, "r") as f:
        vehicles_dict = json.load(f)
    
    if vehicle_id not in vehicles_dict:
        raise ValueError(f"Vehicle {vehicle_id} not found")
    
    vehicles_dict[vehicle_id].update(updates)
    
    with open(VEHICLES_FILE, "w") as f:
        json.dump(vehicles_dict, f, indent=2)
    
    logger.info(f"Updated vehicle: {vehicle_id}")
    return vehicles_dict[vehicle_id]


def assign_driver_to_vehicle(vehicle_id: str, driver_id: str) -> Dict:
    """Assign driver to vehicle."""
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import assign_vehicle_to_driver
        return assign_vehicle_to_driver(driver_id, vehicle_id)
    return update_vehicle(vehicle_id, current_driver_id=driver_id)
