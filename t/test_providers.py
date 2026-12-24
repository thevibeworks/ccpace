"""Provider identity, optional windows, and read-only OAuth collection."""

import asyncio
import base64
import html
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from conftest import cc
from test_calendar import loaded
from textual.events import MouseScrollRight
from textual.widgets import DataTable

from ccpace_calendar import (
    AlertJournal,
    CalendarModel,
    DemoSource,
    Snapshot,
    evaluate,
    meters,
)
from ccpace_providers import CodexSource, FleetSource, codex_meters
from ccpace_tui import CalendarApp


def payload(now, account="workspace-a"):
    return {
        "account_id": account,
        "email": "synthetic@example.invalid",
        "plan_type": "pro",
        "rate_limit": {
            "primary_window": {
                "used_percent": 31,
                "limit_window_seconds": 18000,
                "reset_at": now.timestamp() + 3600,
            },
            "secondary_window": {
                "used_percent": 64,
                "limit_window_seconds": 604800,
                "reset_at": now.timestamp() + 86400,
            },
        },
        "credits": {"balance": "25"},
    }


def auth_file(store, account="workspace-a", name="auth.work.json"):
    path = store / name
    path.write_text(
        json.dumps(
            {
                "tokens": {
                    "access_token": "synthetic-access-token",
                    "account_id": account,
                    "refresh_token": "synthetic-refresh-token",
                }
            }
        )
    )
    return path


def test_missing_reset_preserves_idle_and_unknown(utc_now):
    result = meters(
        {"five_hour": {"utilization": 0, "resets_at": None}, "seven_day": None}
    )
    assert [(m.key, m.state) for m in result] == [
        ("session", "inactive"),
        ("weekly_all", "unavailable"),
    ]
    assert all(not m.timed for m in result)
    # five_hour null with no session limit is a plan without a 5h cap, not idle.
    no_cap = meters({"five_hour": None, "seven_day": {"utilization": 0, "resets_at": None}})
    assert [m.key for m in no_cap] == ["weekly_all"]
    snapshot = Snapshot(
        "work",
        "a",
        "pro",
        {"five_hour": {"utilization": 0, "resets_at": None}},
        utc_now.timestamp(),
    )
    assert snapshot.meters[0].used == 0 and snapshot.meters[0].reset is None
    assert evaluate(snapshot, utc_now)[0] == []
    assert (
        CalendarModel(snapshot, utc_now)
        .bucket(utc_now, utc_now + timedelta(hours=1))
        .forecast
        is None
    )


def test_codex_duration_mapping_handles_weekly_primary(utc_now):
    data = payload(utc_now)
    data["rate_limit"] = {
        "primary_window": data["rate_limit"]["secondary_window"],
        "secondary_window": None,
    }
    result = codex_meters(data)
    assert [(m.key, m.used) for m in result] == [("weekly_all", 64)]
    data["rate_limit"]["primary_window"]["reset_at"] = None
    data["rate_limit"]["primary_window"]["used_percent"] = 0
    assert codex_meters(data)[0].state == "inactive"


def test_codex_reads_are_scoped_cached_and_do_not_change_auth(store):
    now = datetime.now(timezone.utc)
    path = auth_file(store)
    original = path.read_bytes()
    calls = []

    def handler(request):
        calls.append(request)
        assert request.method == "GET"
        assert request.headers["ChatGPT-Account-Id"] == "workspace-a"
        if request.url.path.endswith("/usage"):
            return httpx.Response(200, json=payload(now))
        return httpx.Response(
            200,
            json={
                "available_count": 1,
                "credits": [
                    {"expires_at": now.timestamp() + 86400, "status": "available"}
                ],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        source = CodexSource(path, client=client)
        snapshot = source.load()[0]
        assert not snapshot.error and snapshot.provider == "codex"
        assert snapshot.reset_inventory["available_count"] == 1
        assert source.load(True)[0].observed == snapshot.observed
    assert len(calls) == 2 and path.read_bytes() == original
    root = next((cc.data_root() / "providers/codex/accounts").iterdir())
    persisted = (root / "usage.cache").read_text() + (root / "usage.jsonl").read_text()
    assert (
        "synthetic-access-token" not in persisted
        and "synthetic-refresh-token" not in persisted
    )
    assert (
        "synthetic@example.invalid" not in persisted and "workspace-a" not in persisted
    )
    assert len((root / "usage.jsonl").read_text().splitlines()) == 1


def test_cached_codex_state_survives_auth_failure_after_restart(store):
    now = datetime.now(timezone.utc)
    path = auth_file(store)
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                200, json=payload(now) if r.url.path.endswith("/usage") else {}
            )
        )
    ) as client:
        CodexSource(path, client=client).load()
    cache_path = next((store / "providers").rglob("usage.cache"))
    cache = json.loads(cache_path.read_text())
    cache["timestamp"] -= 1200
    cache_path.write_text(json.dumps(cache))
    with httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(401))
    ) as client:
        snapshot = CodexSource(path, client=client).load()[0]
    assert snapshot.error and snapshot.observed == cache["timestamp"]
    assert snapshot.meters[0].used == 31


def test_account_mismatch_cannot_publish_another_pool(store):
    path = auth_file(store)
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                200, json=payload(datetime.now(timezone.utc), "workspace-b")
            )
        )
    ) as client:
        snapshot = CodexSource(path, client=client).load()[0]
    assert "does not match" in snapshot.error
    assert not list((store / "providers").rglob("usage.cache"))


def test_fleet_keeps_same_alias_from_different_providers(store):
    source = DemoSource()
    a = source.load()[0]
    b = replace(
        a, provider="codex", uuid="different", limits=codex_meters(payload(source.now))
    )

    class Stub:
        def __init__(self, snapshots):
            self.snapshots = snapshots

        def load(self, force=False):
            return self.snapshots

    fleet = FleetSource(
        [Stub([a]), Stub([b]), Stub([replace(a, source_id="other-file")])], notify=False
    )
    result = fleet.load()
    assert len(result) == 2
    assert (
        result[0].account == result[1].account
        and result[0].identity != result[1].identity
    )


def test_users_in_same_codex_workspace_keep_separate_histories(store):
    now = datetime.now(timezone.utc)
    identities = []
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                200, json=payload(now) if r.url.path.endswith("/usage") else {}
            )
        )
    ) as client:
        for user in ("user-a", "user-b"):
            path = auth_file(store, name=f"auth.{user}.json")
            auth = json.loads(path.read_text())
            encoded = (
                base64.urlsafe_b64encode(json.dumps({"sub": user}).encode())
                .decode()
                .rstrip("=")
            )
            auth["tokens"]["id_token"] = f"synthetic.{encoded}.signature"
            path.write_text(json.dumps(auth))
            identities.append(CodexSource(path, client=client).load()[0].identity)
    assert len(set(identities)) == 2
    assert len(list((store / "providers").rglob("usage.cache"))) == 2


def test_provider_events_never_share_identity(utc_tz):
    source = DemoSource("weekly")
    claude = source.load()[0]
    codex = replace(claude, provider="codex")
    assert evaluate(claude, source.now)[0][0].id != evaluate(codex, source.now)[0][0].id
    journal = AlertJournal()
    events = journal.update([claude, codex], source.now)
    assert {e["data"]["provider"] for e in events} == {"claude", "codex"}


def test_codex_is_asked_once_per_interval_however_often_a_view_redraws(store):
    path, now = auth_file(store), datetime.now(timezone.utc)
    calls = []

    def respond(request):
        calls.append(request.url.path)
        return httpx.Response(200, json=payload(now)) if request.url.path.endswith("/usage") else httpx.Response(500)

    def asks():
        return len([c for c in calls if c.endswith("/usage")])

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        source = CodexSource(path, client=client)
        for _ in range(4):
            source.load()
        assert asks() == 1
        # another ccpace on the same store shares that answer
        CodexSource(path, client=client).load()
        assert asks() == 1
        # a failing endpoint is paced the same way
        cache_path = next((store / "providers").rglob("usage.cache"))
        cache_path.unlink()
        source.client = httpx.Client(transport=httpx.MockTransport(lambda r: calls.append("/usage") or httpx.Response(503)))
        source.load()
        assert asks() == 1
        source.load(True)
        source.load()
        assert asks() == 2


def test_a_jittered_tick_does_not_halve_the_rate(monkeypatch):
    """Views tick at interval +/-10%. A tick just short of the interval was "not
    due" and waited for the next: 1681 s between requests instead of 900."""
    from ccpace_providers import Paced

    class Source(Paced):
        interval = 900

    source, asked, now = Source(), [], 10_000.0
    for step in (840, 950, 820, 990, 815, 905):
        now += step
        if source.due([], now, False):
            asked.append(now)
    assert len(asked) == 6
    asked = [t for t in range(int(now), int(now) + 9000, 60) if source.due([], t, False)]
    assert 9 <= len(asked) <= 12  # a minute's redraw still asks once per interval


def test_codex_429_respects_cooldown_even_on_manual_refresh(store):
    path = auth_file(store)
    calls = []

    def limited(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "3600"})

    with httpx.Client(transport=httpx.MockTransport(limited)) as client:
        source = CodexSource(path, client=client)
        assert source.load()[0].error
        assert source.load(True)[0].error
    assert len(calls) == 1


def test_account_overview_mouse_and_tab_keys(utc_tz):
    async def run():
        app = CalendarApp(DemoSource())
        async with app.run_test(size=(120, 36)) as pilot:
            await loaded(app, pilot)
            assert app.view == "accounts"
            table = app.query_one("#live-accounts", DataTable)
            assert table.row_count == 4
            table.move_cursor(row=2)
            await pilot.pause()
            assert app.snapshot.provider == "codex"
            await pilot.press("enter")
            await pilot.pause()
            assert app.view == "calendar" and app.snapshot.provider == "codex"
            assert "00:00" in html.unescape(app.export_screenshot()).replace(
                "\u00a0", " "
            )
            table = app.query_one("#table", DataTable)
            before = app.week
            for _ in range(3):
                table.post_message(
                    MouseScrollRight(table, 1, 1, 1, 0, 0, False, False, False)
                )
            await pilot.pause()
            assert app.week == before + timedelta(days=7)
            await pilot.press("r")
            await loaded(app, pilot)
            assert app.snapshot.provider == "codex"
            await pilot.click("#table", offset=(12, 2))
            await pilot.pause()
            assert app.view == "calendar"
            await pilot.click("#table", offset=(12, 0))
            await pilot.pause()
            assert app.whole_day
            await pilot.click("#table", offset=(12, 2))
            await pilot.pause()
            assert app.view == "calendar"
            await pilot.click("#table", offset=(12, 2), times=2)
            await pilot.pause()
            assert app.view == "day"
            await pilot.press("escape", "ctrl+pagedown")
            await pilot.pause()
            assert app.view == "history"
            await pilot.press("0")
            await pilot.pause()
            assert app.view == "accounts"

    asyncio.run(run())


def test_default_and_watch_are_classic_bars(monkeypatch):
    """Bare ccpace is the glance and --watch the live bars; only --calendar
    and --accounts open the TUI, each on the view it names."""
    import ccpace_providers
    from ccpace_calendar import LiveSource

    monkeypatch.setattr(cc.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cc.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(CalendarApp, "run", lambda self: pytest.fail("started TUI"))
    credentials = [(cc.Path("synthetic.credentials.json"), "synthetic-token")]
    fleet = FleetSource([LiveSource(credentials, notify=False)], notify=False)
    monkeypatch.setattr(ccpace_providers, "build_source", lambda *a, **k: fleet)
    called = []
    monkeypatch.setattr(
        cc, "info_usage", lambda creds, *a, **k: called.append(("glance", creds)) or 0
    )
    monkeypatch.setattr(
        cc, "info_usage_watch", lambda creds, *a, **k: called.append(("watch", creds)) or 0
    )
    assert cc.main([]) == 0
    assert cc.main(["--once"]) == 0
    assert cc.main(["--watch"]) == 0
    assert called == [
        ("glance", credentials),
        ("glance", credentials),
        ("watch", credentials),
    ]

    opened = []
    monkeypatch.setattr(CalendarApp, "run", lambda self: opened.append(self.requested_view))
    assert cc.main(["--calendar"]) == 0
    assert cc.main(["--accounts"]) == 0
    assert cc.main(["--calendar", "timeline", "--demo"]) == 0
    assert opened == ["calendar", "accounts", "calendar"]


def test_requested_view_wins_over_the_account_count(utc_tz):
    async def run(view):
        app = CalendarApp(DemoSource(), view=view)
        async with app.run_test(size=(100, 30)) as pilot:
            await loaded(app, pilot)
            return app.view, len(app.snapshots)

    assert asyncio.run(run("calendar")) == ("calendar", 4)
    assert asyncio.run(run("accounts")) == ("accounts", 4)
    assert asyncio.run(run(None)) == ("accounts", 4)


def test_demo_glance_writes_nothing(store, utc_tz, monkeypatch, capsys):
    monkeypatch.setattr(cc.sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(cc.sys.stdout, "isatty", lambda: False)
    monkeypatch.setattr(CalendarApp, "run", lambda self: pytest.fail("started TUI"))
    monkeypatch.setattr(
        cc, "claude_logins", lambda *a: pytest.fail("demo read credentials")
    )
    assert cc.main(["--demo"]) == 0
    output = capsys.readouterr().out
    assert "-- [20x] work --" in output and "5h     88%" in output
    assert "[codex pro] work" in output
    assert "on your pattern" in output  # synthetic history reaches the forecast
    assert list(store.iterdir()) == []


def test_watch_demo_is_rejected(capsys):
    with pytest.raises(SystemExit) as error:
        cc.main(["--watch", "--demo"])
    assert error.value.code == cc.EXIT_USAGE
    assert "--calendar --demo" in capsys.readouterr().err


def test_no_active_window_is_visible_and_clock_axis_is_independent(utc_tz):
    async def run():
        app = CalendarApp(DemoSource())
        async with app.run_test(size=(80, 24)) as pilot:
            await loaded(app, pilot)
            app.query_one("#live-accounts", DataTable).move_cursor(row=3)
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            # The live table now keeps every account's state; its narrow cells
            # may wrap the phrase across terminal lines.
            live = app.query_one("#live-accounts", DataTable)
            assert "No active window" in str(live.get_row_at(3)[1])
            labels = [
                str(app.query_one("#table", DataTable).get_row_at(i)[0])
                for i in range(4)
            ]
            assert labels == ["00:00", "06:00", "12:00", "18:00"]

    asyncio.run(run())


def test_noninteractive_json_does_not_enter_tui(monkeypatch, capsys):
    monkeypatch.setattr(cc.sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(cc.sys.stdout, "isatty", lambda: False)
    monkeypatch.setattr(CalendarApp, "run", lambda self: pytest.fail("started TUI"))
    assert cc.main(["--demo", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["schema"] == 1
    assert {a["provider"] for a in result["accounts"]} == {"claude", "codex"}


def test_json_dates_old_readings_and_keeps_the_no_cap_session_entry(store, monkeypatch):
    """--json is a contract: an old reading is `stale`, the per-model limits
    say when they were read, and a plan without a 5h cap keeps its inactive
    session entry even though the views no longer draw one."""
    from ccpace_calendar import LiveSource
    from ccpace_providers import snapshot_json

    now = datetime.now(timezone.utc)
    data = {
        "five_hour": None,
        "seven_day": {"utilization": 40, "resets_at": (now + timedelta(days=2)).isoformat()},
        "fetched_at": now.timestamp() - 7200,
        "detail_at": int(now.timestamp()) - 90000,
    }
    monkeypatch.setattr(cc, "claude_state", dict)
    monkeypatch.setattr(cc, "store_usage", lambda *a: data)
    live = LiveSource([cc.ClaudeLogin(cc.Path("work.credentials.json"), "a")], no_log=True, notify=False)
    snapshot = live.load()[0]
    assert [m.key for m in snapshot.meters] == ["weekly_all"]
    result = snapshot_json(snapshot, live.now)
    assert result["error"] is None and result["stale"] is True
    assert result["limits"][0].pop("observed_at") == result["observed_at"]
    assert result["limits"][0] == {
        "key": "session",
        "name": "5h",
        "used": None,
        "reset": None,
        "duration": cc.WINDOW_5H_SEC,
        "state": "inactive",
    }
    assert [m["key"] for m in result["limits"]] == ["session", "weekly_all"]


def test_duplicate_sources_prefer_the_newer_observation(store):
    older = DemoSource().load()[0]
    newer = replace(older, observed=older.observed + 30, source_id="second-source")

    class Source:
        def __init__(self, snapshot):
            self.snapshot = snapshot

        def load(self, force=False):
            return [self.snapshot]

    rows = FleetSource([Source(older), Source(newer)], notify=False).load()
    assert len(rows) == 1
    assert rows[0].observed == newer.observed


def test_live_clock_is_local_when_no_zone_is_configured(store, monkeypatch):
    """CCPACE_TZ unset means local time, never UTC."""
    import os
    import time

    from ccpace_calendar import LiveSource, failure_text

    monkeypatch.setattr(cc, "DISPLAY_TZS", [(None, "local")])
    original = os.environ.get("TZ")
    os.environ["TZ"] = "America/Los_Angeles"
    time.tzset()
    try:
        local = datetime.now().astimezone().utcoffset()
        assert local != timedelta(0)
        assert FleetSource([], notify=False).now.utcoffset() == local
        assert LiveSource([], notify=False).now.utcoffset() == local
        # The views format other instants with now.tzinfo: it must be the
        # zone, not today's offset, or a week across a DST change is an hour off.
        zone = FleetSource([], notify=False).now.tzinfo
        winter = datetime(2026, 1, 15, 12, tzinfo=timezone.utc)
        summer = datetime(2026, 7, 15, 12, tzinfo=timezone.utc)
        assert winter.astimezone(zone).utcoffset() == timedelta(hours=-8)
        assert summer.astimezone(zone).utcoffset() == timedelta(hours=-7)
    finally:
        if original is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = original
        time.tzset()
    assert [failure_text(c) for c in ("000", "429", "401", "", "idle")] == [
        "network error",
        "rate limited",
        "HTTP 401",
        "",
        "idle",
    ]
