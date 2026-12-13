# Driver, Vehicle & Notification System Setup

## Overview

This system manages drivers, vehicles, and sends automated notifications to users and drivers 10 minutes before each ride. All booking operations remain fast (JSON-based), while analytics and historical data are archived daily to PostgreSQL.

## Architecture

```
FAST LAYER (During Booking):
├── JSON files for drivers.json, vehicles.json
├── < 100ms response time
└── No database calls

NOTIFICATION LAYER (Scheduled):
├── Background scheduler (runs every 5 minutes)
├── Checks for rides departing in ~10 minutes
├── Sends WhatsApp to: driver, passengers, admin
└── 0 impact on booking performance

ARCHIVE LAYER (End of Day):
├── Batch insert to PostgreSQL
├── Preserves historical data
├── Enables customer analytics
└── Async task (no blocking)
```

## Files Added

1. **app/drivers.py** - Driver management
   - Add/update drivers
   - Assign vehicles to drivers
   - Track driver info (name, phone, vehicle_id)

2. **app/vehicles.py** - Vehicle management
   - Add/update vehicles
   - Store vehicle info (number plate, type, seats)
   - Assign drivers to vehicles

3. **app/notifications.py** - Pre-ride notifications
   - 10-min before ride notifications
   - Sends to: driver, passengers, admin
   - Formats pickup point, vehicle details, driver info

4. **app/archival.py** - End-of-day archival
   - Batch insert bookings to PostgreSQL
   - Retrieve customer statistics
   - Query booking history

5. **app/scheduler.py** - Background scheduler
   - Runs every 5 minutes
   - Triggers notifications
   - Manages daily archival

6. **app/main.py** (updated)
   - New admin endpoints for drivers/vehicles
   - Startup initialization
   - Customer stats endpoints

## Admin API Endpoints

### Driver Management

**List all drivers:**
```bash
GET /admin/api/drivers
```

**Add a new driver:**
```bash
POST /admin/api/drivers
{
  "driver_id": "D001",
  "name": "John Doe",
  "phone": "919876543210",
  "vehicle_id": "V001"
}
```

**Update driver:**
```bash
PUT /admin/api/drivers/{driver_id}
{
  "name": "John Updated",
  "vehicle_id": "V002"
}
```

### Vehicle Management

**List all vehicles:**
```bash
GET /admin/api/vehicles
```

**Add a new vehicle:**
```bash
POST /admin/api/vehicles
{
  "vehicle_id": "V001",
  "number_plate": "DL-01-AB-1234",
  "vehicle_type": "sedan",
  "total_seats": 4
}
```

**Update vehicle:**
```bash
PUT /admin/api/vehicles/{vehicle_id}
{
  "vehicle_type": "suv",
  "total_seats": 5
}
```

### Customer Analytics

**Get customer stats (bookings, spending, recency):**
```bash
GET /admin/api/customers/{phone_number}/stats
```

**Get customer booking history:**
```bash
GET /admin/api/customers/{phone_number}/bookings?limit=10
```

## Setup Steps

### 1. Install Dependencies
```bash
cd /path/to/metrooffice
pip install -r requirements.txt
```

### 2. Add Environment Variables (Render)

Go to Render Dashboard → Settings → Environment Variables:

```
# For git persistence (already added)
GIT_TOKEN=your_github_token

# For PostgreSQL archival (optional)
DATABASE_URL=postgresql://user:password@host:port/dbname
```

### 3. Initialize Drivers & Vehicles

Use admin endpoints to add drivers and vehicles:

```bash
# Add a vehicle
curl -X POST https://your-app.onrender.com/admin/api/vehicles \
  -H "Content-Type: application/json" \
  -u "admin_username:admin_password" \
  -d '{
    "vehicle_id": "V001",
    "number_plate": "DL-01-XY-1234",
    "vehicle_type": "sedan",
    "total_seats": 4
  }'

# Add a driver
curl -X POST https://your-app.onrender.com/admin/api/drivers \
  -H "Content-Type: application/json" \
  -u "admin_username:admin_password" \
  -d '{
    "driver_id": "D001",
    "name": "Ramesh Kumar",
    "phone": "919876543210",
    "vehicle_id": "V001"
  }'
```

### 4. Assign Driver to Rides

When creating a service/ride, include `driver_id`:

```python
# In booking.py or main.py
service = {
    "service_id": "...",
    "route_id": "route_1",
    "departure_time": "07:30",
    "driver_id": "D001",  # <-- Add this
    "bookings": [...]
}
```

### 5. Redeploy to Render
```bash
git add .
git commit -m "Add driver, vehicle & notification system"
git push
```

## How It Works

### Pre-Ride Notifications (10 min before)

1. **Scheduler checks every 5 minutes** for rides departing soon
2. **For each ride in the 10-min window:**
   - Sends driver WhatsApp: passenger list + payment type
   - Sends each passenger: pickup point, vehicle, driver details
   - Sends admin: ride summary (optional)

**Driver Message Example:**
```
*Ride Briefing - Ramesh Kumar*

📋 *Passengers (3):*
• Priya Singh (919111111111)
• Amit Patel (919222222222)
• Neha Gupta (919333333333)

💰 *Payment Type:* CASH
⚠️ COLLECT CASH on completion

Please confirm receipt. Safe ride! 🚗
```

**Passenger Message Example:**
```
*Your Ride is Ready! 🚗*

Hi Priya Singh,

Your ride departs in 10 minutes at *7:30 AM*

📍 *Pickup Point:* Botanical Metro -> Sector 144

🚗 *Vehicle:* Sedan - DL-01-XY-1234

👨‍💼 *Driver:* Ramesh Kumar
📞 *Contact:* 919876543210

Be ready at pickup point. Thank you for choosing us! 🙏
```

### End-of-Day Archival

**Automatically runs at end of day:**
1. Collects all completed bookings for the day
2. Batch inserts to PostgreSQL `bookings_archive` table
3. No impact on real-time booking performance
4. Enables customer analytics

**Archived data includes:**
- Booking ID, service ID, route ID
- Customer name, phone, email
- Payment type and amount
- Booking timestamp

## Data Files

- **data/drivers.json** - Stores driver information (fast access)
- **data/vehicles.json** - Stores vehicle information (fast access)
- **config/routes.yaml** - Git-persisted routes (already set up)
- **PostgreSQL** - Archived bookings (optional, for analytics)

## Performance

✅ **Booking: < 100ms** (JSON-based, no database)
✅ **Notifications: Async** (doesn't block bookings)
✅ **Archival: Async** (batch insert, non-blocking)
✅ **Free tier: Fully supported** (no extra infrastructure needed)

## Troubleshooting

### Notifications not sending?
- Check if scheduler is running: `logs | grep "Notification scheduler"`
- Verify driver_id is assigned to service
- Check WhatsApp token is valid

### Database connection errors?
- Archival is optional. If `DATABASE_URL` not set, it logs warning and continues
- Remove `DATABASE_URL` to disable archival

### Performance degradation?
- Scheduler runs every 5 minutes (low overhead)
- JSON files are small (< 1MB typically)
- If > 100 drivers, consider moving to Redis

## Next Steps

1. **Add to your admin panel** (site/admin.html):
   - UI to manage drivers/vehicles
   - Display customer analytics
   - View upcoming rides

2. **Enhance notifications:**
   - Add ride location map link
   - ETA updates
   - Emergency contact option

3. **Analytics dashboard:**
   - Most frequent customers
   - Peak booking times
   - Driver performance

4. **Promotion campaigns:**
   - Target frequent riders
   - Loyalty discounts
   - Referral rewards

## Questions?

For issues or enhancements, check:
- Logs: `Render dashboard → Logs`
- Database: `PostgreSQL admin panel`
- Routes: Git history (all changes tracked)
