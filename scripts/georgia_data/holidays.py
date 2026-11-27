"""Georgian public holidays from our own table plus the Orthodox Easter computus. No network."""
import datetime as dt

from georgia_data import sanity

MIN_YEAR, MAX_YEAR = 2000, 2099  # the +13 day Julian-to-Gregorian offset holds for 1900-2099

#: Added to the statutory list from 2025; 2024's was a decree day, which this table does not carry.
FAMILY_DAY = (5, 17, "Day of Family Sanctity and Respect for Parents")
FAMILY_DAY_FROM = 2025

NOTE = ("Statutory public holidays only. Extra days off set by government decree are not included, "
        "and this never says a bank is closed.")

FIXED = (
    (1, 1, "New Year's Day"),
    (1, 2, "New Year's Day (second day)"),
    (1, 7, "Orthodox Christmas"),
    (1, 19, "Epiphany"),
    (3, 3, "Mother's Day"),
    (3, 8, "International Women's Day"),
    (4, 9, "National Unity Day"),
    (5, 9, "Victory Day"),
    (5, 12, "Saint Andrew the First-Called Day"),
    (5, 26, "Independence Day"),
    (8, 28, "Saint Mary's Day"),
    (10, 14, "Svetitskhovloba"),
    (11, 23, "Saint George's Day"),
)


def orthodox_easter(year):
    """Meeus Julian algorithm, then +13 days to the Gregorian calendar."""
    a, b, c = year % 4, year % 7, year % 19
    d = (19 * c + 15) % 30
    e = (2 * a + 4 * b - d + 34) % 7
    month, day = divmod(d + e + 114, 31)
    return dt.date(year, month, day + 1) + dt.timedelta(days=13)


def table(year):
    """{date: our English name} for one year. Raises ValueError outside 2000-2099 or if the gate trips."""
    if not MIN_YEAR <= year <= MAX_YEAR:
        raise ValueError("year out of range")
    out = {}

    def add(day, name):   # two holidays on one date are both kept: "A / B"
        out[day] = f"{out[day]} / {name}" if day in out else name

    for m, d, name in FIXED + ((FAMILY_DAY,) if year >= FAMILY_DAY_FROM else ()):
        add(dt.date(year, m, d), name)
    easter = orthodox_easter(year)
    add(easter - dt.timedelta(days=2), "Orthodox Good Friday")
    add(easter - dt.timedelta(days=1), "Orthodox Holy Saturday")
    add(easter, "Orthodox Easter Sunday")
    add(easter + dt.timedelta(days=1), "Orthodox Easter Monday")
    if not sanity.holidays_ok(out, year):
        raise ValueError("holiday table failed its own check")
    return dict(sorted(out.items()))
