# MetroOffice Ride Operations

## Admin dashboard setup

The operations dashboard is served by the API at `/admin` and its API endpoints require HTTP Basic authentication.

1. In Render, open the `metrooffice-api` web service and add `ADMIN_USERNAME` and `ADMIN_PASSWORD` as environment variables. `render.yaml` declares these as manual secret values.
2. Use a dedicated username and a long, unique password (preferably generated and stored in a password manager). Do not put credentials in Git, the static website, or WhatsApp.
3. Redeploy/restart the API service after setting them.
4. Open `https://<your-api-host>/admin` and enter those credentials when prompted. Use the HTTPS URL only.

If the credentials are not set, admin endpoints return `503` and the dashboard remains unavailable.

## Daily operations

- **Choose a route first:** The admin now groups operations by route, then date and departure time.
- **Edit route settings:** Set the full/short name, cash fare, online fare, seat capacity, daily start/end window, and optional departure frequency in minutes. For example, start `08:00`, end `18:30`, frequency `30` generates `08:00`, `08:30`, `09:00`, and so on through `18:30`. Saving generates the selected date's rides automatically. Fares for new bookings change; already-booked seat fares remain as booked. Changing the window or frequency retains obsolete rides as `inactive`; it does not delete their booking history.
- **Add a route:** Create a unique route ID, names, fares, capacity, operating window, and optional frequency. With a frequency set, departures for the selected date are generated immediately. Leave it blank to manage individual times manually.
- **Add a departure:** Choose a time inside the selected route's start/end window and date. The departure is added to that route's configured schedule and a ride record is created for the chosen date.
- **Generate configured times:** This action creates the currently configured departures for all routes on the chosen date. It does not delete or reactivate existing rides.
- **Edit an individual ride:** Select its departure, change date/time, per-ride cash/online fares, or driver details. A departure-time change is added to the route's configured times. Rescheduling queues a WhatsApp notice for booked passengers.
- **Activate/deactivate/cancel:** `Inactive` rides remain in the admin schedule but are hidden from WhatsApp booking. Cancelling a ride also queues notices to booked passengers; it does not issue refunds or rebook anyone.
- **Passenger manifest and cash reconciliation:** Select a departure to see passenger names/phones, seats, payment types, cash due/collected, and online paid totals. Mark cash received seat by seat. Treat this manifest as confidential.

Route settings created/edited in admin are persisted in `data/routes.json` and take precedence over the initial `config/routes.yaml` values. Keep a backup of this file if using the file-backed store.

In WhatsApp, route selection no longer displays fares. After the customer selects a departure, the seat-count step shows the online fare per seat and online totals for each seat-count option. The next payment step displays both the route-configured online fare and cash fare.

WhatsApp outbound reschedule/cancellation messages may fail outside the customer-service window unless an approved template is implemented. A queued notification count is not a delivery receipt. Check provider status and contact customers through an approved channel when necessary.

Older bookings created before payment status was recorded show `unknown`; verify those manually rather than assuming their payment method.

## Production-readiness limits

The current booking store writes JSON files under `data/seat_inventory`, and pending checkout/conversation state is partly held in process memory. These changes make operations manageable for a controlled pilot, but JSON files and in-memory payment state are not a robust multi-instance production database. Before scaling or relying on it for live paid rides, migrate service, booking, payment, and idempotency records to PostgreSQL (or another durable transactional store), deploy backups, and verify the Render service's persistent-storage configuration. Test a restore and a deployment/restart before accepting real volume.

Also complete the WhatsApp production checklist: verify webhook signatures, secure/remove diagnostic endpoints as appropriate, use approved templates for out-of-window messages, and test payment-provider production callbacks and refund handling.
