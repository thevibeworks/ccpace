"""Current usage must be visible for every account without selecting one."""

import asyncio
from dataclasses import replace

import pytest
from test_calendar import loaded
from textual.widgets import DataTable

from ccpace_calendar import DemoSource, Meter
from ccpace_tui import CalendarApp


def text_rows(table):
    return [
        " ".join(str(cell) for cell in table.get_row_at(i))
        for i in range(table.row_count)
    ]


@pytest.mark.parametrize("size", [(50, 24), (80, 24), (120, 36), (160, 48)])
def test_all_current_limits_are_visible_before_selection_and_above_details(
    size, utc_tz
):
    async def run():
        app = CalendarApp(DemoSource())
        async with app.run_test(size=size) as pilot:
            await loaded(app, pilot)
            accounts = app.query_one("#live-accounts", DataTable)
            rows = text_rows(accounts)
            assert len(rows) == 4
            assert all(value in rows[0] for value in ("88%", "38%", "57%", "Fable"))
            assert all(value in rows[1] for value in ("21%", "72%"))
            assert all(
                value in rows[2]
                for value in ("31%", "64%", "Paid credits", "Banked resets")
            )
            assert "idle" in rows[3] and "12%" in rows[3]
            assert accounts.region.bottom <= app.query_one("#views").region.y
            for view in ("calendar", "history", "alerts", "accounts"):
                app.action_view(view)
                await pilot.pause()
                assert text_rows(accounts) == rows
                assert accounts.region.height > 0
                assert not app.query_one("#account").display
                if view != "accounts":
                    assert (
                        accounts.region.bottom <= app.query_one("#workspace").region.y
                    )
                    assert app.query_one("#table").size.height >= 4
            assert not app.query_one("#workspace").display

    asyncio.run(run())


def test_additional_scoped_limits_are_never_hidden_by_account_selection(utc_tz):
    async def run():
        app = CalendarApp(DemoSource())
        async with app.run_test(size=(120, 36)) as pilot:
            await loaded(app, pilot)
            second = app.snapshots[1]
            extra = Meter(
                "weekly_scoped:Other",
                "7d Other",
                43,
                app.source.now.timestamp() + 86400,
                7 * 86400,
            )
            app.snapshots[1] = replace(second, limits=[*second.meters, extra])
            app.redraw()
            accounts = app.query_one("#live-accounts", DataTable)
            assert app.account_index == 0
            assert "43%" in text_rows(accounts)[1] and "Other" in text_rows(accounts)[1]
            rows = text_rows(accounts)
            accounts.move_cursor(row=2)
            await pilot.pause()
            assert text_rows(accounts) == rows
            await pilot.press("enter")
            await pilot.pause()
            assert app.snapshot.provider == "codex"
            assert text_rows(accounts) == rows
            date = app.selected_date
            app.snapshots[1] = replace(
                app.snapshots[1], limits=[*second.meters, replace(extra, used=45)]
            )
            app.redraw()
            assert "45%" in text_rows(accounts)[1]
            assert app.snapshot.provider == "codex" and app.selected_date == date

    asyncio.run(run())
