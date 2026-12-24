"""Scoped admin contract and banked resets, entirely off the network."""

import asyncio
import json
import os
import time
from dataclasses import replace
from datetime import UTC, datetime

import httpx
import pytest
from conftest import cc
from test_calendar import loaded
from textual.widgets import DataTable, Input, Static

from ccpace_calendar import DemoSource
from ccpace_providers import FleetSource, build_source, snapshot_json
from ccpace_sub2api import (
    Sub2APIError,
    Sub2APISource,
    quota_usage,
    reset_blocked,
    settings,
)
from ccpace_tui import CalendarApp, ResetScreen

ORIGIN = "https://sub2api.example.test"
KEY = "adm_sc_synthetic"
ADMIN = "admin-synthetic"
PRIVATE = "never-return-this"


def ok(data):
    return httpx.Response(200, json={"code": 0, "message": "success", "data": data})


def account(ident, **overrides):
    return {
        "id": ident,
        "platform": "openai",
        "type": "oauth",
        "status": "active",
        "name": "work",
        "schedulable": True,
        "notes": PRIVATE,
        "credentials": {"access_token": PRIVATE},
        **overrides,
    }


def quota(now, count=2, used=81):
    return {
        "email": "private@example.invalid",
        "user_id": PRIVATE,
        "plan_type": "plus",
        "fetched_at": now,
        "rate_limit": {
            "primary_window": {
                "used_percent": used,
                "limit_window_seconds": 18000,
                "reset_at": now + 3600,
                "token": PRIVATE,
            },
            "secondary_window": {
                "used_percent": 50,
                "limit_window_seconds": 604800,
                "reset_after_seconds": 86400,
            },
        },
        "additional_rate_limits": [
            {
                "limit_name": "Spark",
                "metered_feature": "codex_spark",
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 11,
                        "limit_window_seconds": 18000,
                        "reset_at": now + 1800,
                        "secret": PRIVATE,
                    }
                },
            }
        ],
        "rate_limit_reset_credits": {
            "available_count": count,
            "credits": [
                {
                    "expires_at": datetime.fromtimestamp(
                        now + 7200 - i * 3600, UTC
                    ).isoformat(),
                    "id": PRIVATE,
                }
                for i in range(count)
            ],
        },
        "credits": {"balance": "6.25", "id": PRIVATE},
    }


class Server:
    def __init__(self):
        self.requests = []
        self.now = int(time.time())
        self.pages = [[account(7)]]
        self.quotas = {7: quota(self.now)}
        self.result = ok({"code": "ok", "windows_reset": 2, "credit": {"id": PRIVATE}})
        self.list_error = None

    def source(self, **options):
        return Sub2APISource(
            ORIGIN,
            KEY,
            label="Lab",
            transport=httpx.MockTransport(self.respond),
            **options,
        )

    @property
    def posts(self):
        return [r.url.path for r in self.requests if r.method == "POST"]

    def respond(self, request):
        self.requests.append(request)
        assert request.headers["x-api-key"] == KEY
        assert "authorization" not in request.headers
        assert request.url.host == "sub2api.example.test"
        assert KEY not in str(request.url)
        path = request.url.path.removeprefix("/api/v1/admin/")
        if path == "accounts":
            assert request.method == "GET"
            if self.list_error:
                return self.list_error
            params = request.url.params
            assert params["platform"] == "openai" and params["type"] == "oauth"
            page = int(params["page"])
            return ok(
                {"items": self.pages[page - 1], "pages": len(self.pages), "page": page}
            )
        if path.startswith("accounts/"):
            assert request.method == "GET"
            return ok(
                next(
                    a
                    for page in self.pages
                    for a in page
                    if a["id"] == int(path.split("/")[-1])
                )
            )
        prefix, collection, ident, operation = path.split("/")
        assert (prefix, collection) == ("openai", "accounts")
        ident = int(ident)
        if operation == "quota":
            assert request.method == "GET"
            item = self.quotas[ident]
            return item if isinstance(item, httpx.Response) else ok(item)
        assert operation == "reset-quota" and request.method == "POST"
        assert not request.content
        assert request.extensions["timeout"]["read"] == 90
        if isinstance(self.result, Exception):
            raise self.result
        self.quotas[ident] = quota(self.now, count=1, used=0)
        return self.result


@pytest.fixture
def config(store, monkeypatch):
    file = store / "scoped.env"
    file.write_text(
        f"SUB2API_BASE_URL={ORIGIN}\nSUB2API_LABEL='Lab'\n"
        f'export SUB2API_ADMSC="{KEY}"\nSUB2API_ADMIN_TOKEN={ADMIN}\n'
    )
    for key in list(os.environ):
        if key.startswith("SUB2API_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("SUB2API_ADMIN_TOKEN", ADMIN)
    monkeypatch.setenv("CCPACE_ENV_FILE", str(file))
    return file


def test_opt_in_settings_and_no_super_admin_fallback(config, monkeypatch):
    assert set(settings()) == {"SUB2API_BASE_URL", "SUB2API_LABEL", "SUB2API_ADMSC"}
    args = cc.build_parser().parse_args(["--provider", "sub2api"])
    monkeypatch.setattr(
        cc, "discover_credential_files", lambda: pytest.fail("read local auth")
    )
    fleet = build_source(args, notify=False)
    assert len(fleet.sources) == 1 and fleet.sources[0].label == "Lab"
    assert KEY not in repr(fleet.sources)
    monkeypatch.setenv("SUB2API_LABEL", "Override")
    assert Sub2APISource.configured().label == "Override"
    for bad in ("", ADMIN, "malformed\nheader"):
        monkeypatch.setenv("SUB2API_ADMSC", bad)
        with pytest.raises(SystemExit, match="scoped Sub2API key"):
            build_source(args, notify=False)


@pytest.mark.parametrize(
    "url",
    [
        "",
        "http://example.org",
        "https://foo@example.org",
        ORIGIN + "/other",
        ORIGIN + "?x=1",
        ORIGIN + "#other",
    ],
)
def test_keys_are_bound_to_an_https_origin(url):
    with pytest.raises(Sub2APIError):
        Sub2APISource(url, KEY)


def test_private_labels_follow_id_and_origin_without_changing_identity(
    config, store, monkeypatch
):
    server = Server()
    server.pages = [[account(7, name="private@example.test"), account(9)]]
    server.quotas[9] = httpx.Response(401)
    original = server.source().load()
    with config.open("a") as file:
        file.write(f'SUB2API_LABELS_ORIGIN={ORIGIN}/\nSUB2API_LABEL_7="Atlas A"\n')
        file.write("SUB2API_LABEL_9=Birch\nSUB2API_LABEL_OTHER=ignored\n")
    assert "SUB2API_LABEL_OTHER" not in settings()
    server.pages[0].reverse()
    transport = httpx.MockTransport(server.respond)
    source = Sub2APISource.configured(transport=transport)
    failed, row = source.load()
    assert failed.account == "Birch" and "401" in failed.error
    assert row.account == "Atlas A" and row.identity == original[0].identity
    output = json.dumps(snapshot_json(row, datetime.now(UTC)))
    assert "Atlas A" in output and "private" not in output
    for path in store.rglob("usage.*"):
        assert "Atlas A" not in path.read_text() and "private" not in path.read_text()
    monkeypatch.setenv("SUB2API_LABEL_7", "Atlas B")
    assert Sub2APISource.configured(transport=transport).load()[1].account == "Atlas B"
    monkeypatch.setenv("SUB2API_LABEL_7", "private@example.test")
    assert Sub2APISource.configured(transport=transport).load()[1].account == "Codex #7"
    monkeypatch.setenv("SUB2API_LABELS_ORIGIN", "https://elsewhere.example.test")
    assert Sub2APISource.configured(transport=transport).load()[0].account == "work"
    assert not server.posts


def test_local_label_cannot_mask_a_rename_before_reset(config):
    server = Server()
    server.pages = [[account(7, name="one@example.test")]]
    with config.open("a") as file:
        file.write(f"SUB2API_LABELS_ORIGIN={ORIGIN}\nSUB2API_LABEL_7=Atlas\n")
    source = Sub2APISource.configured(transport=httpx.MockTransport(server.respond))
    row = source.load()[0]
    assert row.account == "Atlas"
    server.pages[0][0]["name"] = "two@example.test"
    with pytest.raises(Sub2APIError, match="Account changed"):
        source.apply_reset(row)
    assert not server.posts
    assert "Lab #7 · Atlas" in source.apply_reset(source.load(True)[0])
    assert server.posts == ["/api/v1/admin/openai/accounts/7/reset-quota"]


def test_paginated_fleet_cache_identity_and_privacy(config, store, monkeypatch, capsys):
    server = Server()
    server.pages = [
        [account(7), account(1, platform="anthropic"), account(2, type="apikey")],
        [account(7), account(9, name="hidden@example.test")],
    ]
    server.quotas[9] = quota(server.now, 0, 14)
    source = server.source()
    updates = []
    rows = FleetSource([source], notify=False).load(
        on_update=lambda r: updates.append(r)
    )
    assert len(rows) == 2 and all(len(r) == 2 for r in updates)
    assert len(updates) >= 3
    first, second = rows
    assert first.identity != second.identity and first.provider == "sub2api"
    assert [r.managed.id for r in rows] == [7, 9]
    assert [m.used for m in first.meters] == [81, 50, 11]
    assert [m.reset for m in first.meters] == [
        server.now + 3600,
        server.now + 86400,
        server.now + 1800,
    ]
    assert first.banked_count == 2 and first.credit_balance == "6.25"
    assert first.reset_expiries == [server.now + 3600, server.now + 7200]
    assert second.banked_count == 0 and second.reset_expiries == []
    assert second.account == "Codex #9"
    assert len(server.requests) == 4 and not server.posts
    # A new process can use quota caches, but still checks the authorized roster.
    source = server.source()
    monkeypatch.setattr(Sub2APISource, "configured", lambda **kw: source)
    assert cc.main(["--provider", "sub2api", "--json"]) == 0
    output = capsys.readouterr().out
    data = json.loads(output)["accounts"]
    assert data[0]["sub2api"]["id"] == 7 and data[1]["limits"][0]["used"] == 14
    assert data[0]["reset_inventory"]["available_count"] == 2
    assert len(server.requests) == 6 and not server.posts
    files = list((store / "providers" / "sub2api").rglob("usage.*"))
    assert len([f for f in files if f.name == "usage.jsonl"]) == 2
    content = output + "".join(f.read_text() for f in files)
    for secret in (PRIVATE, KEY, ADMIN, "@", "access_token", "user_id"):
        assert secret not in content
    assert cc.main(["--provider", "sub2api", "--once"]) == 0
    text = capsys.readouterr().out
    assert "Lab #7" in text and "2 banked resets" in text and "expires" in text
    assert not server.posts


def test_failed_account_retains_only_its_own_reading_and_honors_retry_after(store):
    server = Server()
    server.pages = [[account(7), account(9)]]
    server.quotas[7] = quota(server.now - 120)
    server.quotas[9] = quota(server.now - 120, used=11)
    source = server.source(no_log=True)
    before = source.load()
    server.quotas[7] = httpx.Response(429, headers={"Retry-After": "900"}, text=PRIVATE)
    server.quotas[9] = quota(server.now, used=92)
    after = source.load(True)
    assert after[0].observed == before[0].observed and after[0].meters[0].used == 81
    assert "429" in after[0].error and PRIVATE not in after[0].error
    assert not after[1].error and after[1].meters[0].used == 92
    source.load(True)
    assert len([r for r in server.requests if r.url.path.endswith("/7/quota")]) == 2
    assert not list(store.rglob("usage.jsonl"))
    server.pages = [[account(9)]]
    assert [s.managed.id for s in source.load(True)] == [9]


def test_redraws_do_not_become_requests(store):
    server = Server()
    source = server.source(no_log=True)
    first = source.load()
    asked = len(server.requests)
    for _ in range(5):
        assert source.load() is first
    assert len(server.requests) == asked


@pytest.mark.parametrize(
    "failure",
    [
        httpx.Response(403, text=PRIVATE),
        httpx.Response(302, headers={"Location": "https://other.example.test"}),
        httpx.Response(200, json={"code": 1, "message": PRIVATE}),
        httpx.Response(200, text=PRIVATE),
        None,
    ],
)
def test_empty_denied_redirect_and_invalid_never_escalate(
    config, failure, monkeypatch, capsys
):
    server = Server()
    server.pages = [[]]
    server.list_error = failure
    monkeypatch.setattr(Sub2APISource, "configured", lambda **kw: server.source())
    assert cc.main(["--provider", "sub2api", "--json"]) == cc.EXIT_RUNTIME
    result = json.loads(capsys.readouterr().out)
    assert result["accounts"] == [] and result["errors"]
    assert PRIVATE not in str(result)
    assert len(server.requests) == 1 and not server.posts


def test_unknown_inventory_does_not_become_zero_or_paid_credits(store):
    server = Server()
    del server.quotas[7]["rate_limit_reset_credits"]
    row = server.source().load()[0]
    assert row.banked_count is None and row.credit_balance == "6.25"
    assert reset_blocked(row, datetime.now(UTC))
    assert snapshot_json(row, datetime.now(UTC))["reset_inventory"] is None
    assert "rate_limit_reset_credits" not in quota_usage(
        quota(server.now) | {"rate_limit_reset_credits": {"available_count": True}}
    )


@pytest.mark.parametrize(
    "change",
    ["account", "depleted", "lower", "expired", "denied", "inactive", "shadow"],
)
def test_confirmed_account_and_inventory_rechecked_before_spending(store, change):
    server = Server()
    source = server.source()
    row = source.load()[0]
    if change == "account":
        server.pages[0][0]["name"] = "renamed"
    elif change == "depleted":
        server.quotas[7] = quota(server.now, count=0)
    elif change == "lower":
        server.quotas[7] = quota(server.now, used=3)
    elif change == "expired":
        server.quotas[7]["rate_limit_reset_credits"]["credits"][0]["expires_at"] = (
            server.now - 1
        )
    elif change == "denied":
        server.quotas[7] = httpx.Response(403, text=PRIVATE)
    elif change == "inactive":
        server.pages[0][0]["status"] = "inactive"
    elif change == "shadow":
        server.pages[0][0]["parent_account_id"] = 55
    with pytest.raises(Sub2APIError) as error:
        source.apply_reset(row)
    assert PRIVATE not in str(error.value)
    assert not server.posts


def test_duplicate_or_uncertain_resets_never_replay(store):
    server = Server()
    source = server.source()
    row = source.load()[0]
    with pytest.raises(Sub2APIError):
        source.apply_reset(replace(row, uuid="other"))
    server.result = httpx.ReadTimeout(PRIVATE)
    with pytest.raises(Sub2APIError, match="Check inventory"):
        source.apply_reset(row)
    with pytest.raises(Sub2APIError):
        source.apply_reset(row)
    assert server.posts == ["/api/v1/admin/openai/accounts/7/reset-quota"]
    assert not list(store.rglob("usage.cache"))
    source.load(True)
    assert len(server.posts) == 1


def test_confirm_dialog_targets_selected_row_and_refreshes_without_replay(
    store, utc_tz
):
    server = Server()
    server.pages = [[account(7), account(12)]]
    server.quotas[12] = quota(server.now)

    async def run():
        app = CalendarApp(FleetSource([server.source()], notify=False), view="accounts")
        async with app.run_test(size=(80, 24)) as pilot:
            await loaded(app, pilot)
            table = app.query_one("#live-accounts", DataTable)
            table.move_cursor(row=1)
            await pilot.pause()
            assert app.snapshot.managed.id == 12
            await pilot.press("b")
            await pilot.pause()
            assert isinstance(app.screen, ResetScreen)
            text = str(app.screen.query_one("#reset-info", Static).render())
            assert "#12" in text and "cannot be undone" in text
            await pilot.press("7", "enter")
            assert not server.posts and isinstance(app.screen, ResetScreen)
            await pilot.press("escape")
            await pilot.pause()
            assert not server.posts and not isinstance(app.screen, ResetScreen)
            await pilot.press("b", "1", "2", "enter")
            for _ in range(80):
                await pilot.pause(0.05)
                if server.posts and not app.reset_busy and not app.loading:
                    break
            assert server.posts == ["/api/v1/admin/openai/accounts/12/reset-quota"]
            assert app.snapshot.managed.id == 12 and app.snapshot.banked_count == 1
            assert app.snapshots[0].banked_count == 2
            assert not app.load_error

    asyncio.run(run())


def test_local_inventory_has_no_spend_control(store, utc_tz):
    async def run():
        app = CalendarApp(DemoSource())
        async with app.run_test(size=(50, 24)) as pilot:
            await loaded(app, pilot)
            app.query_one("#live-accounts", DataTable).move_cursor(row=2)
            await pilot.pause()
            await pilot.press("b")
            assert isinstance(app.screen, ResetScreen)
            assert not app.screen.query(Input)
            await pilot.press("escape")

    asyncio.run(run())


def test_empty_scope_recovers_on_refresh_without_fake_rows(store):
    server = Server()
    server.pages = [[]]

    async def run():
        app = CalendarApp(FleetSource([server.source()], notify=False), view="accounts")
        async with app.run_test(size=(80, 24)) as pilot:
            for _ in range(80):
                await pilot.pause(0.05)
                if app.load_error:
                    break
            assert not app.snapshots and "No OpenAI OAuth" in str(
                app.query_one("#advice", Static).render()
            )
            server.pages = [[account(7)]]
            await pilot.press("r")
            await loaded(app, pilot)
            assert not app.load_error and app.snapshot.managed.id == 7
            server.pages = [[]]
            await pilot.press("r")
            await pilot.pause(0.25)
            assert not app.snapshots
            assert not app.query_one("#live-accounts", DataTable).row_count

    asyncio.run(run())


@pytest.mark.parametrize("size", [(50, 24), (80, 24), (98, 25), (120, 30), (160, 48)])
def test_fleet_sort_filter_selection_and_expiry_visibility(size, store, utc_tz):
    async def run():
        app = CalendarApp(DemoSource("fleet"), view="accounts")
        async with app.run_test(size=size) as pilot:
            await loaded(app, pilot)
            table = app.query_one("#live-accounts", DataTable)
            assert table.virtual_size.width <= table.size.width
            assert not table.show_horizontal_scrollbar
            text = " ".join(str(cell) for cell in table.get_row_at(0))
            assert "100%" in text and "14:56" in text and "6h00m" in text
            selected = app.snapshot.identity
            await pilot.press("s")
            await pilot.pause()
            assert "fjord" in str(table.get_row_at(0)[0])
            assert selected == app.snapshot.identity
            await pilot.press("s")
            await pilot.pause()
            assert "elm" in str(table.get_row_at(0)[0])
            assert selected == app.snapshot.identity
            await pilot.press("/")
            await pilot.press("#", "4", "5", "enter")
            await pilot.pause()
            assert table.row_count == 1 and app.snapshot.managed.id == 45
            await pilot.press("b")
            assert isinstance(app.screen, ResetScreen) and not app.screen.query(Input)
            assert "2 ×" in str(app.screen.query_one("#reset-info", Static).render())
            await pilot.press("escape", "escape", "s")
            await pilot.pause()
            assert "atlas" in str(table.get_row_at(0)[0])
            assert table.row_count == 8

    asyncio.run(run())


def test_changed_window_and_unconfirmed_recovery_require_review(store):
    server = Server()
    source = server.source()
    row = source.load()[0]
    server.quotas[7]["rate_limit"]["primary_window"]["reset_at"] += 10000
    with pytest.raises(Sub2APIError, match="Quota changed"):
        source.apply_reset(row)
    assert not server.posts
    refreshed = source.load(True)[0]
    assert refreshed.meters[0].reset != row.meters[0].reset
    server.result = ok(
        {"windows_reset": 2, "warning_code": "account_state_refresh_failed"}
    )
    assert "Check account state" in source.apply_reset(refreshed)
    assert len(server.posts) == 1


def test_combined_mode_respects_explicit_local_files_and_demo_is_offline(
    config, store, monkeypatch
):
    path = store / "auth.foo.json"
    path.write_text('{"tokens":{"access_token":"synthetic","account_id":"workspace"}}')
    fleet = build_source(
        cc.build_parser().parse_args(["--sub2api", "--codex-file", str(path)])
    )
    assert len(fleet.sources) == 2 and isinstance(fleet.sources[-1], Sub2APISource)
    monkeypatch.setattr(
        Sub2APISource, "configured", lambda **kw: pytest.fail("demo read settings")
    )
    assert cc.main(["--provider", "sub2api", "--demo", "fleet", "--json"]) == 0


def test_two_dashboards_cannot_replay_an_uncertain_reset(store):
    server = Server()
    first, second = server.source(), server.source()
    a, b = first.load()[0], second.load()[0]
    server.result = httpx.ReadTimeout(PRIVATE)
    with pytest.raises(Sub2APIError, match="Check inventory"):
        first.apply_reset(a)
    with pytest.raises(Sub2APIError, match="Refresh"):
        second.apply_reset(b)
    assert len(server.posts) == 1
    server.quotas[7] = quota(server.now, count=1)
    assert second.load(True)[0].banked_count == 1
    assert len(server.posts) == 1


def test_nearest_banked_expiry_schedules_a_read_only_check(store):
    server = Server()
    server.quotas[7]["rate_limit_reset_credits"]["credits"][0]["expires_at"] = (
        server.now + 45
    )

    async def run():
        app = CalendarApp(FleetSource([server.source()], notify=False), view="accounts")
        async with app.run_test(size=(80, 24)) as pilot:
            await loaded(app, pilot)
            assert app.next_poll == server.now + 45 + cc.RESET_POLL_GRACE
            assert not server.posts

    asyncio.run(run())
