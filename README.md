# sparkwatch

**Spark Name expiry watcher for Firo.**

Spark Names are rented, not owned. Every name has a `validUntil` block
height; when the chain passes it, the name lapses and *anyone* can
register it. A 1-character name costs 1,000 FIRO a year, a 2-character
name 100 FIRO a year — and the latest Firo Core wallet does show the
expiry date for your own names — but only when you open it and look.
There is no email, no push notification, no warning that reaches you
on its own. The name just stops being yours.

sparkwatch is the missing warning:

```console
$ sparkwatch check @sparky
chain tip: 1420861
@sparky               WARN     valid until block 1440000  (19139 blocks, ~33.2 days, est. 2027-01-01)  renew 1 FIRO/yr
```

## What it does

- `check NAME...` — status of one or more names: expiry block, blocks
  and days left, estimated expiry date, and the renewal fee per year
  for that name (from the consensus fee schedule, not a guess).
- `watch watchlist.json` — the same for every name in your watchlist.
- `scan --days 90` — every name on the network expiring within N days.
- `ics watchlist.json` — an `.ics` calendar file with one event per
  name on its expiry date and alarms 30, 14 and 7 days before, so the
  warning lives in the calendar you already use.

Statuses: `OK`, `WARN` (≤30 days by default), `CRITICAL` (≤7 days),
`EXPIRED`, `NOT FOUND`. Exit codes are script-friendly: `0` all fine,
`1` warning, `2` critical/expired/not found, `3` source error — so a
cron job or CI check can alert you only when it matters:

```cron
0 9 * * *  sparkwatch watch ~/names.json || telegram-send "Spark Name needs renewal"
```

## Data sources (your choice)

1. **Your own node (recommended for your own names).** Talks JSON-RPC
   to your `firod` using the same `.cookie` auth as `firo-cli`
   (`getsparknamedata`, `getsparknames`, `getblockcount`). Nothing
   leaves your machine, and sparkwatch never handles keys — signing
   stays in your wallet, exactly like renewal does today.
2. **Public explorer.** `--explorer` reads the registry from
   explorer.firo.org (`/api/sparknames`). Zero setup, ideal for `scan`.
   Trade-off: a single-name lookup tells the explorer which name you
   care about; the bulk scan reveals nothing.
3. **Offline file.** `--from-json saved.json` replays a saved
   `getsparknames` result — used by the test suite, handy for audits.

## Numbers it relies on (from the Firo source, not blog posts)

- Block target: 24 blocks/hour → 150 s/block, 210,240 blocks/year
  (`src/sparkname.cpp`: `nBlockPerYear = 365*24*24`).
- Renewal fee per year by name length (`src/chainparams.cpp`,
  `standardSparkNamesFee`): 1 char = 1,000 FIRO, 2 chars = 100 FIRO,
  3–5 chars = 10 FIRO, 6–20 chars = 1 FIRO.
- Expiry dates are *estimates*: block times vary, so sparkwatch always
  prints the exact `validUntil` height next to the estimated date.
  Renew against the height, not the calendar.

## Live snapshot (29 Nov 2026, explorer data)

615 names registered. Expiring within 90 days: **14**. Within a year:
**242** — every one of them lapses silently unless its owner happens
to check in time.

```console
$ sparkwatch --explorer scan --days 90
chain tip: 1420861
...
14 name(s) expiring within 90 days
```

## Install & test

One file, Python 3 standard library only. No dependencies, no build:

```console
$ cp sparkwatch.py ~/bin/sparkwatch && chmod +x ~/bin/sparkwatch
$ python3 -m unittest discover -s tests   # 8 tests, offline
```

The tests run against a fake node and a fake explorer that enforce the
same response shapes as the real ones, plus unit tests for the fee
schedule, status thresholds, exit codes and calendar generation.

## Roadmap

- Telegram/e-mail alert sender for `watch` (the exit codes already
  make this a one-liner; a built-in sender is planned).
- Optional explorer fallback when the local node is behind the tip.

## License

MIT. Author: boyavenue-s.
