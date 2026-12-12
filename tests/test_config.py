from datetime import date, datetime, timezone

import pytest

from gbwatch.config import default_prefixes, load_config, season_start_year


@pytest.mark.parametrize(
    "day, year",
    [
        (date(2026, 9, 1), 2026),
        (date(2026, 12, 10), 2026),
        (date(2027, 1, 1), 2026),
        (date(2027, 6, 15), 2026),
        (date(2027, 8, 31), 2026),
        (date(2027, 9, 1), 2027),
        (date(2027, 10, 20), 2027),
    ],
)
def test_season_start_year_rolls_over_on_1_september(day, year):
    assert season_start_year(day) == year


def test_default_prefixes_follow_the_season():
    assert default_prefixes(date(2026, 12, 10)) == ("00226", "00426", "00526", "00626")
    assert default_prefixes(date(2027, 6, 15)) == ("00226", "00426", "00526", "00626")
    assert default_prefixes(date(2027, 10, 20)) == ("00227", "00427", "00527", "00627")
    assert default_prefixes(date(2099, 10, 20)) == ("00299", "00499", "00599", "00699")
    assert default_prefixes(date(2100, 10, 20)) == ("00200", "00400", "00500", "00600")


def test_load_config_derives_prefixes_and_env_override_wins(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("GAME_ID_PREFIXES", raising=False)
    december = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    october_2027 = datetime(2027, 10, 20, 12, 0, tzinfo=timezone.utc)
    assert load_config(december).id_prefixes == ("00226", "00426", "00526", "00626")
    assert load_config(october_2027).id_prefixes == ("00227", "00427", "00527", "00627")
    monkeypatch.setenv("GAME_ID_PREFIXES", "00126, 00225")
    assert load_config(october_2027).id_prefixes == ("00126", "00225")
    monkeypatch.setenv("GAME_ID_PREFIXES", " , ")
    assert load_config(october_2027).id_prefixes == ("00227", "00427", "00527", "00627")


def test_default_prefixes_use_the_et_date(monkeypatch, tmp_path):
    # 2027-09-01 02:00 UTC is still 2027-08-31 in ET.
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("GAME_ID_PREFIXES", raising=False)
    assert load_config(datetime(2027, 9, 1, 2, 0, tzinfo=timezone.utc)).id_prefixes == ("00226", "00426", "00526", "00626")
