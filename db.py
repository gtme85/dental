import os
import random
import sqlite3
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

# В Docker база лежит в томе (DB_PATH=/app/data/clinic.db), чтобы переживать пересборку образа
DB_PATH = Path(os.getenv("DB_PATH") or Path(__file__).parent / "clinic.db")
# Часовой пояс клиники. Время берём в нём явно, а не из настроек компьютера: на ПК разработчика
# (не в Остине) бот иначе получал местное время под подписью «Austin, TX» — «it's 10:10 PM».
CLINIC_TZ = ZoneInfo(os.getenv("CLINIC_TZ", "America/Chicago"))


def clinic_now() -> datetime:
    """Текущее время клиники без tzinfo — как и все времена в БД ('YYYY-MM-DD HH:MM')."""
    return datetime.now(CLINIC_TZ).replace(tzinfo=None, second=0, microsecond=0)


def clinic_today() -> date:
    return clinic_now().date()


SLOT_MIN = 30
FMT = "%Y-%m-%d %H:%M"

# Дни работы (0=Пн ... 5=Сб) — совпадает с clinic_info.md
PROVIDER_DAYS = {
    "Dr. Emily Carter": {0, 1, 2, 3},
    "Dr. James Patel": {0, 2, 4},
    "Dr. Sofia Nguyen": {1, 3, 5},
    "Maria Lopez, RDH": {0, 1, 2, 4},
    "Kevin Brooks, RDH": {1, 2, 3, 5},
}

DENTISTS = ["Dr. Emily Carter", "Dr. James Patel", "Dr. Sofia Nguyen"]
HYGIENISTS = ["Maria Lopez, RDH", "Kevin Brooks, RDH"]

# услуга: (длительность в минутах, кто выполняет)
SERVICES = {
    "new_patient_visit": (90, DENTISTS),
    "exam": (30, DENTISTS),
    "cleaning": (60, HYGIENISTS),
    "deep_cleaning": (90, HYGIENISTS),
    "emergency": (30, ["Dr. Emily Carter", "Dr. James Patel"]),
    "filling": (60, ["Dr. Emily Carter", "Dr. Sofia Nguyen"]),
    "extraction": (60, ["Dr. James Patel"]),
    "root_canal": (90, ["Dr. James Patel"]),
    "crown": (90, ["Dr. Emily Carter"]),
    "whitening": (90, ["Dr. Emily Carter"]),
    "implant_consult": (30, ["Dr. James Patel"]),
    "invisalign_consult": (30, ["Dr. Sofia Nguyen"]),
    "pediatric_visit": (60, ["Dr. Sofia Nguyen"]),
}

LUNCH = (time(12), time(13))


# Праздники — клиника закрыта (вариант A, 14.12): раньше код считал 25 декабря обычной пятницей,
# и бот давал кнопки на Рождество, тут же говоря «не могу подтвердить часы в праздник».
FIXED_HOLIDAYS = {(1, 1): "New Year's Day", (7, 4): "Independence Day", (12, 24): "Christmas Eve",
                  (12, 25): "Christmas Day", (12, 31): "New Year's Eve"}


def holiday_name(d: date) -> str | None:
    if (d.month, d.day) in FIXED_HOLIDAYS:
        return FIXED_HOLIDAYS[(d.month, d.day)]
    if d.month == 11 and d.weekday() == 3 and 22 <= d.day <= 28:  # 4-й четверг ноября
        return "Thanksgiving"
    return None


def upcoming_holidays(today: date, days: int = 45) -> str:
    """«Thursday, December 24 (Christmas Eve), …» — для промпта: на что клиника закрыта."""
    out = []
    for i in range(days + 1):
        d = today + timedelta(days=i)
        if holiday_name(d):
            out.append(f"{d:%A, %B} {d.day} ({holiday_name(d)})")
    return ", ".join(out) or "none in the next 6 weeks"


def clinic_hours(d: date) -> tuple[time, time] | None:
    if holiday_name(d):
        return None
    wd = d.weekday()
    if wd <= 3:
        return time(8), time(17)
    if wd == 4:
        return time(8), time(14)
    if wd == 5 and d.isocalendar().week % 2 == 0:  # суббота через неделю
        return time(9), time(13)
    return None


def fmt_clock(t: time) -> str:
    return f"{t:%I:%M %p}".lstrip("0")  # 08:00 AM -> 8:00 AM


def clinic_status(now: datetime) -> str:
    """Открыта ли клиника прямо сейчас — считает код, а не модель."""
    hours = clinic_hours(now.date())
    # «every other Saturday» в clinic_info сбивал модель: «can't confirm we're open today» (sim 12.12).
    # Код уже знает, рабочая ли эта суббота, — говорим прямо
    note = lambda d: " This Saturday is an open Saturday." if d.weekday() == 5 else ""
    holiday = holiday_name(now.date())
    if holiday:
        note_today = f" Today is {holiday}: the clinic is closed all day."
    else:
        note_today = ""
    if hours and hours[0] <= now.time() < hours[1]:
        return f"OPEN now, until {fmt_clock(hours[1])} today ({now:%A}).{note(now.date())}"
    for i in range(0, 15):
        d = now.date() + timedelta(days=i)
        h = clinic_hours(d)
        if h and (i > 0 or now.time() < h[0]):
            # день недели и дата всегда: модель путала «сегодня суббота» с «откроемся в понедельник»
            day = f"{d:%A, %B} {d.day}"
            when = f"today ({day})" if i == 0 else f"tomorrow ({day})" if i == 1 else day
            return (f"CLOSED now.{note_today} Next opening: {when}, {fmt_clock(h[0])}-{fmt_clock(h[1])}."
                    f"{note(d)}")
    return f"CLOSED now.{note_today}"


def connect() -> sqlite3.Connection:
    # isolation_level=None: транзакции открываем явно (BEGIN IMMEDIATE) там, где пишем
    conn = sqlite3.connect(DB_PATH, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(days_ahead: int = 30, seed: int = 42) -> None:
    conn = connect()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS appointments (
            id INTEGER PRIMARY KEY,
            provider TEXT NOT NULL,
            service TEXT NOT NULL,
            start TEXT NOT NULL,          -- 'YYYY-MM-DD HH:MM'
            end TEXT NOT NULL,
            patient_name TEXT,
            patient_phone TEXT,
            status TEXT NOT NULL DEFAULT 'booked'   -- booked | cancelled
        )""")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS callbacks (
            id INTEGER PRIMARY KEY,
            created_at TEXT NOT NULL,
            patient_name TEXT,
            patient_phone TEXT NOT NULL,
            reason TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open'
        )""")
    # неудачные проверки личности (телефон + фамилия не совпали) — защита от перебора
    conn.execute("""
        CREATE TABLE IF NOT EXISTS lookup_failures (
            id INTEGER PRIMARY KEY,
            phone TEXT NOT NULL,
            ts TEXT NOT NULL
        )""")
    if conn.execute("SELECT COUNT(*) FROM appointments").fetchone()[0] == 0:
        rnd = random.Random(seed)
        today = clinic_today()
        conn.execute("BEGIN")
        for i in range(days_ahead):
            d = today + timedelta(days=i)
            hours = clinic_hours(d)
            if not hours:
                continue
            for provider, days in PROVIDER_DAYS.items():
                if d.weekday() not in days:
                    continue
                t = datetime.combine(d, hours[0])
                while t < datetime.combine(d, hours[1]):
                    if rnd.random() < 0.5:
                        end = t + timedelta(minutes=SLOT_MIN)
                        conn.execute(
                            "INSERT INTO appointments (provider, service, start, end, patient_name)"
                            " VALUES (?, 'existing', ?, ?, 'Existing patient')",
                            (provider, f"{t:{FMT}}", f"{end:{FMT}}"))
                    t += timedelta(minutes=SLOT_MIN)
        conn.execute("COMMIT")
    conn.close()


def free_slots(conn, provider: str, d: date, duration: int,
               exclude_id: int | None = None) -> list[datetime]:
    """Свободные старты на день. exclude_id — не считать занятой эту запись (для переноса)."""
    hours = clinic_hours(d)
    if not hours or d.weekday() not in PROVIDER_DAYS[provider]:
        return []
    sql = ("SELECT start, end FROM appointments"
           " WHERE provider = ? AND status = 'booked' AND start LIKE ?")
    params: list = [provider, f"{d:%Y-%m-%d}%"]
    if exclude_id is not None:
        sql += " AND id != ?"
        params.append(exclude_id)
    busy = [(datetime.strptime(r["start"], FMT), datetime.strptime(r["end"], FMT))
            for r in conn.execute(sql, params)]
    if hours[1] == time(17):
        busy.append((datetime.combine(d, LUNCH[0]), datetime.combine(d, LUNCH[1])))

    dur = timedelta(minutes=duration)
    t, day_end = datetime.combine(d, hours[0]), datetime.combine(d, hours[1])
    now = clinic_now()
    result = []
    while t + dur <= day_end:
        overlaps = any(t < b_end and t + dur > b_start for b_start, b_end in busy)
        if not overlaps and t > now:
            result.append(t)
        t += timedelta(minutes=SLOT_MIN)
    return result


def is_slot_free(conn, provider: str, start: datetime, duration: int,
                 exclude_id: int | None = None) -> bool:
    return start in free_slots(conn, provider, start.date(), duration, exclude_id)


def insert_appointment(conn, provider, service, start: datetime, duration, name, phone) -> int:
    end = start + timedelta(minutes=duration)
    cur = conn.execute(
        "INSERT INTO appointments (provider, service, start, end, patient_name, patient_phone)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (provider, service, f"{start:{FMT}}", f"{end:{FMT}}", name, phone))
    return cur.lastrowid


def get_appointment(conn, appointment_id: int):
    return conn.execute("SELECT * FROM appointments WHERE id = ?", (appointment_id,)).fetchone()


def upcoming_for_phone(conn, phone: str) -> list:
    return conn.execute(
        "SELECT * FROM appointments WHERE patient_phone = ? AND status = 'booked'"
        " AND start >= ? ORDER BY start",
        (phone, f"{clinic_now():{FMT}}")).fetchall()


def set_status(conn, appointment_id: int, status: str) -> None:
    conn.execute("UPDATE appointments SET status = ? WHERE id = ?", (status, appointment_id))


def move_appointment(conn, appointment_id: int, provider: str, start: datetime, duration: int) -> None:
    end = start + timedelta(minutes=duration)
    conn.execute("UPDATE appointments SET provider = ?, start = ?, end = ? WHERE id = ?",
                 (provider, f"{start:{FMT}}", f"{end:{FMT}}", appointment_id))


def insert_callback(conn, name: str | None, phone: str, reason: str) -> int:
    cur = conn.execute(
        "INSERT INTO callbacks (created_at, patient_name, patient_phone, reason) VALUES (?, ?, ?, ?)",
        (f"{datetime.now():{FMT}}", name, phone, reason))
    return cur.lastrowid


def record_lookup_failure(conn, phone: str) -> None:
    conn.execute("INSERT INTO lookup_failures (phone, ts) VALUES (?, ?)",
                 (phone, datetime.now().isoformat(timespec="seconds")))


def recent_lookup_failures(conn, phone: str, hours: int = 24) -> int:
    since = (datetime.now() - timedelta(hours=hours)).isoformat(timespec="seconds")
    return conn.execute("SELECT COUNT(*) FROM lookup_failures WHERE phone = ? AND ts >= ?",
                        (phone, since)).fetchone()[0]