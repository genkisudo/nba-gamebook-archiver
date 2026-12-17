# gbwatch (aka "archival ace bot")

This README is the spec.

Captures the first post-game NBA official game book PDF (the one Polymarket player props resolve on), asks the Wayback Machine to snapshot it, and writes a JSON line when that first final is late. The live watcher stores one book per game: the first page-1 `FINAL BOX`.

No LLM calls. Python 3.11+, `httpx`, poppler (`pdftotext`, `pdfinfo`), and the stdlib `sqlite3`.

Production runs on GitHub Actions.

The book URL is overwritten in place:

`https://statsdmz.nba.com/pdfs/YYYYMMDD/YYYYMMDD_AWAYHOME_book.pdf`

## Where to find the archived game books

The PDFs are on the [`gamebooks`](https://github.com/genkisudo/nba-gamebook-archiver/tree/gamebooks) branch, under `YYYYMMDD/AWAYHOME/` (Eastern slate date and away/home abbreviations). That folder has the PDF, a `manifest.json`, and a `stats.json` with the parsed box score. The branch root `manifest.jsonl` lists every stored version.

### Proof hierarchy

For the first `final` book of each game, strongest evidence first:

1. **`ia_file_url`, `ia_status: verified`**: gbwatch uploaded the exact bytes it fetched to archive.org (item `nba-gamebooks-YYYYMMDD`, file `YYYYMMDD_AWAYHOME_book_<sha8>.pdf`, plus a `.json` sidecar with `sha256`, `md5`, `fetched_utc`, `Last-Modified`, `etag`, and the source URL). It checks archive.org's public metadata for the same size and md5 before calling the copy verified, and the item's own upload time is independent of this repository.
2. **`wayback_url`**: Save Page Now fetched the live book URL and the snapshot hashes to our file. `wayback_mismatch_url` / `late_retry` mean it did not, so it proves nothing about our file.
3. **The PDF on the `gamebooks` branch** with `fetched_utc` and `Last-Modified`. `late_capture: true` weakens this: the fetch came long after the game ended, so it may not be the first book.

Uploads run on a worker thread and never delay a poll. Each attempt lists the item's metadata first, so a retry never uploads a file that is already there. They need the same `IA_ACCESS` / `IA_SECRET` as Save Page Now and are skipped without them. A shift waits up to about four minutes at the end for in-flight uploads; whatever is left resumes in the next shift. A refused upload keeps archive.org's error in `last_error` (the first 300 characters of the response, on one line, as `s3 status 400: ...`), and a job that gives up after 24 hours keeps it too (`gave up after 24h; last: ...`). To re-queue books that gave up, run `gbwatch ia-upload --retry-failed` (optionally with `--date` or `--game`); each gets a fresh 24 hour window, and without `--retry-failed` failed uploads are left alone. To upload books that were stored before this existed, restore the branch and run `gbwatch ia-upload --date YYYYMMDD` (or `--game AWAYHOME`); publish afterwards so the manifests record it. `gbwatch watchdog` reports `ia_copy_missing` when a first final is over an hour old and still not verified, and `ia_copy_skipped` when its `ia_status` is `skipped`.

## Setup

```bash
sudo apt-get install -y poppler-utils python3-venv
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

Archive.org Save Page Now keys are read from the environment only. They are never printed or written to the database. If they are unset, local copies are still kept.

```bash
export IA_ACCESS=...
export IA_SECRET=...
export DATA_DIR=./data          # default ./data
export GAME_FILTER=polymarket   # polymarket | all | comma-separated game ids
export GAME_ID_PREFIXES=00226,00426,00526,00626   # optional override; default is derived from today's ET date (see below)
```

The default `GAME_ID_PREFIXES` is worked out from today's ET date: the season start year is the calendar year from 1 September, otherwise the previous year, and the prefixes are `002YY` (regular season), `004YY` (playoffs), `005YY` (play-in) and `006YY` (NBA Cup championship game). For example, 2026-12-10 and 2027-06-15 both give `00226,00426,00526,00626`, and 2027-10-20 gives `00227,00427,00527,00627`. Any other game id on NBA.com's slate (for example a type 007 game) is skipped with a WARNING that names the game and its prefix, once per run, so a new game type is never ignored silently; preseason (`001`) is logged at INFO only. Set `GAME_ID_PREFIXES` only to override this.

`GAME_FILTER=polymarket` (the default) watches a game only when Gamma has a player-prop market for it (`Points`, `Rebounds`, `Assists`, `Steals`, `Blocks`, `3PM`, or `3-Pointers Made`, with `O/U`). A game already being watched is not dropped if the market later closes.

Slate and box-score pages come from `www.nba.com`. The book PDF is on `statsdmz.nba.com`. Both get a browser User-Agent. `cdn.nba.com` and `stats.nba.com` return 403 and are not used.

## GitHub Actions

Workflow: `.github/workflows/watch.yml`. It runs only after it is on the default branch. Schedule and `workflow_dispatch` do not run from a pull request.

### Schedule

Cron is UTC. One shift stays up for at most five hours (`GBWATCH_BUDGET_SECONDS` overrides that; the job timeout is 340 minutes) so setup and the publish step finish inside GitHub's six-hour cap. The next fire restores SQLite from the `gamebooks` branch and continues any game that is not `DONE`.

| UTC | Why it is there |
| --- | --- |
| hourly `15:00`–`23:00` and `00:00`–`10:00` | A noon-ET weekend tip is ~16:00 UTC in summer and ~17:00 UTC in winter. A late West Coast ending is ~06:30 UTC. The hourly grid covers both, plus the resume after a shift hits the five-hour cap. |
| `:30` past `15`, `16`, `5`, and `6` | A delayed top-of-hour fire still starts before the early quiet window and around the late endings. |

GitHub sometimes delays or drops a cron fire. The concurrency group `gbwatch` (`cancel-in-progress: false`) means a second fire waits, and GitHub keeps only the newest pending run. A late or duplicate fire does not cancel the shift that is already polling. When the running shift exits, the pending one starts with a fresh five-hour budget.

Before any watched game is within 15 minutes of tip, the shift only refreshes the slate every five minutes (that refresh is what notices quarter 4 and opens the book early). It does not poll the PDF on the 60-second loop yet. If no game enters that window before the shift's deadline, the watcher exits after one slate check, without sleeping. A shift whose games do fall inside the five hours waits, then polls on these intervals: book quiet until tip+105 minutes, quarter 4, or Final; every 60 seconds through the live window; every 30 seconds after Final; stop when the first `FINAL BOX` is stored.

### Keeping shifts chained

Measured on 20 Nov–5 Dec 2026: GitHub fired only about 18% of the scheduled cron runs (2–6 a day, not 26), and every late first capture happened while no shift was running. Dispatch an extra run from outside GitHub so a gap never lasts long:

```bash
gh workflow run watch.yml --ref main -R genkisudo/nba-gamebook-archiver
```

Dispatching every 2 hours from 15:00 to 07:00 UTC (9 a day) is enough. A shift lasts up to five hours and waits for any game that tips inside that window, and the concurrency group queues at most one pending run, which starts as soon as the running shift ends, so extra dispatches never overlap a running shift and coverage stays continuous. A run with nothing to watch inside its five hours exits in about a minute. The trade-off: if a shift dies early, the next one starts within two hours.

`gbwatch watchdog` checks the published data without SQLite. It prints one JSON line per problem (`final_without_book`: the box score says Final and no `final` book is stored after `--grace-minutes`, default 30; `done_without_final`: the game is DONE with no `final` book; `ia_copy_missing`: the first final is more than an hour old and its archive.org copy is not `verified`, ignoring manifests with no `ia_status`; `ia_copy_skipped`: the first final is more than an hour old and its `ia_status` is `skipped`, so no archive.org upload was queued, e.g. the IA credentials were missing) and a `summary` line, and exits 1 when it found any (2 when it could not check). It fetches the `gamebooks` branch from `origin` unless you pass `--data DIR`; `--days N` limits the check to the last N ET dates (default 3; 0 checks every stored manifest but still reads only today's box score) and `--no-box-score` skips the NBA.com requests. The morning report runs it once a day (about 09:30 Madrid) alongside the list of new first books.

### Publishing during a shift

A shift runs up to five hours, but readers (and `gbwatch watchdog`) only see the `gamebooks` branch. So `gbwatch actions` also publishes mid-shift: about a minute after a new book, alert, Wayback status, or archive.org status appears (changes inside that minute are batched), it writes the manifests, snapshots the data directory, and runs the same `publish_data` as the Publish step on a worker thread. A slow or failed push never delays a poll: it is logged, retried after two minutes, and the Publish step at the end of the shift still publishes everything. Pushes are plain fast-forwards (a non-fast-forward is fetched and rebased, never forced), and the concurrency group means one shift writes the branch at a time. It uses the checkout credentials already in the Watch step (`persist-credentials: true`, `contents: write`), only runs after `gbwatch restore`, and is turned off with `GBWATCH_LIVE_PUBLISH=0`. `gbwatch watchdog` keeps its 30-minute grace and prints `branch_commit_utc` in its summary, so a stale branch is visible.

### What a night costs

This repository is public, so GitHub-hosted Actions minutes are free. The figures are wall-clock time, not a bill.

A shift that starts hours before tip and whose quiet window is still inside its five-hour budget waits on the runner. That is deliberate: a dropped later cron must not leave a gap. Concurrency keeps it to one runner. Typical wall clock:

- Off night, or a fire with nothing due before its deadline: the job is checkout, install, one slate check, and exit. A few minutes.
- Weeknight (about 7:00 pm ET through a ~06:30 UTC ending): one runner from about 19:00 UTC until the last book is stored, roughly 11–12 hours, plus about an hour of short jobs that exit immediately.
- Weekend with a noon-ET tip: the chain starts around 15:00 UTC, roughly 15–16 hours.
- A month of the regular season is on the order of 300–400 hours. Nothing is billed for a public repository.

### Data branch `gamebooks`

Each shift restores this branch into `data/`, watches, then commits it back. The branch is created on the first night there is something to store. `github-actions[bot]` needs permission to push it (the workflow sets `contents: write`). Do not protect the branch in a way that blocks that push.

```
gamebooks
├── README.md
├── manifest.jsonl                          # one JSON object per stored version
├── alerts.jsonl                            # first_final and late_first_capture
├── gbwatch.sqlite                          # games, versions, alerts, Wayback queue
└── YYYYMMDD/AWAYHOME/
    ├── manifest.json                       # the same records for this game
    ├── stats.json                          # parsed player box score of the first FINAL BOX
    └── YYYYMMDDTHHMMSSZ_<sha8>.pdf
```

`fetched_utc` is when the GET completed, in UTC. `last_modified` and `etag` are that response's headers. `pdf_created` is CreationDate from `pdfinfo -isodates`, stored in UTC. `late_capture: true` means the file arrived too late to prove it was the first post-game book. `wayback_url` is a verified Wayback snapshot of this stored file. A snapshot of the same book URL that does not hash to this file is recorded as `wayback_mismatch_url` instead (the NBA overwrites the live URL). `wayback_status` is `pending`, `submitted`, `done`, `failed`, `late_retry` (a retry's snapshot was taken more than 10 minutes after our fetch and differs from it), or `skipped`. Save Page Now is retried after 45 seconds, then 2, 5 and 10 minutes, then every 20 minutes, for at most one hour, and never on a later day. `ia_status` is `pending`, `uploaded`, `verified`, `failed`, or `skipped`; `ia_item_url`, `ia_file_url`, and `ia_uploaded_utc` describe the archive.org copy (see below). `first_final` marks the first `kind=final` row. Paths in the branch are relative to the branch root.

A game that is still being polled is not `DONE` in `gbwatch.sqlite`. The next shift continues it. Opening SQLite without a real change does not produce an empty commit.

`data/` on the default branch is gitignored. Do not commit captures there.

### Secrets

Save Page Now uses repository secrets `IA_ACCESS` and `IA_SECRET` (Settings → Secrets and variables → Actions). The request header is `Authorization: LOW $IA_ACCESS:$IA_SECRET`. The values are never printed, never written to the database, and a commit that contains either value is refused.

If either secret is missing, the shift logs a warning, skips Wayback, and still stores the PDF. Add both secrets before relying on the archive URL.

### Manual run

Actions → Watch game books → Run workflow.

- `mode=watch` (default) polls the live book. `date` (`YYYY-MM-DD`, Eastern slate date) adds that date to today and yesterday. A game whose `actualEndTimeUTC` is already more than six hours old the first time this run sees it is not watched; the PDF at that URL is no longer the first book.
- `mode=backfill` requires `date` and reads Wayback CDX (then `wayback/available`) for that slate.

## Commands

```bash
gbwatch actions                  # one shift, then exit (what Actions runs)
gbwatch restore                  # copy the gamebooks branch into $DATA_DIR
gbwatch publish                  # commit $DATA_DIR to the gamebooks branch and push
gbwatch backfill 2026-11-18     # Wayback CDX, then wayback/available
gbwatch show 0022600258
gbwatch show MEMCLE 2026-11-18
gbwatch diff 0022600258          # manual stat compare of stored finals
gbwatch alerts --since 0
gbwatch ack 1
gbwatch summary 2026-11-18
gbwatch ia-upload --date 20261204   # upload stored first finals to archive.org
gbwatch ia-upload --retry-failed --game PORDAL --date 20261210   # re-queue an upload that gave up
gbwatch watchdog                 # JSON lines for missing first books or archive.org copies; exit 1 if any, 2 if it could not check
gbwatch import --game WASTOR --date 20261118 --fetched-utc 2026-11-19T03:09:00Z \
  --source otb --text capture.txt --note "resolver artifact"
```

`gbwatch actions` logs to stderr, which is the workflow log.

## What it stores

- PDFs at `data/YYYYMMDD/AWAYHOME/<fetched_utc>_<sha8>.pdf` and text captures at the same path with a `.txt` suffix (`fetched_utc` is `YYYYMMDDTHHMMSSZ`)
- SQLite at `data/gbwatch.sqlite` (games, versions, alerts, wayback jobs)
- `data/alerts.jsonl`, one JSON object per line
- `data/manifest.jsonl` and `data/YYYYMMDD/AWAYHOME/manifest.json`, rewritten from SQLite by an Actions shift
- `data/YYYYMMDD/AWAYHOME/stats.json`, the player lines parsed from the first final book (`players`, `teams`, `score`, `attendance`, plus `game_id`, `matchup`, `et_date`, `sha256`, `pdf_filename`, `fetched_utc`, `late_capture`). It is rewritten only when the first final's sha256 changes, and only when the book has player lines

On GitHub Actions that tree is the `gamebooks` branch. That is the durable copy.

The live watcher stores one book per game: the first `final`. Before the box score says Final, an in-game body is checked with HEAD and not written to disk. Once the box score says Final, a body that is not yet `FINAL BOX` is kept as evidence. Once the final is stored and a Wayback save is queued, the game is `DONE` and polling stops. Alerts are `first_final` or `late_first_capture`. `gbwatch alerts` prints alerts that have not been `ack`ed. `gbwatch show` prints the first final's fetch time, server `Last-Modified`, PDF `CreationDate`, sha256, Wayback URL, and source. `gbwatch diff` compares later imported or backfilled finals against that first one.

Timestamps are UTC. `show` also prints Europe/Madrid and America/Mexico_City.

## Tests

```bash
pytest
```

The suite is offline: HTTP is faked, the clock is faked, and the PDFs under `tests/fixtures/` are the only books that are parsed.

## Behavior notes

- `gbwatch actions` runs one bounded poll shift. Until 15 minutes before tip it only refreshes the slate every five minutes. It exits when every watched game is `DONE`, or five hours after the process started.
- A book is `final` only when page 1 says `FINAL BOX`. A running header such as `4th QUARTER (12:00) -` or a 1–4 score table without that header is `in_game`, even if attendance has already been counted. `FINAL BOX` wins over `Attendance: Not Yet Counted`; the attendance line is stored on the version note.
- `gameEt` on nba.com is an Eastern clock time with a `Z` suffix. The slate date is that calendar date. `gameTimeUTC` is the real tip.
- PDF CreationDate and ModDate come from `pdfinfo -isodates`, which keeps the file's offset, and are stored as UTC. Plain `pdfinfo` prints those instants in the process timezone.
- The book is not polled from tip-off. Until `QUIET_MINUTES` after tip (default 105, about the length of a game) the box score is checked at most every 10 minutes and the PDF is not requested. From then until Final, both are checked every 60 seconds. Quarter 4 or later starts that active window early. If the game is still pre-game 30 minutes after the listed tip, that tip is ignored and the book waits for quarter 4 or a revised tip. Once Final is seen, even before the quiet window ends, the book is checked every 30 seconds until the first final PDF is stored.
- A first `final` fetched more than `LATE_CAPTURE_MINUTES` (default 20) after its anchor is late, measured from the earlier of the live final observation and the box score's `actualEndTimeUTC`. It is stored as `final` with `late_capture=1` and alert type `late_first_capture`. A live book for a game discovered already final, with no live observation and no `actualEndTimeUTC`, is late as well: the final was not seen. `show` labels it `LATE: not proof of first book`. Games whose `actualEndTimeUTC` is more than 6 hours before the process started are not watched; `backfill` can still archive them. When that end time is missing, a game discovered already final is still watched and is dropped 12 hours after discovery.
- Wayback failures (network errors, 429, bad responses) are retried after 45 seconds, then 2, 5 and 10 minutes, then every 20 minutes, and the job is marked failed one hour after it was queued. Every failed submit, status or verify attempt logs one warning with the matchup, attempt number, HTTP status or exception, and a short snippet of Save Page Now's response body (IA keys masked); giving up logs one more. A shift that stored books and has nothing left to watch (typically the night's last game) stays alive for its open Wayback jobs: it polls, retries and verifies them on the cadence above until every job is `done` or `failed`, the oldest job reaches the one-hour limit, or the shift budget (`GBWATCH_BUDGET_SECONDS`) runs out, whichever is first, then exits straight away. Status changes are published like any other change (the live publisher while the shift runs, the Publish step at the end). A shift that watched nothing (the idle exit) does not save anything new: it polls and verifies Save Page Now jobs an earlier shift already submitted for up to about a minute, and closes any job past the one-hour limit. It never starts a new save, because Save Page Now fetches the live URL and a late save could archive a later revision; a job still waiting for its retry is left for a shift that has a game to watch, or fails once it is an hour old. Snapshots are only ever attached when they hash to the stored first book.
- Gamma's `tag_slug=nba&closed=false` listing is futures-first, so the client also sends `series_slug=nba-{year}` and, if needed, looks up `nba-{away}-{home}-{date}`. If that fetch fails or returns no events, every game on the slate is watched.
- Player-prop questions on Gamma say `3-Pointers Made` as well as the `3PM` form in the spec. Both count.
- Wayback jobs are queued (at most 10 submitted at once) and retried with backoff on HTTP 429. A Save Page Now failure leaves the local PDF in place.
- Backfill stores CDX captures with `source=wayback` and `fetched_utc` set to the capture time, oldest first, so the earliest final stays the first final.
- `gbwatch import` stores a PDF or pdftotext-style text from another system (`--source otb`, `wayback`, or `manual`). Text versions are hashed from normalized text (LF, trimmed lines). Among imported and backfilled copies, the earliest `final` by fetch time is the first final. `show` prints each version's source.
