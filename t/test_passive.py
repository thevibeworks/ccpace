"""Claude usage without a request: what Claude Code left on disk, and nothing else."""

import ast
import json
import os
import subprocess
import time
from datetime import datetime, timedelta, timezone

import pytest

from conftest import ROOT, cc

ME, OTHER = "acct-me", "acct-other"
MODULES = ("ccpace.py", "ccpace_calendar.py", "ccpace_providers.py", "ccpace_sub2api.py", "ccpace_tui.py")


def iso(seconds: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


def reading(ago: float, seven: int, fable: int, uuid: str = ME) -> dict:
    """`cachedUsageUtilization`, as Claude Code 2.1.357 keeps it."""
    week = iso(3 * 86400)
    return {
        "accountUuid": uuid,
        "fetchedAtMs": int((time.time() - ago) * 1000),
        "utilization": {
            "five_hour": None,
            "seven_day": {"utilization": seven, "utilization_precise": seven - 0.4, "resets_at": week},
            "limits": [
                {"kind": "weekly_all", "percent": seven, "percent_precise": seven - 0.4, "resets_at": week, "scope": None},
                {"kind": "weekly_scoped", "percent": fable, "resets_at": week,
                 "scope": {"model": {"id": None, "display_name": "Fable"}}},
            ],
            "extra_usage": {"is_enabled": False},
        },
    }


@pytest.fixture
def home(store, monkeypatch):
    """A signed-in machine: Claude Code's files, and an empty shared store."""
    claude = store / "claude"
    claude.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.setenv("CCPACE_DATA_DIR", str(claude / "statusline"))

    class Home:
        credentials = claude / ".credentials.json"
        data = claude / "statusline"

        def sign_in(self, uuid=ME, path=None):
            (path or self.credentials).write_text(json.dumps({"claudeAiOauth": {
                "accessToken": "tok-secret", "refreshToken": "ref-secret", "expiresAt": 1000,
                "accountUuid": uuid, "subscriptionType": "max", "rateLimitTier": "default_claude_max_20x"}}))

        def state(self, record=None, uuid=ME):
            (claude / ".claude.json").write_text(json.dumps({
                "oauthAccount": {"accountUuid": uuid, "emailAddress": "who@example.invalid",
                                 "organizationType": "claude_max", "subscriptionCreatedAt": "2026-01-02T03:04:05Z"},
                **({"cachedUsageUtilization": record} if record else {})}))

        def cache(self, where="", **values):
            path = self.data / where / "usage.cache"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(values))
            return path

        def login(self):
            return cc.claude_logins(None, False)[0]

        def usage(self):
            state = cc.claude_state()
            return cc.claude_usage(self.login(), state, cc.claude_profile(self.login(), state))

        def rows(self):
            path = self.data / "usage.jsonl"
            return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    home = Home()
    home.sign_in()
    home.state()
    return home


def test_no_claude_endpoint_token_or_borrowed_identity_in_the_code():
    for name in MODULES:
        strings = [
            node.value for node in ast.walk(ast.parse((ROOT / name).read_text()))
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        ]
        for text in strings:
            for banned in ("api.anthropic.com", "platform.claude.com", "claude-cli/", "oauth-2025",
                           "refreshToken", "accessToken", "9d1c250a", "find-generic-password"):
                assert banned not in text, f"{name}: {banned}"


def test_a_glance_makes_no_request_and_leaves_the_login_alone(home, monkeypatch, capsys):
    home.state(reading(60, 40, 22))
    before = home.credentials.read_bytes(), home.credentials.stat().st_mtime_ns
    monkeypatch.setattr(cc.httpx, "get", lambda *a, **k: pytest.fail("a request"))
    monkeypatch.setattr(cc.httpx, "post", lambda *a, **k: pytest.fail("a request"))
    monkeypatch.setattr(cc.subprocess, "run", lambda *a, **k: pytest.fail("a subprocess"))
    assert cc.main(["--provider", "claude"]) == cc.EXIT_OK
    out = capsys.readouterr().out
    assert "7d     40%" in out and "fable  22%" in out
    assert (home.credentials.read_bytes(), home.credentials.stat().st_mtime_ns) == before
    stored = "".join(p.read_text() for p in home.data.rglob("*") if p.is_file())
    assert "tok-secret" not in stored and "ref-secret" not in stored


def test_claude_codes_reading_is_adopted_once_and_dated_when_it_was_taken(home):
    home.state(reading(120, 40, 22))
    data = home.usage()
    assert (data["seven_day"]["utilization"], data["source"], data["account_uuid"]) == (40, "claude-code", ME)
    assert "_stale" not in data
    home.usage()
    rows = home.rows()
    assert len(rows) == 1 and 119 <= time.time() - rows[0]["timestamp"] <= 125
    assert rows[0]["user"]["uuid"] == ME and rows[0]["source"].startswith("ccpace/")


def test_a_newer_live_window_stands_and_the_scoped_limit_still_arrives(home):
    week, five = iso(3 * 86400), iso(7200)
    home.cache(fetched_at=time.time() - 30, source="stdin", account_uuid=ME,
               five_hour={"utilization": 9, "resets_at": five}, seven_day={"utilization": 43, "resets_at": week})
    home.state(reading(120, 40, 22))
    data = home.usage()
    assert (data["five_hour"]["utilization"], data["seven_day"]["utilization"]) == (9, 43)
    assert [row["percent"] for row in data["limits"]] == [43, 22]
    assert "percent_precise" not in data["limits"][0]
    assert 119 <= time.time() - data["detail_at"] <= 125


def test_another_accounts_files_are_never_ours(home):
    """deva mounts one account's credentials over a home other accounts share."""
    home.state(reading(60, 88, 99, uuid=OTHER), uuid=OTHER)
    home.cache(fetched_at=time.time(), account_uuid=OTHER, seven_day={"utilization": 88, "resets_at": iso(9999)})
    assert home.usage() is None
    profile = json.loads((home.data / "profile.cache").read_text())
    assert profile["account"]["uuid"] == ME and "email" not in profile["account"]
    assert cc.get_account_tier_label(profile) == "max20x"


def test_the_newest_reading_wins_wherever_a_session_left_it(home):
    week = iso(3 * 86400)
    home.cache(fetched_at=time.time() - 9000, account_uuid=ME, seven_day={"utilization": 20, "resets_at": week})
    home.cache("accounts/box", fetched_at=time.time() - 50, account_uuid=ME, seven_day={"utilization": 31, "resets_at": week})
    home.cache("accounts/them", fetched_at=time.time(), account_uuid=OTHER, seven_day={"utilization": 99, "resets_at": week})
    home.data.joinpath("accounts/box/usage.jsonl").touch()
    home.data.joinpath("accounts/them/usage.jsonl").touch()
    assert home.usage()["seven_day"]["utilization"] == 31


def test_an_old_reading_says_so_and_an_ended_window_reads_empty(home, capsys):
    home.cache(fetched_at=time.time() - 7300, detail_at=time.time() - 200000, account_uuid=ME,
               five_hour={"utilization": 87, "resets_at": iso(-60)}, seven_day={"utilization": 34, "resets_at": iso(86400)},
               limits=[{"kind": "weekly_scoped", "percent": 41, "resets_at": iso(86400), "scope": {"model": {"display_name": "Fable"}}},
                       {"kind": "weekly_scoped", "percent": 70, "resets_at": iso(-60), "scope": {"model": {"display_name": "Opus"}}}])
    assert cc.main(["--provider", "claude"]) == cc.EXIT_OK
    out = capsys.readouterr().out
    assert "(idle 2h 1m)" in out and "87%" not in out
    fable = next(line for line in out.splitlines() if line.startswith("fable"))
    assert fable.endswith("~2d 7h")
    assert "opus" not in out


def test_no_advice_compares_a_live_week_with_an_old_model_limit(home, monkeypatch):
    seen = []
    monkeypatch.setattr(cc, "build_advice", lambda data, windows, *a: seen.append([w["name"] for w in windows]) or [])
    for ago in (60, 7200):
        row = {"kind": "weekly_scoped", "percent": 41, "resets_at": iso(86400), "scope": {"model": {"display_name": "Fable"}}}
        cc.format_usage_display({"detail_at": time.time() - ago, "fetched_at": time.time(), "limits": [row],
                                 "seven_day": {"utilization": 80, "resets_at": iso(86400)}})
    assert seen == [["7d", "Fable"], ["7d"]]


def test_no_log_writes_nothing(home):
    home.state(reading(60, 40, 22))
    assert cc.main(["--provider", "claude", "--no-log"]) == cc.EXIT_OK
    assert not home.data.exists() or not list(home.data.rglob("*.*"))


def test_a_signed_in_account_with_no_reading_says_what_to_do(home, caplog):
    assert cc.main(["--provider", "claude"]) == cc.EXIT_RUNTIME
    assert "run /usage in Claude Code" in caplog.text


@pytest.mark.parametrize("junk", ["", "{", "[]", '{"cachedUsageUtilization": 3}', '{"oauthAccount": null}'])
def test_a_half_written_state_file_is_no_state(home, junk):
    (home.credentials.parent / ".claude.json").write_text(junk)
    assert home.usage() is None


def test_the_statusline_and_ccpace_read_one_store_the_same_way(home, tmp_path):
    """The other writer's rules, run for real. CI checks the statusline out."""
    script = os.environ.get("CCPACE_STATUSLINE")
    if not script:
        pytest.skip("set CCPACE_STATUSLINE to a statusline.sh to check parity")
    home.state(reading(120, 40, 22))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("DEVA_", "ANTHROPIC_", "STATUSLINE_"))}
    env |= {"HOME": str(tmp_path / "h"), "CLAUDE_CONFIG_DIR": str(home.credentials.parent), "CLAUDE_DATA_DIR": str(tmp_path / "sl")}
    (tmp_path / "h/.claude").mkdir(parents=True)
    (tmp_path / "h/.claude/.credentials.json").write_text(home.credentials.read_text())
    subprocess.run(["bash", script], input='{"session_id":"s","model":{"id":"m"},"cwd":"/"}', text=True, env=env, check=True, capture_output=True)
    for _ in range(100):
        if (tmp_path / "sl/prune.stamp").exists():
            break
        time.sleep(0.1)
    theirs, ours = json.loads((tmp_path / "sl/usage.cache").read_text()), home.usage()
    assert {k: v for k, v in ours.items() if not k.startswith("_")} == theirs
    profile = json.loads((tmp_path / "sl/profile.cache").read_text())
    assert json.loads((home.data / "profile.cache").read_text()) == profile


def test_each_window_keeps_its_own_latest_reading(home, capsys):
    """Whole sessions report no 5h: their responses must not date an old one."""
    five, week = iso(7200), iso(3 * 86400)
    home.cache(fetched_at=time.time() - 5, five_at=time.time() - 10200, seven_at=time.time() - 5, account_uuid=ME,
               five_hour={"utilization": 20, "resets_at": five}, seven_day={"utilization": 41, "resets_at": week})
    assert cc.main(["--provider", "claude", "--no-log"]) == cc.EXIT_OK
    rows = capsys.readouterr().out.splitlines()
    assert next(r for r in rows if r.startswith("5h")).endswith("~2h 50m")
    assert "~" not in next(r for r in rows if r.startswith("7d"))
    record = reading(20, 39, 22)
    record["utilization"]["five_hour"] = {"utilization": 85, "resets_at": five}
    home.state(record)
    data = home.usage()
    assert (data["five_hour"]["utilization"], data["seven_day"]["utilization"]) == (85, 41)


def test_a_login_that_changes_hands_takes_no_numbers_with_it(home):
    home.state(reading(60, 90, 97))
    home.usage()
    (home.data / "forecast.cache").write_text('{"computed_at": 1}')
    home.credentials.unlink()  # macOS: only .claude.json says who
    home.state(uuid=OTHER)
    assert home.login().uuid == OTHER
    assert home.usage() is None
    assert not (home.data / "forecast.cache").exists() and not (home.data / "usage.cache").exists()
    assert home.rows()[0]["user"]["uuid"] == ME  # history keeps its owner


def test_looking_at_another_file_never_touches_the_default_accounts_store(home, tmp_path, capsys):
    """Every `.credentials.json` maps to the store root by name."""
    home.state(reading(60, 40, 22))
    home.usage()
    (home.data / "forecast.cache").write_text(json.dumps({"computed_at": 1, "corpus": {"uuid": ME}}))
    before = {p.name: p.read_bytes() for p in home.data.iterdir() if p.is_file()}
    other = tmp_path / "other" / ".credentials.json"
    other.parent.mkdir()
    for uuid in (OTHER, None):  # None: a file that does not name its account
        home.sign_in(uuid, other)
        cc.main(["-f", str(other), "--once"])
        assert "40%" not in capsys.readouterr().out  # nor are its numbers borrowed
        cc.main(["-f", str(other), "--json"])
        capsys.readouterr()
        assert {p.name: p.read_bytes() for p in home.data.iterdir() if p.is_file()} == before
    # the default file by another spelling is still the live login
    home.sign_in(OTHER)
    home.state(uuid=OTHER)
    same = home.credentials.parent / ".." / home.credentials.parent.name / ".credentials.json"
    assert cc.may_write(cc.read_claude_login(same), OTHER)


def test_two_files_of_one_name_do_not_evict_each_other(home, tmp_path):
    logins = []
    for folder, uuid in (("a", ME), ("b", OTHER)):
        path = tmp_path / folder / "work.credentials.json"
        path.parent.mkdir()
        home.sign_in(uuid, path)
        logins.append(cc.read_claude_login(path))
    for _ in range(2):  # a --watch cycle
        for login in logins:
            assert cc.claude_profile(login, cc.claude_state())["account"]["uuid"] == login.uuid
    owner = json.loads((home.data / "accounts" / "work" / "profile.cache").read_text())
    assert owner["account"]["uuid"] == ME


def test_a_week_with_no_5h_reported_is_still_in_the_ledger(home):
    """The statusline leaves `five_hour` out when stdin did: "not reported"."""
    week = iso(3 * 86400)
    rows = [{"type": "usage", "timestamp": int(time.time()) - h * 3600, "user": {"uuid": ME},
             "seven_day": {"utilization": 90 - h, "resets_at": week}} for h in range(60, 0, -5)]
    log = home.data / "usage.jsonl"
    home.data.mkdir(parents=True, exist_ok=True)
    log.write_text("".join(json.dumps(row) + "\n" for row in rows))
    absent = cc.load_usage_samples([log])
    log.write_text("".join(json.dumps(row | {"five_hour": None}) + "\n" for row in rows))
    os.utime(log, (1, 1))
    assert len(absent) == len(rows) and absent == cc.load_usage_samples([log])


def test_a_cache_from_before_v3_belongs_to_the_profile_beside_it(home):
    home.cache(fetched_at=time.time(), seven_day={"utilization": 77, "resets_at": iso(9999)})
    (home.data / "profile.cache").write_text(json.dumps({"account": {"uuid": OTHER}, "organization": {}}))
    assert home.usage() is None


def test_a_tagged_login_with_no_uuid_never_borrows_a_siblings_name(home, monkeypatch):
    home.sign_in(uuid=None)
    home.state(reading(60, 85, 91, uuid=OTHER), uuid=OTHER)
    monkeypatch.setenv("STATUSLINE_ACCOUNT", "work")
    assert home.login().uuid == "" and home.usage() is None
    monkeypatch.delenv("STATUSLINE_ACCOUNT")
    assert home.login().uuid == OTHER  # one home, one account


@pytest.mark.parametrize("bad", [
    {"fetched_at": None}, {"fetched_at": float("nan")}, {"fetched_at": "x"}, {"detail_at": None}, {"five_at": [1]},
    {"five_hour": "x"}, {"five_hour": {"utilization": "9"}}, {"seven_day": []}, {"limits": {"a": 1}}, {"extra_usage": 3},
    {"seven_day": {"utilization": 40, "resets_at": "2026-12-30T00:00:00"}}, {"seven_day": {"utilization": 40, "resets_at": 5}},
    {"limits": [None, {"kind": "weekly_scoped", "percent": None}, {"kind": "weekly_scoped", "percent": 3, "scope": "x"}]},
])
def test_no_shape_of_store_or_record_takes_a_view_down(home, bad, capsys):
    from ccpace_calendar import LiveSource

    good = {"fetched_at": time.time() - 60, "account_uuid": ME, "seven_day": {"utilization": 40, "resets_at": iso(86400)},
            "limits": [{"kind": "weekly_scoped", "percent": 3, "resets_at": iso(86400), "scope": {"model": {"display_name": "Fable"}}}]}
    home.cache(**good | bad)
    record = reading(3600, 40, 22)
    record["utilization"] |= {k: v for k, v in bad.items() if not k.endswith("_at")}
    home.state(record)
    assert cc.main(["--provider", "claude", "--no-log"]) == cc.EXIT_OK
    assert LiveSource([home.login()], no_log=True).load()[0].observed > 0


def scoped_snapshot(home, detail_ago, observed_ago=60, fable=30):
    from ccpace_calendar import LiveSource

    week = iso(1.5 * 86400)
    home.cache(fetched_at=time.time() - observed_ago, seven_at=time.time() - observed_ago, detail_at=time.time() - detail_ago,
               account_uuid=ME, seven_day={"utilization": 81, "resets_at": week},
               limits=[{"kind": "weekly_scoped", "percent": fable, "resets_at": week, "scope": {"model": {"display_name": "Fable"}}}])
    source = LiveSource([home.login()], no_log=True, notify=False)
    return source.load()[0], source.now


def test_the_calendar_reasons_only_from_numbers_of_one_age(home):
    from ccpace_calendar import evaluate

    fresh, now = scoped_snapshot(home, 60)
    assert "scoped_surplus" in {c.event for c in evaluate(fresh, now)[0]}
    old, now = scoped_snapshot(home, 2 * 86400)
    conditions, advice = evaluate(old, now)
    assert "scoped_surplus" not in {c.event for c in conditions} and not any("Fable" in a for a in advice)
    # the old number is an observation of two days ago, not of this minute
    (seen,) = [o for o in old.observations if o.meter.key == "weekly_scoped:Fable"]
    assert 2 * 86400 - 5 <= time.time() - seen.at <= 2 * 86400 + 5
    # a wall does not age
    wall, now = scoped_snapshot(home, 2 * 86400, fable=100)
    assert "full" in {c.event for c in evaluate(wall, now)[0]}


def test_an_alert_is_neither_confirmed_nor_cleared_by_another_meter_moving(home):
    from ccpace_calendar import AlertJournal

    def fable(events):
        return [(e["event"], e["data"]["phase"]) for e in events if "Fable" in e["data"]["window"]]

    journal = AlertJournal()
    hot, now = scoped_snapshot(home, 600, fable=95)  # a pace notice takes two readings
    assert fable(journal.update([hot], now)) == []
    for ago in (30, 20, 10):  # the 7d is read again and again; Fable is not
        same, now = scoped_snapshot(home, 600, observed_ago=ago, fable=95)
        same.payload["detail_at"] = hot.payload["detail_at"]
        assert fable(journal.update([same], now)) == []
    again, now = scoped_snapshot(home, 5, observed_ago=5, fable=96)
    assert fable(journal.update([again], now)) == [("pace", "entered")]
    for ago in (4, 3, 2):  # hours later: Fable too old to reason from, not recovered
        later, now = scoped_snapshot(home, 7200, observed_ago=ago, fable=96)
        assert fable(journal.update([later], now)) == []
    assert any("weekly_scoped:Fable" in key for key in journal.state["conditions"])


def test_json_dates_every_limit_and_never_calls_an_ended_one_active(home, capsys):
    home.cache(fetched_at=time.time() - 60, five_at=time.time() - 60, seven_at=time.time() - 60, detail_at=time.time() - 90000,
               account_uuid=ME, five_hour={"utilization": 87, "resets_at": iso(-30)}, seven_day={"utilization": 40, "resets_at": iso(86400)},
               limits=[{"kind": "weekly_scoped", "percent": 30, "resets_at": iso(86400), "scope": {"model": {"display_name": "Fable"}}}])
    assert cc.main(["--provider", "claude", "--json", "--no-log"]) == cc.EXIT_OK
    limits = {row["key"]: row for row in json.loads(capsys.readouterr().out)["accounts"][0]["limits"]}
    assert limits["session"]["state"] == "ended" and limits["weekly_all"]["state"] == "active"
    assert time.time() - limits["weekly_scoped:Fable"]["observed_at"] > 89000


def test_rotation_never_moves_a_new_log_over_the_history(home, monkeypatch):
    log = home.cache().with_name("usage.jsonl")
    monkeypatch.setattr(cc, "USAGE_LOG_MAX_BYTES", 100)
    log.write_text("h" * 200)
    mkdir = cc.Path.mkdir

    def racing(path, *args, **kwargs):  # another writer rotates before our lock
        log.replace(f"{log}.1")
        log.write_text("new")
        mkdir(path, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(cc.Path, "mkdir", racing)
        cc.rotate_usage_log(log)
    assert log.read_text() == "new" and len(cc.Path(f"{log}.1").read_text()) == 200
    log.write_text("h" * 200)
    lock = cc.Path(f"{log}.rotate.lock")
    lock.mkdir()
    os.utime(lock, (1, 1))  # its writer died
    cc.rotate_usage_log(log)
    cc.rotate_usage_log(log)
    assert not log.exists() and not lock.exists()


# --- the last resort -----------------------------------------------------------

@pytest.fixture
def claude_cli(home, monkeypatch):
    """A `claude` that answers /usage the way 2.1.357 does: by updating its own
    state file."""
    calls = []
    answer = {"version": "2.1.357 (Claude Code)", "record": lambda: reading(0, 55, 30), "code": 0}

    def run(command, **kwargs):
        calls.append((command[1:], kwargs))
        if command[1] == "--version":
            return subprocess.CompletedProcess(command, 0, answer["version"], "")
        if record := answer["record"]():
            home.state(record)
        return subprocess.CompletedProcess(command, answer["code"], "[]", "")

    monkeypatch.setattr(cc.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(cc.subprocess, "run", run)
    return calls, answer


def asks(calls):
    return [c for c, _ in calls if c[0] == "-p"]


def test_refresh_has_claude_code_ask_and_reads_its_answer(home, claude_cli, capsys):
    calls, _ = claude_cli
    assert cc.main(["--provider", "claude", "--refresh"]) == cc.EXIT_OK
    assert "7d     55%" in capsys.readouterr().out
    (command,) = asks(calls)
    assert list(command[:2]) == ["-p", "/usage"]
    assert "--no-session-persistence" in command
    assert not any("tok-secret" in str(part) for c, k in calls for part in (c, k))


def test_refresh_is_one_ask_per_account_however_many_want_it(home, claude_cli):
    calls, answer = claude_cli
    assert cc.refresh_through_claude(home.login()) == ""
    assert "again in" in cc.refresh_through_claude(home.login())
    assert len(asks(calls)) == 1
    # a failure keeps the claim: a failing endpoint is the last thing to ask again
    (stamp,) = home.data.glob("refresh-*.stamp")
    assert ME not in stamp.name
    stamp.write_text(str(time.time() - cc.REFRESH_EVERY_SEC - 1))
    answer["record"] = lambda: None
    assert "no new reading" in cc.refresh_through_claude(home.login())
    assert "again in" in cc.refresh_through_claude(home.login())
    assert len(asks(calls)) == 2


def test_one_account_is_one_claim_under_any_name(home, claude_cli, monkeypatch, tmp_path):
    calls, _ = claude_cli
    named = tmp_path / "work.credentials.json"
    home.sign_in(ME, named)
    assert cc.refresh_through_claude(home.login()) == ""
    monkeypatch.setenv("STATUSLINE_ACCOUNT", "box")
    assert "again in" in cc.refresh_through_claude(home.login())
    assert "again in" in cc.refresh_through_claude(cc.read_claude_login(named))
    assert len(asks(calls)) == 1


def test_refresh_never_prompts_a_model_or_asks_for_the_wrong_account(home, claude_cli, tmp_path):
    calls, answer = claude_cli
    answer["version"] = "2.1.200 (Claude Code)"
    assert "needs Claude Code" in cc.refresh_through_claude(home.login())
    other = tmp_path / "other.credentials.json"
    home.sign_in(OTHER, other)
    assert "another account" in cc.refresh_through_claude(cc.read_claude_login(other))
    assert asks(calls) == []


def test_the_refresh_claim_is_exclusive_across_processes(home):
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); import ccpace; "
        "print(ccpace.claim_refresh(sys.argv[2]))"
    )
    procs = [
        subprocess.Popen([cc.sys.executable, "-c", code, str(ROOT), ME], stdout=subprocess.PIPE, text=True)
        for _ in range(8)
    ]
    waits = [int(p.communicate(timeout=60)[0]) for p in procs]
    assert waits.count(0) == 1 and not list(home.data.glob("*.lock"))
