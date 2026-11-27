"""argparse front end: strict subcommands, every user value checked against an allowlist before use."""
import argparse
import datetime as dt
import json
import math
import os
import sys

from georgia_data import __version__, commands, holidays, store as store_mod
from georgia_data.core import AIR_CITIES, CURRENCIES, DEFAULT_CURRENCIES, FUEL_GRADES, WEATHER_CITIES
from georgia_data.core import now as clock_now
from georgia_data.core import output as core_output
from georgia_data.core import resolve_data_dir, unavailable

MAX_AMOUNT = 1_000_000_000
HISTORY_MIN_DAYS, HISTORY_MAX_DAYS, HISTORY_DEFAULT_DAYS = 1, 400, 30
_WHATS = {w.lower(): w for w in store_mod.HISTORY_WHATS}


def _currency(text):
    value = text.strip().upper()
    if value not in CURRENCIES:
        raise argparse.ArgumentTypeError(f"currency must be one of {', '.join(CURRENCIES)}")
    return value


def _currency_list(text):
    out = []
    for part in text.split(","):
        c = _currency(part)
        if c not in out:
            out.append(c)
    return tuple(out)


def _amount(text):
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("amount must be a number") from None
    if not math.isfinite(value) or not 0 < value <= MAX_AMOUNT:
        raise argparse.ArgumentTypeError(f"amount must be above 0 and at most {MAX_AMOUNT}")
    return value


def _grade_list(text):
    out = []
    for part in text.split(","):
        g = part.strip().lower()
        if g not in FUEL_GRADES:
            raise argparse.ArgumentTypeError(f"grade must be one of {', '.join(FUEL_GRADES)}")
        out.append(g)
    return tuple(out)


def _year(text):
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("year must be a number") from None
    if not holidays.MIN_YEAR <= value <= holidays.MAX_YEAR:
        raise argparse.ArgumentTypeError(f"year must be {holidays.MIN_YEAR}-{holidays.MAX_YEAR}")
    return value


def _date(text):
    try:
        value = dt.date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError("date must be YYYY-MM-DD") from None
    _year(str(value.year))
    return value


def _what(text):
    value = _WHATS.get(text.lower())
    if value is None:
        raise argparse.ArgumentTypeError("what must be one of " + ", ".join(store_mod.HISTORY_WHATS))
    return value


def _days(text):
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("days must be a whole number") from None
    if not HISTORY_MIN_DAYS <= value <= HISTORY_MAX_DAYS:
        raise argparse.ArgumentTypeError(f"days must be {HISTORY_MIN_DAYS}-{HISTORY_MAX_DAYS}")
    return value


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--text", action="store_true", help="short plain lines instead of JSON")
    common.add_argument("--data-dir", help="where the store lives (default: env GE_DATA_DIR, else <instance>/memory/georgia inside a Ray_OS tree, else a per-user data dir)")

    p = argparse.ArgumentParser(prog="ge.py", description="Public Georgian data with source and time on every number.")
    p.add_argument("--version", action="version", version=f"georgia-data {__version__}")
    sub = p.add_subparsers(dest="command", required=True, metavar="command")

    r = sub.add_parser("rates", parents=[common], help="official and bank exchange rates")
    r.add_argument("--currency", type=_currency_list, default=DEFAULT_CURRENCIES,
                   help="comma list from " + ",".join(CURRENCIES))

    b = sub.add_parser("best", parents=[common], help="which bank gives the best rate")
    g = b.add_mutually_exclusive_group(required=True)
    g.add_argument("--sell", nargs=2, metavar=("CUR", "AMOUNT"), help="you sell CUR to a bank")
    g.add_argument("--buy", nargs=2, metavar=("CUR", "AMOUNT"), help="you buy CUR from a bank")

    f = sub.add_parser("fuel", parents=[common], help="pump prices")
    f.add_argument("--grade", type=_grade_list, default=(), help="comma list from " + ",".join(FUEL_GRADES))

    a = sub.add_parser("air", parents=[common], help="air quality")
    a.add_argument("--city", choices=sorted(AIR_CITIES), default="tbilisi")

    w = sub.add_parser("weather", parents=[common], help="current weather")
    w.add_argument("--city", choices=sorted(WEATHER_CITIES), default="tbilisi")
    w.add_argument("--contact", help="email or https URL sent to MET Norway in the User-Agent (default: env GE_CONTACT)")

    h = sub.add_parser("holidays", parents=[common], help="public holidays")
    hg = h.add_mutually_exclusive_group()
    hg.add_argument("--year", type=_year)
    hg.add_argument("--date", type=_date)

    sub.add_parser("inflation", parents=[common], help="latest year-over-year consumer inflation")

    hi = sub.add_parser("history", parents=[common], help="readings this tool stored earlier (never fetches)")
    hi.add_argument("what", type=_what, metavar="WHAT", help="a name from the items of rates/fuel/air/inflation, e.g. USD.official")
    hi.add_argument("--days", type=_days, default=HISTORY_DEFAULT_DAYS,
                    help=f"how far back, {HISTORY_MIN_DAYS}-{HISTORY_MAX_DAYS} (default {HISTORY_DEFAULT_DAYS})")
    return p


def render_text(out):
    lines = []
    for it in out["items"]:
        value = it["value"]
        unit = f" {it['unit']}" if it["unit"] else ""
        when = f"fetched {it['fetched_at'][:16].replace('T', ' ')}"
        if it["upstream_as_of"]:
            when += f", as of {it['upstream_as_of']}"
        stale = " (STALE)" if it["stale"] else ""
        lines.append(f"{it['what']}: {value}{unit} [{it['source']}, {when}]{stale}")
    for u in out["unavailable"]:
        lines.append(f"unavailable: {u['source']} - {u['reason']}")
    if out["note"]:
        lines.append(out["note"])
    return "\n".join(lines)


def _pair(parser, pair):
    cur, amount = pair
    try:
        return _currency(cur), _amount(amount)
    except argparse.ArgumentTypeError as e:
        parser.error(str(e))


def _dispatch(parser, args, when, store):
    """Runs the chosen command. User values were already checked by argparse and _pair; nothing here may turn
    a ValueError raised inside a command into 'bad usage'."""
    cmd = args.command
    if cmd == "rates":
        return commands.rates(args.currency, when, store)
    if cmd == "best":
        side = "sell" if args.sell else "buy"
        cur, amount = _pair(parser, args.sell or args.buy)
        return commands.best(side, cur, amount, when, store)
    if cmd == "fuel":
        return commands.fuel_prices(args.grade, when, store)
    if cmd == "air":
        return commands.air_quality(args.city, when, store)
    if cmd == "weather":
        return commands.weather_now(args.city, when, args.contact or os.environ.get("GE_CONTACT"), store)
    if cmd == "holidays":
        return commands.holidays(args.year, args.date, when)
    if cmd == "history":
        return commands.history(args.what, args.days, when, store)
    return commands.inflation_yoy(when, store)


def _render(out, text):
    # allow_nan=False: a NaN that slipped past every gate must fail loudly, never print as invalid JSON
    return render_text(out) if text else json.dumps(out, ensure_ascii=False, indent=1, allow_nan=False)


def main(argv=None, *, script_path=None, now=None, stdout=None):
    """Returns the process exit code: 0 answered, 1 nothing available, 2 bad usage (argparse)."""
    parser = build_parser()
    args = parser.parse_args(argv)
    out_stream = stdout or sys.stdout
    store = None
    try:
        when = now or clock_now()
        data_dir = resolve_data_dir(args.data_dir, script_path=script_path)
        # the holiday table is static: it neither reads nor creates a store
        store = store_mod.open_store(data_dir) if args.command != "holidays" else None
        out = _dispatch(parser, args, when, store)
        if store is None and args.command not in ("holidays", "history"):
            out["unavailable"].append(unavailable("store", "store unavailable, answered without history"))
        rendered = _render(out, args.text)
    except Exception:   # nothing unexpected may reach the user as a traceback; SystemExit (usage) passes through
        out = core_output([], [unavailable("georgia-data", "unexpected error")])
        rendered = _render(out, args.text)
    finally:
        if store is not None:
            store.close()
    print(rendered, file=out_stream)
    return 0 if out["ok"] else 1
