"""The reading store: one SQLite file of parsed, typed rows (never payloads), plus a small key/value meta table.

The data dir is writable by the agent that runs us, so every row is treated as untrusted on the way back out:
`row_ok` re-checks source, unit, value range, timestamps and the `what` name before a row may feed any answer.
"""
import datetime as dt
import math
import os
import re
import sqlite3
import time
from collections import namedtuple

from georgia_data import sanity
from georgia_data.core import AIR_CITIES, CURRENCIES, FUEL_GRADES, WEATHER_CITIES, TBILISI, iso
from georgia_data.sources import air, commercial, fuel, inflation, nbg, weather

DB_NAME = "georgia.db"
BUSY_TIMEOUT_MS = 5000
RETENTION_DAYS = 400          # rates/fuel/air rows older than this are thinned to one per day (plan A6)
FUTURE_SLACK = dt.timedelta(minutes=5)   # a reading "fetched" later than this ahead of now is forged or clock-broken
MAX_HISTORY_ROWS = 1000

Row = namedtuple("Row", "source what value unit fetched_at upstream_as_of")

WEATHER_FIELDS = {   # field -> (unit, range check)
    "temperature": ("C", sanity.temperature_ok),
    "wind_speed": ("m/s", sanity.wind_ok),
    "humidity": ("%", sanity.humidity_ok),
    "precipitation_next_hour": ("mm", sanity.precipitation_ok),
}

_DATE = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)
_MONTH = re.compile(r"\d{4}-(0[1-9]|1[0-2])", re.ASCII)

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS readings (source TEXT NOT NULL, what TEXT NOT NULL, value REAL NOT NULL, "
    "unit TEXT NOT NULL, fetched_at TEXT NOT NULL, upstream_as_of TEXT)",
    "CREATE INDEX IF NOT EXISTS readings_source_time ON readings (source, fetched_at)",
    "CREATE INDEX IF NOT EXISTS readings_what_time ON readings (what, fetched_at)",
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
)

SOURCE_URLS = {nbg.SOURCE: nbg.URL_JSON, fuel.SOCAR: fuel.SOCAR_URL, fuel.WISSOL: fuel.WISSOL_URL,
               air.SOURCE: air.URL, inflation.SOURCE: inflation.TABLE_URL, weather.SOURCE: weather.BASE,
               **commercial.URLS}


def _positive(value):
    return sanity.in_range(value, (0.0, math.inf)) and value > 0


def _spec(what):
    """(allowed sources, allowed units, value check, upstream_as_of kind) for a `what` name, or None if it is not ours."""
    parts = what.split(".", 2)   # "air.tbilisi.PM2.5": the substance name itself contains a dot
    if len(parts) == 2 and parts[0] in CURRENCIES:
        unit = {f"GEL/{parts[0]}"}
        if parts[1] == "official":
            return (nbg.SOURCE,), unit, _positive, "date"
        if parts[1] in ("bank_buy", "bank_sell"):
            return commercial.SOURCES, unit, _positive, "date_or_none"
    if len(parts) == 2 and parts[0] == "fuel" and parts[1] in FUEL_GRADES:
        return (fuel.SOCAR, fuel.WISSOL), {fuel.unit_for(parts[1])}, sanity.fuel_ok, "none"
    if len(parts) == 3 and parts[0] == "air" and parts[1] in AIR_CITIES and parts[2] in air.SUBSTANCES:
        return (air.SOURCE,), {"ug/m3", "mg/m3"}, lambda v: sanity.air_ok(parts[2], v), "datetime"
    if what == "inflation.yoy":
        return (inflation.SOURCE,), {"percent"}, sanity.inflation_ok, "month"
    if len(parts) == 3 and parts[0] == "weather" and parts[1] in WEATHER_CITIES and parts[2] in WEATHER_FIELDS:
        unit, check = WEATHER_FIELDS[parts[2]]
        return (weather.SOURCE,), {unit}, check, "datetime"
    return None


def _history_whats():
    out = []
    for ccy in CURRENCIES:
        out += [f"{ccy}.official", f"{ccy}.bank_buy", f"{ccy}.bank_sell"]
    out += [f"fuel.{g}" for g in FUEL_GRADES]
    out += [f"air.{c}.{s}" for c in AIR_CITIES for s in air.SUBSTANCES]
    return tuple(out) + ("inflation.yoy",)


HISTORY_WHATS = _history_whats()   # weather is a replace-on-write cache, not a series


def _as_of_ok(kind, as_of):
    if kind == "none":
        return as_of is None
    if as_of is None:
        return kind == "date_or_none"
    if not isinstance(as_of, str):
        return False
    try:
        if kind in ("date", "date_or_none"):
            return bool(_DATE.fullmatch(as_of)) and bool(dt.date.fromisoformat(as_of))
        if kind == "month":
            return bool(_MONTH.fullmatch(as_of))
        stamp = dt.datetime.fromisoformat(as_of)
        return stamp.utcoffset() is not None
    except ValueError:
        return False


def row_ok(row, now):
    """A6: the plausibility gate, applied again to what comes back out of the store."""
    spec = _spec(row.what) if isinstance(row.what, str) else None
    if spec is None:
        return False
    sources, units, value_ok, kind = spec
    if row.source not in sources or row.unit not in units:
        return False
    if not value_ok(row.value):
        return False
    if row.fetched_at is None or row.fetched_at - now > FUTURE_SLACK:
        return False
    return _as_of_ok(kind, row.upstream_as_of)


def parse_stamp(text, convert=True):
    """An aware ISO stamp, or None. `convert` moves it to Tbilisi time; off, it keeps the offset it was stored with
    (so a value an upstream dated in UTC prints exactly as it did when it was fetched)."""
    try:
        stamp = dt.datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    if stamp.utcoffset() is None:
        return None
    return stamp.astimezone(TBILISI) if convert else stamp


class Store:
    def __init__(self, conn):
        self._conn = conn

    def close(self):
        self._conn.close()

    # ---- meta

    def meta_get(self, key):
        try:
            row = self._conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        except sqlite3.Error:
            return None
        return row[0] if row else None

    # ---- writes: always one short BEGIN IMMEDIATE transaction (A6)

    def _in_txn(self, fn):
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            fn()
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    def write(self, rows, now, replace=None, meta=None):
        """Insert typed rows. `replace` is (source, what GLOB) whose rows go in the same transaction (weather keeps
        one current set per city). `meta` is {key: value|None}. Returns False, never raises, if the file is unusable:
        a broken store must not stop an answer."""
        def body():
            if replace:
                self._conn.execute("DELETE FROM readings WHERE source=? AND what GLOB ?", replace)
            self._conn.executemany(
                "INSERT INTO readings VALUES (?,?,?,?,?,?)",
                [(r.source, r.what, float(r.value), r.unit, iso(r.fetched_at), r.upstream_as_of) for r in rows])
            for key, value in (meta or {}).items():
                if value is None:
                    self._conn.execute("DELETE FROM meta WHERE key=?", (key,))
                else:
                    self._conn.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, value))
        try:
            self._in_txn(body)
            self.thin_if_due(now)
        except sqlite3.Error:
            return False
        return True

    def thin_if_due(self, now):
        """Once a day, in the refresh path: rates/fuel/air rows older than RETENTION_DAYS keep one row per
        (source, what, day). Weather is replace-on-write and inflation is monthly, so neither is thinned."""
        today = now.date().isoformat()
        if self.meta_get("last_thin") == today:
            return False
        cutoff = iso(now - dt.timedelta(days=RETENTION_DAYS))
        scope = "what NOT GLOB 'weather.*' AND what NOT GLOB 'inflation.*'"

        def body():
            self._conn.execute(
                f"DELETE FROM readings WHERE fetched_at < ? AND {scope} AND rowid NOT IN "
                f"(SELECT MAX(rowid) FROM readings WHERE fetched_at < ? AND {scope} "
                f"GROUP BY source, what, substr(fetched_at, 1, 10))", (cutoff, cutoff))
            self._conn.execute("INSERT OR REPLACE INTO meta VALUES ('last_thin', ?)", (today,))
        try:
            self._in_txn(body)
        except sqlite3.Error:
            return False
        return True

    # ---- reads: every row is re-checked (row_ok) before it is returned

    def _rows(self, cursor, now):
        out = []
        for source, what, value, unit, fetched, as_of in cursor:
            stamp = parse_stamp(fetched)
            if stamp is None or not isinstance(value, (int, float)) or isinstance(value, bool):
                continue
            row = Row(source, what, float(value), unit, stamp, as_of)
            if row_ok(row, now):
                out.append(row)
        return out

    def newest_batch(self, source, what_glob, now):
        """The valid rows written together at the source's newest fetched_at (a refresh writes one batch)."""
        try:
            ceiling = iso(now + FUTURE_SLACK)
            top = self._conn.execute(
                "SELECT MAX(fetched_at) FROM readings WHERE source=? AND what GLOB ? AND fetched_at <= ?",
                (source, what_glob, ceiling)).fetchone()[0]
            if top is None:
                return []
            cur = self._conn.execute(
                "SELECT source, what, value, unit, fetched_at, upstream_as_of FROM readings "
                "WHERE source=? AND what GLOB ? AND fetched_at=? ORDER BY rowid", (source, what_glob, top))
            return self._rows(cur, now)
        except sqlite3.Error:
            return []

    def previous_value(self, source, what, before_as_of):
        """The value stored for the newest upstream day before `before_as_of`, as (value, as_of) or None."""
        try:
            row = self._conn.execute(
                "SELECT value, upstream_as_of FROM readings WHERE source=? AND what=? AND upstream_as_of < ? "
                "ORDER BY upstream_as_of DESC LIMIT 1", (source, what, before_as_of)).fetchone()
        except sqlite3.Error:
            return None
        if not row or not isinstance(row[0], (int, float)) or isinstance(row[0], bool) or not _as_of_ok("date", row[1]):
            return None
        return float(row[0]), row[1]

    def history(self, what, days, now, limit=MAX_HISTORY_ROWS):
        """Valid rows for `what` fetched in the last `days` days, oldest first, at most `limit` (the newest ones).
        Returns (rows, total matching before the limit)."""
        since = iso(now - dt.timedelta(days=days))
        ceiling = iso(now + FUTURE_SLACK)
        try:
            total = self._conn.execute(
                "SELECT COUNT(*) FROM readings WHERE what=? AND fetched_at >= ? AND fetched_at <= ?",
                (what, since, ceiling)).fetchone()[0]
            cur = self._conn.execute(
                "SELECT source, what, value, unit, fetched_at, upstream_as_of FROM readings "
                "WHERE what=? AND fetched_at >= ? AND fetched_at <= ? ORDER BY fetched_at DESC, rowid DESC LIMIT ?",
                (what, since, ceiling, limit))
            rows = self._rows(cur, now)
        except sqlite3.Error:
            return [], 0
        rows.reverse()
        return rows, total


OPEN_ATTEMPTS = 4
_OPEN_BACKOFF_S = 0.25


def open_store(data_dir):
    """Open (creating a 0700 dir and the schema if missing). Returns None when the location is unusable."""
    try:
        if not os.path.isdir(data_dir):
            os.makedirs(data_dir, mode=0o700, exist_ok=True)
            os.chmod(data_dir, 0o700)
    except OSError:
        return None
    # Two first-ever opens at once: switching a new file to WAL can answer "database is locked" without waiting
    # on busy_timeout, so one writer got no store (S1527 ship gate, under suite load). Retry briefly, then give up.
    for attempt in range(OPEN_ATTEMPTS):
        conn = None
        try:
            conn = sqlite3.connect(os.path.join(data_dir, DB_NAME), timeout=BUSY_TIMEOUT_MS / 1000,
                                   isolation_level=None)
            conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
            conn.execute("PRAGMA journal_mode=WAL")
            for statement in SCHEMA:
                conn.execute(statement)
            return Store(conn)
        except sqlite3.OperationalError as e:
            if conn is not None:
                conn.close()
            if "locked" not in str(e) and "busy" not in str(e):
                return None
            time.sleep(_OPEN_BACKOFF_S * (attempt + 1))
        except (OSError, sqlite3.Error):
            if conn is not None:
                conn.close()
            return None
    return None
