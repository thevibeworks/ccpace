"""The classic bars: the default glance, the demo, and Codex in one grammar."""

import os
import re
import subprocess
import sys
import textwrap
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from conftest import ROOT, cc

from ccpace_calendar import DemoSource, Meter, Snapshot


def rows(output: str) -> list[str]:
    return [line for line in output.splitlines() if line.strip()]


def week(now, util=40):
    return {"utilization": util, "resets_at": (now + timedelta(days=2)).isoformat()}


def test_a_plan_without_a_5h_cap_draws_no_5h_row(utc_tz, utc_now, capsys):
    """`five_hour: null` with no session limit is not an idle window; a
    `no session` row would invent a cap the plan does not have."""
    data = {"five_hour": None, "seven_day": week(utc_now), "limits": []}
    cc.format_usage_display(data, now=utc_now, history=([], None))
    lines = rows(capsys.readouterr().out)
    assert not any(line.startswith("5h") for line in lines)
    assert lines[0].startswith("7d     40%")


def test_an_idle_5h_window_still_says_no_session(utc_tz, utc_now, capsys):
    data = {
        "five_hour": {"utilization": 0, "resets_at": None},
        "seven_day": week(utc_now),
    }
    cc.format_usage_display(data, now=utc_now, history=([], None))
    lines = rows(capsys.readouterr().out)
    assert lines[0].startswith("5h") and lines[0].endswith("no session")


def test_a_given_history_never_touches_the_store(store, utc_tz, monkeypatch, capsys):
    """The demo hands its synthetic history in; the shared store is neither
    read nor written."""
    for name in ("load_account_corpus", "read_forecast_cache", "write_forecast_cache"):
        monkeypatch.setattr(cc, name, lambda *a, **k: pytest.fail("store access"))
    source = DemoSource()
    snapshot = source.load()[0]
    samples = [
        cc.Sample(o.at, 0.0, o.meter.used, "demo", o.meter.reset)
        for o in snapshot.observations
        if o.meter.key == "weekly_all"
    ]
    cc.format_usage_display(
        snapshot.payload, "work", now=source.now, history=(samples, snapshot.forecast)
    )
    output = capsys.readouterr().out
    assert "5h     88%" in output and "on your pattern" in output
    assert list(store.iterdir()) == []


def test_codex_accounts_use_the_same_rows(utc_tz, capsys):
    source = DemoSource()
    work, idle = [s for s in source.load() if s.provider == "codex"]
    cc.format_meter_block(work, source.now)
    cc.format_meter_block(idle, source.now)
    lines = rows(capsys.readouterr().out)
    assert lines[0].startswith("-- [codex pro] work --")
    assert lines[1].startswith("5h     31% ") and "@17:00" in lines[1]
    assert lines[2].startswith("7d     64% ")
    assert lines[3].startswith("-- [codex plus] personal --")
    assert lines[4].startswith("5h") and lines[4].endswith("no session")


def test_a_stale_codex_reading_says_its_age_and_drops_expired_windows(utc_tz, capsys):
    """A failed refresh keeps the last snapshot. Its age rides the rule as on
    Claude's blocks, and a window whose reset has passed is over: `no
    session`, never its old number drawn as current usage."""
    now = datetime(2026, 8, 26, 9, 0, tzinfo=timezone.utc)
    then = now.timestamp() - 83 * 86400
    stale = Snapshot(
        "team", "codex-t", "pro", {}, then, provider="codex",
        error="Usage unavailable (ConnectError)",
        limits=[
            Meter("session", "5h", 92, then + 3600, cc.WINDOW_5H_SEC),
            Meter("weekly_all", "7d all", 71, then + 86400, cc.WINDOW_7D_SEC),
        ],
    )

    class Source:
        def load(self, force=False):
            return [stale]

    assert cc.print_codex_blocks([Source()], now)  # shown, as Claude's stale fallback
    lines = rows(capsys.readouterr().out)
    assert lines[0].startswith("-- [codex pro] team (stale 83d 0h · !) --")
    assert lines[1].startswith("5h") and lines[1].endswith("no session")
    assert lines[2].startswith("7d") and lines[2].endswith("no session")
    assert "92%" not in lines[1] and "71%" not in lines[2]
    assert lines[3].strip() == "Usage unavailable (ConnectError)"

    live = replace(stale, observed=now.timestamp() - 600, limits=[
        Meter("weekly_all", "7d all", 71, now.timestamp() + 86400, cc.WINDOW_7D_SEC),
    ])
    cc.format_meter_block(live, now)
    lines = rows(capsys.readouterr().out)
    assert "(stale 10m · !)" in lines[0]
    assert lines[1].startswith("7d     71% ")


def test_codex_extra_limit_windows_get_distinct_tags(utc_tz, capsys):
    """Claude's scoped rows are always 7d; a Codex extra limit can carry a
    5h and a 7d window, so the span is part of the tag."""
    from ccpace_providers import codex_meters

    now = datetime(2026, 8, 26, 9, 0, tzinfo=timezone.utc)

    def window(secs, used, left):
        return {
            "limit_window_seconds": secs,
            "used_percent": used,
            "reset_at": int(now.timestamp() + left),
        }

    payload = {
        "rate_limit": {
            "primary_window": window(cc.WINDOW_5H_SEC, 31, 7200),
            "secondary_window": window(cc.WINDOW_7D_SEC, 64, 3 * 86400),
        },
        "code_review_rate_limit": {"primary_window": window(cc.WINDOW_7D_SEC, 5, 86400)},
        "additional_rate_limits": [{
            "limit_name": "GPT-5.3-Codex-Spark",
            "metered_feature": "codex_spark",
            "rate_limit": {
                "primary_window": window(cc.WINDOW_5H_SEC, 12, 3600),
                "secondary_window": window(cc.WINDOW_7D_SEC, 40, 4 * 86400),
            },
        }],
    }
    snapshot = Snapshot(
        "work", "codex-a", "pro", payload, now.timestamp(), provider="codex",
        limits=codex_meters(payload),
    )
    cc.format_meter_block(snapshot, now)
    tags = [line.split()[0] for line in rows(capsys.readouterr().out)[1:]]
    assert tags == ["5h", "7d", "cod7d", "gpt5h", "gpt7d"]


def test_a_codex_account_with_nothing_to_show_fails_the_glance(capsys):
    failed = Snapshot(
        "team", "", "", {}, 0, error="Sign in again", provider="codex", limits=[]
    )

    class Source:
        def load(self, force=False):
            return [failed]

    assert cc.info_usage([], False, codex_sources=[Source()]) == cc.EXIT_RUNTIME
    lines = rows(capsys.readouterr().out)
    assert lines[0].startswith("-- [codex] team --")
    assert lines[1].strip() == "Sign in again"


def test_the_bars_never_import_textual(store):
    """The glance is plain ANSI; Textual loads only for --calendar/--accounts."""
    probe = (
        "import sys; sys.path.insert(0, sys.argv[1]); import ccpace; "
        "code = ccpace.main(['--demo']); "
        "print('textual' in sys.modules, code)"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe, str(ROOT)],
        capture_output=True,
        text=True,
        env={**os.environ, "CCPACE_DATA_DIR": str(store)},
        check=True,
    )
    assert result.stdout.splitlines()[-1] == "False 0"
    assert "[codex pro] work" in result.stdout


def test_the_live_glance_never_imports_textual(store):
    """The same for a live --once: Claude fetch stubbed, render real."""
    probe = textwrap.dedent(
        """
        import sys
        sys.path.insert(0, sys.argv[1])
        from datetime import datetime, timedelta, timezone
        import ccpace as cc
        import ccpace_providers
        from ccpace_calendar import LiveSource
        from ccpace_providers import FleetSource

        now = datetime.now(timezone.utc)
        payload = {
            "five_hour": {"utilization": 20, "resets_at": (now + timedelta(hours=2)).isoformat()},
            "seven_day": {"utilization": 40, "resets_at": (now + timedelta(days=2)).isoformat()},
        }
        payload["fetched_at"] = now.timestamp()
        logins = [cc.ClaudeLogin(cc.Path("work.credentials.json"), "acct-a")]
        ccpace_providers.build_source = lambda *a, **k: FleetSource(
            [LiveSource(logins, notify=False)], notify=False
        )
        cc.claude_state = dict
        cc.store_usage = lambda *a: payload
        code = cc.main(["--once", "--no-log"])
        print(any(m.split(".")[0] in ("textual", "rich") for m in sys.modules), code)
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", probe, str(ROOT)],
        capture_output=True,
        text=True,
        env={**os.environ, "CCPACE_DATA_DIR": str(store)},
        check=True,
    )
    assert result.stdout.splitlines()[-1] == "False 0"
    assert "-- work --" in result.stdout and "7d     40%" in result.stdout


def test_advice_fits_an_80_column_terminal(store, utc_tz, monkeypatch, capsys):
    """A long budget or wall sentence breaks at its clauses in the same
    column; a terminal wrapping it mid-word scrolls the watch frame."""
    monkeypatch.setattr(cc.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(cc.shutil, "get_terminal_size", lambda *a: os.terminal_size((80, 24)))
    assert cc.info_demo(DemoSource()) == cc.EXIT_OK
    lines = [re.sub(r"\x1b\[[0-9;]*m", "", line) for line in capsys.readouterr().out.splitlines()]
    assert max(len(line) for line in lines) <= 79
    budget = next(i for i, line in enumerate(lines) if "budget: ~4 windows left" in line)
    assert lines[budget].strip() == "budget: ~4 windows left · 15.5%/window stays even"
    assert lines[budget + 1] == " " * cc.ROW_BAR_INDENT + "lands ~61% on your pattern"
    wall = next(i for i, line in enumerate(lines) if "hard stop" in line)
    assert lines[wall - 1].endswith("before reset;") and lines[wall].startswith("    then")
