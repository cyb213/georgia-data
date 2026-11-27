"""Plausibility gate (plan A7). A reading that fails here is reported, never shown or ranked."""
import datetime as dt
import math

from georgia_data.core import median

NBG_DAY_BOUND = 0.03      # NBG moves at most 3 % day over day
COMMERCIAL_BAND = 0.05    # the reference rate may sit this far outside a quote's own buy..sell interval
COMMERCIAL_BAND_WIDE = 0.08   # when NBG is older than 24 h (weekends)
MIN_FOR_MEDIAN = 3        # distinct upstream fetches needed to vote when NBG is missing
FUEL_RANGE = (1.0, 10.0)  # GEL per litre (or per m3 of CNG)
PM_RANGE = (0.0, 1000.0)
GAS_RANGE = (0.0, 2000.0)  # ug/m3
CO_RANGE = (0.0, 100.0)   # mg/m3
TEMP_RANGE = (-40.0, 50.0)
WIND_RANGE = (0.0, 75.0)       # m/s
HUMIDITY_RANGE = (0.0, 100.0)  # percent
PRECIP_RANGE = (0.0, 200.0)    # mm in one hour
INFLATION_RANGE = (-20.0, 100.0)  # percent y/y


def in_range(value, bounds):
    return (isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
            and bounds[0] <= value <= bounds[1])


def nbg_day_over_day_ok(rate, diff):
    """rate and diff are per-unit. diff None means the feed gave no usable change, so nothing to compare."""
    if not isinstance(rate, (int, float)) or not math.isfinite(rate):
        return False
    if diff is None:
        return True
    if not isinstance(diff, (int, float)) or not math.isfinite(diff):
        return False
    previous = rate - diff
    return previous > 0 and abs(diff) / previous <= NBG_DAY_BOUND


def nbg_gap_ok(rate, previous, gap_days):
    """A stored NBG rate against the stored one from `gap_days` days earlier (the store has no `diff` column):
    it may move 3 % per day of gap, and a gap over a week proves nothing either way."""
    if gap_days > 7:
        return True
    if not isinstance(previous, (int, float)) or not math.isfinite(previous) or previous <= 0 or gap_days < 1:
        return True
    return abs(rate - previous) / previous <= NBG_DAY_BOUND * gap_days


def fuel_ok(price):
    return in_range(price, FUEL_RANGE)


def air_ok(substance, value):
    if substance in ("PM2.5", "PM10"):
        return in_range(value, PM_RANGE)
    if substance == "CO":
        return in_range(value, CO_RANGE)
    return in_range(value, GAS_RANGE)


def temperature_ok(value):
    return in_range(value, TEMP_RANGE)


def inflation_ok(value):
    return in_range(value, INFLATION_RANGE)


def wind_ok(value):
    return in_range(value, WIND_RANGE)


def humidity_ok(value):
    return in_range(value, HUMIDITY_RANGE)


def precipitation_ok(value):
    return in_range(value, PRECIP_RANGE)


def holidays_ok(table, year):
    """Exactly one Easter, every date inside the year, and no holiday lost: names that fall on one date are
    joined with " / ", so the count of names is 18 from 2025 (Family Day added) and 17 before."""
    names = [part for name in table.values() for part in name.split(" / ")]
    easters = [n for n in names if n == "Orthodox Easter Sunday"]
    return len(easters) == 1 and all(d.year == year for d in table) and len(names) == (18 if year >= 2025 else 17)


def _interval_holds(center, quote, band):
    """True when `center` sits inside [buy*(1-band), sell*(1+band)] (two-sided) or within `band` of the one price."""
    buy, sell = quote.get("buy"), quote.get("sell")
    if buy is not None and sell is not None:
        return buy * (1 - band) <= center <= sell * (1 + band)
    price = buy if buy is not None else sell
    return abs(price - center) / center <= band


def check_commercial(rows_by_source, nbg_rate, nbg_age, upstream=None, stale=()):
    """Gate one currency's commercial rows.

    rows_by_source: {source: {"buy": float|None, "sell": float|None}} (per-unit).
    nbg_rate: NBG per-unit rate or None. nbg_age: timedelta or None.
    upstream: {source: fetch id}; sources sharing an id (Kursi's BoG and TBC) are ONE vote. Default: one each.
    stale: sources whose quote is too old to vote.
    Returns (ok_rows, rejected) where rejected is {source: reason}.

    NBG, when present, is the anchor: a two-sided row stands iff NBG lies inside its buy..sell interval widened
    by the band. Only without NBG do the commercial rows vote, one vote per distinct upstream fetch.
    """
    accepted, rejected = {}, {}
    for src, q in rows_by_source.items():
        buy, sell = q.get("buy"), q.get("sell")
        if buy is not None and buy <= 0 or sell is not None and sell <= 0:
            rejected[src] = "non-positive quote"
        elif buy is None and sell is None:
            rejected[src] = "empty quote"
        elif buy is not None and sell is not None and buy >= sell:
            rejected[src] = "buy not below sell"
        else:
            accepted[src] = q

    if nbg_rate is not None:
        center = nbg_rate
    else:
        groups = {}
        for src, q in accepted.items():
            if src not in stale and q.get("buy") is not None and q.get("sell") is not None:
                groups.setdefault((upstream or {}).get(src, src), []).append((q["buy"] + q["sell"]) / 2)
        center = median([median(mids) for mids in groups.values()]) if len(groups) >= MIN_FOR_MEDIAN else None
    if center is None:
        for src in list(accepted):
            rejected[src] = "no reference rate to check against"
        return {}, rejected

    band = COMMERCIAL_BAND_WIDE if (nbg_age is not None and nbg_age > dt.timedelta(hours=24)) else COMMERCIAL_BAND
    final = {}
    for src, q in accepted.items():
        if _interval_holds(center, q, band):
            final[src] = q
        else:
            rejected[src] = f"outside {round(band * 100)}% of the reference rate"
    return final, rejected
