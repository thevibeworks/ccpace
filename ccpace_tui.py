"""Usage calendar with hourly patterns and evidence on selection."""

from __future__ import annotations

import asyncio
import os
import time as clock
from collections import Counter
from datetime import datetime, time, timedelta, timezone

from rich.text import Text
from textual import events, on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.theme import Theme
from textual.widgets import Button, DataTable, Footer, Input, Select, Static, Tab, Tabs

import ccpace as cc
from ccpace_calendar import (
    SCENARIOS,
    CalendarModel,
    DemoSource,
    evaluate,
    failure_text,
    weekly_projection,
)
from ccpace_providers import FleetSource
from ccpace_sub2api import Sub2APIError, Sub2APISource, reset_blocked

THEMES = {
    "spectrum": "ccpace-spectrum",
    "quiet": "ccpace-dark",
    "paper": "ccpace-light",
}

BAND_HOURS = 6


def countdown(seconds):
    """A fixed-width companion to the local reset clock."""
    minutes = int(seconds // 60)
    if minutes < 1:
        return "<1m"
    if minutes < 60:
        return f"{minutes}m"
    if minutes < 1440:
        return f"{minutes // 60}h{minutes % 60:02}m"
    return f"{minutes // 1440}d{minutes // 60 % 24:02}h"


class ResetScreen(ModalScreen[bool]):
    """Inventory inspection is free. Spending requires a typed account ID."""

    BINDINGS = [Binding("escape", "cancel", "Back")]
    DEFAULT_CSS = """
    ResetScreen { align: center middle; }
    ResetScreen #reset-box {
        width: 56; max-width: 96%; height: auto; max-height: 96%;
        padding: 1 2; background: $surface; border: round $primary;
    }
    ResetScreen #reset-info { height: auto; }
    ResetScreen #reset-id { margin-top: 1; }
    ResetScreen #reset-hint { color: $text-muted; margin-top: 1; }
    """

    def __init__(self, row, now, *, can_apply):
        super().__init__()
        self.row, self.now = row, now
        self.reason = reset_blocked(row, now) if can_apply else "Read-only inventory"

    def compose(self):
        row = self.row
        theme = self.app.current_theme
        title = row.provider_label + (f" #{row.managed.id}" if row.managed else "")
        text = Text(f"{title}  ·  {row.account}\n", style="bold")
        count = row.banked_count if row.banked_count is not None else "—"
        text.append(f"\nBanked resets  {count}\n", style=theme.primary)
        dates = Counter(
            datetime.fromtimestamp(t, self.now.tzinfo) for t in row.reset_expiries
        )
        if dates:
            text.append("Expiry dates\n", style="dim not bold")
        for date, n in dates.items():
            left = (date - self.now).total_seconds()
            label = countdown(left) if left > 0 else "expired"
            text.append(f"{n} ×  {date:%a %d %b %H:%M %Z}  ", style="not bold")
            text.append(
                label + "\n",
                style=theme.warning if left <= cc.GRANT_WARN_SEC else "not bold",
            )
        if row.banked_count and len(row.reset_expiries) < count:
            text.append("Some expiry dates are unavailable\n", style="dim not bold")
        if row.credit_balance is not None:
            text.append(f"Paid credits  {row.credit_balance}\n", style="not bold")
        text.append("\nScheduled resets\n", style=theme.primary)
        for meter in row.meters:
            at = (
                datetime.fromtimestamp(meter.reset, self.now.tzinfo)
                if meter.reset
                else None
            )
            when = f"{at:%a %d %b %H:%M}" if at else "—"
            pct = "—" if meter.used is None else f"{meter.used:.0f}%"
            text.append(f"{meter.name:<9}  {pct:>4}  {when}\n", style="not bold")
        if self.reason:
            text.append("\n" + self.reason, style="not bold")
        else:
            text.append(
                "\nUse one banked reset? This cannot be undone.", style=theme.warning
            )
            text.append(
                f"\nType {row.managed.id} and press Enter to confirm.", style="not bold"
            )
        with VerticalScroll(id="reset-box"):
            yield Static(text, id="reset-info", markup=False)
            if not self.reason:
                yield Input(placeholder="Account ID", id="reset-id", type="integer")
            yield Static("Esc  Back", id="reset-hint")

    def on_mount(self):
        if not self.reason:
            self.query_one("#reset-id").focus()

    @on(Input.Submitted, "#reset-id")
    def confirm(self, event):
        event.stop()
        if not self.reason and event.value == str(self.row.managed.id):
            self.dismiss(True)
        else:
            self.query_one("#reset-hint", Static).update(
                "Account ID does not match  ·  Esc to cancel"
            )

    def action_cancel(self):
        self.dismiss(False)


class CalendarTable(DataTable):
    async def _on_click(self, event: events.Click):
        event.prevent_default()
        event.stop()
        if event.button != 1:
            return
        row, column = event.style.meta.get("row"), event.style.meta.get("column")
        if (
            row is None
            or column is None
            or column < 0
            or event.style.meta.get("out_of_bounds")
        ):
            return
        self.focus()
        if row == -1 and column < len(self.ordered_columns):
            col = self.ordered_columns[column]
            self.post_message(
                DataTable.HeaderSelected(self, col.key, column, label=col.label)
            )
        elif 0 <= row < self.row_count and column < len(self.ordered_columns):
            self.app.whole_day = False
            self.move_cursor(row=row, column=column, animate=False)
            if event.chain >= 2:
                self._post_selected_message()

    def _on_mouse_scroll_left(self, event):
        if self.id == "table" and self.app.view == "calendar":
            event.prevent_default()
            event.stop()
            self.app.pan_calendar(-7)

    def _on_mouse_scroll_right(self, event):
        if self.id == "table" and self.app.view == "calendar":
            event.prevent_default()
            event.stop()
            self.app.pan_calendar(7)

    def _on_mouse_scroll_down(self, event):
        if self.id == "table" and event.shift and self.app.view == "calendar":
            event.prevent_default()
            event.stop()
            self.app.pan_calendar(7)

    def _on_mouse_scroll_up(self, event):
        if self.id == "table" and event.shift and self.app.view == "calendar":
            event.prevent_default()
            event.stop()
            self.app.pan_calendar(-7)


class CalendarApp(App):
    TITLE = "ccpace"
    ENABLE_COMMAND_PALETTE = False
    CSS = """
    Screen { background: $background; color: $foreground; }
    #brand { height: 1; margin: 0 2; }
    #controls { height: 1; margin: 1 1; }
    Select { border: none; margin: 0 1; }
    SelectCurrent { padding: 0 1; }
    #account { display: none; }
    #detail-account { height: 1; margin: 0 2; }
    #live-accounts { height: 1fr; margin: 0 2; background: $background; }
    #live-accounts > .datatable--cursor { background: $primary 16%; color: $foreground; text-style: none; }
    #live-accounts > .datatable--even-row { background: $surface 38%; }
    #live-accounts > .datatable--header { background: $surface; color: $foreground; text-style: bold; }
    #live-legend { height: 1; margin: 0 2; color: $text-muted; }
    #metric { width: 22; }
    #palette { width: 17; }
    #refresh { width: 9; min-width: 9; height: 1; border: none; margin: 0 1; }
    #filter { display: none; height: 3; margin: 0 1; }
    .overview #detail-account, .overview #workspace, .overview #bottom-detail { display: none; }
    .overview #controls { display: none; }
    #advice { height: auto; min-height: 1; margin: 0 2; }
    .empty #live-accounts, .empty #live-legend, .empty #views,
    .empty #filter, .empty #controls, .empty #detail-account,
    .empty #workspace, .empty #bottom-detail { display: none; }
    .empty #advice { height: 1fr; content-align: left middle; padding: 0 2; }
    Tabs { margin: 0 1; }
    #workspace { height: 1fr; margin: 0 2; }
    #primary { width: 1fr; }
    #period { height: 2; align-vertical: middle; }
    #period Button { height: 1; min-width: 3; width: 3; border: none; margin: 0 1; }
    #period #today { width: 7; }
    #range { width: 1fr; height: 1; color: $text-muted; }
    #table { height: 1fr; background: $background; }
    DataTable > .datatable--header { background: $surface; color: $text-muted; text-style: none; }
    DataTable > .datatable--odd-row { background: $background; }
    DataTable > .datatable--even-row { background: $background; }
    DataTable > .datatable--cursor { background: $primary; color: $background; text-style: bold; }
    DataTable > .datatable--header-cursor { background: $surface; color: $foreground; }
    DataTable > .datatable--fixed { background: $background; color: $text-muted; }
    #legend { height: 1; color: $text-muted; }
    #inspector { width: 35; margin: 0 0 0 2; padding: 1 0 0 2; border-left: solid $surface-lighten-2; }
    #detail { height: auto; }
    #bottom-detail { height: 2; margin: 0 2; color: $text-muted; }
    Footer { background: $surface; }
    .compact #controls { margin: 0; }
    .compact #workspace { margin: 0 1; }
    .compact #period { height: 1; }
    .narrow #metric { width: 17; }
    .narrow #palette { width: 13; }
    .narrow #controls { margin: 0; }
    .narrow Select { margin: 0; }
    .narrow #refresh { display: none; }
    """
    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("r", "refresh_data", "Refresh"),
        Binding("b", "banked", "Banked resets"),
        Binding("s", "sort_accounts", "Sort"),
        Binding("slash", "filter_accounts", "Filter", show=False),
        Binding("enter", "inspect", "Inspect", show=False),
        Binding("x", "acknowledge", "Acknowledge"),
        Binding("escape", "back", "Back", show=False),
        Binding("t", "today", "Today", show=False),
        Binding("0", "view('accounts')", "Accounts", show=False),
        Binding(
            "ctrl+pageup", "cycle_view(-1)", "Previous tab", show=False, priority=True
        ),
        Binding(
            "ctrl+pagedown", "cycle_view(1)", "Next tab", show=False, priority=True
        ),
        Binding("left_square_bracket", "previous_week", "Previous week", show=False),
        Binding("right_square_bracket", "next_week", "Next week", show=False),
        Binding("1", "view('calendar')", "Calendar", show=False),
        Binding("2", "view('history')", "History", show=False),
        Binding("3", "view('alerts')", "Alerts", show=False),
        Binding("a", "account", "Account", show=False),
        Binding("m", "metric", "Meter", show=False),
        Binding("d", "scenario", "Scenario", show=False),
        Binding("ctrl+t", "theme_mode", "Theme", show=False),
    ]

    def __init__(self, source, *, theme=None, view=None):
        super().__init__()
        self.source = source
        # The view a flag asked for (--calendar / --accounts); None lets the
        # account count choose. The first snapshots land on it.
        self.requested_view = view
        self.snapshots = []
        self.account_index = 0
        self.metric = "weekly_all"
        self.selected_date = source.now.date()
        self.week = self.selected_date - timedelta(days=self.selected_date.weekday())
        self.band = source.now.hour // BAND_HOURS
        self.whole_day = False
        self.last_pan = 0.0
        self.view = "calendar"
        self.loading = False
        self.reset_busy = False
        self.load_error = ""
        self.next_poll = 0.0
        self.rebuilding = False
        self.model = None
        self.row_metadata = []
        self.account_rows = []
        self.last_size = (0, 0)
        self.register_theme(
            Theme(
                name="ccpace-spectrum",
                primary="#62d9e8",
                secondary="#a0dca4",
                accent="#ed9abd",
                foreground="#e6e7ec",
                background="#17181d",
                surface="#272930",
                panel="#272930",
                warning="#f0c578",
                error="#f18a8c",
                success="#a0dca4",
                dark=True,
            )
        )
        self.register_theme(
            Theme(
                name="ccpace-dark",
                primary="#68c7bd",
                secondary="#a3b6a8",
                accent="#68c7bd",
                foreground="#e3e8e5",
                background="#161a19",
                surface="#252b29",
                panel="#252b29",
                warning="#e5bd73",
                error="#e47c78",
                success="#90bf95",
                dark=True,
            )
        )
        self.register_theme(
            Theme(
                name="ccpace-light",
                primary="#226e66",
                secondary="#526c5d",
                accent="#226e66",
                foreground="#25312b",
                background="#fafcfb",
                surface="#e9efeb",
                panel="#e9efeb",
                warning="#8b5a14",
                error="#b23c37",
                success="#346844",
                dark=False,
            )
        )
        self.theme = (
            THEMES[theme]
            if theme
            else (
                "ccpace-light"
                if os.getenv("COLORFGBG", "").split(";")[-1] in ("7", "15")
                else "ccpace-spectrum"
            )
        )
        self.freshness_state = None
        self.account_filter = ""
        self.account_order = "Source"
        self.initial_view_chosen = False

    def compose(self) -> ComposeResult:
        yield Static("ccpace", id="brand", markup=False)
        yield Static("Loading observations...", id="advice", markup=False)
        yield Input(placeholder="Filter accounts or providers", id="filter")
        yield CalendarTable(
            id="live-accounts",
            cursor_type="row",
            cell_padding=1,
            show_row_labels=False,
            zebra_stripes=True,
            cursor_foreground_priority="renderable",
        )
        yield Static(
            "All limits USED / — unknown / idle = no window",
            id="live-legend",
            markup=False,
        )
        yield Tabs(
            Tab("Overview", id="accounts"),
            Tab("Calendar", id="calendar"),
            Tab("History", id="history"),
            Tab("Alerts", id="alerts"),
            id="views",
        )
        yield Static("", id="detail-account", markup=False)
        with Horizontal(id="controls"):
            yield Select(
                [("Loading accounts", "loading")],
                value="loading",
                allow_blank=False,
                id="account",
                compact=True,
            )
            yield Select(
                [("7d all", "weekly_all")],
                value="weekly_all",
                allow_blank=False,
                id="metric",
                compact=True,
            )
            yield Select(
                [(key.title(), value) for key, value in THEMES.items()],
                value=self.theme,
                allow_blank=False,
                id="palette",
                compact=True,
            )
            yield Button("Refresh", id="refresh", tooltip="Refresh observations")
        with Horizontal(id="workspace"):
            with Vertical(id="primary"):
                with Horizontal(id="period"):
                    yield Static("", id="range", markup=False)
                    yield Button("\u2039", id="previous", tooltip="Previous week")
                    yield Button("Today", id="today")
                    yield Button("\u203a", id="next", tooltip="Next week")
                yield CalendarTable(
                    id="table", cursor_type="cell", cell_padding=1, show_row_labels=True
                )
                yield Static("", id="legend", markup=False)
            with VerticalScroll(id="inspector"):
                yield Static("", id="detail", markup=False)
        yield Static("", id="bottom-detail", markup=False)
        yield Footer()

    def on_mount(self):
        self.responsive()
        self.set_interval(1, self.tick)
        self.fetch()

    def on_resize(self):
        if self.is_mounted:
            self.call_after_refresh(self.responsive)

    def responsive(self):
        if not self.query("#table"):
            return
        size = (self.size.width, self.size.height)
        if size == self.last_size:
            return
        self.last_size = size
        self.screen.set_class(self.size.height <= 28, "compact")
        self.screen.set_class(self.size.width < 70, "narrow")
        self.layout_view()
        if self.snapshots:
            self.draw_table()

    def layout_view(self):
        self.screen.set_class(not self.snapshots, "empty")
        overview = not self.snapshots or self.view == "accounts"
        self.screen.set_class(overview, "overview")
        self.query_one("#inspector").display = not overview and self.size.width >= 115
        self.query_one("#bottom-detail").display = (
            not overview and self.size.width < 115
        )
        if not overview:
            self.query_one("#filter").display = False
        elif self.account_filter:
            self.query_one("#filter").display = True

    def tick(self):
        if not self.query("#brand") or isinstance(self.screen, ResetScreen):
            return
        now = self.source.now
        mode = f"DEMO / {self.source.scenario}" if self.source.demo else "LIVE"
        status = (
            "Applying reset…"
            if self.reset_busy
            else "Refreshing…"
            if self.loading
            else mode
        )
        title = Text("ccpace", style=f"bold {self.current_theme.primary}")
        title.append(f"   {status}", style=f"not bold {self.current_theme.foreground}")
        clock = now.strftime(
            "%H:%M %Z" if self.size.width < 70 else "%a %d %b %H:%M %Z"
        )
        title.append(" " * max(2, self.size.width - 4 - title.cell_len - len(clock)))
        title.append(clock, style=f"not bold {self.current_theme.foreground}")
        self.query_one("#brand", Static).update(title)
        if self.snapshots:
            # Refresh relative labels together once per minute, even if each
            # account has a different reset second. Boundaries still update now.
            at = now.timestamp()
            state = (
                int(at // 60),
                tuple(
                    (
                        s.identity,
                        s.stale(now),
                        any(t <= at for t in s.reset_expiries),
                        tuple(m.reset is not None and m.reset <= at for m in s.meters),
                    )
                    for s in self.snapshots
                ),
            )
            if state != self.freshness_state:
                self.freshness_state = state
                self.redraw()
            self.draw_overview_summary()
        if (
            not self.source.demo
            and not self.loading
            and not self.reset_busy
            and now.timestamp() >= self.next_poll
        ):
            self.fetch()

    @work(exclusive=True)
    async def fetch(self, force=False):
        if self.loading or self.reset_busy:
            return
        self.loading = True
        self.tick()
        try:
            if isinstance(self.source, FleetSource):

                def publish(rows):
                    if self.is_running:
                        try:
                            self.call_from_thread(self.accept_snapshots, rows)
                        except RuntimeError:
                            # The screen can close while a provider is in flight.
                            pass

                snapshots = await asyncio.to_thread(
                    self.source.load,
                    force,
                    on_update=publish,
                )
            else:
                snapshots = await asyncio.to_thread(self.source.load, force)
            if not self.query("#brand"):
                return
            self.load_error = " · ".join(getattr(self.source, "errors", []))
            self.accept_snapshots(snapshots)
            if not self.initial_view_chosen:
                self.initial_view_chosen = True
                self.action_view(
                    self.requested_view
                    or ("accounts" if len(snapshots) > 1 else "calendar")
                )
        except Exception as error:
            self.load_error = f"refresh failed ({type(error).__name__})"
            self.query_one("#advice", Static).update(
                f"{self.load_error}; previous observations retained"
            )
        finally:
            self.rebuilding = False
            self.loading = False
            now = self.source.now
            delay = cc.jittered(getattr(self.source, "read_every", self.source.interval))
            boundaries = [
                m.reset for s in self.snapshots for m in s.meters if m.reset is not None
            ]
            # A credit expiring is a reason to recheck inventory. It says
            # nothing about a quota window resetting or a credit being spent.
            boundaries.extend(
                at
                for s in self.snapshots
                for at in s.reset_expiries[:1]
                if at > s.observed
            )
            resets = [
                at - now.timestamp() + cc.RESET_POLL_GRACE
                for at in boundaries
                if at > now.timestamp()
            ]
            if any(at <= now.timestamp() for at in boundaries):
                # A boundary check can reuse a pre-reset shared response. Retry
                # after its freshness window instead of waiting another 15m.
                delay = min(
                    delay, max(cc.MIN_WATCH_INTERVAL, cc.SHARED_USAGE_FRESH_SEC)
                )
            self.next_poll = now.timestamp() + min([delay, *resets])
            self.tick()

    def accept_snapshots(self, snapshots):
        if not self.query("#brand"):
            return
        if not snapshots:
            if self.loading and not self.load_error:
                return
            self.snapshots = []
            self.account_rows = []
            self.layout_view()
            self.query_one("#live-accounts", DataTable).clear(columns=True)
            self.query_one("#table", DataTable).clear(columns=True)
            message = Text(self.load_error or "No accounts found", style="bold")
            if "No OpenAI OAuth accounts" in self.load_error:
                message.append(
                    "\n\nCheck the key's groups, platform (openai) and account type (oauth)."
                    "\nMonitoring needs accounts.read and openai.quota.read.",
                    style="not bold",
                )
            message.append("\n\nPress r to refresh.", style=self.current_theme.primary)
            self.query_one("#advice", Static).update(message)
            self.refresh_bindings()
            return
        first = not self.snapshots
        previous = self.snapshot.identity if self.snapshots else None
        self.snapshots = snapshots
        self.account_index = next(
            (i for i, s in enumerate(snapshots) if s.identity == previous), 0
        )
        self.rebuilding = True
        account = self.query_one("#account", Select)
        account.set_options(
            [
                (Text(f"{s.provider_label} / {s.account} / {s.tier}"), str(i))
                for i, s in enumerate(snapshots)
            ]
        )
        account.value = str(self.account_index)
        self.sync_metrics()
        if first:
            self.view = self.requested_view or "accounts"
            self.query_one("#views", Tabs).active = self.view
        self.rebuilding = False
        self.redraw()
        if first:
            self.query_one(
                "#live-accounts" if self.view == "accounts" else "#table", DataTable
            ).focus()

    @property
    def snapshot(self):
        return self.snapshots[self.account_index]

    def sync_metrics(self):
        options = [
            (Text(m.name), m.key) for m in self.snapshot.meters if m.key != "session"
        ]
        options = options or [("7d all", "weekly_all")]
        if self.metric not in {key for _, key in options}:
            self.metric = options[0][1]
        selector = self.query_one("#metric", Select)
        selector.set_options(options)
        selector.value = self.metric

    def redraw(self):
        if self.snapshots:
            self.draw_table()

    def draw_limits(self):
        table = self.query_one("#live-accounts", DataTable)
        previous_rebuilding = self.rebuilding
        self.rebuilding = True
        scroll = table.scroll_offset
        table.clear(columns=True)
        self.account_rows = []
        height = self.accounts_table(table)
        if self.account_rows:
            if self.snapshot.identity not in self.account_rows:
                self.account_index = next(
                    i
                    for i, s in enumerate(self.snapshots)
                    if s.identity == self.account_rows[0]
                )
                self.query_one("#account", Select).value = str(self.account_index)
                self.sync_metrics()
            table.move_cursor(
                row=self.account_rows.index(self.snapshot.identity),
                animate=False,
                scroll=False,
            )
        table.scroll_to(x=scroll.x, y=scroll.y, animate=False, immediate=True)
        table.styles.height = (
            "1fr"
            if self.view == "accounts"
            else min(height, max(4, self.size.height // 2 - 5))
        )
        legend = (
            "Used · local reset times · — unknown · idle = no active window"
            if self.size.width >= 100
            else "Used · local resets · — unknown"
        )
        if self.view == "accounts" and len(self.account_rows) > 1:
            order = f"Sort  {self.account_order}"
            legend = (
                legend + order.rjust(self.size.width - 4 - len(legend))
                if self.size.width >= 70
                else order + "   ·   — unknown"
            )
        self.query_one("#live-legend", Static).update(
            legend if self.account_rows else "No matching accounts"
        )
        self.query_one("#detail-account", Static).update(
            Text(
                f"{self.view.title()}   {self.snapshot.provider_label} / {self.snapshot.account}"
                + (f"  ·  {self.snapshot.tier}" if self.snapshot.tier else "")
            )
        )
        self.draw_overview_summary()
        self.rebuilding = previous_rebuilding

    def midnight(self, day):
        return datetime.combine(day, time(), self.source.now.tzinfo)

    def cell(self, bucket):
        if bucket.forecast is not None:
            style = f"dim {self.current_theme.primary}"
        elif bucket.burn is None:
            style = "dim"
        else:
            style = (
                self.current_theme.success
                if bucket.burn >= 2
                else self.current_theme.secondary
            )
        return Text(bucket.label + (" |" if bucket.reset else ""), style=style)

    def hour_strip(self, day, start_hour=0, hours=24):
        strip = Text()
        for hour in range(start_hour, start_hour + hours):
            cursor = self.midnight(day) + timedelta(hours=hour)
            bucket = self.model.bucket(cursor, cursor + timedelta(hours=1))
            if bucket.forecast is not None:
                strip.append("\u2591", style=f"dim {self.current_theme.primary}")
            elif bucket.burn is None or bucket.uncertain:
                strip.append(" ")
            else:
                strip.append(
                    cc.burn_glyph(bucket.burn * 4), style=self.current_theme.secondary
                )
        return strip

    def unavailable_label(self, start, bucket):
        if bucket.reset:
            return "Quota boundary"
        if start.timestamp() >= self.source.now.timestamp():
            if (
                self.model.meter
                and self.model.meter.reset is not None
                and start.timestamp() >= self.model.meter.reset
            ):
                return "Next quota period"
            return "No forecast"
        return "No observations"

    def draw_table(self):
        if not self.snapshots or not self.query("#table"):
            return
        self.layout_view()
        self.draw_limits()
        self.model = CalendarModel(self.snapshot, self.source.now, self.metric)
        table = self.query_one("#table", DataTable)
        self.rebuilding = True
        old_row = table.cursor_row
        table.clear(columns=True)
        table.cursor_type = "cell"
        table.show_row_labels = False
        table.fixed_columns = 0
        self.row_metadata = []
        name = self.model.meter.name if self.model.meter else self.metric
        start, end = self.week, self.week + timedelta(days=6)
        label = f"{start:%d %b} - {end:%d %b %Y} / {name}"
        legend = "points used / + partial / ~ forecast / | reset"
        if self.view == "accounts":
            self.rebuilding = False
            self.refresh_bindings()
            return
        elif self.view == "history":
            self.history_table(table)
            label, legend = (
                f"Quota periods / {name}",
                "Used is the last observation, not a claim about usage at reset",
            )
        elif self.view == "alerts":
            self.alerts_table(table)
            label, legend = (
                "Condition history",
                "Delivery attempted does not confirm receipt by an agent",
            )
        elif self.view == "day":
            self.day_table(table)
            label = f"{self.selected_date:%A %d %b} / hourly detail"
        elif self.size.width < 65:
            self.agenda_table(table)
        else:
            table.add_column("Time", width=5)
            table.fixed_columns = 1
            width = max(
                5,
                (
                    (
                        table.size.width
                        or self.size.width - (41 if self.size.width >= 115 else 4)
                    )
                    - 9
                )
                // 7
                - 2,
            )
            for day in range(7):
                date = self.week + timedelta(days=day)
                table.add_column(
                    Text(
                        date.strftime("%a %d"),
                        style=f"bold {self.current_theme.primary}"
                        if date == self.source.now.date()
                        else "dim"
                        if date > self.source.now.date()
                        else "",
                    ),
                    width=width,
                )
            for band in range(24 // BAND_HOURS):
                cells = []
                for day in range(7):
                    cursor = self.midnight(self.week + timedelta(days=day)) + timedelta(
                        hours=band * BAND_HOURS
                    )
                    cell = self.cell(
                        self.model.bucket(cursor, cursor + timedelta(hours=BAND_HOURS))
                    )
                    if self.size.height >= 32:
                        cell.append("\n")
                        cell.append_text(
                            self.hour_strip(
                                cursor.date(), band * BAND_HOURS, BAND_HOURS
                            )
                        )
                    cells.append(cell)
                table.add_row(
                    Text(f"{band * BAND_HOURS:02}:00", style="dim"),
                    *cells,
                    height=2 if self.size.height >= 32 else 1,
                )
            table.move_cursor(
                row=self.band,
                column=1 + max(0, min(6, (self.selected_date - self.week).days)),
                animate=False,
            )
        if self.view in ("history", "alerts") and table.row_count:
            table.move_cursor(row=min(old_row, table.row_count - 1), animate=False)
        self.query_one("#range", Static).update(label)
        for button in ("#previous", "#today", "#next"):
            self.query_one(button).display = self.view in ("calendar", "day")
        self.query_one("#legend", Static).update(
            legend
            if self.size.width >= 70 or self.view == "accounts"
            else "points used / + partial / ~ forecast"
        )
        if not table.row_count:
            self.query_one("#legend", Static).update(
                "No alert transitions"
                if self.view == "alerts"
                else "No matching accounts"
                if self.view == "accounts"
                else "No recorded history for this account"
            )
        self.rebuilding = False
        self.refresh_bindings()
        self.draw_detail()
        if self.focused is None:
            table.focus()

    def account_state(self, snapshot):
        now = self.source.now
        if snapshot.error == "Loading":
            return "Loading…", None, "", []
        if snapshot.stale(now):
            if snapshot.managed and snapshot.error:
                return snapshot.error, None, "stale", []
            error = snapshot.error.lower()
            status = (
                "Sign in again"
                if any(
                    word in error
                    for word in ("401", "403", "token", "oauth", "sign in")
                )
                else "Rate limited"
                if "429" in error or "rate limit" in error
                else "Unavailable"
                if not snapshot.observed
                else "Refresh failed"
                if snapshot.error and snapshot.error != "idle"
                else "Stale"
            )
            return status, None, "stale", []
        conditions, _ = evaluate(snapshot, now, self.source.threshold)
        pressure = sorted(
            (c for c in conditions if c.severity != "info"),
            key=lambda c: (c.event != "full", c.event != "pace", c.meter != "session"),
        )
        labels = []
        for condition in pressure:
            name = (
                condition.window.removesuffix(" all")
                if condition.meter == "weekly_all"
                else condition.window.removeprefix("7d ")
            )
            suffix = (
                "capped"
                if condition.event == "full"
                else "cap projected"
                if condition.event == "pace"
                else "pressure"
            )
            labels.append(f"{name} {suffix}")
        expired = any(
            m.reset is not None and m.reset <= now.timestamp() for m in snapshot.meters
        )
        if expired:
            labels.append("Awaiting reset confirmation")
        if snapshot.access_end and snapshot.access_end <= now:
            labels.append("Access ended")
        if snapshot.managed:
            if snapshot.managed.status != "active":
                labels.append(snapshot.managed.status.title())
            elif snapshot.managed.schedulable is False:
                labels.append("Scheduling off")
        if not snapshot.meters:
            labels.append("Limits unavailable")
        relevant = next(
            (m for m in snapshot.meters if pressure and m.key == pressure[0].meter),
            None,
        )
        upcoming = [
            m
            for m in snapshot.meters
            if m.reset is not None and m.reset > now.timestamp()
        ]
        relevant = relevant or (
            min(upcoming, key=lambda m: m.reset) if upcoming else None
        )
        kind = (
            "capped"
            if any(c.event == "full" for c in pressure)
            else "pressure"
            if pressure
            else "pending"
            if expired
            else ""
        )
        return " · ".join(labels) or "—", relevant, kind, conditions

    def matching_accounts(self):
        rows = [
            s
            for s in self.snapshots
            if self.account_filter.casefold()
            in (
                f"{s.provider} {s.account} {s.tier} {s.provider_label}"
                + (f" codex #{s.managed.id}" if s.managed else "")
            ).casefold()
        ]
        now = self.source.now

        def sort_time(row):
            if row.stale(now):
                return float("inf")
            clocks = (
                row.reset_expiries
                if self.account_order == "Banked expiry"
                else [m.reset for m in row.meters if m.reset]
            )
            return min(
                (at for at in clocks if at > now.timestamp()), default=float("inf")
            )

        return rows if self.account_order == "Source" else sorted(rows, key=sort_time)

    def draw_overview_summary(self):
        counts = {"capped": 0, "pressure": 0, "stale": 0, "pending": 0}
        visible = self.matching_accounts()
        for snapshot in visible:
            kind = self.account_state(snapshot)[2]
            if kind:
                counts[kind] += 1
        count = (
            f"{len(visible)}/{len(self.snapshots)}"
            if self.account_filter
            else str(len(self.snapshots))
        )
        theme = self.current_theme
        summary = Text(f"{count} account{'s' if count != '1' else ''}", style="bold")
        for kind, total in counts.items():
            if total:
                summary.append("  ·  ", style="dim")
                color = theme.error if kind == "capped" else theme.warning
                summary.append(f"{total} {kind}", style=color)
        now = self.source.now
        banked = [
            s
            for s in visible
            if s.banked_count
            and not s.stale(now)
            and not any(at <= now.timestamp() for at in s.reset_expiries)
        ]
        if banked and self.size.width >= 72:
            summary.append("  ·  ", style="dim")
            summary.append(f"{len(banked)} with resets", style=theme.primary)
        if not self.loading and self.load_error:
            summary.append(f"  ·  {self.load_error}", style=theme.warning)
        elif not self.source.demo and not self.loading and not self.reset_busy:
            seconds = max(0, int(self.next_poll - now.timestamp()))
            clock = f"Next check {seconds // 60:02}:{seconds % 60:02}"
            if self.size.width - summary.cell_len >= len(clock) + 6:
                summary.append(
                    clock.rjust(self.size.width - 4 - summary.cell_len),
                    style="not bold dim",
                )
        self.query_one("#advice", Static).update(summary)

    @staticmethod
    def observation_age(snapshot, now):
        if not snapshot.observed:
            return "—"
        return CalendarApp.age_text(now.timestamp() - snapshot.observed)

    @staticmethod
    def age_text(seconds):
        minutes = int(max(0, seconds) // 60)
        return (
            "<1m"
            if minutes == 0
            else f"{minutes}m"
            if minutes < 60
            else f"{minutes // 60}h"
            if minutes < 1440
            else f"{minutes // 1440}d"
        )

    def meter_text(self, snapshot, meter, *, width, inline=False):
        if meter is None:
            return Text("—", style="dim")
        now = self.source.now
        theme = self.current_theme
        expired = meter.reset is not None and meter.reset <= now.timestamp()
        # this number's own age, when the rest of the account is fresher
        behind = now.timestamp() - (meter.observed or now.timestamp())
        old = behind >= cc.AGE_MARK_SEC and not snapshot.stale(now)
        muted = expired or old or snapshot.stale(now)
        if meter.state == "inactive":
            used, reset = "idle", "No active window"
        else:
            used = "—" if meter.used is None else f"{meter.used:.0f}%"
            if expired:
                reset = "Awaiting reset"
            elif meter.reset is None:
                reset = "Reset unknown"
            else:
                reset = datetime.fromtimestamp(meter.reset, now.tzinfo).strftime(
                    "%a %H:%M"
                )
        color = (
            theme.error
            if (meter.used or 0) >= 100
            else theme.warning
            if (meter.used or 0) >= self.source.threshold
            else theme.success
        )
        style = "dim" if muted or used in ("—", "idle") else f"bold {color}"
        clock_style = "dim" if muted or not meter.reset else f"bold {theme.foreground}"
        eta = (
            countdown(meter.reset - now.timestamp())
            if meter.reset and not muted
            else ""
        )
        value = Text()
        main = meter.key in ("session", "weekly_all")
        if inline or not main:
            label = meter.name.removesuffix(" all")
            value.append(
                label.ljust(4) if inline else label, style="" if main else theme.accent
            )
            value.append(" " + (used.rjust(4) if inline else used), style=style)
        else:
            value.append(used.rjust(4), style=style)
            if width >= 16 and meter.timed and not muted:
                cells = min(12, width - 6)
                filled = round(cells * min(100, meter.used) / 100)
                value.append("  " + "━" * filled, style=color)
                value.append("─" * (cells - filled), style="dim")
            elif eta:
                value.append(eta.rjust(width - value.cell_len), style="dim")
                eta = ""
        if old and not expired:
            mark = f" ~{self.age_text(behind)}"
            if inline or value.cell_len + len(mark) <= width:
                value.append(mark, style="dim")
        value.append("  " if inline else "\n")
        value.append(reset, style=clock_style)
        room = width - (value.cell_len if inline else len(reset))
        if eta and room > len(eta):
            value.append(eta.rjust(room), style="dim")
        return value

    def weekly_outlook(self, snapshot, *, compact=False):
        now = self.source.now
        weekly = next(
            (
                m
                for m in snapshot.meters
                if m.key == "weekly_all" and m.timed and m.reset > now.timestamp()
            ),
            None,
        )
        if (
            not weekly
            or snapshot.stale(now)
            or (snapshot.access_end and snapshot.access_end <= now)
        ):
            return "No forecast" if compact else "Forecast unavailable"
        if weekly.used >= 100:
            return "Weekly capped"
        landing, _, provenance, boundary = weekly_projection(snapshot, now, weekly)
        if landing is None:
            return "No forecast" if compact else "Forecast unavailable"
        basis = "pattern" if provenance == "on your pattern" else "avg pace"
        if compact and boundary == "reset":
            return f"~{max(0, 100 - landing):.0f}% left · {basis.removesuffix(' pace')}"
        text = f"~{max(0, 100 - landing):.0f}% unused · {basis}"
        return text + (" at access end" if boundary != "reset" else "")

    def inventory_text(self, snapshot, *, separate=False, width=16):
        text = Text()
        now = self.source.now
        count = snapshot.banked_count
        expiry = next(iter(snapshot.reset_expiries), None)
        stale = snapshot.stale(now) or bool(expiry and expiry <= now.timestamp())
        if count is not None or snapshot.managed:
            amount = str(count) if count is not None else "—"
            if not separate:
                text.append("Banked resets ", style="dim" if stale or not count else "")
            text.append(
                amount,
                style="dim"
                if stale or not count
                else f"bold {self.current_theme.primary}",
            )
            if separate and count is not None:
                text.append(" left", style="dim" if stale or not count else "")
            if expiry:
                at = datetime.fromtimestamp(expiry, now.tzinfo)
                remaining = expiry - now.timestamp()
                when = f"by {at:%d %b %H:%M}" if remaining > 0 else "Verify expiry"
                style = (
                    "dim"
                    if snapshot.stale(now)
                    else f"bold {self.current_theme.warning}"
                    if remaining <= cc.GRANT_WARN_SEC
                    else self.current_theme.foreground
                )
                suffix = f"  exp {countdown(remaining)}" if remaining > 0 else ""
                if separate and remaining > 0:
                    text.append(
                        countdown(remaining).rjust(width - text.cell_len), style=style
                    )
                    when = ("Exp " if width >= 16 else "") + f"{at:%d %b %H:%M}"
                if not separate and suffix and text.cell_len + len(suffix) <= width:
                    text.append(suffix, style=style)
                else:
                    text.append("\n" + when, style=style)
        if snapshot.credit_balance is not None and not separate:
            if text:
                text.append("\n")
            text.append(f"Paid credits {snapshot.credit_balance}", style="dim")
        return text

    def account_notes(self, snapshot, narrow=False, *, paid=False, compact=False):
        status, _, kind, _ = self.account_state(snapshot)
        text = Text()
        if status != "—":
            text.append(
                status.replace("cap projected", "~cap") if narrow else status,
                style=f"bold {self.current_theme.error}"
                if kind == "capped"
                else self.current_theme.warning
                if kind
                else "dim",
            )
        outlook = self.weekly_outlook(snapshot, compact=compact)
        if outlook != "Weekly capped" or "7d capped" not in status:
            text.append(("\n" if text else "") + outlook, style="dim")
        if paid and snapshot.credit_balance is not None:
            label = "Paid" if compact else "Paid credits"
            text.append(f"\n{label} {snapshot.credit_balance}", style="dim")
        extra = snapshot.payload.get("extra_usage") or {}
        if extra.get("is_enabled"):
            amount, limit = extra.get("used_credits"), extra.get("monthly_limit")
            if isinstance(amount, (int, float)) and isinstance(limit, (int, float)):
                divisor = 10 ** int(extra.get("decimal_places", 2))
                text.append(
                    f"\nPaid usage: {amount / divisor:.2f}/{limit / divisor:.2f} {extra.get('currency', 'USD')}",
                    style="dim",
                )
            else:
                text.append("\nPaid usage enabled", style="dim")
        return text

    def accounts_table(self, table):
        available = max(32, self.size.width - 6)  # margins and vertical scrollbar
        narrow = self.size.width < 80
        rows = self.matching_accounts()
        managed = not narrow and all(s.managed for s in rows)
        bank_column = self.size.width >= 98 or managed
        compact_bank = managed and self.size.width < 98
        bank_width = 12 if compact_bank else 16
        other_column = self.size.width >= 120 and any(
            m.key not in ("session", "weekly_all") for row in rows for m in row.meters
        )
        if narrow:
            widths = [12, available - 16]
            headings = ["Account", "Used    ·    Resets"]
        else:
            account_width = min(25, 16 + (self.size.width - 80) // 14)
            limit_width = 12 if self.size.width < 98 else 16
            if compact_bank:
                account_width, limit_width = 14, 11
            widths = [account_width, limit_width, limit_width]
            headings = ["Account", "5h · resets", "7d · resets"]
            if other_column:
                widths.append(min(24, 14 + (self.size.width - 120) // 3))
                headings.append("Other limits")
            if bank_column:
                widths.append(bank_width)
                headings.append(
                    "Banked · exp"
                    if compact_bank
                    else "Banked resets"
                    if managed
                    else "Resets & credits"
                )
            headings.append(
                "Weekly outlook" if other_column or managed else "Limits & outlook"
            )
            widths.append(available - sum(widths) - len(headings) * 2)
        for heading, width in zip(headings, widths):
            table.add_column(heading, width=width)
        total_height = 1
        for snapshot in rows:
            self.account_rows.append(snapshot.identity)
            age = self.observation_age(snapshot, self.source.now)
            identity = Text(snapshot.account, style="bold")
            if snapshot.managed and not snapshot.account.endswith(
                f"#{snapshot.managed.id}"
            ):
                identity.append(
                    f"  #{snapshot.managed.id}",
                    style=f"not bold {self.current_theme.primary}",
                )
            identity.append("\n" + snapshot.provider_label, style="not bold")
            identity.append(f" · {age}", style="dim not bold")
            notes = self.account_notes(
                snapshot, narrow, paid=managed, compact=compact_bank
            )
            inventory = self.inventory_text(
                snapshot,
                separate=managed,
                width=bank_width if bank_column else widths[-1],
            )
            if narrow:
                usage = [
                    self.meter_text(snapshot, m, width=widths[-1], inline=True)
                    for m in snapshot.meters
                ]
                if not usage:
                    usage.append(Text("No usage observation", style="dim"))
                if inventory:
                    usage.append(inventory)
                values = [identity, Text("\n").join([*usage, notes])]
            else:
                meters = {m.key: m for m in snapshot.meters}
                values = [
                    identity,
                    *(
                        self.meter_text(snapshot, meters.get(key), width=limit_width)
                        for key in ("session", "weekly_all")
                    ),
                ]
                extra = [
                    self.meter_text(
                        snapshot,
                        m,
                        width=widths[3] if other_column else widths[-1],
                        inline=not other_column,
                    )
                    for m in snapshot.meters
                    if m.key not in ("session", "weekly_all")
                ]
                if other_column:
                    values.append(
                        Text("\n").join(extra) if extra else Text("—", style="dim")
                    )
                    extra = []
                if bank_column:
                    values.append(inventory or Text("—", style="dim"))
                elif inventory:
                    extra.append(inventory)
                values.append(Text("\n").join([*extra, notes]))
            height = max(
                len(value.wrap(self.console, width, overflow="fold"))
                for value, width in zip(values, widths)
            )
            table.add_row(*values, height=height, key=snapshot.identity)
            total_height += height
        return total_height

    def agenda_table(self, table):
        table.cursor_type = "row"
        table.add_columns("Day", "Points", "Coverage")
        for day in range(7):
            date = self.week + timedelta(days=day)
            bucket = self.model.bucket(
                self.midnight(date), self.midnight(date + timedelta(days=1))
            )
            table.add_row(
                date.strftime("%a %d"),
                self.cell(bucket),
                f"{bucket.coverage:.0%}" if bucket.burn is not None else "",
            )
        table.move_cursor(
            row=max(0, min(6, (self.selected_date - self.week).days)), animate=False
        )

    def day_table(self, table):
        table.add_column("Time", width=11)
        table.fixed_columns = 1
        available = self.snapshot.meters
        for meter in available:
            table.add_column(meter.name)
        models = [
            CalendarModel(self.snapshot, self.source.now, m.key) for m in available
        ]
        start = self.midnight(self.selected_date).astimezone(timezone.utc)
        end = self.midnight(self.selected_date + timedelta(days=1)).astimezone(
            timezone.utc
        )
        cursor = start
        while cursor < end:
            local = cursor.astimezone(self.source.now.tzinfo)
            self.row_metadata.append(cursor)
            table.add_row(
                local.strftime("%H:%M %z"),
                *(
                    self.cell(
                        model.bucket(cursor, min(end, cursor + timedelta(hours=1)))
                    )
                    for model in models
                ),
            )
            cursor += timedelta(hours=1)
        table.move_cursor(
            row=min(table.row_count - 1, self.band * BAND_HOURS), animate=False
        )

    def history_table(self, table):
        table.cursor_type = "row"
        table.add_columns("Reset", "Last seen", "Used", "Samples", "State")
        periods = {}
        for observation in self.snapshot.observations:
            if (
                observation.meter.key == self.metric
                and observation.meter.timed
                and observation.at <= self.source.now.timestamp()
            ):
                periods.setdefault(round(observation.meter.reset / 60), []).append(
                    observation
                )
        for _, rows in sorted(periods.items(), reverse=True):
            rows = sorted(
                {(o.at, o.meter.used): o for o in rows}.values(), key=lambda o: o.at
            )
            last = rows[-1]
            reset = datetime.fromtimestamp(last.meter.reset, self.source.now.tzinfo)
            self.row_metadata.append(
                datetime.fromtimestamp(last.at, self.source.now.tzinfo).date()
            )
            table.add_row(
                reset.strftime("%d %b %H:%M"),
                datetime.fromtimestamp(last.at, self.source.now.tzinfo).strftime(
                    "%d %b %H:%M"
                ),
                f"{last.meter.used:.1f}%",
                str(len(rows)),
                "rebase"
                if any(
                    i.pool[0] == round(last.meter.reset / 60) * 60 and i.pool[1] > 0
                    for i in self.model.intervals
                )
                else "observed",
            )

    def alerts_table(self, table):
        table.cursor_type = "row"
        table.add_columns("Time", "Limit", "Condition", "Delivery")
        for event in reversed(self.source.journal.events):
            if (
                not event["data"]
                .get("condition_id", "")
                .startswith(self.snapshot.identity + ":")
            ):
                continue
            data = event["data"]
            self.row_metadata.append(event)
            table.add_row(
                datetime.fromtimestamp(
                    data["observed_at"], self.source.now.tzinfo
                ).strftime("%d %b %H:%M"),
                data["window"],
                f"{event['event']} / {data['phase']}",
                "acknowledged" if event.get("acknowledged") else event["delivery"],
            )

    def draw_detail(self):
        # A queued highlight can arrive after the screen's children detach.
        if not self.snapshots or not self.query("#table"):
            return
        table = self.query_one("#table", DataTable)
        now, snapshot = self.source.now, self.snapshot
        if self.view == "accounts":
            return
        detail = Text()
        if self.view == "alerts" and self.row_metadata:
            event = self.row_metadata[min(table.cursor_row, len(self.row_metadata) - 1)]
            detail.append(event["data"]["message"] + "\n\n", style="bold")
            detail.append(event["data"]["provenance"] + "\n", style="dim")
            detail.append("condition\n" + event["data"]["condition_id"], style="dim")
        else:
            start = self.midnight(self.selected_date) + timedelta(
                hours=self.band * BAND_HOURS
            )
            end = start + timedelta(hours=BAND_HOURS)
            if self.whole_day:
                start = self.midnight(self.selected_date)
                end = self.midnight(self.selected_date + timedelta(days=1))
            if self.view == "day" and self.row_metadata:
                start = self.row_metadata[
                    min(table.cursor_row, len(self.row_metadata) - 1)
                ]
                end = start + timedelta(hours=1)
            bucket = self.model.bucket(start, end)
            detail.append(f"{self.selected_date:%A %d %b}\n", style="bold")
            detail.append(
                f"{start.astimezone(now.tzinfo):%H:%M} - {end.astimezone(now.tzinfo):%H:%M %Z}\n\n",
                style="dim",
            )
            name = self.model.meter.name if self.model.meter else self.metric
            selected_window = next(
                (
                    m
                    for m in snapshot.meters
                    if m.key == "session"
                    and m.timed
                    and start.timestamp() <= m.reset
                    and end.timestamp() > m.reset - m.duration
                ),
                None,
            )
            if selected_window:
                opened = datetime.fromtimestamp(
                    selected_window.reset - selected_window.duration, now.tzinfo
                )
                closes = datetime.fromtimestamp(selected_window.reset, now.tzinfo)
                detail.append(
                    f"5h window {opened:%H:%M} - {closes:%H:%M}\n\n", style="dim"
                )
            if bucket.forecast is not None:
                detail.append(
                    f"~{bucket.forecast:.1f} {name} points\n",
                    style=self.current_theme.primary,
                )
                detail.append("Forecast on your pattern\n", style="dim")
            elif bucket.burn is not None:
                detail.append(
                    f"{bucket.burn:.1f} {name} points observed\n", style="bold"
                )
            else:
                detail.append(self.unavailable_label(start, bucket) + "\n", style="dim")
            if bucket.burn is not None and start.timestamp() < now.timestamp():
                detail.append(f"{bucket.coverage:.0%} interval coverage\n", style="dim")
            if bucket.uncertain and bucket.burn is not None:
                detail.append(
                    "Partial coverage; observed amount only\n",
                    style="dim",
                )
            elif bucket.partial:
                detail.append("Interval still in progress\n", style="dim")
            if bucket.reset:
                detail.append(
                    "Quota boundary in this interval\n",
                    style=self.current_theme.primary,
                )
            overlapping = [
                i
                for i in self.model.intervals
                if i.start < end.timestamp()
                and i.end > start.timestamp()
                and (
                    i.uncertain
                    or i.start < start.timestamp()
                    or i.end > end.timestamp()
                )
            ]
            if overlapping:
                item = overlapping[0]
                a, b, burn = item.start, item.end, item.burn
                detail.append(
                    f"\n{datetime.fromtimestamp(a, now.tzinfo):%d %b %H:%M} - {datetime.fromtimestamp(b, now.tzinfo):%d %b %H:%M}\n",
                    style="dim",
                )
                detail.append(
                    (
                        item.reason
                        if item.reason == "Counter rebase suspected"
                        else f"{burn:.1f} points across observations"
                    )
                    + "\n",
                    style="dim",
                )
            strip = self.hour_strip(self.selected_date)
            if strip.plain.strip():
                detail.append("\nDay pattern\n", style="bold")
                detail.append("00                    24\n", style="dim")
                detail.append_text(strip)
                detail.append("\n\n", style="dim")
                for hour in range(
                    self.band * BAND_HOURS, min(24, self.band * BAND_HOURS + BAND_HOURS)
                ):
                    cursor = self.midnight(self.selected_date) + timedelta(hours=hour)
                    item = self.model.bucket(cursor, cursor + timedelta(hours=1))
                    if item.label:
                        detail.append(
                            f"{hour:02}:00  {item.label} points\n", style="dim"
                        )
        observed = (
            datetime.fromtimestamp(snapshot.observed, now.tzinfo).strftime(
                "%d %b %H:%M %Z"
            )
            if snapshot.observed
            else "unavailable"
        )
        detail.append(f"\nAccount observed\n{observed}\n", style="dim")
        if snapshot.error:
            detail.append(
                "Stale / " + failure_text(snapshot.error) + "\n",
                style=self.current_theme.warning,
            )
        if snapshot.forecast:
            detail.append(
                f"{snapshot.forecast.get('days_history', 0)} days in forecast\n",
                style="dim",
            )
        self.query_one("#detail", Static).update(detail)
        start = self.midnight(self.selected_date) + timedelta(
            hours=self.band * BAND_HOURS
        )
        end = start + timedelta(hours=BAND_HOURS)
        if self.whole_day:
            start = self.midnight(self.selected_date)
            end = self.midnight(self.selected_date + timedelta(days=1))
        if self.view == "day" and self.row_metadata:
            start = self.row_metadata[min(table.cursor_row, len(self.row_metadata) - 1)]
            end = start + timedelta(hours=1)
        if self.view == "alerts" and self.row_metadata:
            compact = detail.plain.splitlines()[0]
        else:
            bucket = self.model.bucket(start, end)
            amount = (
                f"{bucket.label} points"
                if bucket.label
                else self.unavailable_label(start, bucket)
            )
            compact = f"{self.selected_date:%a %d} {start.astimezone(now.tzinfo):%H:%M}-{end.astimezone(now.tzinfo):%H:%M} / {amount}"
            if self.size.width >= 70 and bucket.burn is not None:
                compact += f" / coverage {bucket.coverage:.0%}"
        compact += f"\nObserved {observed}" + (
            f" / stale {failure_text(snapshot.error)}" if snapshot.error else ""
        )
        self.query_one("#bottom-detail", Static).update(Text(compact, style="dim"))

    @on(DataTable.CellHighlighted, "#table")
    def cell_highlighted(self, event):
        if self.rebuilding or not self.snapshots:
            return
        row, col = event.coordinate
        if self.view == "calendar" and self.size.width >= 65:
            if col == 0:
                return
            day, self.band = col - 1, row
            self.selected_date = self.week + timedelta(days=min(6, day))
        self.draw_detail()

    @on(DataTable.RowHighlighted, "#table")
    def row_highlighted(self, event):
        if self.rebuilding or not self.snapshots:
            return
        if self.view == "calendar":
            self.selected_date = self.week + timedelta(days=min(6, event.cursor_row))
        self.draw_detail()

    @on(DataTable.RowHighlighted, "#live-accounts")
    def live_account_highlighted(self, event):
        if self.rebuilding or not self.snapshots or not self.query("#live-accounts"):
            return
        table = self.query_one("#live-accounts", DataTable)
        if event.cursor_row != table.cursor_row or event.cursor_row >= len(
            self.account_rows
        ):
            return
        identity = self.account_rows[event.cursor_row]
        if identity == self.snapshot.identity:
            return
        self.account_index = next(
            i for i, s in enumerate(self.snapshots) if s.identity == identity
        )
        self.query_one("#account", Select).value = str(self.account_index)
        self.sync_metrics()
        self.draw_table()

    @on(DataTable.RowSelected, "#live-accounts")
    def live_account_selected(self):
        if self.account_rows:
            self.action_view("calendar")

    @on(DataTable.CellSelected, "#table")
    @on(DataTable.RowSelected, "#table")
    def selected(self):
        self.action_inspect()

    @on(DataTable.HeaderSelected, "#table")
    def date_selected(self, event):
        if self.view == "calendar" and self.size.width >= 65 and event.column_index > 0:
            self.selected_date = self.week + timedelta(days=event.column_index - 1)
            self.whole_day = True
            self.draw_detail()

    @on(Select.Changed)
    def select_changed(self, event):
        if self.rebuilding or not self.snapshots or event.value is Select.BLANK:
            return
        # Delivered late: the widget has moved on since (a redraw set it), or the
        # screen is coming down. Acting on it would undo the newer selection.
        if event.value != event.select.value or not self.query("#metric"):
            return
        if event.select.id == "palette":
            self.theme = str(event.value)
        elif event.select.id == "account" and event.value != "loading":
            if self.account_index == int(event.value):
                return
            self.account_index = int(event.value)
            self.sync_metrics()
        elif event.select.id == "metric":
            if self.metric == event.value:
                return
            self.metric = str(event.value)
        self.redraw()

    @on(Tabs.TabActivated, "#views")
    def tab_changed(self, event):
        self.view = event.tab.id
        if self.loading and self.view != "accounts":
            self.initial_view_chosen = True
        self.draw_table()

    @on(Button.Pressed)
    def button_pressed(self, event):
        actions = {
            "refresh": self.action_refresh_data,
            "previous": self.action_previous_week,
            "next": self.action_next_week,
            "today": self.action_today,
        }
        if event.button.id in actions:
            actions[event.button.id]()

    def action_refresh_data(self):
        if (
            not self.loading
            and not self.reset_busy
            and not isinstance(self.screen, ResetScreen)
        ):
            self.fetch(True)

    def action_banked(self):
        if not self.check_action("banked", ()):
            return
        row = self.snapshot
        source = next(
            (
                s
                for s in getattr(self.source, "sources", [])
                if isinstance(s, Sub2APISource) and any(row is r for r in s.snapshots)
            ),
            None,
        )

        def confirmed(apply):
            if (
                apply
                and source is not None
                and not self.reset_busy
                and not self.loading
            ):
                self.reset_busy = True
                self.refresh_bindings()
                self.apply_reset(source, row)

        self.push_screen(
            ResetScreen(row, self.source.now, can_apply=source is not None),
            confirmed,
        )

    @work(group="reset")
    async def apply_reset(self, source, row):
        try:
            message = await asyncio.to_thread(source.apply_reset, row)
            self.notify(message, title="Banked reset", timeout=10)
        except Sub2APIError as error:
            self.notify(str(error), severity="warning", timeout=12)
        except Exception:
            self.notify(
                "Check reset inventory before trying again.",
                severity="error",
                timeout=12,
            )
        finally:
            self.reset_busy = False
            if self.is_running:
                self.fetch(True)

    def check_action(self, action, parameters):
        if action == "sort_accounts":
            return bool(self.view == "accounts" and len(self.account_rows) > 1)
        if action == "banked":
            return bool(
                self.snapshots
                and self.account_rows
                and not self.reset_busy
                and not self.loading
                and not isinstance(self.screen, ResetScreen)
                and (self.snapshot.managed or self.snapshot.reset_inventory is not None)
            )
        if action == "refresh_data":
            return not self.reset_busy and not isinstance(self.screen, ResetScreen)
        if action == "acknowledge":
            return (
                True
                if self.view == "alerts" and self.row_metadata and not self.loading
                else False
            )
        return True

    def action_acknowledge(self):
        if self.view == "alerts" and self.row_metadata and not self.loading:
            event = self.row_metadata[self.query_one("#table", DataTable).cursor_row]
            try:
                self.source.journal.acknowledge(event["id"])
                self.draw_table()
            except OSError:
                self.notify("Could not record acknowledgement", severity="error")

    def action_inspect(self):
        self.whole_day = False
        if self.view == "accounts" or self.focused is self.query_one("#live-accounts"):
            if not self.account_rows:
                return
            self.initial_view_chosen = True
            self.action_view("calendar")
            return
        if self.view == "history" and self.row_metadata:
            self.selected_date = self.row_metadata[
                self.query_one("#table", DataTable).cursor_row
            ]
            self.week = self.selected_date - timedelta(
                days=self.selected_date.weekday()
            )
        if self.view in ("calendar", "history"):
            self.view = "day"
            self.draw_table()

    def action_back(self):
        if self.view == "accounts":
            self.query_one("#filter", Input).value = ""
            self.query_one("#filter").display = False
            self.query_one(
                "#live-accounts" if self.view == "accounts" else "#table", DataTable
            ).focus()
        else:
            self.action_view(
                "accounts"
                if self.view == "calendar" and len(self.snapshots) > 1
                else "calendar"
            )

    def action_filter_accounts(self):
        if self.view == "accounts":
            self.query_one("#filter").display = True
            self.query_one("#filter", Input).focus()

    def action_sort_accounts(self):
        orders = ("Source", "Next reset", "Banked expiry")
        self.account_order = orders[
            (orders.index(self.account_order) + 1) % len(orders)
        ]
        self.redraw()
        table = self.query_one("#live-accounts", DataTable)
        table.move_cursor(row=table.cursor_row, animate=False, scroll=True)

    @on(Input.Changed, "#filter")
    def filter_changed(self, event):
        self.account_filter = event.value
        if self.view == "accounts":
            self.draw_table()

    @on(Input.Submitted, "#filter")
    def filter_submitted(self):
        self.query_one(
            "#live-accounts" if self.view == "accounts" else "#table", DataTable
        ).focus()

    def action_view(self, view):
        self.initial_view_chosen = True
        self.whole_day = False
        self.view = view
        self.query_one("#views", Tabs).active = view
        self.draw_table()
        self.query_one(
            "#live-accounts" if self.view == "accounts" else "#table", DataTable
        ).focus()

    def shift_week(self, delta):
        self.week += timedelta(days=delta)
        self.selected_date += timedelta(days=delta)
        self.view = "calendar"
        self.query_one("#views", Tabs).active = "calendar"
        self.draw_table()

    def pan_calendar(self, days):
        now = clock.monotonic()
        previous, self.last_pan = self.last_pan, now
        if now - previous >= 0.3:
            self.shift_week(days)

    def action_cycle_view(self, step):
        views = ("accounts", "calendar", "history", "alerts")
        current = "calendar" if self.view == "day" else self.view
        self.action_view(views[(views.index(current) + step) % len(views)])

    def action_previous_week(self):
        self.shift_week(-7)

    def action_next_week(self):
        self.shift_week(7)

    def action_today(self):
        self.selected_date = self.source.now.date()
        self.week = self.selected_date - timedelta(days=self.selected_date.weekday())
        self.band = self.source.now.hour // BAND_HOURS
        self.action_view("calendar")

    def action_account(self):
        if self.account_rows:
            current = self.account_rows.index(self.snapshot.identity)
            next_id = self.account_rows[(current + 1) % len(self.account_rows)]
            self.query_one("#account", Select).value = str(
                next(
                    i for i, row in enumerate(self.snapshots) if row.identity == next_id
                )
            )

    def action_metric(self):
        if self.snapshots:
            keys = [m.key for m in self.snapshot.meters if m.key != "session"]
            if keys:
                self.query_one("#metric", Select).value = keys[
                    (keys.index(self.metric) + 1) % len(keys)
                ]

    def action_scenario(self):
        if self.source.demo and not self.loading:
            self.source = DemoSource(
                SCENARIOS[(SCENARIOS.index(self.source.scenario) + 1) % len(SCENARIOS)]
            )
            self.fetch()

    def action_theme_mode(self):
        themes = list(THEMES.values())
        self.query_one("#palette", Select).value = themes[
            (themes.index(self.theme) + 1) % len(themes)
        ]
