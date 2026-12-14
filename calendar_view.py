"""Календарь расписания для сотрудников: /admin/calendar (тот же вход, что у админки).

Показывает по врачу на месяц, какие получасовки заняты, а какие свободны, и где можно начать
выбранную услугу. «Можно начать» считает та же функция db.free_slots, что и бот, поэтому
календарь — способ проверить ответ бота («у Kevin нет слотов на следующей неделе») по базе.

Имён и телефонов пациентов здесь нет: только услуга записи. Только чтение.
"""
from datetime import date, datetime, time, timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse

import admin
import db

router = APIRouter(prefix="/admin", include_in_schema=False)
PAGE = Path(__file__).parent / "static" / "calendar.html"
DAY_START, DAY_END = 8 * 60, 17 * 60  # сетка 8:00–17:00 для всех дней, чтобы столбцы совпадали


def providers() -> list[dict]:
    """Врачи, их услуги (специализация) и рабочие дни."""
    out = []
    for name, days in db.PROVIDER_DAYS.items():
        services = [s for s, (_, who) in db.SERVICES.items() if name in who]
        out.append({"name": name, "services": services,
                    "durations": {s: db.SERVICES[s][0] for s in services},
                    "days": sorted(days)})
    return out


def month_grid(provider: str, month: str, service: str | None = None) -> dict:
    """Сетка на месяц: для каждого дня — получасовки со статусом и старты, где помещается услуга."""
    if provider not in db.PROVIDER_DAYS:
        raise ValueError(f"unknown provider: {provider}")
    if service and provider not in db.SERVICES.get(service, (0, []))[1]:
        raise ValueError(f"{provider} does not do {service}")
    first = datetime.strptime(month, "%Y-%m").date().replace(day=1)
    nxt = (first + timedelta(days=32)).replace(day=1)
    now = db.clinic_now()

    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT service, start, end FROM appointments WHERE provider = ? AND status = 'booked'"
            " AND start >= ? AND start < ?", (provider, f"{first}", f"{nxt}")).fetchall()
        busy_by_day: dict[str, list] = {}
        for r in rows:
            busy_by_day.setdefault(r["start"][:10], []).append(
                (datetime.strptime(r["start"], db.FMT), datetime.strptime(r["end"], db.FMT), r["service"]))

        days, d = [], first
        while d < nxt:
            hours = db.clinic_hours(d)
            works = d.weekday() in db.PROVIDER_DAYS[provider]
            day = {"date": f"{d}", "weekday": f"{d:%a}", "open": bool(hours), "works": works,
                   "holiday": db.holiday_name(d),
                   "hours": f"{db.fmt_clock(hours[0])}–{db.fmt_clock(hours[1])}" if hours else None,
                   "cells": [], "fits": 0}
            starts = set()
            if hours and works and service:
                starts = {f"{t:%H:%M}" for t in db.free_slots(conn, provider, d, db.SERVICES[service][0])}
                day["fits"] = len(starts)
            for m in range(DAY_START, DAY_END, db.SLOT_MIN):
                t0 = datetime.combine(d, datetime.min.time()) + timedelta(minutes=m)
                t1 = t0 + timedelta(minutes=db.SLOT_MIN)
                cell = {"time": f"{t0:%H:%M}"}
                if not hours or not works or t0.time() < hours[0] or t1.time() > hours[1]:
                    cell["status"] = "closed"
                elif t0 <= now:
                    cell["status"] = "past"
                elif hours[1] == time(17) and db.LUNCH[0] <= t0.time() < db.LUNCH[1]:
                    # обед — как в db.free_slots: только в полные дни до 17:00
                    cell["status"] = "lunch"
                else:
                    hit = next((b for b in busy_by_day.get(f"{d}", []) if t0 < b[1] and t1 > b[0]), None)
                    if hit:
                        cell["status"], cell["service"] = "booked", hit[2]
                    else:
                        cell["status"] = "free"
                cell["start_ok"] = cell["time"] in starts
                day["cells"].append(cell)
            days.append(day)
            d += timedelta(days=1)
    finally:
        conn.close()
    return {"provider": provider, "month": f"{first:%Y-%m}", "service": service,
            "now": f"{now:{db.FMT}}", "slot_min": db.SLOT_MIN, "days": days}


@router.get("/calendar")
def page(_=Depends(admin._auth)) -> FileResponse:
    return FileResponse(PAGE)


@router.get("/api/providers")
def api_providers(_=Depends(admin._auth)) -> list[dict]:
    return providers()


@router.get("/api/calendar")
def api_calendar(provider: str, month: str = "", service: str = "",
                 _=Depends(admin._auth)) -> dict:
    try:
        return month_grid(provider, month or f"{db.clinic_today():%Y-%m}", service or None)
    except ValueError as e:
        raise HTTPException(400, str(e))