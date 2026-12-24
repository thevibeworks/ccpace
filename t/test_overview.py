"""The overview must expose constraints and freshness without selecting each row."""

import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from test_calendar import loaded
from textual.widgets import DataTable, Input, Static

from ccpace_calendar import DemoSource
from ccpace_tui import CalendarApp


def cells(table, row):
    return [str(cell) for cell in table.get_row_at(row)]


@pytest.mark.parametrize("size", [(50, 24), (79, 24), (80, 24), (120, 36), (160, 48)])
def test_overview_exposes_scoped_cap_and_uses_full_width(size, utc_tz):
    async def run():
        app = CalendarApp(DemoSource("scoped"))
        async with app.run_test(size=size) as pilot:
            await loaded(app, pilot)
            table = app.query_one("#live-accounts", DataTable)
            row = cells(table, 0)
            assert "52%" in " ".join(row) and "62%" in " ".join(row)
            assert "Fable capped" in " ".join(row)
            assert "Fable" in " ".join(row) and "Wed 09:00" in " ".join(row)
            assert table.size.height >= 14
            assert table.virtual_size.width <= table.size.width
            assert table.virtual_size.height <= table.size.height
            assert not app.query_one("#inspector").display
            assert "1 capped" in str(app.query_one("#advice", Static).render())
            if size[0] >= 120:
                assert "unused" in row[-1] and "pattern" in row[-1]
            await pilot.press("enter")
            await pilot.pause()
            assert app.view == "calendar"
            assert app.query_one("#live-accounts").region.height > 0
            await pilot.press("escape")
            assert app.view == "accounts"

    asyncio.run(run())


def test_large_fleet_keeps_scroll_and_never_needs_horizontal_scroll(utc_tz):
    class ManyAccounts(DemoSource):
        def load(self, force=False):
            base = super().load(force)[0]
            return [
                replace(base, uuid=f"fixture-{i}", account=f"a{i:02}")
                for i in range(40)
            ]

    async def run():
        app = CalendarApp(ManyAccounts())
        async with app.run_test(size=(80, 24)) as pilot:
            await loaded(app, pilot)
            table = app.query_one("#live-accounts", DataTable)
            assert table.show_vertical_scrollbar
            assert not table.show_horizontal_scrollbar
            table.scroll_to(y=25, immediate=True, animate=False)
            await pilot.pause()
            offset, identity = table.scroll_offset, app.snapshot.identity
            app.redraw()
            await pilot.pause()
            assert table.scroll_offset == offset and app.snapshot.identity == identity

    asyncio.run(run())


def test_twelve_accounts_and_filter_keep_identity(utc_tz):
    class ManyAccounts(DemoSource):
        def load(self, force=False):
            base = super().load(force)[0]
            limits = [
                replace(m, used=10)
                for m in base.meters
                if m.key in ("session", "weekly_all")
            ]
            return [
                replace(
                    base,
                    uuid=f"fixture-{i}",
                    account=f"a{i:02}",
                    provider="claude" if i < 6 else "codex",
                    limits=limits,
                )
                for i in range(12)
            ]

    async def run():
        app = CalendarApp(ManyAccounts())
        async with app.run_test(size=(80, 24)) as pilot:
            await loaded(app, pilot)
            table = app.query_one("#live-accounts", DataTable)
            assert table.row_count == 12
            assert not table.show_horizontal_scrollbar
            table.move_cursor(row=9)
            await pilot.pause()
            identity = app.snapshot.identity
            await pilot.press("r")
            await loaded(app, pilot)
            assert app.snapshot.identity == identity
            await pilot.press("/")
            await pilot.press(*"codex")
            await pilot.pause()
            assert app.query_one("#filter", Input).value == "codex"
            assert table.row_count == 6
            assert app.snapshot.identity == identity
            table.move_cursor(row=1)
            await pilot.pause()
            assert app.snapshot.account == "a07"
            await pilot.press("enter")  # Finish entering the filter.
            await pilot.press("enter")  # Inspect the selected account.
            assert app.view == "calendar" and app.snapshot.account == "a07"
            await pilot.press("0", "/")
            app.query_one("#filter", Input).value = "no matches"
            await pilot.pause()
            assert table.row_count == 0
            await pilot.press("enter", "enter")
            assert app.view == "accounts"
            await pilot.press("escape")
            await pilot.pause()
            assert table.row_count == 12 and not app.query_one("#filter").display

    asyncio.run(run())


def test_unselected_account_ages_and_reset_needs_confirmation(utc_tz):
    async def run():
        app = CalendarApp(DemoSource())
        async with app.run_test(size=(120, 36)) as pilot:
            await loaded(app, pilot)
            now = app.source.now
            app.snapshots[1] = replace(
                app.snapshots[1],
                observed=now.timestamp() - 1799,
                max_age=1800,
                error="",
            )
            third = app.snapshots[2]
            app.snapshots[2] = replace(
                third,
                limits=[
                    replace(m, used=100, reset=now.timestamp() + 1)
                    if m.key == "session"
                    else m
                    for m in third.meters
                ],
            )
            app.redraw()
            app.tick()
            table = app.query_one("#live-accounts", DataTable)
            assert "capped" in " ".join(cells(table, 2))
            identity = app.snapshot.identity
            app.source.now += timedelta(seconds=2)
            app.tick()
            assert app.snapshot.identity == identity
            assert "Stale" in " ".join(cells(table, 1))
            assert "Forecast unavailable" in " ".join(cells(table, 1))
            assert "Awaiting reset confirmation" in " ".join(cells(table, 2))
            assert "capped" not in " ".join(cells(table, 2))
            assert "100%" in cells(table, 2)[1]

    asyncio.run(run())


def test_auto_refresh_and_reset_schedule_without_keypress(utc_tz):
    class ClockSource(DemoSource):
        demo = False

        def __init__(self):
            super().__init__()
            self.calls = 0
            snapshot = super().load()[0]
            self.rows = [
                replace(
                    snapshot,
                    limits=[
                        replace(snapshot.meters[0], reset=self.now.timestamp() + 10)
                    ],
                )
            ]

        def load(self, force=False):
            self.calls += 1
            return self.rows

    async def run():
        source = ClockSource()
        app = CalendarApp(source)
        async with app.run_test(size=(80, 24)) as pilot:
            await loaded(app, pilot)
            assert app.view == "calendar"  # Single account still opens directly.
            assert app.next_poll == source.now.timestamp() + 15
            source.now += timedelta(seconds=16)
            await pilot.pause(1.2)
            await loaded(app, pilot)
            assert source.calls == 2
            # The provider still reports the expired window. Recheck after the
            # shared cache TTL, rather than leaving it unconfirmed for 15m.
            assert app.next_poll == source.now.timestamp() + 60

    asyncio.run(run())


def test_completed_accounts_render_while_another_is_blocked(store, utc_tz):
    from threading import Event

    from ccpace_providers import FleetSource

    demo = DemoSource()
    first, second = demo.load()[:2]
    release = Event()

    class Source:
        blocked = False

        def __init__(self, snapshot):
            self.snapshots = [snapshot]

        def load(self, force=False):
            if self.blocked:
                assert release.wait(5), "test failed to release provider"
                raise ValueError("synthetic provider failure")
            return self.snapshots

    class Fleet(FleetSource):
        @property
        def now(self):
            return demo.now

    fast, slow = Source(first), Source(second)

    async def run():
        app = CalendarApp(Fleet([fast, slow], notify=False))
        async with app.run_test(size=(80, 24)) as pilot:
            await loaded(app, pilot)
            table = app.query_one("#live-accounts", DataTable)
            table.move_cursor(row=1)
            await pilot.pause()
            selected = app.snapshot.identity
            fast.snapshots = [
                replace(first, limits=[replace(m, used=77) for m in first.meters])
            ]
            slow.blocked = True
            try:
                app.fetch()
                for _ in range(100):
                    await pilot.pause(0.02)
                    if "77%" in " ".join(cells(table, 0)):
                        break
                else:
                    pytest.fail("fast account waited for the blocked provider")
                assert app.loading
                assert table.row_count == 2
                assert app.snapshot.identity == selected
            finally:
                release.set()
            await loaded(app, pilot)
            assert app.snapshot.identity == selected
            assert "Refresh failed" in " ".join(cells(table, 1))
            assert app.snapshots[1].observed == second.observed

    asyncio.run(run())
