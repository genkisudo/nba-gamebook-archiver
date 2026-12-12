"""gbwatch command line."""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

from gbwatch.backfill import backfill_date
from gbwatch.config import load_config
from gbwatch.http import make_client
from gbwatch.ingest import ensure_matchup, ingest_bytes, ingest_text
from gbwatch.notify import render_diff, render_show, render_summary
from gbwatch.redact import install_redaction
from gbwatch.store import Store
from gbwatch.timeutil import SystemClock, et_calendar, format_utc, parse_utc, utcnow


def cli() -> None:
    sys.exit(main())


def main(argv: list[str] | None = None) -> int:
    install_redaction()
    parser = argparse.ArgumentParser(prog="gbwatch", description="Archive NBA official game books.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    actions = sub.add_parser(
        "actions",
        help="one GitHub Actions shift: watch until every first final is stored or the budget ends",
    )
    actions.add_argument("--date", default=None, help="extra ET slate date YYYY-MM-DD")
    actions.add_argument("--mode", choices=("watch", "backfill"), default=None)

    dog = sub.add_parser(
        "watchdog",
        help="JSON lines for games with no first final book; exit 1 when any are found",
    )
    dog.add_argument("--data", default=None, help="data dir with manifest.json files; default fetches the gamebooks branch")
    dog.add_argument("--days", type=int, default=3, help="recent ET dates to check (default 3, 0 = all stored)")
    dog.add_argument("--grace-minutes", type=int, default=30, help="minutes after Final before a missing book is flagged")
    dog.add_argument("--no-box-score", action="store_true", help="manifest-only check, no NBA.com requests")

    upload = sub.add_parser(
        "ia-upload",
        help="upload stored first-final books that are not on archive.org yet (needs IA_ACCESS / IA_SECRET)",
    )
    upload.add_argument("--date", default=None, help="only this ET date, YYYYMMDD or YYYY-MM-DD")
    upload.add_argument("--game", default=None, help="only this AWAYHOME, for example SASDAL")
    upload.add_argument(
        "--retry-failed",
        action="store_true",
        help="also re-queue uploads that gave up (status failed), with a fresh 24 hour window",
    )
    upload.add_argument("--wait-seconds", type=int, default=300, help="how long to wait for archive.org to list the files")

    sub.add_parser("restore", help="copy the gamebooks branch into DATA_DIR")
    sub.add_parser("publish", help="commit DATA_DIR to the gamebooks branch and push")

    back = sub.add_parser("backfill", help="download Wayback copies for one ET date")
    back.add_argument("date", help="YYYY-MM-DD")

    show = sub.add_parser("show", help="print the first final and later diffs")
    show.add_argument("game", help="game id, or AWAYHOME such as MEMCLE")
    show.add_argument("date", nargs="?", help="ET date, required with AWAYHOME")

    diff = sub.add_parser("diff", help="print stat diffs versus the first final")
    diff.add_argument("game_id")

    alerts = sub.add_parser("alerts", help="print unacked alerts")
    alerts.add_argument("--since", type=int, default=0, help="only ids greater than this")

    ack = sub.add_parser("ack", help="mark an alert as read")
    ack.add_argument("id", type=int)

    summary = sub.add_parser("summary", help="markdown table for one ET date")
    summary.add_argument("date")

    imported = sub.add_parser("import", help="store a PDF or pdftotext capture for one game")
    imported.add_argument("--game", required=True, help="AWAYHOME, for example WASTOR")
    imported.add_argument("--date", required=True, help="ET game date YYYYMMDD")
    imported.add_argument("--fetched-utc", required=True, help="when this copy was fetched, UTC ISO-8601")
    imported.add_argument("--source", required=True, choices=("otb", "wayback", "manual"))
    body = imported.add_mutually_exclusive_group(required=True)
    body.add_argument("--pdf", help="path to a game-book PDF")
    body.add_argument("--text", help="path to pdftotext-style book text")
    imported.add_argument("--note", default=None, help="optional note stored with the version")

    args = parser.parse_args(argv)
    config = load_config()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if args.cmd == "actions":
        return _actions(config, args)
    if args.cmd == "restore":
        return _restore(config)
    if args.cmd == "watchdog":
        return _watchdog(config, args)
    if args.cmd == "publish":
        return _publish(config)
    store = Store(config.data_dir)
    try:
        if args.cmd == "backfill":
            return _backfill(config, store, date.fromisoformat(args.date))
        if args.cmd in {"show", "diff"}:
            game = _resolve(store, args.game, args.date) if args.cmd == "show" else store.get_game(args.game_id)
            if game is None:
                print("game not found", file=sys.stderr)
                return 1
            sys.stdout.write((render_show if args.cmd == "show" else render_diff)(store, game))
            return 0
        if args.cmd == "alerts":
            for alert in store.unread_alerts(args.since):
                print(json.dumps(alert, separators=(",", ":")))
            return 0
        if args.cmd == "ack":
            if store.ack(args.id, utcnow()):
                print(f"acked {args.id}")
                return 0
            print(f"no such alert {args.id}", file=sys.stderr)
            return 1
        if args.cmd == "summary":
            sys.stdout.write(render_summary(store, args.date))
            return 0
        if args.cmd == "import":
            return _import(store, args)
        if args.cmd == "ia-upload":
            return _ia_upload(store, args)
    finally:
        store.close()
    return 2


def _ia_upload(store: Store, args) -> int:
    import time

    from gbwatch.ia_upload import IAUploader
    from gbwatch.persist import write_manifests

    clock = SystemClock()
    client = make_client()
    uploader = IAUploader(store, client, clock)
    try:
        if not uploader.enabled():
            print("IA_ACCESS and IA_SECRET are not set", file=sys.stderr)
            return 2
        day = args.date.replace("-", "") if args.date else None
        queued = {upload.version_id for upload in store.all_ia_uploads()}
        if args.retry_failed:
            for upload in store.all_ia_uploads():
                if upload.status != "failed":
                    continue
                if day and upload.item != f"nba-gamebooks-{day}":
                    continue
                if args.game and f"_{args.game.upper()}_" not in upload.filename:
                    continue
                store.requeue_failed_ia(upload.id, clock.now())
        for game in store.all_games():
            if day and game.date_et.replace("-", "") != day:
                continue
            if args.game and f"{game.away}{game.home}" != args.game.upper():
                continue
            first = next((v for v in store.versions(game.game_id) if v.kind == "final"), None)
            if first is not None and first.id not in queued:
                uploader.enqueue(first.id)
        end = time.monotonic() + max(args.wait_seconds, 0)
        while uploader.pending() and time.monotonic() < end:
            uploader.drain()
            uploader.flush(timedelta(seconds=10))
            time.sleep(2)
        write_manifests(store)
        bad = 0
        for upload in store.all_ia_uploads():
            if day and upload.item != f"nba-gamebooks-{day}":
                continue
            if args.game and f"_{args.game.upper()}_" not in upload.filename:
                continue
            bad += upload.status != "verified"
            print(
                json.dumps(
                    {
                        "item": upload.item,
                        "file": upload.filename,
                        "status": upload.status,
                        "ia_file_url": upload.ia_file_url,
                        "last_error": upload.last_error,
                    },
                    separators=(",", ":"),
                )
            )
        return 1 if bad else 0
    finally:
        uploader.close()
        client.close()


def _actions(config, args) -> int:
    from gbwatch.session import run_session

    mode = (args.mode or os.environ.get("GBWATCH_MODE") or "watch").strip() or "watch"
    raw_date = args.date
    if raw_date is None:
        raw_date = os.environ.get("GBWATCH_SLATE_DATE", "")
    raw_date = (raw_date or "").strip()
    slate = None
    if raw_date:
        try:
            slate = date.fromisoformat(raw_date)
        except ValueError:
            print("date must be YYYY-MM-DD", file=sys.stderr)
            return 2
    if mode not in {"watch", "backfill"}:
        print("mode must be watch or backfill", file=sys.stderr)
        return 2
    publisher = None
    if mode == "watch":
        from gbwatch.livepublish import LivePublisher

        publisher = LivePublisher.for_data_dir(_repo_root(), config.data_dir)
    outcome = run_session(config, slate_date=slate, mode=mode, publisher=publisher)
    if outcome == "error":
        return 2
    print(f"gbwatch actions: {outcome}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(f"## gbwatch\n\n- Outcome: `{outcome}`\n")
    return 0


def _watchdog(config, args) -> int:
    import tempfile

    from gbwatch.persist import restore_data
    from gbwatch.watchdog import discover_games, find_issues, load_manifests

    now = utcnow()
    branch_commit = None
    since = None if args.days <= 0 else et_calendar(now) - timedelta(days=args.days - 1)
    with tempfile.TemporaryDirectory(prefix="gbwatch-watchdog-") as tmp:
        if args.data:
            data_dir = Path(args.data).expanduser()
        else:
            data_dir = Path(tmp)
            if not restore_data(_repo_root(), data_dir):
                print("gamebooks branch not found", file=sys.stderr)
                return 2
            branch_commit = _branch_commit_utc(_repo_root())
        manifests = load_manifests(data_dir, since)
    games = []
    failed_days: list[str] = []
    if not args.no_box_score:
        client = make_client()
        try:
            games, failed_days = discover_games(client, now, max(args.days, 1), config.id_prefixes, config.game_filter)
        except Exception as exc:
            print(f"box score discovery failed: {type(exc).__name__}", file=sys.stderr)
            return 2
        finally:
            client.close()
        if len(failed_days) >= max(args.days, 1):
            print("box score discovery failed for every date", file=sys.stderr)
            return 2
    issues = find_issues(manifests, games, now, timedelta(minutes=args.grace_minutes))
    for issue in issues:
        print(json.dumps(issue, separators=(",", ":")))
    summary = {
        "type": "summary",
        "checked_utc": format_utc(now),
        "manifests": len(manifests),
        "box_score_games": len(games),
        "box_score_failed_dates": failed_days,
        "branch_commit_utc": branch_commit,
        "issues": len(issues),
        "ok": not issues,
    }
    print(json.dumps(summary, separators=(",", ":")))
    return 1 if issues else 0


def _branch_commit_utc(repo: Path) -> str | None:
    """When the gamebooks branch was last published, so a stale branch is visible in the summary."""
    proc = subprocess.run(
        ["git", "-C", str(repo), "log", "-1", "--format=%cI", "refs/remotes/origin/gamebooks"],
        capture_output=True,
        text=True,
        check=False,
    )
    text = proc.stdout.strip()
    return format_utc(parse_utc(text)) if proc.returncode == 0 and text else None


def _restore(config) -> int:
    from gbwatch.persist import restore_data

    restore_data(_repo_root(), config.data_dir)
    return 0


def _publish(config) -> int:
    from gbwatch.persist import SecretLeak, publish_data

    try:
        publish_data(_repo_root(), config.data_dir)
    except SecretLeak as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


def _repo_root() -> Path:
    proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return Path(proc.stdout.strip())
    return Path.cwd()


def _backfill(config, store: Store, day: date) -> int:
    client = make_client()
    try:
        count = backfill_date(day, store, client, prefixes=config.id_prefixes, clock=SystemClock())
    finally:
        client.close()
    print(f"stored {count} new version(s) for {day.isoformat()}")
    return 0


def _resolve(store: Store, ident: str, when: str | None):
    if when:
        matchup = ident.strip().upper()
        if len(matchup) != 6 or not matchup.isalpha():
            print("matchup must look like MEMCLE", file=sys.stderr)
            return None
        return store.find_matchup(matchup[:3], matchup[3:], when)
    return store.get_game(ident)


def _import(store: Store, args) -> int:
    matchup = args.game.strip().upper()
    if len(matchup) != 6 or not matchup.isalpha():
        print("game must look like WASTOR", file=sys.stderr)
        return 1
    if len(args.date) != 8 or not args.date.isdigit():
        print("date must be YYYYMMDD", file=sys.stderr)
        return 1
    day = date(int(args.date[0:4]), int(args.date[4:6]), int(args.date[6:8]))
    try:
        fetched = parse_utc(args.fetched_utc)
    except ValueError:
        print("fetched-utc must be ISO-8601", file=sys.stderr)
        return 1
    game = ensure_matchup(store, matchup[:3], matchup[3:], day)
    if args.pdf:
        pdf_path = Path(args.pdf)
        if not pdf_path.is_file():
            print(f"no such file {pdf_path}", file=sys.stderr)
            return 1
        result = ingest_bytes(
            store,
            game,
            pdf_path.read_bytes(),
            url=game.book_url,
            fetched_at=fetched,
            source=args.source,
            last_modified=None,
            etag=None,
            size=None,
            now=fetched,
            note=args.note,
        )
    else:
        text_path = Path(args.text)
        if not text_path.is_file():
            print(f"no such file {text_path}", file=sys.stderr)
            return 1
        result = ingest_text(
            store,
            game,
            text_path.read_text(encoding="utf-8"),
            url=game.book_url,
            fetched_at=fetched,
            source=args.source,
            now=fetched,
            note=args.note,
        )
    print(f"{result} {game.matchup} {args.source} {format_utc(fetched)}")
    return 0 if result in {"stored", "duplicate"} else 1
