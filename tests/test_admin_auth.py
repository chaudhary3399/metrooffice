from datetime import date, time

from fastapi.testclient import TestClient

from app import main


def test_admin_dashboard_requires_credentials_and_serves_page(monkeypatch):
    monkeypatch.setattr(main, "ADMIN_USERNAME", "operations")
    monkeypatch.setattr(main, "ADMIN_PASSWORD", "test-only-strong-password")
    client = TestClient(main.app)

    assert client.get("/admin").status_code == 401
    assert client.get("/site/admin.html").status_code == 404
    response = client.get("/admin", auth=("operations", "test-only-strong-password"))
    assert response.status_code == 200
    assert "Select or add a route" in response.text
    assert "Cash fare / seat" in response.text


def test_admin_api_rejects_wrong_password(monkeypatch):
    monkeypatch.setattr(main, "ADMIN_USERNAME", "operations")
    monkeypatch.setattr(main, "ADMIN_PASSWORD", "test-only-strong-password")
    client = TestClient(main.app)

    response = client.get("/admin/api/services", auth=("operations", "wrong-password"))

    assert response.status_code == 401


def test_admin_api_accepts_selected_service_date(monkeypatch, tmp_path):
    from app import bookings

    monkeypatch.setattr(main, "ADMIN_USERNAME", "operations")
    monkeypatch.setattr(main, "ADMIN_PASSWORD", "test-only-strong-password")
    monkeypatch.setattr(bookings, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(bookings, "SEAT_DIR", tmp_path / "data" / "seat_inventory")
    client = TestClient(main.app)

    response = client.get(
        "/admin/api/services?service_date=2030-05-06",
        auth=("operations", "test-only-strong-password"),
    )

    assert response.status_code == 200
    assert response.json()["service_date"] == "2030-05-06"
    assert response.json()["services"] == []


def test_daily_passengers_returns_live_same_day_bookings(monkeypatch):
    monkeypatch.setattr(main, "ADMIN_USERNAME", "operations")
    monkeypatch.setattr(main, "ADMIN_PASSWORD", "test-only-strong-password")
    monkeypatch.setattr(main, "local_today", lambda: date(2026, 12, 13))
    monkeypatch.setattr(main, "list_services_for_date", lambda _: [{
        "id": 123,
        "short_name": "Botanical to Sector 144",
        "service_time": time(13, 0),
    }])
    monkeypatch.setattr(main, "get_service_manifest", lambda _: {
        "passengers": [{
            "customer_name": "Test Passenger",
            "phone_number": "919999999999",
            "seat_number": 1,
            "payment_method": "cash",
            "payment_status": "cash_due",
            "amount": 99,
        }],
    })

    response = TestClient(main.app).get(
        "/admin/api/daily-passengers?date=2026-12-13",
        auth=("operations", "test-only-strong-password"),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["summary"]["source"] == "live_services"
    assert body["passengers"][0]["service_id"] == 123
    assert body["passengers"][0]["service_time"] == "13:00:00"
