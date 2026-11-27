"""Headline CPI inflation (year over year) from Geostat's PXWeb API."""
import json

from georgia_data import http
from georgia_data.core import SourceError, num, parsing

SOURCE = "Geostat"
# Same-month-of-previous-year=100, whole country, all groups. The trailing slash is required: IIS 404s without it.
TABLE_URL = ("https://pc-axis.geostat.ge/PXWeb/api/v1/en/Database/Price%20Statistics/CPI/"
             "National%20Consumer%20Price%20Index/CPI_in_Georgia(same_month_of_the_previous_year=100_orenovani2.px/")
REGION_GEORGIA = "0"
GROUP_TOTAL = "0"


def build_query(year_codes):
    """Body built from constants plus year codes read from the table's own metadata."""
    return {
        "query": [
            {"code": "Region", "selection": {"filter": "item", "values": [REGION_GEORGIA]}},
            {"code": "Groups", "selection": {"filter": "item", "values": [GROUP_TOTAL]}},
            {"code": "Year", "selection": {"filter": "item", "values": list(year_codes)}},
            {"code": "month", "selection": {"filter": "all", "values": ["*"]}},
        ],
        "response": {"format": "json"},
    }


def latest_year_codes(meta):
    with parsing():
        year = next(v for v in meta["variables"] if v["code"] == "Year")
        if len(year["values"]) != len(year["valueTexts"]) or len(year["values"]) < 2:
            raise SourceError("parse failed")
        return year["values"][-2:], dict(zip(year["values"], year["valueTexts"]))


def parse(data, year_names):
    """The newest month with a number. Returns (percent y/y, 'YYYY-MM')."""
    with parsing():
        best = None
        for row in data["data"]:
            region, group, year, month = row["key"]
            raw = row["values"][0]
            if region != REGION_GEORGIA or group != GROUP_TOTAL or raw in ("..", "", "-"):
                continue
            code = int(month)
            yr = int(year_names[year])
            if not 0 <= code <= 11 or not 1900 <= yr <= 2100:
                raise SourceError("parse failed")
            period = (yr, code + 1)  # month codes are 0..11 for I..XII
            if best is None or period > best[0]:
                best = (period, num(raw))
        if best is None:
            raise SourceError("no published month")
        (yr, mo), index = best
        return round(index - 100.0, 1), f"{yr:04d}-{mo:02d}"


def fetch():
    try:
        codes, names = latest_year_codes(http.fetch_json(TABLE_URL))
        body = json.dumps(build_query(codes)).encode("utf-8")
        data = http.fetch_json(TABLE_URL, data=body, headers={"Content-Type": "application/json"})
        value, period = parse(data, names)
    except http.FetchError as e:
        raise SourceError(e.reason, e.kind) from None
    return {"url": TABLE_URL, "value": value, "period": period}
