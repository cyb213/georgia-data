---
name: georgia-data
description: >
  Live Georgian everyday data from official and bank sources: the National
  Bank (NBG) exchange rate, bank buy/sell rates and which bank is best for a
  given amount, pump fuel prices, air quality, weather, public holidays and
  consumer inflation, plus the stored history of each. Use when asked "what is
  the dollar rate", "where should I change 500 euros", "how much is petrol",
  "is the air bad today", "weather in Batumi", "is Monday a holiday",
  "what is inflation in Georgia", "how did the lari move this month",
  "კურსი", "დოლარის კურსი", "ბენზინის ფასი", "ამინდი", "უქმე დღე".
---

# georgia-data

A command-line tool, stdlib Python, no API keys. Every command prints one JSON
object; you read it and answer the person in their language.

**Where it lives.** The tool is `scripts/ge.py` inside this skill folder. In a
Ray_OS instance the folder is `skills/cold/integrations/georgia-data/` under the
instance root, which is your Bash tool's default working directory:

```bash
python3 skills/cold/integrations/georgia-data/scripts/ge.py rates
```

## Which command answers which question

| Question | Command |
|---|---|
| Official rate, bank rates | `ge.py rates` (default USD, EUR) · `--currency USD,EUR,GBP,RUB,TRY` |
| "Where do I get the most lari for 500 USD?" | `ge.py best --sell USD 500` |
| "Where is buying 300 EUR cheapest?" | `ge.py best --buy EUR 300` |
| Fuel prices | `ge.py fuel` · `--grade regular,premium,diesel,…` |
| Air quality | `ge.py air --city tbilisi` (tbilisi, kutaisi, batumi, rustavi) |
| Weather | `ge.py weather --city batumi` |
| Holidays | `ge.py holidays --year 2027` or `--date 2027-05-26` |
| Inflation | `ge.py inflation` |
| How a number moved | `ge.py history <what> --days 30` (1–400 days; see below) |

`--text` gives short plain lines instead of JSON. Never pass anything else a
person typed straight into a flag; the tool rejects values outside its lists.

## Reading the answer

```json
{"ok": true,
 "items": [{"what", "value", "unit", "source", "source_url", "fetched_at", "upstream_as_of", "stale"}],
 "unavailable": [{"source", "reason"}],
 "note": "..."}
```

- **Quote every number with its source and time.** Say where it came from
  (`source`, link `source_url`) and when (`upstream_as_of` if set, else
  `fetched_at`, in Tbilisi time). A bank rate is "posted on that bank's site",
  not a promise at the counter.
- `stale: true` means the value is older than its normal refresh time. Say so.
- `unavailable` lists sources that failed or looked wrong (a value that fails
  the tool's sanity check never reaches `items`). Mention them only if the
  person asked about that source.
- `best --sell` ranks by the bank's **buy** rate (the bank buys from you);
  `best --buy` ranks by its **sell** rate.
- Holidays are statutory days only. Extra days off by government decree are
  not included, and the tool never says a bank is closed.
- Weather comes from MET Norway; credit "MET Norway" when you give it.
  Weather needs a contact (`GE_CONTACT` in the environment, or `--contact`);
  without one it answers `unavailable` and you say weather is not set up.

## History

The tool keeps what it fetched in a small local store and answers from it
while a value is fresh (bank rates 30 min, NBG and fuel 6 h, air 1 h,
inflation 24 h; weather follows MET's own expiry, at most 6 h). `history` never fetches; it
lists stored readings, oldest first, at most 1000. `what` is one of:

- `USD.official`, `USD.bank_buy`, `USD.bank_sell` (also `EUR`, `GBP`, `RUB`, `TRY`)
- `fuel.regular`, `fuel.premium`, `fuel.super`, `fuel.super_100`, `fuel.diesel`,
  `fuel.diesel_premium`, `fuel.diesel_energy`, `fuel.lpg`, `fuel.cng`
- `air.<city>.<PM2.5|PM10|NO2|O3|SO2|CO>` for tbilisi, kutaisi, batumi, rustavi
- `inflation.yoy`

History only holds what someone asked for before; a gap means nobody asked
then, not that the value did not change. With nothing stored it answers
`ok: false` and you say there is no history yet.

## What it does not do

No currency conversion advice beyond the posted rates, no forecasts of the
rate, no law text (use your web tools and cite the matsne.gov.ge link).
