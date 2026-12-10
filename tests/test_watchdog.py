import json
from datetime import date, datetime, timedelta, timezone

from gbwatch.cli import main
from gbwatch.models import Game
from gbwatch.watchdog import find_issues, load_manifests

NOW = datetime(2026, 12, 6, 6, 0, tzinfo=timezone.utc)


def _game(game_id, *, final=True, ended_minutes_ago=60, away="UTA", home="GSW"):
    return Game(
        game_id=game_id,
        date_et="2026-12-05",
        away=away,
        home=home,
        slug=f"{away.lower()}-vs-{home.lower()}-{game_id}",
        book_url=f"https://statsdmz.nba.com/pdfs/20261205/20261205_{away}{home}_book.pdf",
        tip_utc=NOW - timedelta(hours=4),
        game_status=3 if final else 2,
        game_status_text="Final" if final else "Q4 3:00",
        final_end_utc=NOW - timedelta(minutes=ended_minutes_ago) if final else None,
    )


def _manifest(game_id, kinds, state="DONE", away="UTA", home="GSW"):
    return {
        "game_id": game_id,
        "date_et": "2026-12-05",
        "away": away,
        "home": home,
        "book_url": "u",
        "state": state,
        "versions": [{"kind": kind} for kind in kinds],
    }


def test_final_box_score_without_a_stored_final_is_flagged_after_the_grace():
    issues = find_issues([], [_game("1", ended_minutes_ago=45)], NOW)
    assert [(i["type"], i["game_id"], i["minutes_since_final"], i["manifest"]) for i in issues] == [
        ("final_without_book", "1", 45, False)
    ]


def test_fresh_final_live_game_and_stored_final_are_not_flagged():
    games = [
        _game("1", ended_minutes_ago=10),
        _game("2", final=False),
        _game("3", ended_minutes_ago=120),
    ]
    assert find_issues([_manifest("3", ["in_game", "final"])], games, NOW) == []


def test_in_game_versions_alone_do_not_count_as_the_first_final():
    issues = find_issues([_manifest("1", ["in_game"], state="WATCHING")], [_game("1", ended_minutes_ago=90)], NOW)
    assert issues[0]["type"] == "final_without_book" and issues[0]["manifest"] is True


def test_done_manifest_without_final_is_flagged_once():
    manifests = [_manifest("9", ["in_game"] * 9), _manifest("1", ["in_game"])]
    issues = find_issues(manifests, [_game("1", ended_minutes_ago=90)], NOW)
    assert sorted((i["type"], i["game_id"]) for i in issues) == [
        ("done_without_final", "9"),
        ("final_without_book", "1"),
    ]


def test_missing_box_score_end_falls_back_to_tip_plus_two_and_a_half_hours():
    game = _game("1")
    game.final_end_utc = None
    issues = find_issues([], [game], NOW)
    assert issues[0]["final_at_basis"] == "tip_plus_2h30"


def _write(tmp_path, date_dir, matchup, manifest):
    folder = tmp_path / date_dir / matchup
    folder.mkdir(parents=True)
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def test_load_manifests_filters_by_slate_date(tmp_path):
    old = _manifest("1", ["final"])
    old["date_et"] = "2026-11-01"
    _write(tmp_path, "20261101", "UTAGSW", old)
    _write(tmp_path, "20261205", "UTAGSW", _manifest("2", ["final"]))
    assert [m["game_id"] for m in load_manifests(tmp_path)] == ["1", "2"]
    assert [m["game_id"] for m in load_manifests(tmp_path, date(2026, 12, 5))] == ["2"]


def test_cli_watchdog_prints_json_lines_and_exits_one_on_issues(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "unused"))
    data = tmp_path / "data"
    _write(data, "20261205", "UTAGSW", _manifest("9", ["in_game"]))
    code = main(["watchdog", "--data", str(data), "--days", "0", "--no-box-score"])
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert code == 1
    assert lines[0]["type"] == "done_without_final" and lines[0]["game_id"] == "9"
    assert lines[-1]["type"] == "summary" and lines[-1]["ok"] is False and lines[-1]["issues"] == 1


def test_cli_watchdog_exits_zero_when_clean(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "unused"))
    data = tmp_path / "data"
    _write(data, "20261205", "UTAGSW", _manifest("9", ["in_game", "final"]))
    assert main(["watchdog", "--data", str(data), "--days", "0", "--no-box-score"]) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["ok"] is True


def test_games_before_the_first_archived_day_are_not_misses():
    early = _game("0")
    early.date_et = "2026-11-01"
    assert find_issues([_manifest("1", ["final"])], [early], NOW) == []


def _with_ia(status, fetched="2026-12-06T03:00:00Z"):
    manifest = _manifest("1", ["final"])
    manifest["versions"] = [{"kind": "final", "first_final": True, "fetched_utc": fetched, "ia_status": status}]
    return manifest


def test_unverified_archive_org_copy_is_flagged_after_an_hour():
    issues = find_issues([_with_ia("pending")], [], NOW)
    assert [(i["type"], i["ia_status"], i["minutes_since_fetch"]) for i in issues] == [("ia_copy_missing", "pending", 180)]
    assert find_issues([_with_ia("pending", "2026-12-06T05:30:00Z")], [], NOW) == []
    assert find_issues([_with_ia("verified")], [], NOW) == []


def test_skipped_archive_org_copy_is_flagged_after_an_hour():
    issues = find_issues([_with_ia("skipped")], [], NOW)
    assert [(i["type"], i["ia_status"], i["minutes_since_fetch"]) for i in issues] == [("ia_copy_skipped", "skipped", 180)]
    assert find_issues([_with_ia("skipped", "2026-12-06T05:30:00Z")], [], NOW) == []
    assert find_issues([_manifest("1", ["final"])], [], NOW) == []


def test_cli_watchdog_reports_skipped_archive_org_copy(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "unused"))
    data = tmp_path / "data"
    _write(data, "20261205", "UTAGSW", _with_ia("skipped", "2020-01-01T00:00:00Z"))
    code = main(["watchdog", "--data", str(data), "--days", "0", "--no-box-score"])
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert code == 1
    assert lines[0]["type"] == "ia_copy_skipped" and lines[0]["ia_status"] == "skipped"
    assert lines[-1]["type"] == "summary" and lines[-1]["ok"] is False and lines[-1]["issues"] == 1
