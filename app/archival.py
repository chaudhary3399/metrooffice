"""End-of-day archival to PostgreSQL."""
import logging
from datetime import datetime, date
from typing import List, Dict, Optional

from .config import BOOKING_STORAGE, DATABASE_URL

logger = logging.getLogger(__name__)

try:
    import psycopg2
    from psycopg2.extras import execute_values
    HAS_PSYCOPG2 = True
except ImportError:
    HAS_PSYCOPG2 = False


def get_db_connection():
    """Get PostgreSQL connection from environment variables."""
    if not HAS_PSYCOPG2:
        return None
    
    db_url = DATABASE_URL
    if not db_url:
        return None
    
    try:
        # Parse DATABASE_URL format: postgresql://user:password@host:port/dbname
        import psycopg2.errors
        conn = psycopg2.connect(db_url)
        return conn
    except Exception as e:
        logger.error(f"Failed to connect to database: {e}")
        return None


def initialize_archive_tables() -> bool:
    """Create archive tables if they don't exist."""
    if not HAS_PSYCOPG2:
        logger.warning("psycopg2 not available, skipping database initialization")
        return False
    
    conn = get_db_connection()
    if not conn:
        logger.warning("No database connection, skipping initialization")
        return False
    
    try:
        cur = conn.cursor()
        
        # Create bookings archive table
        cur.execute("""
            CREATE TABLE IF NOT EXISTS bookings_archive (
                id SERIAL PRIMARY KEY,
                booking_id VARCHAR(50) UNIQUE,
                service_id VARCHAR(50),
                route_id VARCHAR(50),
                customer_name VARCHAR(100),
                phone_number VARCHAR(20),
                email VARCHAR(100),
                payment_type VARCHAR(20),
                amount DECIMAL(10,2),
                payment_status VARCHAR(20),
                booked_at TIMESTAMP,
                archived_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                data JSONB
            )
        """)
        
        # Create drivers archive table
        cur.execute("""
            CREATE TABLE IF NOT EXISTS drivers_archive (
                id SERIAL PRIMARY KEY,
                driver_id VARCHAR(50) UNIQUE,
                name VARCHAR(100),
                phone VARCHAR(20),
                vehicle_id VARCHAR(50),
                total_rides INT DEFAULT 0,
                date_archived DATE,
                archived_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        
        # Create vehicles archive table
        cur.execute("""
            CREATE TABLE IF NOT EXISTS vehicles_archive (
                id SERIAL PRIMARY KEY,
                vehicle_id VARCHAR(50) UNIQUE,
                number_plate VARCHAR(20),
                vehicle_type VARCHAR(50),
                total_seats INT,
                total_trips INT DEFAULT 0,
                date_archived DATE,
                archived_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        
        conn.commit()
        cur.close()
        logger.info("Archive tables initialized")
        return True
    except Exception as e:
        logger.error(f"Failed to initialize archive tables: {e}")
        return False
    finally:
        conn.close()


def archive_bookings(bookings: List[Dict], archive_date: Optional[date] = None) -> bool:
    """
    Archive completed bookings to PostgreSQL.
    Should be called at end of day with all bookings for that day.
    """
    if not HAS_PSYCOPG2 or not bookings:
        return False
    
    conn = get_db_connection()
    if not conn:
        logger.warning("No database connection, cannot archive bookings")
        return False
    
    try:
        cur = conn.cursor()
        
        values = []
        for booking in bookings:
            values.append((
                booking.get("booking_id"),
                booking.get("service_id"),
                booking.get("route_id"),
                booking.get("customer_name"),
                booking.get("phone_number"),
                booking.get("email"),
                booking.get("payment_type"),
                booking.get("amount"),
                booking.get("payment_status", "completed"),
                booking.get("booked_at"),
                booking  # Full JSON for reference
            ))
        
        execute_values(cur, """
            INSERT INTO bookings_archive 
            (booking_id, service_id, route_id, customer_name, phone_number, email, 
             payment_type, amount, payment_status, booked_at, data)
            VALUES %s
            ON CONFLICT (booking_id) DO NOTHING
        """, values)
        
        conn.commit()
        logger.info(f"Archived {cur.rowcount} bookings")
        cur.close()
        return True
    except Exception as e:
        logger.error(f"Failed to archive bookings: {e}")
        return False
    finally:
        conn.close()


def archive_daily_summary(date_archived: date, summary: Dict) -> bool:
    """Archive daily summary statistics."""
    if not HAS_PSYCOPG2:
        return False
    
    conn = get_db_connection()
    if not conn:
        return False
    
    try:
        cur = conn.cursor()
        
        # You can store this in a summary table
        # For now, just log it
        logger.info(f"Daily summary for {date_archived}: {summary}")
        
        cur.close()
        return True
    except Exception as e:
        logger.error(f"Failed to archive summary: {e}")
        return False
    finally:
        conn.close()


def get_booking_history(phone_number: str, limit: int = 10) -> List[Dict]:
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import get_booking_history as get_postgres_history
        return get_postgres_history(phone_number, limit)
    """Get booking history for a customer from archive."""
    if not HAS_PSYCOPG2:
        return []
    
    conn = get_db_connection()
    if not conn:
        return []
    
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT booking_id, service_id, route_id, payment_type, amount, booked_at
            FROM bookings_archive
            WHERE phone_number = %s
            ORDER BY booked_at DESC
            LIMIT %s
        """, (phone_number, limit))
        
        rows = cur.fetchall()
        cur.close()
        
        return [
            {
                "booking_id": row[0],
                "service_id": row[1],
                "route_id": row[2],
                "payment_type": row[3],
                "amount": float(row[4]) if row[4] else 0,
                "booked_at": row[5].isoformat() if row[5] else None
            }
            for row in rows
        ]
    except Exception as e:
        logger.error(f"Failed to get booking history: {e}")
        return []
    finally:
        conn.close()


def get_customer_stats(phone_number: str) -> Optional[Dict]:
    if BOOKING_STORAGE == "postgres":
        from .postgres_store import get_customer_stats as get_postgres_stats
        return get_postgres_stats(phone_number)
    """Get customer statistics from booking archive."""
    if not HAS_PSYCOPG2:
        return None
    
    conn = get_db_connection()
    if not conn:
        return None
    
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT 
                COUNT(*) as total_bookings,
                SUM(amount) as total_spent,
                MAX(booked_at) as last_booking
            FROM bookings_archive
            WHERE phone_number = %s AND payment_status = 'completed'
        """, (phone_number,))
        
        row = cur.fetchone()
        cur.close()
        
        if row:
            return {
                "total_bookings": row[0] or 0,
                "total_spent": float(row[1]) if row[1] else 0,
                "last_booking": row[2].isoformat() if row[2] else None
            }
        return None
    except Exception as e:
        logger.error(f"Failed to get customer stats: {e}")
        return None
    finally:
        conn.close()


def get_daily_passengers(for_date: Optional[date] = None) -> List[Dict]:
    """
    Get all passengers (name + phone) for a specific day from bookings_archive.
    Returns list sorted by customer_name.
    """
    if not HAS_PSYCOPG2:
        return []
    
    if not for_date:
        for_date = datetime.now().date()
    
    conn = get_db_connection()
    if not conn:
        return []
    
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT DISTINCT customer_name, phone_number
            FROM bookings_archive
            WHERE DATE(booked_at) = %s AND payment_status = 'completed'
            ORDER BY customer_name
        """, (for_date,))
        
        rows = cur.fetchall()
        cur.close()
        
        return [
            {
                "customer_name": row[0],
                "phone_number": row[1]
            }
            for row in rows
        ]
    except Exception as e:
        logger.error(f"Failed to get daily passengers: {e}")
        return []
    finally:
        conn.close()


def get_daily_passengers_summary(for_date: Optional[date] = None) -> Dict:
    """Get summary of daily passengers including count and totals."""
    if not HAS_PSYCOPG2:
        return {}
    
    if not for_date:
        for_date = datetime.now().date()
    
    conn = get_db_connection()
    if not conn:
        return {}
    
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT 
                COUNT(*) as total_bookings,
                COUNT(DISTINCT phone_number) as unique_passengers,
                SUM(amount) as total_revenue,
                ARRAY_AGG(DISTINCT payment_type) as payment_types
            FROM bookings_archive
            WHERE DATE(booked_at) = %s AND payment_status = 'completed'
        """, (for_date,))
        
        row = cur.fetchone()
        cur.close()
        
        if row:
            return {
                "date": for_date.isoformat(),
                "total_bookings": row[0] or 0,
                "unique_passengers": row[1] or 0,
                "total_revenue": float(row[2]) if row[2] else 0,
                "payment_types": list(row[3]) if row[3] else []
            }
        return {}
    except Exception as e:
        logger.error(f"Failed to get daily summary: {e}")
        return {}
    finally:
        conn.close()
