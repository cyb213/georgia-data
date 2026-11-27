"""The Tier 1 commands plus `history`. Each takes validated values and returns one output dict (core.output).

`store` is optional everywhere: without one a command fetches every time and writes nothing (the v1 behaviour).
With one, a command answers from the store while the newest row of each source is inside its TTL (plan D3/D4),
and otherwise fetches, sanity-checks, writes and answers. Rows read back are re-checked by the same gate.
"""
import datetime as dt
import json
import re
from email.utils import parsedate_to_datetime

from georgia_data import holidays as holiday_table
from georgia_data import sanity, store as store_mod
from georgia_data.core import (AIR_CITIES, CURRENCIES, FUEL_GRADES, TBILISI, WEATHER_CITIES, business_days_between,
                               validate_contact, iso, is_stale, make_item, output, run_parallel, error_reason,
                               unavailable)
from georgia_data.sources import air, commercial, fuel, inflation, nbg, weather

NBG_MAX_AGE = dt.timedelta(days=4)   # a Friday rate stays current through Monday
AIR_MAX_AGE = dt.timedelta(hours=3)
WEATHER_MAX_AGE = dt.timedelta(hours=6)
INFLATION_MAX_AGE = dt.timedelta(days=75)
NBG_TTL = dt.timedelta(hours=6)          # D3 refresh TTLs: how long a stored reading is served without a fetch
COMMERCIAL_TTL = dt.timedelta(minutes=30)
FUEL_TTL = dt.timedelta(hours=6)
AIR_TTL = dt.timedelta(hours=1)
INFLATION_TTL = dt.timedelta(hours=24)
WEATHER_FALLBACK_TTL = dt.timedelta(minutes=10)   # MET always sends Expires; this covers a reply without a usable one
WEATHER_MAX_TTL = dt.timedelta(hours=6)           # an Expires further out than this is not believed
# re.ASCII: `\d` also matches e.g. Arabic-Indic digits, which then break the latin-1 header (S1527 review F1).
HTTP_DATE = re.compile(r"[A-Z][a-z]{2}, \d{2} [A-Z][a-z]{2} \d{4} \d{2}:\d{2}:\d{2} GMT", re.ASCII)
# The only rejection reasons sanity.check_commercial writes. A stored reason is shown to the user, so it is matched
# against this shape on the way back in: the store is agent-writable and must not be a channel for free text.
REJECT_REASON = re.compile(r"non-positive quote|empty quote|buy not below sell|no reference rate to check against|"
                           r"outside \d{1,2}% of the reference rate")
QUOTE_MAX_BUSINESS_DAYS = 1   # a dated commercial quote (Basisbank) older than this is stale and never ranked

KURSI_NOTE = ("BoG and TBC rows come from the Kursi.ge aggregator and carry no upstream timestamp, "
              "so their time is when we fetched them (time unknown upstream).")
RATES_NOTE = ("NBG is the official rate. Bank and bureau rows are what each site posts, not a branch quote; "
              "a row that fails the plausibility check is listed under unavailable and never ranked.")


def _cached_nbg(store, now):
    """NBG as the store holds it, or None when it is missing, past its TTL, incomplete or fails the re-check."""
    rows = store.newest_batch(nbg.SOURCE, "*", now)
    if len(rows) != len(CURRENCIES) or now - rows[0].fetched_at > NBG_TTL:
        return None
    valid_from = rows[0].upstream_as_of
    if any(r.upstream_as_of != valid_from for r in rows):
        return None
    rates = {}
    for r in rows:
        prev = store.previous_value(nbg.SOURCE, r.what, valid_from)
        if prev is not None:
            gap = (dt.date.fromisoformat(valid_from) - dt.date.fromisoformat(prev[1])).days
            if not sanity.nbg_gap_ok(r.value, prev[0], gap):
                return None
        rates[r.what.split(".")[0]] = {"per_unit": r.value, "diff": None}
    published = store_mod.parse_stamp(store.meta_get("nbg.published"))
    if published is None:
        published = dt.datetime.fromisoformat(valid_from).replace(tzinfo=TBILISI)
    return {"rates": rates, "valid_from": valid_from, "published": published, "url": nbg.URL_JSON,
            "fetched_at": rows[0].fetched_at}


def _cached_quotes(store, source, now):
    rows = store.newest_batch(source, "*", now)
    if not rows or now - rows[0].fetched_at > COMMERCIAL_TTL:
        return None
    quotes = {}
    for r in rows:
        ccy, side = r.what.split(".")
        quotes.setdefault(ccy, {"buy": None, "sell": None})["buy" if side == "bank_buy" else "sell"] = r.value
    return {"url": commercial.URLS[source], "as_of": rows[0].upstream_as_of, "rows": quotes,
            "fetched_at": rows[0].fetched_at, "rejected": _stored_rejections(store, source)}


def _stored_rejections(store, source):
    """{ccy: reason} this source's last refresh failed the gate on (those rows are not stored, so the fact is)."""
    try:
        got = json.loads(store.meta_get(f"reject.{source}") or "{}")
    except ValueError:
        return {}
    if not isinstance(got, dict):
        return {}
    return {k: v for k, v in got.items() if k in CURRENCIES and isinstance(v, str) and REJECT_REASON.fullmatch(v)}


def _cached_rates(store, now):
    """{job: data} in the fetchers' own shape for every job the store can answer. A job counts only if ALL its
    sources have stored rows; a source with none is fetched again."""
    cached = {}
    nbg_data = _cached_nbg(store, now)
    if nbg_data:
        cached["NBG"] = nbg_data
    for job, sources in commercial.JOB_SOURCES.items():
        entries = {src: _cached_quotes(store, src, now) for src in sources}
        if all(entries.values()):
            cached[job] = entries
    return cached


def _rate_rows(c, fresh, now):
    """Typed rows for what this call fetched and the gate accepted: all currencies, not only the asked ones."""
    rows = []
    if "NBG" in fresh and c["nbg"] is not None:
        for ccy, r in c["nbg_rates"].items():
            rows.append(store_mod.Row(nbg.SOURCE, f"{ccy}.official", r["per_unit"], f"GEL/{ccy}", now,
                                      c["nbg"]["valid_from"]))
    for job in fresh:
        for src in commercial.JOB_SOURCES.get(job, ()):
            if src not in c["by_source"]:
                continue
            for ccy, q in c["accepted"].items():
                for side, key in (("bank_buy", "buy"), ("bank_sell", "sell")):
                    if src in q and q[src].get(key) is not None:
                        rows.append(store_mod.Row(src, f"{ccy}.{side}", q[src][key], f"GEL/{ccy}", now,
                                                  c["by_source"][src].get("as_of")))
    return rows


def _collect_rates(currencies, now, store=None):
    """Fetch (or read from the store) NBG + commercial sources and gate them. Returns a plain dict for rates/best."""
    cached = _cached_rates(store, now) if store else {}
    jobs = {"NBG": nbg.fetch}
    jobs.update(commercial.FETCHERS)
    fetched = run_parallel({n: f for n, f in jobs.items() if n not in cached}) if len(cached) < len(jobs) else {}
    for name, (data, err) in fetched.items():
        if err:
            continue
        for entry in ([data] if name == "NBG" else data.values()):
            entry["fetched_at"] = now
    results = {name: (cached[name], None) if name in cached else fetched[name] for name in jobs}
    unavail = []

    nbg_data, nbg_err = results["NBG"]
    nbg_rates, nbg_age = {}, None
    if nbg_err:
        unavail.append(unavailable(nbg.SOURCE, error_reason(nbg_err)))
    else:
        bad = []
        for ccy, r in nbg_data["rates"].items():
            if sanity.nbg_day_over_day_ok(r["per_unit"], r["diff"]):
                nbg_rates[ccy] = r
            else:
                bad.append(ccy)
        if bad:
            unavail.append(unavailable(nbg.SOURCE, "failed sanity check (day-over-day move): " + ", ".join(bad)))
        nbg_age = now - nbg_data["published"]

    by_source = {}  # source name -> {"url", "rows"}
    for job, (data, err) in results.items():
        if job == "NBG":
            continue
        if err:
            names = (commercial.BOG, commercial.TBC) if job == "kursi" else (job,)
            unavail.extend(unavailable(n, error_reason(err)) for n in names)
        else:
            by_source.update(data)

    stale = {s for s, d in by_source.items() if _quote_stale(d, now)}
    upstream = {s: d["url"] for s, d in by_source.items()}   # sources sharing a fetch (Kursi) cast one vote
    accepted = {}   # ccy -> {source: quote}; every currency, so a refresh stores a complete set
    rejections = {}  # ccy -> {source: reason}
    for ccy in CURRENCIES:
        rows = {s: d["rows"][ccy] for s, d in by_source.items() if ccy in d["rows"]}
        ref = nbg_rates[ccy]["per_unit"] if ccy in nbg_rates else None
        accepted[ccy], rejections[ccy] = sanity.check_commercial(rows, ref, nbg_age, upstream, stale)
    for src, d in by_source.items():   # what a stored source failed on last time still counts as a failure now
        for ccy, why in d.get("rejected", {}).items():
            rejections[ccy].setdefault(src, why)
    failed = {}     # source -> [ccy: reason]; only for the asked currencies
    for ccy in currencies:
        for src, why in rejections[ccy].items():
            failed.setdefault(src, []).append(f"{ccy} {why}")
    for src, whys in failed.items():
        unavail.append(unavailable(src, "failed sanity check (" + "; ".join(whys) + ")"))
    c = {"nbg": None if nbg_err else nbg_data, "nbg_rates": nbg_rates, "by_source": by_source,
         "accepted": accepted, "stale": stale, "unavailable": unavail, "rejections": rejections}
    fresh = [n for n, (_, err) in fetched.items() if not err]
    if store and fresh:
        meta = {"nbg.published": iso(nbg_data["published"])} if "NBG" in fresh else {}
        for job in fresh:
            for src in commercial.JOB_SOURCES.get(job, ()):
                if src in by_source:
                    own = {ccy: r[src] for ccy, r in rejections.items() if src in r}
                    meta[f"reject.{src}"] = json.dumps(own) if own else None
        store.write(_rate_rows(c, fresh, now), now, meta=meta)
    return c


def _quote_stale(entry, now):
    """A commercial source that dates its quote: stale after one business day."""
    as_of = entry.get("as_of")
    return bool(as_of) and business_days_between(dt.date.fromisoformat(as_of), now.date()) > QUOTE_MAX_BUSINESS_DAYS


def _nbg_stale(collected, now):
    valid = dt.datetime.fromisoformat(collected["nbg"]["valid_from"]).replace(tzinfo=now.tzinfo)
    return is_stale(valid, NBG_MAX_AGE, now)


def _nbg_item(ccy, collected, now):
    data = collected["nbg"]
    return make_item(f"{ccy}.official", collected["nbg_rates"][ccy]["per_unit"], f"GEL/{ccy}", nbg.SOURCE,
                     data["url"], data["fetched_at"], data["valid_from"], _nbg_stale(collected, now))


def rates(currencies, now, store=None):
    c = _collect_rates(currencies, now, store)
    items = []
    for ccy in currencies:
        if ccy in c["nbg_rates"]:
            items.append(_nbg_item(ccy, c, now))
        for src in commercial.SOURCES:
            q = c["accepted"][ccy].get(src)
            if not q:
                continue
            for side, key in (("bank_buy", "buy"), ("bank_sell", "sell")):
                if q.get(key) is not None:
                    items.append(make_item(f"{ccy}.{side}", q[key], f"GEL/{ccy}", src,
                                           c["by_source"][src]["url"], c["by_source"][src]["fetched_at"],
                                           c["by_source"][src].get("as_of"), src in c["stale"]))
    return output(items, c["unavailable"], RATES_NOTE + " " + KURSI_NOTE)


def best(side, currency, amount, now, store=None):
    """side 'sell': the user sells `currency` to a bank, so rank by the bank's BUY rate (higher wins).
    side 'buy': the user buys it, so rank by the bank's SELL rate (lower wins)."""
    c = _collect_rates((currency,), now, store)
    key = "buy" if side == "sell" else "sell"
    ranked = []
    unavail = list(c["unavailable"])
    for src, q in c["accepted"][currency].items():
        if src in c["stale"]:
            unavail.append(unavailable(src, f"stale quote (as of {c['by_source'][src]['as_of']}), not ranked"))
        elif q.get("buy") is None or q.get("sell") is None:
            unavail.append(unavailable(src, "one-sided quote, not ranked"))
        else:
            ranked.append((src, q))
    # name breaks ties so equal rates always come out in the same order
    ranked.sort(key=lambda sq: (-sq[1][key] if side == "sell" else sq[1][key], sq[0]))
    items = []
    for i, (src, q) in enumerate(ranked, 1):
        items.append(make_item(f"{currency}.{side}.rank{i}", q[key], f"GEL/{currency}", src,
                               c["by_source"][src]["url"], c["by_source"][src]["fetched_at"],
                               c["by_source"][src].get("as_of")))
    if ranked:
        src, q = ranked[0]
        url, as_of = c["by_source"][src]["url"], c["by_source"][src].get("as_of")
        got = c["by_source"][src]["fetched_at"]
        label = "proceeds" if side == "sell" else "cost"
        items.append(make_item(f"{currency}.{side}.{label}", round(amount * q[key], 2), "GEL", src, url, got, as_of))
        if currency in c["nbg_rates"]:
            ref = c["nbg_rates"][currency]["per_unit"]
            # built from the bank quote AND the NBG rate: it is only as fresh as the older of the two
            nbg_day = c["nbg"]["valid_from"]
            items.append(make_item(f"{currency}.{side}.best_vs_nbg_pct", round((q[key] / ref - 1) * 100, 2),
                                   "percent", src, url, min(got, c["nbg"]["fetched_at"]),
                                   min(nbg_day, as_of) if as_of else nbg_day,
                                   _nbg_stale(c, now)))
    note = (f"Ranked for a customer who {'sells' if side == 'sell' else 'buys'} {amount:g} {currency}: "
            f"{'bank buy' if side == 'sell' else 'bank sell'} rate, "
            f"{'highest' if side == 'sell' else 'lowest'} first. Posted rates, not branch quotes. " + KURSI_NOTE)
    return output(items, unavail, note)


def _cached_fuel(store, source, now):
    rows = store.newest_batch(source, "fuel.*", now)
    if not rows or now - rows[0].fetched_at > FUEL_TTL:
        return None
    return {"url": store_mod.SOURCE_URLS[source], "prices": {r.what.split(".", 1)[1]: r.value for r in rows},
            "fetched_at": rows[0].fetched_at}


def fuel_prices(grades, now, store=None):
    cached = {n: d for n in (fuel.SOCAR, fuel.WISSOL) if store and (d := _cached_fuel(store, n, now))}
    fetched = run_parallel({n: f for n, f in fuel.FETCHERS.items() if n not in cached}) if len(cached) < 2 else {}
    items, unavail, rows = [], [], []
    for name in (fuel.SOCAR, fuel.WISSOL):
        data, err = (cached[name], None) if name in cached else fetched[name]
        if err:
            unavail.append(unavailable(name, error_reason(err)))
            continue
        got = data.get("fetched_at", now)
        bad = []
        for grade, price in data["prices"].items():
            if sanity.fuel_ok(price):
                if name not in cached:
                    rows.append(store_mod.Row(name, f"fuel.{grade}", price, fuel.unit_for(grade), now, None))
                if not grades or grade in grades:
                    items.append(make_item(f"fuel.{grade}", price, fuel.unit_for(grade), name, data["url"], got))
            elif not grades or grade in grades:
                bad.append(grade)
        if bad:
            unavail.append(unavailable(name, "failed sanity check (price out of range): " + ", ".join(bad)))
    if store and rows:
        store.write(rows, now)
    return output(items, unavail, "Retail pump prices as each company posts them; no upstream date is shown "
                                  "because the feeds' date fields are of unverified meaning.")


def _cached_air(store, city, now):
    rows = store.newest_batch(air.SOURCE, f"air.{city}.*", now)
    if not rows or now - rows[0].fetched_at > AIR_TTL:
        return None
    readings = {r.what.split(".", 2)[2]: {"value": r.value, "unit": r.unit,
                                          "as_of": dt.datetime.fromisoformat(r.upstream_as_of)} for r in rows}
    # the URL is a pure function of (city, the moment we fetched), so the original link is rebuilt exactly
    return {"url": air.build_url(city, rows[0].fetched_at), "readings": readings, "fetched_at": rows[0].fetched_at}


def air_quality(city, now, store=None):
    data = _cached_air(store, city, now) if store else None
    fresh = data is None
    if fresh:
        try:
            data = air.fetch(city, now)
        except Exception as e:  # SourceError / FetchError
            return output([], [unavailable(air.SOURCE, error_reason(e))], "")
        data["fetched_at"] = now
    got = data["fetched_at"]
    items, bad, rows = [], [], []
    for sub, r in data["readings"].items():
        if not sanity.air_ok(sub, r["value"]):
            bad.append(sub)
            continue
        stamp = iso(r["as_of"])
        value = round(r["value"], 2)
        items.append(make_item(f"air.{city}.{sub}", value, r["unit"], air.SOURCE, data["url"], got,
                               stamp, is_stale(r["as_of"], AIR_MAX_AGE, now)))
        rows.append(store_mod.Row(air.SOURCE, f"air.{city}.{sub}", value, r["unit"], now, stamp))
    if store and fresh and rows:
        store.write(rows, now)
    unavail = [unavailable(air.SOURCE, "failed sanity check: " + ", ".join(bad))] if bad else []
    return output(items, unavail, "Each value is the median of the newest hourly reading at every station "
                                  "in the city that reported within the last 3 hours.")


def _expiry(raw, fetched_at):
    """When a MET answer stops being fresh: its Expires header if it is a well-formed HTTP date, capped at
    WEATHER_MAX_TTL; the fallback TTL when there is none."""
    if isinstance(raw, str) and HTTP_DATE.fullmatch(raw):
        try:
            return min(parsedate_to_datetime(raw).astimezone(TBILISI), fetched_at + WEATHER_MAX_TTL)
        except (TypeError, ValueError):
            pass
    return fetched_at + WEATHER_FALLBACK_TTL


def _cached_weather(store, city, now):
    """The stored MET answer for a city with its Expires / Last-Modified, or None when anything is missing."""
    rows = store.newest_batch(weather.SOURCE, f"weather.{city}.*", now)
    got = {r.what.rsplit(".", 1)[1]: r for r in rows}
    if not {"temperature", "wind_speed", "humidity"} <= set(got):
        return None
    expires = store_mod.parse_stamp(store.meta_get(f"met.{city}.expires"))
    valid = store_mod.parse_stamp(store.meta_get(f"met.{city}.valid_time"), convert=False)
    updated = store_mod.parse_stamp(got["temperature"].upstream_as_of, convert=False)
    last_modified = store.meta_get(f"met.{city}.last_modified")
    if expires is None or valid is None or updated is None:
        return None
    # The store is agent-writable: re-apply the write-time cap on read, or a forged far-future Expires freezes the
    # city forever (S1527 review F2). fetched_at is a parsed stamp, already capped near now by newest_batch.
    expires = min(expires, got["temperature"].fetched_at + WEATHER_MAX_TTL)
    if last_modified is not None and not HTTP_DATE.fullmatch(last_modified):
        last_modified = None
    precip = got.get("precipitation_next_hour")
    reading = {"temperature": got["temperature"].value, "wind_speed": got["wind_speed"].value,
               "humidity": got["humidity"].value, "precipitation_next_hour": precip.value if precip else None,
               "valid_time": valid, "updated_at": updated}
    return {"reading": reading, "expires": expires, "last_modified": last_modified,
            "fetched_at": got["temperature"].fetched_at}


def weather_now(city, now, contact=None, store=None):
    """MET Norway requires a contactable UA. Without a valid contact we make no request at all.
    With a store: before the stored `Expires` no request is made; after it, If-Modified-Since goes out
    and a 304 reuses the stored values (MET's terms ask for exactly this)."""
    if not contact:
        return output([], [unavailable(weather.SOURCE, "contact not set (GE_CONTACT)")], weather.CREDIT)
    contact = validate_contact(contact)
    if contact is None:
        return output([], [unavailable(weather.SOURCE, "contact invalid (email or https URL)")], weather.CREDIT)
    lat, lon = WEATHER_CITIES[city]
    url = weather.build_url(lat, lon)
    cached = _cached_weather(store, city, now) if store else None
    write = None   # (last_modified, expires) to persist when we talked to MET
    if cached and now < cached["expires"]:
        r, got = cached["reading"], cached["fetched_at"]
    else:
        try:
            data = weather.fetch(lat, lon, now, contact, cached["last_modified"] if cached else None)
        except Exception as e:
            return output([], [unavailable(weather.SOURCE, error_reason(e))], weather.CREDIT)
        r, got = (cached["reading"] if data["not_modified"] else data["reading"]), now
        last_modified = data["last_modified"]
        if last_modified is None and data["not_modified"]:
            last_modified = cached["last_modified"]
        if not (isinstance(last_modified, str) and HTTP_DATE.fullmatch(last_modified)):
            last_modified = None
        write = (last_modified, _expiry(data["expires"], now))
    bad = [name for name, ok in (("temperature", sanity.temperature_ok(r["temperature"])),
                                 ("wind", sanity.wind_ok(r["wind_speed"])),
                                 ("humidity", sanity.humidity_ok(r["humidity"])),
                                 ("precipitation", r["precipitation_next_hour"] is None
                                  or sanity.precipitation_ok(r["precipitation_next_hour"]))) if not ok]
    if bad:
        return output([], [unavailable(weather.SOURCE, "failed sanity check (" + ", ".join(bad) + ")")], weather.CREDIT)
    stamp = iso(r["updated_at"])
    stale = is_stale(r["updated_at"], WEATHER_MAX_AGE, now)

    def item(what, value, unit):
        return make_item(f"weather.{city}.{what}", value, unit, weather.SOURCE, url, got, stamp, stale)

    items = [item("temperature", r["temperature"], "C"), item("wind_speed", r["wind_speed"], "m/s"),
             item("humidity", r["humidity"], "%")]
    if r["precipitation_next_hour"] is not None:
        items.append(item("precipitation_next_hour", r["precipitation_next_hour"], "mm"))
    if store and write:
        last_modified, expires = write
        rows = [store_mod.Row(weather.SOURCE, i["what"], i["value"], i["unit"], now, stamp) for i in items]
        store.write(rows, now, replace=(weather.SOURCE, f"weather.{city}.*"),
                    meta={f"met.{city}.expires": iso(expires), f"met.{city}.last_modified": last_modified,
                          f"met.{city}.valid_time": iso(r["valid_time"])})
    return output(items, [], weather.CREDIT + " Forecast entry valid " + iso(r["valid_time"]) + ".")


def holidays(year=None, date=None, now=None):
    """`date` given: is it a holiday. Otherwise list the year (default: this year)."""
    source = "georgia-data holiday table"
    note = holiday_table.NOTE
    if date is not None:
        names = holiday_table.table(date.year)
        name = names.get(date)
        items = [make_item(f"holiday.{date.isoformat()}", name if name else False, None, source, None, now),
                 make_item(f"weekend.{date.isoformat()}", date.weekday() >= 5, None, source, None, now)]
        return output(items, [], note)
    year = year or now.year
    items = [make_item(f"holiday.{d.isoformat()}", name, None, source, None, now)
             for d, name in holiday_table.table(year).items()]
    return output(items, [], note)


def _cached_inflation(store, now):
    rows = store.newest_batch(inflation.SOURCE, "inflation.yoy", now)
    if not rows or now - rows[0].fetched_at > INFLATION_TTL:
        return None
    return {"url": inflation.TABLE_URL, "value": rows[0].value, "period": rows[0].upstream_as_of,
            "fetched_at": rows[0].fetched_at}


def inflation_yoy(now, store=None):
    data = _cached_inflation(store, now) if store else None
    fresh = data is None
    if fresh:
        try:
            data = inflation.fetch()
        except Exception as e:
            return output([], [unavailable(inflation.SOURCE, error_reason(e))], "")
        data["fetched_at"] = now
    if not sanity.inflation_ok(data["value"]):
        return output([], [unavailable(inflation.SOURCE, "failed sanity check (inflation out of range)")], "")
    yr, mo = (int(x) for x in data["period"].split("-"))
    # the figure covers the whole month; it is stale once the next one is long overdue
    period_end = dt.datetime(yr, mo, 28, tzinfo=now.tzinfo)
    item = make_item("inflation.yoy", data["value"], "percent", inflation.SOURCE, data["url"], data["fetched_at"],
                     data["period"], is_stale(period_end, INFLATION_MAX_AGE, now))
    if store and fresh:
        store.write([store_mod.Row(inflation.SOURCE, "inflation.yoy", data["value"], "percent", now,
                                   data["period"])], now)
    return output([item], [], "Consumer prices, all groups, whole country, change against the same month a year earlier.")


def history(what, days, now, store=None):
    """Stored readings for one `what` over the last `days` days, oldest first. Never fetches. `stale` is always
    false: staleness is a property of a reading at the moment it was asked for, and these are past readings."""
    if store is None:
        return output([], [unavailable("store", "store unavailable")], "")
    rows, total = store.history(what, days, now)
    if not rows:
        return output([], [unavailable("store", "no stored readings for this in the period")], "")
    items = [make_item(r.what, r.value, r.unit, r.source, store_mod.SOURCE_URLS[r.source], r.fetched_at,
                       r.upstream_as_of) for r in rows]
    note = ("Readings this tool stored when it was asked, oldest first, one row per refresh and source; "
            "gaps mean nobody asked. Each row is checked on the way out, but only singly: the cross-source "
            "check applies when rows are fetched.")
    if total > len(rows):
        note += f" Showing the newest {len(rows)} of {total} stored."
    return output(items, [], note)


CITY_CHOICES = {"air": tuple(AIR_CITIES), "weather": tuple(WEATHER_CITIES)}
