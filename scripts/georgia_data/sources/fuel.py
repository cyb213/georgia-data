"""Retail fuel prices from SOCAR and Wissol. Grade names are mapped to our own enum, never passed through."""
from georgia_data import http
from georgia_data.core import SourceError, num, parsing

SOCAR = "SOCAR"
WISSOL = "Wissol"
SOCAR_URL = "https://sgp.ge/sgp-backend/api/integration/info/current-prices"
WISSOL_URL = "https://api.wissol.ge/FuelPrice"

SOCAR_GRADES = {
    "SUPER": "super", "PREMIUM": "premium", "EURREG": "regular",
    "DIESEL": "diesel", "EURODSL": "diesel_premium", "LPG": "lpg", "CNG": "cng",
}
WISSOL_GRADES = {
    "01": "super", "02": "premium", "03": "diesel_premium", "05": "regular",
    "06": "diesel_energy", "07": "super_100", "08": "diesel", "09": "lpg",
}


def unit_for(grade):
    return "GEL/m3" if grade == "cng" else "GEL/l"


def parse_socar(payload):
    """SOCAR's ActionDate is a per-grade price-change stamp of unverified meaning, so it is dropped."""
    with parsing():
        status = payload["GetCurrentPrices"]
        if str(status["Status"]) != "1":
            raise SourceError("parse failed")
        out = {}
        for r in status["Results"]:
            grade = SOCAR_GRADES.get(r["FuelCode"])
            if grade:
                out[grade] = num(r["FuelUnitPrice"])
    return out or _fail()


def parse_wissol(payload):
    with parsing():
        out = {}
        for r in payload:
            grade = WISSOL_GRADES.get(r["productCode"])
            if grade and r["isActive"] is True:
                out[grade] = num(r["price"])
    return out or _fail()


def _fail():
    raise SourceError("parse failed")


def _wrap(parser, url):
    def run():
        try:
            return {"url": url, "prices": parser(http.fetch_json(url))}
        except http.FetchError as e:
            raise SourceError(e.reason, e.kind) from None
    return run


FETCHERS = {SOCAR: _wrap(parse_socar, SOCAR_URL), WISSOL: _wrap(parse_wissol, WISSOL_URL)}
