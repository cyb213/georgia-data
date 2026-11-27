"""Commercial bank / exchange-bureau rates as the sites post them: Kursi (BoG + TBC), Basisbank, Crystal, MBC.

Every fetcher returns {source_name: {"url", "as_of", "rows": {ccy: {"buy", "sell"}}}} with buy/sell per ONE unit
of the currency, in GEL. buy is what the bank pays the customer, sell is what it charges. as_of is the upstream's
own YYYY-MM-DD when it states one (Basisbank), else None.
"""
import datetime as dt
import json
import re

from georgia_data import http
from georgia_data.core import CURRENCIES, SourceError, num, parsing

KURSI_URL = "https://api-core.kursi.ge/api/public/currencies"
BASIS_URL = "https://static.bb.ge/api/view/bb/websiteXrates"
CRYSTAL_URL = "https://currency.crystal.ge/api/Conversion/GetWebRateByProductID"
MBC_URL = "https://fxrates.mbc.com.ge:8022/api/fxrates/mbc/commercial"

BOG = "Bank of Georgia (via Kursi)"
TBC = "TBC Bank (via Kursi)"
BASIS = "Basisbank"
CRYSTAL = "Crystal"
MBC = "MBC"

# Order is the order rows appear in output.
SOURCES = (BOG, TBC, BASIS, CRYSTAL, MBC)
URLS = {BOG: KURSI_URL, TBC: KURSI_URL, BASIS: BASIS_URL, CRYSTAL: CRYSTAL_URL, MBC: MBC_URL}


def _num(value):
    """A positive float, or None for a missing/zero quote (one-sided)."""
    if value is None:
        return None
    value = num(value)
    return value if value > 0 else None


def _quote(buy, sell, multiplier=1):
    multiplier = num(multiplier)
    if multiplier <= 0:
        raise SourceError("parse failed")
    buy, sell = _num(buy), _num(sell)
    return {"buy": None if buy is None else buy / multiplier,
            "sell": None if sell is None else sell / multiplier}


def parse_kursi(payload):
    """Kursi lists its own average plus per-bank rows. We keep only the BoG and TBC rows, GEL pairs."""
    out = {BOG: {}, TBC: {}}
    with parsing():
        for row in payload:
            ccy = row["secondaryCurrencyCode"]
            if row["baseCurrencyCode"] != "GEL" or ccy not in CURRENCIES:
                continue
            banks = row["bankRates"]
            for key, name in (("BOG", BOG), ("TBC", TBC)):
                if key in banks:
                    out[name][ccy] = _quote(banks[key].get("buyRate"), banks[key].get("sellRate"))
    return {name: rows for name, rows in out.items() if rows} or _fail()


_DAY = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)


def _basis_newest(payload):
    newest = max(payload, key=lambda d: d["date"])
    if not _DAY.fullmatch(newest["date"]):
        raise SourceError("parse failed")
    dt.date.fromisoformat(newest["date"])
    return newest


def basisbank_as_of(payload):
    """The date of the newest entry: the feed is a list of days, newest not always first."""
    with parsing():
        return _basis_newest(payload)["date"]


def parse_basisbank(payload):
    with parsing():
        newest = _basis_newest(payload)
        xrates = json.loads(newest["xrates"])  # the feed double-encodes: a JSON string inside JSON
        rows = {}
        for code, ccy in (("USD", "USD"), ("EUR", "EUR"), ("GBP", "GBP"), ("RUR", "RUB")):
            if ccy in CURRENCIES and code in xrates["kursBuy"]:
                rows[ccy] = _quote(xrates["kursBuy"][code], xrates["kursSell"][code])
    return {BASIS: rows} if rows else _fail()


def parse_crystal(payload):
    with parsing():
        if payload["data"]["success"] is not True:
            raise SourceError("parse failed")
        rows = {}
        for r in payload["data"]["data"]:
            if r["TargetISO"] == "GEL" and r["SourceISO"] in CURRENCIES and not r.get("IsCash"):
                # BuyRate/SellRate are per `Multiplier` units (RUB is per 100), same as the NBG column.
                rows[r["SourceISO"]] = _quote(r["BuyRate"], r["SellRate"], r["Multiplier"])
    return {CRYSTAL: rows} if rows else _fail()


def parse_mbc(payload):
    with parsing():
        rows = {}
        for r in payload["FXRates"]:
            if r["ToCcy"] == "GEL" and r["FromCcy"] in CURRENCIES:
                rows[r["FromCcy"]] = _quote(r["Buy"], r["Sell"], r["Multiplier"])
    return {MBC: rows} if rows else _fail()


def _fail():
    raise SourceError("parse failed")


def _wrap(parser, url, as_of=None):
    def run():
        try:
            payload = http.fetch_json(url)
            parsed = parser(payload)
            stamp = as_of(payload) if as_of else None
        except http.FetchError as e:
            raise SourceError(e.reason, e.kind) from None
        return {name: {"url": URLS[name], "as_of": stamp, "rows": rows} for name, rows in parsed.items()}
    return run


# One job per upstream URL. Kursi feeds two of our source names.
FETCHERS = {
    "kursi": _wrap(parse_kursi, KURSI_URL),
    BASIS: _wrap(parse_basisbank, BASIS_URL, basisbank_as_of),
    CRYSTAL: _wrap(parse_crystal, CRYSTAL_URL),
    MBC: _wrap(parse_mbc, MBC_URL),
}

# Which of our source names each fetch job (one per upstream URL) produces.
JOB_SOURCES = {"kursi": (BOG, TBC), BASIS: (BASIS,), CRYSTAL: (CRYSTAL,), MBC: (MBC,)}
