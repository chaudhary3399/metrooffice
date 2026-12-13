from datetime import datetime as real_datetime, time
from zoneinfo import ZoneInfo

from app import notifications


BUSINESS_TZ = ZoneInfo("Asia/Kolkata")


class FrozenDateTime:
    @classmethod
    def now(cls, tz=None):
        return real_datetime(2026, 12, 13, 11, 55, tzinfo=tz or BUSINESS_TZ)

    combine = staticmethod(real_datetime.combine)


def test_preride_notification_reads_manifest_and_runs_with_time_objects(monkeypatch):
    sent = []
    service = {
        "id": 42,
        "route_id": "route_1",
        "service_date": real_datetime(2026, 12, 13).date(),
        "service_time": time(12, 0),
        "status": "active",
        "driver_id": "D001",
        "short_name": "Test route",
    }
    manifest = {
        "service": {"preride_notification_sent_at": None},
        "passengers": [{
            "customer_name": "Test Passenger",
            "phone_number": "919999999999",
            "payment_method": "cash",
        }],
    }

    monkeypatch.setattr(notifications, "datetime", FrozenDateTime)
    monkeypatch.setattr(notifications, "list_services_for_date", lambda _: [service])
    monkeypatch.setattr(notifications, "get_service_manifest", lambda _: manifest)
    monkeypatch.setattr(notifications, "get_route", lambda _: {"short_name": "Pickup", "name": "Test"})
    monkeypatch.setattr(notifications, "get_driver", lambda _: {"name": "Driver", "phone": "919888888888", "vehicle_id": "V001"})
    monkeypatch.setattr(notifications, "get_vehicle", lambda _: {"vehicle_type": "Sedan", "number_plate": "TEST-1"})
    monkeypatch.setattr(notifications, "send_driver_notification", lambda **kwargs: sent.append(("driver", kwargs)) or True)
    monkeypatch.setattr(notifications, "send_user_notification", lambda **kwargs: sent.append(("passenger", kwargs)) or True)
    monkeypatch.setattr(notifications, "send_admin_notification", lambda **kwargs: sent.append(("admin", kwargs)) or True)
    monkeypatch.setattr(notifications, "mark_preride_notification_sent", lambda service_id, sent_at: sent.append(("marked", service_id)) or True)

    notifications.check_and_send_preride_notifications(["919777777777"])

    assert [entry[0] for entry in sent] == ["driver", "passenger", "admin", "marked"]
    assert sent[1][1]["departure_time"] == "12:00"


def test_preride_notification_skips_service_already_notified(monkeypatch):
    service = {
        "id": 42,
        "route_id": "route_1",
        "service_time": time(12, 0),
        "status": "active",
    }
    monkeypatch.setattr(notifications, "datetime", FrozenDateTime)
    monkeypatch.setattr(notifications, "list_services_for_date", lambda _: [service])
    monkeypatch.setattr(
        notifications,
        "get_service_manifest",
        lambda _: {"service": {"preride_notification_sent_at": "already-sent"}, "passengers": []},
    )

    notifications.check_and_send_preride_notifications([])
