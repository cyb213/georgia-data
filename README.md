# georgia-data

Live everyday numbers for Georgia (the country) from official and bank
sources, as a small command-line tool and an agent skill:

- National Bank of Georgia (NBG) official exchange rates
- bank buy/sell rates (Bank of Georgia, TBC, Basisbank, Crystal, MBC) and
  which one gives the most for a given amount
- pump fuel prices (SOCAR, Wissol)
- air quality (NEA, air.gov.ge)
- weather (MET Norway)
- statutory public holidays (own table + Orthodox Easter)
- year-over-year consumer inflation (Geostat)
- stored history of each, kept in a local SQLite file

Pure Python standard library (3.9+). No API keys, no third-party packages,
no model calls.

## Use

```bash
python3 scripts/ge.py rates --currency USD,EUR
python3 scripts/ge.py best --sell USD 500
python3 scripts/ge.py fuel
python3 scripts/ge.py air --city tbilisi
GE_CONTACT=you@example.org python3 scripts/ge.py weather --city batumi
python3 scripts/ge.py holidays --year 2027
python3 scripts/ge.py history USD.official --days 30
```

Every command prints one JSON object (`--text` for short plain lines):
`items` (each with `value`, `unit`, `source`, `source_url`, `fetched_at`,
`upstream_as_of`, `stale`), `unavailable` (sources that failed or failed the
sanity check) and a `note`.

## Good manners

- **Weather needs a contact.** MET Norway's terms ask every client to send a
  contactable User-Agent. Set `GE_CONTACT` (an email or an https URL) or pass
  `--contact`; without it `weather` makes no request. The contact goes to MET
  only; every other source gets a plain `georgia-data/<version>`.
- Answers are cached locally (bank rates 30 min, NBG and fuel 6 h, air 1 h,
  inflation 24 h; weather follows MET's `Expires`, at most 6 h) and MET gets
  `If-Modified-Since`, so repeated questions do not hit the sources again.
- No browser faking, no TLS tricks, no scraping behind a login.

## Trust

Every reading passes a sanity check before it is shown or stored (bank rates
must sit near the NBG rate; fuel, air, weather and inflation have plausible
ranges), and stored rows are checked again when read back. A posted bank rate
is what that bank's site shows, not a promise at the counter. Holidays are
statutory days only; extra days off by government decree are not included.

## Agent skill

`SKILL.md` follows the open skills format: it tells an agent which command
answers which question and how to quote each number with its source and time.

## Store location

`--data-dir` > `GE_DATA_DIR` > `${XDG_DATA_HOME:-~/.local/share}/georgia-data`.

## License

MIT, see `LICENSE`.
