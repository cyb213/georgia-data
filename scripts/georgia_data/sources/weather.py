"""Weather from MET Norway locationforecast (compact). Credit line is part of every answer."""
import datetime as dt

from georgia_data import http
from georgia_data.core import SourceError, aware, num, parsing

SOURCE = "met_norway"
BASE = "https://api.met.no/weatherapi/locationforecast/2.0/compact"
CREDIT = "Weather data from MET Norway (api.met.no), CC BY 4.0."
EXPECTED_UNITS = {
    "air_temperature": "celsius",
    "wind_speed": "m/s",
    "relative_humidity": "%",
    "precipitation_amount": "mm",
}


def build_url(lat, lon):
    """MET asks for at most 4 decimals; the city table already holds 4 but we format to be safe."""
    return f"{BASE}?lat={lat:.4f}&lon={lon:.4f}"


def parse(payload, now):
    """Returns the forecast entry nearest to `now` that is not in the future."""
    with parsing():
        props = payload["properties"]
        units = props["meta"]["units"]
        for key, expected in EXPECTED_UNITS.items():
            if units[key] != expected:
                raise SourceError("unexpected units")
        updated = aware(dt.datetime.fromisoformat(props["meta"]["updated_at"].replace("Z", "+00:00")))
        entries = []
        for e in props["timeseries"]:
            t = aware(dt.datetime.fromisoformat(e["time"].replace("Z", "+00:00")))
            if t <= now:
                entries.append((t, e))
        if not entries:
            raise SourceError("no current forecast entry")
        t, entry = max(entries, key=lambda x: x[0])
        d = entry["data"]["instant"]["details"]
        nxt = entry["data"].get("next_1_hours", {}).get("details", {})
        out = {
            "temperature": num(d["air_temperature"]),
            "wind_speed": num(d["wind_speed"]),
            "humidity": num(d["relative_humidity"]),
            "precipitation_next_hour": num(nxt["precipitation_amount"]) if "precipitation_amount" in nxt else None,
            "valid_time": t,
            "updated_at": updated,
        }
    return out


def fetch(lat, lon, now, contact, if_modified_since=None):
    """One GET. With `if_modified_since` (a stored Last-Modified value) MET may answer 304: then `reading` is None
    and `not_modified` is True and the caller reuses what it stored. `expires` / `last_modified` are the raw
    response headers (or None); the caller validates them before use."""
    url = build_url(lat, lon)
    headers = {"If-Modified-Since": if_modified_since} if if_modified_since else None
    try:
        resp = http.fetch(url, contact=contact, headers=headers, allow_304=bool(if_modified_since))
        reading = None if resp.status == 304 else parse(http.decode_json(resp), now)
    except http.FetchError as e:
        raise SourceError(e.reason, e.kind) from None
    return {"url": url, "reading": reading, "not_modified": resp.status == 304,
            "expires": resp.headers.get("expires"), "last_modified": resp.headers.get("last-modified")}
