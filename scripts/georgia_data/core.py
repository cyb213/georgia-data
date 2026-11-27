"""Shared pieces: time, constants, the output contract, source errors, data-dir resolution."""
import contextlib
import datetime as dt
import math
import os
import re
import statistics
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, wait

try:
    from zoneinfo import ZoneInfo
    TBILISI = ZoneInfo("Asia/Tbilisi")
except Exception:  # no tzdata on the box; Georgia has had no DST since 2005
    TBILISI = dt.timezone(dt.timedelta(hours=4), "Asia/Tbilisi")

CURRENCIES = ("USD", "EUR", "GBP", "RUB", "TRY")
DEFAULT_CURRENCIES = ("USD", "EUR")

FUEL_GRADES = ("regular", "premium", "super", "super_100", "diesel", "diesel_premium",
               "diesel_energy", "lpg", "cng")

# City centres, rounded to 4 dp (MET Norway asks for at most 4). Approximate by design.
WEATHER_CITIES = {
    "tbilisi": (41.7151, 44.8271),
    "batumi": (41.6168, 41.6367),
    "kutaisi": (42.2679, 42.6946),
    "rustavi": (41.5495, 45.0145),
    "gori": (41.9842, 44.1089),
    "telavi": (41.9198, 45.4731),
    "zugdidi": (42.5088, 41.8709),
    "poti": (42.1462, 41.6719),
    "borjomi": (41.8406, 43.3814),
    "stepantsminda": (42.6566, 44.6436),
    "mestia": (43.0446, 42.7274),
}

# NEA municipality ids, read from air.gov.ge/api/municipalities/ on 2026-11-27.
AIR_CITIES = {"tbilisi": 51, "kutaisi": 52, "batumi": 54, "rustavi": 55}


MAX_CONTACT = 200
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,24}")
_HTTPS = re.compile(r"https://[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*(:[0-9]{1,5})?(/[A-Za-z0-9._~%/+-]*)?")


def validate_contact(text):
    """An email or an https URL, nothing else. fullmatch + no whitespace class means a newline can never ride into a header."""
    if not isinstance(text, str) or not text or len(text) > MAX_CONTACT:
        return None
    if _EMAIL.fullmatch(text) or _HTTPS.fullmatch(text):
        return text
    return None


class SourceError(Exception):
    """A source could not give a trustworthy answer. reason is our own text, never upstream's."""

    def __init__(self, reason, kind="parse"):
        super().__init__(reason)
        self.reason = reason
        self.kind = kind


@contextlib.contextmanager
def parsing():
    """Turn any layout surprise into one SourceError, so a changed site never leaks a traceback."""
    try:
        yield
    except SourceError:
        raise
    except (KeyError, IndexError, TypeError, ValueError, AttributeError, ArithmeticError, ET.ParseError, RecursionError):
        raise SourceError("parse failed") from None


def num(value):
    """A finite float from a number or numeric string. NaN, infinity and booleans are parse errors (inside parsing())."""
    if isinstance(value, bool):
        raise TypeError("bool is not a number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("non-finite number")
    return result


def aware(stamp):
    """A datetime an upstream gave us must carry its own timezone; a naive one cannot be compared to `now`."""
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError("timestamp without a timezone")
    return stamp


def business_days_between(start, end):
    """Monday-Friday days in (start, end]. Georgian holidays are not subtracted, so a quote can read stale
    one day early after a holiday: the safe direction."""
    if (end - start).days > 3650:
        return 3650
    count, day = 0, start
    while day < end:
        day += dt.timedelta(days=1)
        count += day.weekday() < 5
    return count


def now():
    return dt.datetime.now(TBILISI).replace(microsecond=0)


def iso(t):
    return t.isoformat() if t is not None else None


def parse_local(text):
    """A naive 'YYYY-MM-DDTHH:MM:SS' stamp that the upstream states in Tbilisi time."""
    return dt.datetime.fromisoformat(text).replace(tzinfo=TBILISI)


def is_stale(as_of, max_age, at):
    return as_of is not None and (at - as_of) > max_age


def median(values):
    return statistics.median(values)


def make_item(what, value, unit, source, source_url, fetched_at, upstream_as_of=None, stale=False):
    return {
        "what": what,
        "value": value,
        "unit": unit,
        "source": source,
        "source_url": source_url,
        "fetched_at": iso(fetched_at),
        "upstream_as_of": upstream_as_of,
        "stale": bool(stale),
    }


def unavailable(source, reason):
    return {"source": source, "reason": reason}


def output(items, unavailable_list, note=""):
    return {"ok": bool(items), "items": items, "unavailable": unavailable_list, "note": note}


RUN_DEADLINE_S = 40   # the whole fan-out; each request has its own 15 s timeout, this is the backstop


def run_parallel(jobs, deadline=None):
    """jobs: {name: zero-arg callable}. Returns {name: (result, error)}. Exceptions are captured per job.
    A job still running at the overall deadline is reported as a "timeout" SourceError and not waited for."""
    def run(fn):
        try:
            return fn(), None
        except Exception as e:  # SourceError / FetchError are the expected ones; nothing may escape a job
            return None, e

    limit = RUN_DEADLINE_S if deadline is None else deadline
    pool = ThreadPoolExecutor(max_workers=max(1, min(6, len(jobs))))
    try:
        futs = {name: pool.submit(run, fn) for name, fn in jobs.items()}
        wait(futs.values(), timeout=limit)
        return {name: f.result() if f.done() else (None, SourceError("timeout", "timeout")) for name, f in futs.items()}
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def error_reason(err):
    """Our own reason text for a captured exception; never echoes upstream bytes."""
    reason = getattr(err, "reason", None)
    return reason if isinstance(reason, str) else "unexpected error"


def resolve_data_dir(arg=None, env=None, script_path=None, home=None):
    """--data-dir > GE_DATA_DIR > <ROOT>/memory/georgia when the script sits under a <ROOT>/skills/ tree > XDG data home (D1 as amended by A5).
    `env` is a test seam; the literal os.environ reads keep the names visible to the env census."""
    if arg:
        return os.path.abspath(arg)
    data_dir = os.environ.get("GE_DATA_DIR") if env is None else env.get("GE_DATA_DIR")
    if data_dir:
        return os.path.abspath(data_dir)
    if script_path:
        parts = os.path.abspath(script_path).split(os.sep)
        for i, part in enumerate(parts[:-1]):
            if part == ".Ray_OS" and parts[i + 1] == "skills":
                return os.sep.join(parts[: i + 1] + ["memory", "georgia"])
    xdg = os.environ.get("XDG_DATA_HOME") if env is None else env.get("XDG_DATA_HOME")
    xdg = xdg or os.path.join(home or os.path.expanduser("~"), ".local", "share")
    return os.path.join(xdg, "georgia-data")
