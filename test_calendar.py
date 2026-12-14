"""Календарь для сотрудников: /admin/calendar (тот же пароль, что у админки)."""
from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import calendar_view
import db

NOW = datetime(2026, 12, 14, 10, 0)  # понедельник


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(db, "clinic_now", lambda: NOW)
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    db.init_db(days_ahead=0)
    app = FastAPI()
    app.include_router(calendar_view.router)
    return TestClient(app)


def _book(provider, start, minutes=60, service="cleaning"):
    conn = db.connect()
    db.insert_appointment(conn, provider, service, datetime.strptime(start, db.FMT), minutes,
                          "Pat Doe", "5125550999")
    conn.close()


def _day(data, d):
    return next(x for x in data["days"] if x["date"] == d)


def test_needs_admin_password(client):
    assert client.get("/admin/api/providers").status_code == 401
    assert client.get("/admin/calendar").status_code == 401


def test_providers_list_services_and_days(client):
    ps = client.get("/admin/api/providers", auth=("admin", "pw")).json()
    kevin = next(p for p in ps if p["name"] == "Kevin Brooks, RDH")
    assert kevin["services"] == ["cleaning", "deep_cleaning"] and kevin["days"] == [1, 2, 3, 5]


def test_grid_marks_booked_lunch_off_and_service_starts(client):
    _book("Kevin Brooks, RDH", "2026-12-15 09:00")
    data = client.get("/admin/api/calendar", auth=("admin", "pw"),
                      params={"provider": "Kevin Brooks, RDH", "month": "2026-12",
                              "service": "cleaning"}).json()
    tue = {c["time"]: c for c in _day(data, "2026-12-15")["cells"]}
    assert tue["09:00"]["status"] == tue["09:30"]["status"] == "booked"
    assert tue["09:00"]["service"] == "cleaning"
    assert tue["12:00"]["status"] == "lunch"
    assert tue["10:00"]["status"] == "free" and tue["10:00"]["start_ok"]
    assert not tue["08:30"]["start_ok"]          # 60 минут с 8:30 упираются в запись в 9:00
    assert not _day(data, "2026-12-14")["works"]  # понедельник — Kevin не работает
    assert _day(data, "2026-12-13")["open"] is False  # воскресенье
    # «можно начать» = ровно то, что видит бот
    conn = db.connect()
    bot = {f"{t:%H:%M}" for t in db.free_slots(conn, "Kevin Brooks, RDH",
                                                datetime(2026, 12, 15).date(), 60)}
    conn.close()
    assert {t for t, c in tue.items() if c["start_ok"]} == bot


def test_no_patient_names_or_phones(client):
    _book("Kevin Brooks, RDH", "2026-12-15 09:00")
    r = client.get("/admin/api/calendar", auth=("admin", "pw"),
                   params={"provider": "Kevin Brooks, RDH", "month": "2026-12"})
    assert "Pat Doe" not in r.text and "5125550999" not in r.text


def test_wrong_service_for_provider(client):
    r = client.get("/admin/api/calendar", auth=("admin", "pw"),
                   params={"provider": "Kevin Brooks, RDH", "service": "root_canal"})
    assert r.status_code == 400