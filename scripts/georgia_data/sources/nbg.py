"""National Bank of Georgia official rates: JSON, with the RSS feed as fallback."""
import datetime as dt
import re
import xml.etree.ElementTree as ET

from georgia_data import http
from georgia_data.core import CURRENCIES, SourceError, aware, num, parsing

SOURCE = "NBG"
URL_JSON = "https://nbg.gov.ge/gw/api/ct/monetarypolicy/currencies/en/json/"
URL_RSS = "https://nbg.gov.ge/gw/api/ct/monetarypolicy/currencies/en/rss"

_ROW = re.compile(
    r"<td>(\w{3})</td>\s*<td>(\d+)\s[^<]*</td>\s*<td>([\d.]+)</td>\s*"
    r"<td><img\s+src=\"[^\"]*/(\w+)\.gif\"></td>\s*<td>([\d.]+)</td>")
_DAY_PREFIX = re.compile(r"(\d{4}-\d{2}-\d{2})(?:T|\Z)", re.ASCII)   # dashed ISO date, then end or a time part


def _entry(code, quantity, rate, diff):
    """NBG quotes some currencies per 10/100/1000 units. Everything we emit is per ONE unit."""
    quantity = num(quantity)
    if quantity <= 0 or rate <= 0:
        raise SourceError("parse failed")
    return {"per_unit": rate / quantity, "diff": None if diff is None else diff / quantity}


def _from_json(payload):
    with parsing():
        day = payload[0]
        rates = {}
        for c in day["currencies"]:
            if c["code"] in CURRENCIES:
                rates[c["code"]] = _entry(c["code"], c["quantity"], num(c["rate"]), num(c["diff"]))
        published = aware(dt.datetime.fromisoformat(day["currencies"][0]["date"].replace("Z", "+00:00")))
        valid_from = _DAY_PREFIX.match(day["date"]).group(1)
        dt.date.fromisoformat(valid_from)
    if not rates:
        raise SourceError("parse failed")
    return {"rates": rates, "valid_from": valid_from, "published": published, "url": URL_JSON}


def _from_rss(body):
    with parsing():
        text = body.decode("utf-8")
        root = ET.fromstring(text)
        title = root.find("./channel/item/title").text
        valid_from = re.search(r"\d{4}-\d{2}-\d{2}", title).group(0)
        dt.date.fromisoformat(valid_from)
        # the item's own pubDate; the channel's lastBuildDate moves every time the feed is rebuilt
        published = aware(dt.datetime.strptime(root.find("./channel/item/pubDate").text, "%a, %d %b %Y %H:%M:%S %z"))
        description = root.find("./channel/item/description").text
        rates = {}
        for code, quantity, rate, colour, diff in _ROW.findall(description):
            if code not in CURRENCIES:
                continue
            # red = the rate rose, green = it fell or did not move (cross-checked against the JSON feed, 2026-11-27)
            sign = 1 if colour == "red" else -1
            rates[code] = _entry(code, int(quantity), num(rate), sign * num(diff))
    if not rates:
        raise SourceError("parse failed")
    return {"rates": rates, "valid_from": valid_from, "published": published, "url": URL_RSS}


def fetch():
    """Returns {"rates": {ccy: {"per_unit", "diff"}}, "valid_from", "published", "url"}."""
    try:
        return _from_json(http.fetch_json(URL_JSON))
    except (http.FetchError, SourceError):
        pass
    try:
        return _from_rss(http.fetch(URL_RSS).body)
    except http.FetchError as e:
        raise SourceError(e.reason, e.kind) from None
