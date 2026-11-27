"""Air quality from the National Environmental Agency (air.gov.ge), hourly station data."""
import datetime as dt
import urllib.parse

from georgia_data import http
from georgia_data.core import AIR_CITIES, SourceError, median, num, parse_local, parsing

SOURCE = "NEA air.gov.ge"
URL = "https://air.gov.ge/api/get_data_1hour/"

SUBSTANCES = ("PM2.5", "PM10", "NO2", "O3", "SO2", "CO")
UNITS = {"μg/m<sup>3</sup>": "ug/m3", "mg/m<sup>3</sup>": "mg/m3"}  # the only two the API has used
WINDOW = dt.timedelta(hours=6)
MAX_READING_AGE = dt.timedelta(hours=3)


def _hour_stamp(t):
    return t.strftime("%Y-%m-%dT%H:00:00")


def build_url(city, now):
    """Query values are built from our own constants only: a city-table id and formatted times."""
    # air.gov.ge's own page asks for the previous hour until ten minutes past, so we do the same.
    to = now if now.minute > 10 else now - dt.timedelta(hours=1)
    params = [
        ("from_date_time", _hour_stamp(now - WINDOW)),
        ("to_date_time", _hour_stamp(to)),
        ("station_code", "all"),
        ("municipality_id", str(AIR_CITIES[city])),
        ("substance", "all"),
        ("last_data", "false"),
        ("chart", "false"),
        ("format", "json"),
    ]
    return URL + "?" + urllib.parse.urlencode(params)


def parse(payload, city, now):
    """Returns {substance: {"value", "unit", "stations", "as_of"}}: median of each station's newest reading."""
    muni = AIR_CITIES[city]
    out = {}
    with parsing():
        for sub in SUBSTANCES:
            values, newest, unit = [], None, None
            for st in payload:
                if st["municipality_id"] != muni:
                    continue
                for eq in st["stationequipment_set"]:
                    if eq["substance"]["name"] != sub or not eq["data1hour_set"]:
                        continue
                    last = max(eq["data1hour_set"], key=lambda r: r["date_time"])
                    stamp = parse_local(last["date_time"])
                    if now - stamp > MAX_READING_AGE:
                        continue
                    unit = UNITS[eq["substance"]["unit_en"]]  # unknown unit -> KeyError -> parse failed
                    values.append(num(last["value"]))
                    newest = stamp if newest is None or stamp > newest else newest
            if values:
                out[sub] = {"value": median(values), "unit": unit, "stations": len(values), "as_of": newest}
    if not out:
        raise SourceError("no recent readings")
    return out


def fetch(city, now):
    url = build_url(city, now)
    try:
        return {"url": url, "readings": parse(http.fetch_json(url), city, now)}
    except http.FetchError as e:
        raise SourceError(e.reason, e.kind) from None
