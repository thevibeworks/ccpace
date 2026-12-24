"""The watch loop: what it draws, when it wakes, how it ends."""

from datetime import datetime, timedelta, timezone

import pytest

from conftest import cc


def usage(
    *,
    five: int = 20,
    seven: int = 40,
    scoped: int | None = None,
    extra: bool = False,
) -> dict:
    reset_5h = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    reset_7d = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
    limits = []
    if scoped is not None:
        limits.append(
            {
                "kind": "weekly_scoped",
                "percent": scoped,
                "resets_at": reset_7d,
                "scope": {"model": {"display_name": "Fable"}},
            }
        )
    return {
        "five_hour": {"utilization": five, "resets_at": reset_5h},
        "seven_day": {"utilization": seven, "resets_at": reset_7d},
        "limits": limits,
        "extra_usage": {"is_enabled": extra},
    }


def test_only_an_unpaid_weekly_wall_is_terminal():
    assert not cc.account_is_terminal(usage(five=100, seven=53))
    assert not cc.account_is_terminal(usage(seven=53, scoped=100))
    assert cc.account_is_terminal(usage(seven=100))
    assert not cc.account_is_terminal(usage(seven=100, extra=True))


def test_watch_draws_codex_accounts_without_claude(monkeypatch, capsys):
    """A Codex-only watch draws its blocks and never takes the all-failed
    path; with no Claude account Claude Code's files are not opened."""
    from ccpace_calendar import Meter, Snapshot

    now = datetime.now(timezone.utc)
    ok = Snapshot(
        "work", "codex-a", "pro", {}, now.timestamp(), provider="codex",
        limits=[Meter("session", "5h", 31, now.timestamp() + 3600, cc.WINDOW_5H_SEC)],
    )
    failed = Snapshot(
        "team", "", "", {}, 0, error="Sign in again", provider="codex", limits=[]
    )

    class Source:
        def __init__(self, snapshot):
            self.snapshot = snapshot

        def load(self, force=False):
            return [self.snapshot]

    def no_state():
        raise AssertionError("Claude Code's state read for no Claude account")

    sleeps = []
    monkeypatch.setattr(cc.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cc.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(cc, "claude_state", no_state)
    monkeypatch.setattr(
        cc, "countdown_sleep", lambda secs, *a, **k: sleeps.append(secs) or "quit"
    )
    code = cc.info_usage_watch(
        [], 80, 900, None, no_log=True, codex_sources=[Source(ok), Source(failed)]
    )
    out = capsys.readouterr().out
    assert code == cc.EXIT_OK
    assert "watching 2 account(s)" in out and "[codex pro]" in out
    assert "Failed: codex team" in out and "All accounts failed" not in out
    assert "Monitoring stopped." in out
    assert sleeps and sleeps[0] <= 3600 + cc.RESET_POLL_GRACE  # wakes at the reset


def test_watch_without_a_terminal_on_stdin_is_refused(monkeypatch, capsys):
    """The key poll is the loop's 1 s sleep; with stdin from a pipe or
    /dev/null it returns at once and the loop would spin, so refuse."""
    monkeypatch.setattr(cc.sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(cc.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(
        cc, "countdown_sleep", lambda *a, **k: pytest.fail("watch loop started")
    )
    assert cc.info_usage_watch([], 80, 900, None, no_log=True) == cc.EXIT_USAGE
    assert "watching" not in capsys.readouterr().out


def test_sigterm_unwinds_so_the_terminal_is_restored(store, monkeypatch, capsys):
    """The default SIGTERM kills mid key-poll and leaves the tty in cbreak
    with echo off; an exit exception runs check_keypress's finally."""
    import signal

    installed = {}
    monkeypatch.setattr(
        cc.signal, "signal", lambda sig, handler: installed.__setitem__(sig, handler)
    )
    assert cc.main(["--demo"]) == cc.EXIT_OK
    capsys.readouterr()
    with pytest.raises(SystemExit) as stop:
        installed[signal.SIGTERM](signal.SIGTERM, None)
    assert stop.value.code == 128 + signal.SIGTERM
