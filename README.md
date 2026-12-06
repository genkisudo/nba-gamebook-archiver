# NBA game book archive

This branch is data written by the GitHub Actions watcher. The application lives on the default branch.

| Path | What it is |
| --- | --- |
| `manifest.jsonl` | One JSON object per stored book version |
| `YYYYMMDD/AWAYHOME/manifest.json` | The same records for a single game |
| `YYYYMMDD/AWAYHOME/stats.json` | Player box-score lines parsed from the first FINAL BOX (`players`, `teams`, `score`), with `sha256`, `pdf_filename`, `fetched_utc`, and `late_capture` of the source book |
| `YYYYMMDD/AWAYHOME/*.pdf` | PDF bytes. The live watcher keeps the first FINAL BOX, plus an in-game copy only when the box score was already final |
| `alerts.jsonl` | `first_final` and `late_first_capture` alerts |
| `gbwatch.sqlite` | Resume state: games, versions, alerts, Wayback queue |

`fetched_utc` is when the GET completed (UTC). `last_modified` and `etag` are the response headers from that GET. `pdf_created` is the PDF CreationDate from `pdfinfo -isodates`, stored in UTC. `late_capture` means the file arrived too late to prove it was the first post-game book. `wayback_url` is a verified snapshot of this stored file. A snapshot that does not hash to this file is recorded as `wayback_mismatch_url` instead. `wayback_status` is `pending`, `submitted`, `done`, `failed`, `late_retry` (a retry's snapshot was taken more than 10 minutes after our fetch and differs from it), or `skipped` (Save Page Now was not attempted). `ia_status` (`pending`, `uploaded`, `verified`, `failed`, `skipped`), `ia_item_url`, `ia_file_url`, and `ia_uploaded_utc` describe an archive.org copy of the exact stored bytes of the first final (item `nba-gamebooks-YYYYMMDD`, with a `.json` sidecar holding sha256, md5, `fetched_utc`, and `Last-Modified`). Proof, strongest first: a verified archive.org copy, a verified Wayback snapshot, then this branch's PDF. `first_final` marks the first `kind=final` version for that game.

A shift that is still polling leaves games in `gbwatch.sqlite` with a state other than `DONE`. The next run restores this branch and continues.
