from datetime import date, time, timedelta

import pytest
import yaml
from fastapi.testclient import TestClient

from app import bookings
from app import main
from app import whatsapp


def _setup_route_store(monkeypatch, tmp_path):
    data_dir = tmp_path / "data"
    seat_dir = data_dir / "seat_inventory"
    route_file = tmp_path / "routes.yaml"
    route_file.write_text(
        yaml.safe_dump(
            {
                "routes": [
                    {
                        "id": "office",
                        "name": "Metro to Office",
                        "short_name": "Metro → Office",
                        "price": 100,
                        "cash_price": 100,
                        "online_price": 80,
                        "total_seats": 4,
                        "service_start_time": "10:00",
                        "service_end_time": "12:00",
                        "service_times": ["09:00", "10:00", "10:30", "12:00", "12:30"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(bookings, "DATA_DIR", data_dir)
    monkeypatch.setattr(bookings, "SEAT_DIR", seat_dir)
    monkeypatch.setattr(bookings, "BOOKINGS_FILE", data_dir / "bookings.json")
    monkeypatch.setattr(bookings, "CUSTOMERS_FILE", data_dir / "customers.json")
    monkeypatch.setattr(bookings, "ROUTES_FILE", route_file)
    return data_dir


def test_route_window_limits_whatsapp_departures_and_booking(monkeypatch, tmp_path):
    _setup_route_store(monkeypatch, tmp_path)
    service_date = bookings.local_today() + timedelta(days=1)
    bookings.seed_services_for_date(service_date)

    route = bookings.get_routes()[0]
    assert route["service_times"] == ["10:00", "10:30", "12:00"]
    assert bookings.get_route_services("office") == [
        service for service in bookings.get_route_services("office")
        if service["service_time"] >= time(10, 0)
    ]

    before_window_id = bookings._service_id_for("office", service_date, time(9, 0))
    assert bookings.get_service(before_window_id) is None


def test_route_frequency_generates_repeating_departures_within_daily_window(monkeypatch, tmp_path):
    _setup_route_store(monkeypatch, tmp_path)

    route = bookings.update_route(
        "office",
        {
            "service_start_time": "08:00",
            "service_end_time": "10:00",
            "frequency_minutes": 30,
        },
    )

    assert route["frequency_minutes"] == 30
    assert route["service_times"] == [
        "08:00", "08:30", "09:00", "09:30", "10:00",
    ]


def test_changing_frequency_materializes_schedule_and_inactivates_removed_time(monkeypatch, tmp_path):
    _setup_route_store(monkeypatch, tmp_path)
    monkeypatch.setattr(main, "ADMIN_USERNAME", "route-admin")
    monkeypatch.setattr(main, "ADMIN_PASSWORD", "test-only-password")
    client = TestClient(main.app)
    auth = ("route-admin", "test-only-password")
    service_date = bookings.local_today() + timedelta(days=1)
    old_service = bookings.add_route_departure("office", service_date, time(10, 15))

    response = client.patch(
        "/admin/api/routes/office",
        auth=auth,
        json={
            "frequency_minutes": 30,
            "service_start_time": "10:00",
            "service_end_time": "12:00",
            "service_date": service_date.isoformat(),
        },
    )

    assert response.status_code == 200
    services = bookings.list_services_for_date(service_date)
    active_times = [row["service_time"].strftime("%H:%M") for row in services if row["status"] == "active"]
    assert active_times == ["10:00", "10:30", "11:00", "11:30", "12:00"]
    assert bookings.get_service(old_service["id"])["status"] == "inactive"


def test_admin_can_add_route_and_departure_and_preserve_inactive_rows(monkeypatch, tmp_path):
    _setup_route_store(monkeypatch, tmp_path)
    new_route = bookings.create_route(
        {
            "route_id": "airport",
            "name": "Metro to Airport",
            "short_name": "Metro → Airport",
            "cash_price": 200,
            "online_price": 175,
            "total_seats": 3,
            "service_start_time": "06:00",
            "service_end_time": "22:00",
        }
    )
    assert new_route["service_times"] == []
    service_date = bookings.local_today() + timedelta(days=1)

    with pytest.raises(ValueError, match="within this route"):
        bookings.add_route_departure("airport", service_date, time(5, 30))

    service = bookings.add_route_departure("airport", service_date, time(10, 15))
    assert service["cash_price"] == 200
    assert service["online_price"] == 175
    assert bookings.set_service_status(service["id"], "inactive")["status"] == "inactive"
    assert bookings.list_services_for_date(service_date)[0]["status"] == "inactive"


def test_route_price_and_name_changes_apply_to_new_fares_not_existing_bookings(monkeypatch, tmp_path):
    _setup_route_store(monkeypatch, tmp_path)
    service_date = bookings.local_today() + timedelta(days=1)
    service = bookings.add_route_departure("office", service_date, time(10, 30))
    assert bookings.book_seats(service["id"], 1, "919999999991", "Existing Cash", 100, "cash")[0]
    assert bookings.book_seats(service["id"], 1, "919999999992", "Existing Online", 80, "online")[0]

    route = bookings.update_route(
        "office",
        {"name": "New Full Name", "short_name": "New Short", "cash_price": 125, "online_price": 99},
    )
    refreshed = bookings.get_service(service["id"])
    manifest = bookings.get_service_manifest(service["id"])

    assert route["name"] == "New Full Name"
    assert refreshed["short_name"] == "New Short"
    assert refreshed["cash_price"] == 125
    assert refreshed["online_price"] == 99
    assert [p["amount"] for p in manifest["passengers"]] == [100, 80]


def test_seat_count_prompt_displays_online_total_and_route_picker_has_no_fare(monkeypatch):
    payloads = []
    monkeypatch.setattr(whatsapp, "_post", lambda payload: payloads.append(payload) or payload)
    route = {"route_id": "office", "name": "Metro to Office", "short_name": "Metro → Office", "price": 100}
    whatsapp.send_route_list("919999999991", [route])
    whatsapp.send_seat_count_prompt(
        "919999999991",
        {"id": 123, "short_name": "Metro → Office", "online_price": 81.5},
        3,
    )

    route_payload, seats_payload = payloads
    assert "100" not in str(route_payload)
    seat_rows = seats_payload["interactive"]["action"]["sections"][0]["rows"]
    assert seat_rows[0]["description"] == "Online total Rs 81.5"
    assert "Cash fare will be shown in the next step" in seats_payload["interactive"]["body"]["text"]


def test_select_time_row_shows_online_price_inline(monkeypatch):
    payloads = []
    monkeypatch.setattr(whatsapp, "_post", lambda payload: payloads.append(payload) or payload)

    whatsapp.send_service_list(
        "919999999991",
        {"short_name": "Metro → Office"},
        [{
            "id": 123,
            "service_date": date(2026, 10, 18),
            "service_time": time(9, 0),
            "online_price": 50,
            "available_seats": 4,
        }],
    )

    row = payloads[0]["interactive"]["action"]["sections"][0]["rows"][0]
    assert row["title"] == "Oct 18 9AM ₹50"
    assert "online fare" in row["description"]


def test_authenticated_route_admin_api_can_create_edit_and_add_departure(monkeypatch, tmp_path):
    _setup_route_store(monkeypatch, tmp_path)
    monkeypatch.setattr(main, "ADMIN_USERNAME", "route-admin")
    monkeypatch.setattr(main, "ADMIN_PASSWORD", "test-only-password")
    client = TestClient(main.app)
    auth = ("route-admin", "test-only-password")

    created = client.post(
        "/admin/api/routes",
        auth=auth,
        json={
            "route_id": "market",
            "name": "Metro to Market",
            "short_name": "Metro → Market",
            "cash_price": 120,
            "online_price": 105,
            "total_seats": 4,
            "service_start_time": "08:00",
            "service_end_time": "18:00",
        },
    )
    assert created.status_code == 200

    changed = client.patch(
        "/admin/api/routes/market",
        auth=auth,
        json={"cash_price": 125, "online_price": 110, "service_start_time": "09:00"},
    )
    assert changed.status_code == 200
    assert changed.json()["route"]["cash_price"] == 125
    assert changed.json()["route"]["online_price"] == 110

    service_date = bookings.local_today() + timedelta(days=1)
    departure = client.post(
        "/admin/api/routes/market/departures",
        auth=auth,
        json={"service_date": service_date.isoformat(), "service_time": "10:15"},
    )
    assert departure.status_code == 200
    assert departure.json()["service"]["cash_price"] == 125
    assert departure.json()["service"]["online_price"] == 110

    rejected = client.post(
        "/admin/api/routes/market/departures",
        auth=auth,
        json={"service_date": service_date.isoformat(), "service_time": "08:30"},
    )
    assert rejected.status_code == 400
