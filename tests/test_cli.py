import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from gbwatch.cli import main
from gbwatch.ingest import ingest_bytes
from gbwatch.models import Game
from gbwatch.schedule import book_url
from gbwatch.store import Store

FIXTURES = Path(__file__).resolve().parent / "fixtures"
WHEN = datetime(2026, 11, 19, 3, 11, 41, tzinfo=timezone.utc)


def _game():
    return Game(
        game_id="0022600258",
        date_et="2026-11-18",
        away="MEM",
        home="CLE",
        slug="mem-vs-cle-0022600258",
        book_url=book_url(WHEN.date(), "MEM", "CLE"),
        tip_utc=datetime(2026, 11, 19, 0, 0, tzinfo=timezone.utc),
        state="FINAL_SEEN",
        final_seen_utc=WHEN,
        game_status=3,
        game_status_text="Final",
    )


def test_show_alerts_ack_summary_and_hash_path(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("IA_ACCESS", raising=False)
    monkeypatch.delenv("IA_SECRET", raising=False)
    store = Store(tmp_path)
    game = _game()
    store.save_game(game)
    body = (FIXTURES / "MEMCLE_final.pdf").read_bytes()
    assert (
        ingest_bytes(
            store,
            game,
            body,
            url=game.book_url,
            fetched_at=WHEN,
            source="live",
            last_modified="Thu, 19 Nov 2026 03:11:56 GMT",
            etag='"abc"',
            size=len(body),
            now=WHEN,
        )
        == "stored"
    )
    assert (
        ingest_bytes(
            store,
            game,
            body,
            url=game.book_url,
            fetched_at=WHEN,
            source="live",
            last_modified="Thu, 19 Nov 2026 03:11:56 GMT",
            etag='"abc"',
            size=len(body),
            now=WHEN,
        )
        == "duplicate"
    )
    version = store.versions(game.game_id)[0]
    assert version.kind == "final"
    assert version.pdf_created == "2026-11-19T03:11:41Z"
    assert Path(version.path).is_file()
    assert "/20261118/MEMCLE/" in version.path
    assert version.path.endswith(f"_{version.sha256[:8]}.pdf")
    store.close()

    assert main(["show", "MEMCLE", "2026-11-18"]) == 0
    shown = capsys.readouterr().out
    assert "server Last-Modified: Thu, 19 Nov 2026 03:11:56 GMT" in shown
    assert "pdf CreationDate: 2026-11-19T03:11:41Z" in shown
    assert version.sha256 in shown
    assert "first final:" in shown

    assert main(["diff", game.game_id]) == 0
    assert "no later finals" in capsys.readouterr().out

    assert main(["summary", "2026-11-18"]) == 0
    summary = capsys.readouterr().out
    assert "MEM@CLE" in summary
    assert "0022600258" in summary

    assert main(["alerts", "--since", "0"]) == 0
    alert = json.loads(capsys.readouterr().out.strip())
    assert alert["type"] == "first_final"
    assert alert["diffs"] == []
    assert main(["ack", str(alert["id"])]) == 0
    assert capsys.readouterr().out.strip() == f"acked {alert['id']}"
    assert main(["alerts", "--since", "0"]) == 0
    assert capsys.readouterr().out == ""
    assert main(["show", "does-not-exist"]) == 1


def test_redact_filter_scrubs_secret(caplog, monkeypatch):
    monkeypatch.setenv("IA_SECRET", "SUPERSECRETVALUE")
    caplog.set_level(logging.INFO)
    logging.getLogger("gbwatch.test").info("leaked %s", "SUPERSECRETVALUE")
    assert "SUPERSECRETVALUE" not in caplog.text
    assert "[redacted]" in caplog.text


def test_exception_traceback_scrubs_secret(caplog, monkeypatch):
    monkeypatch.setenv("IA_ACCESS", "SUPERSECRETVALUE")
    caplog.set_level(logging.ERROR)
    try:
        raise RuntimeError("header SUPERSECRETVALUE")
    except RuntimeError:
        logging.getLogger("gbwatch.test").exception("wayback failed")
    assert "SUPERSECRETVALUE" not in caplog.text
    assert "[redacted]" in caplog.text



def test_actions_logs_on_stderr_not_the_rotating_file(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr("gbwatch.session.run_session", lambda *_args, **_kwargs: "idle")
    root = logging.getLogger()
    before = list(root.handlers)
    try:
        assert main(["actions"]) == 0
        from logging.handlers import RotatingFileHandler

        added = [handler for handler in root.handlers if handler not in before]
        assert not any(isinstance(handler, RotatingFileHandler) for handler in added)
        assert not (tmp_path / "gbwatch.log").exists()
        assert "gbwatch actions: idle" in capsys.readouterr().out
    finally:
        for handler in list(root.handlers):
            if handler not in before:
                root.removeHandler(handler)
                handler.close()



