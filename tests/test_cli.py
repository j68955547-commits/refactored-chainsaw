"""CLI commands. Fixture mode never issues a ticket."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from desk.cli import main
from desk.config import load_settings
from desk.decimals import D
from desk.models import snapshot_to_dict
from tests.support import MINT_A, make_snapshot
from desk.clock import ManualClock


def test_shipped_defaults_are_tight():
    settings = load_settings(Path("config/desk.toml"))
    assert settings.MAX_ORDER_DEBIT == D("0.03")
    assert settings.POOL_ALLOWLIST == ()
    assert settings.REPORT_CHANNEL == "stdout"
    assert settings.QUOTE_ASSET_MINT.startswith("So111")
    assert settings.MAX_OPEN_PLANS == 2
    assert settings.DAILY_LOSS_LIMIT == D("0.09")


def test_status_pause_history(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DESK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DESK_CONFIG", str(Path("config/desk.toml").resolve()))
    monkeypatch.delenv("DESK_FIXTURE", raising=False)
    assert main(["status"]) == 0
    status = capsys.readouterr().out
    assert "halted: no" in status
    assert "level: WATCH" in status
    assert "max_order_debit_sol: 0.03" in status
    assert main(["pause"]) == 0
    assert "paused: yes" in capsys.readouterr().out
    assert main(["STATUS"]) == 0
    assert "paused: yes" in capsys.readouterr().out
    assert main(["history"]) == 0
    assert "pause" in capsys.readouterr().out
    assert main(["resume"]) == 0


def test_fixture_candidates_do_not_ticket(tmp_path, monkeypatch, capsys):
    now = datetime.now(timezone.utc)
    clock = ManualClock(now)
    snap = make_snapshot(clock, pool_created_at=now - timedelta(hours=48), fetched_at=now)
    fixture = tmp_path / "fixture.json"
    fixture.write_text(json.dumps([snapshot_to_dict(snap)]), encoding="utf-8")
    monkeypatch.setenv("DESK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DESK_CONFIG", str(Path("config/desk.toml").resolve()))
    monkeypatch.setenv("DESK_FIXTURE", str(fixture))
    assert main(["candidates"]) == 0
    out = capsys.readouterr().out
    assert "OBSERVED" in out
    assert "FIXTURE MODE" in out
    assert MINT_A in out
    plan_id = next(line.split()[0] for line in out.splitlines() if line.startswith("plan_"))
    assert main(["review", plan_id, "--propose", "1"]) == 2
    captured = capsys.readouterr()
    assert "ORDER TICKET" not in captured.out
    assert "fixture mode" in captured.err
    assert main(["veto", plan_id, "not this coin"]) == 0
    assert "VETOED" in capsys.readouterr().out


def test_refuses_to_start_when_a_secret_variable_is_set(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DESK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MNEMONIC", "abandon abandon abandon abandon abandon abandon")
    code = main(["status"])
    captured = capsys.readouterr()
    assert code == 4
    assert "abandon" not in captured.err
    assert "abandon" not in captured.out
    assert "never reads keys" in captured.err


def test_missing_plan(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DESK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DESK_CONFIG", str(Path("config/desk.toml").resolve()))
    monkeypatch.delenv("DESK_FIXTURE", raising=False)
    assert main(["review", "plan_missing"]) == 2
    assert "unknown plan" in capsys.readouterr().err
