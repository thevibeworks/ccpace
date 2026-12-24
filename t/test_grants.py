"""Limit-reset grants: read, never redeemed, and never allowed to lapse unseen.

The payload's `cedar_ember` section lists the resets claude.ai hands out
("Free limit reset", model-launch resets). Each has an end date. One that
ends unused is gone, and before this file the only place to see it was the
claude.ai settings page. These tests pin what ccpace says about grants,
where it says it, and that the opt-in query can never cost the numbers.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from conftest import cc

HOUR = 3600
DAY = 86400


def grant(now, gid, ends_in, *, clears=("five_hour", "seven_day"), left=1, **kw):
    g = {
        "id": gid,
        "label": gid,
        "resets_total": left,
        "resets_left": left,
        "starts_at": (now - timedelta(days=10)).isoformat(),
        "ends_at": (now + timedelta(seconds=ends_in)).isoformat(),
        "clears": list(clears),
        "paused": False,
        "usable_now": True,
        "percent_used": {"five_hour": 0, "seven_day": 24, "seven_day_overage_included": 13},
    }
    g.update(kw)
    return g


def payload(now, grants, *, seven=24, seven_in=5 * DAY, cooldown=None, extra=False):
    return {
        "five_hour": {"utilization": 0, "resets_at": None},
        "seven_day": {
            "utilization": seven,
            "resets_at": (now + timedelta(seconds=seven_in)).isoformat(),
        },
        "extra_usage": {"is_enabled": extra},
        "limits": [
            {
                "kind": "weekly_scoped",
                "percent": 13,
                "resets_at": (now + timedelta(seconds=seven_in)).isoformat(),
                "scope": {"model": {"id": None, "display_name": "Fable"}},
            }
        ],
        "cedar_ember": {"grants": grants, "cooldown_until": cooldown},
    }


FULL = ("five_hour", "seven_day", "seven_day_overage_included")
SCOPED = ("five_hour", "seven_day_overage_included")


def advice(data, now, projection=None):
    return cc.build_advice(data, cc.analyze_windows(data, now), None, projection, now, None)


def warns(lines):
    return [msg for level, msg in lines if level == "warn"]


@pytest.fixture
def now(utc_tz):
    return datetime(2026, 12, 11, 1, 15, tzinfo=timezone.utc)


# --- which grants count -----------------------------------------------------

def test_only_spendable_grants_are_live(now):
    data = payload(
        now,
        [
            grant(now, "later", 30 * DAY),
            grant(now, "soon", 2 * DAY),
            grant(now, "spent", 3 * DAY, left=0),
            grant(now, "paused", 3 * DAY, paused=True),
            grant(now, "ended", -HOUR),
            grant(now, "future", 3 * DAY, starts_at=(now + timedelta(days=1)).isoformat()),
        ],
    )
    assert [g["id"] for g in cc.live_grants(data, now)] == ["soon", "later"]


def test_absent_or_null_section_is_no_grants(now):
    assert cc.live_grants({}, now) == []
    assert cc.live_grants({"cedar_ember": None}, now) == []


def test_scoped_key_reads_as_the_one_scoped_model(now):
    data = payload(now, [])
    assert cc.scoped_pool_name(data) == "fable"
    data["limits"].append({"kind": "weekly_scoped", "scope": {"model": {"display_name": "Opus"}}})
    assert cc.scoped_pool_name(data) == "scoped"


# --- the wall ---------------------------------------------------------------

def test_a_grant_that_outlives_the_wall_replaces_the_hard_stop(now):
    data = payload(now, [grant(now, "free", 4 * DAY, clears=FULL)])
    dry = now + timedelta(days=2)
    tail = cc.seven_wall_tail(data, cc.live_grants(data, now), dry, now)
    assert tail.startswith("; a limit reset clears it (1 left, until ")
    assert "hard stop" not in tail


def test_a_grant_that_ends_before_the_wall_is_named_not_counted(now):
    data = payload(now, [grant(now, "free", DAY, clears=FULL)])
    dry = now + timedelta(days=2)
    tail = cc.seven_wall_tail(data, cc.live_grants(data, now), dry, now)
    assert tail.startswith("; then hard stop until reset")
    assert "limit reset ends" in tail and "before the wall" in tail


def test_scoped_grants_never_claim_the_weekly_wall(now):
    data = payload(now, [grant(now, "fable", 60 * DAY, clears=SCOPED, left=3)])
    dry = now + timedelta(days=2)
    tail = cc.seven_wall_tail(data, cc.live_grants(data, now), dry, now)
    assert tail == "; then hard stop until reset"


def test_no_grants_keeps_the_old_sentence(now):
    assert cc.seven_wall_tail({}, [], now + timedelta(days=1), now) == "; then hard stop until reset"
    paid = {"extra_usage": {"is_enabled": True}}
    assert cc.seven_wall_tail(paid, [], now + timedelta(days=1), now) == "; then extra usage billing"


def test_the_narrowest_grant_is_the_one_to_spend(now):
    """Fable capped: the Fable-only grant goes first, because the full one is
    also worth a 7d wall later in the week."""
    grants = cc.live_grants(
        payload(now, [grant(now, "free", 2 * DAY, clears=FULL), grant(now, "fable", 60 * DAY, clears=SCOPED)]),
        now,
    )
    picks = cc.grant_for_wall(grants, "seven_day_overage_included", now)
    assert [g["id"] for g in picks] == ["fable", "free"]


def test_dry_projection_row_carries_the_grant(now):
    data = payload(now, [grant(now, "free", 4 * DAY, clears=FULL)], seven=60, seven_in=3 * DAY)
    rows = warns(advice(data, now, projection=(100.0, now + timedelta(days=2))))
    assert any(r.startswith("7d dry ~") and "a limit reset clears it" in r for r in rows)


def test_capped_week_names_a_usable_grant(now):
    data = payload(now, [grant(now, "free", 4 * DAY, clears=FULL)], seven=100, seven_in=3 * DAY)
    rows = warns(advice(data, now))
    assert any(r.startswith("7d capped") and "a limit reset clears it now" in r for r in rows)


def test_cooldown_or_server_veto_keeps_the_offer_back(now):
    later = (now + timedelta(hours=6)).isoformat()
    for data in (
        payload(now, [grant(now, "free", 4 * DAY, clears=FULL)], seven=100, cooldown=later),
        payload(now, [grant(now, "free", 4 * DAY, clears=FULL, usable_now=False)], seven=100),
    ):
        assert not any("clears it now" in r for r in warns(advice(data, now)))


def test_a_spent_5h_window_is_never_worth_a_reset(now):
    data = payload(now, [grant(now, "free", 4 * DAY, clears=FULL)])
    data["five_hour"] = {"utilization": 100, "resets_at": (now + timedelta(hours=2)).isoformat()}
    rows = warns(advice(data, now))
    assert any(r.startswith("5h capped") for r in rows)
    assert not any(r.startswith("5h capped") and "limit reset" in r for r in rows)


# --- expiry -----------------------------------------------------------------

def test_a_grant_inside_two_days_of_its_end_is_a_warn_row(now):
    data = payload(now, [grant(now, "free", 23 * HOUR, clears=FULL)], seven_in=34 * HOUR)
    rows = warns(advice(data, now))
    row = next(r for r in rows if r.startswith("limit reset expires"))
    assert "unused, 11h 0m before 7d reset" in row
    assert "clears 7d 24%, fable 13%" in row and "5h 0%" not in row
    assert row.endswith("claude.ai/settings/usage")


def test_a_distant_grant_is_a_quiet_summary(now):
    data = payload(
        now,
        [grant(now, "free", 4 * DAY, clears=FULL), grant(now, "fable", 88 * DAY, clears=SCOPED, left=3)],
    )
    lines = advice(data, now)
    assert not any(r.startswith("limit reset expires") for r in warns(lines))
    summary = next(msg for level, msg in lines if msg.startswith("resets:"))
    assert summary.startswith(("resets: 7d x1 until ", "resets: 7d ×1 until "))
    assert "fable" in summary and "3 until Mar 9" in summary


def test_the_expiring_grant_is_not_printed_twice(now):
    data = payload(
        now,
        [grant(now, "free", 23 * HOUR, clears=FULL), grant(now, "fable", 88 * DAY, clears=SCOPED, left=3)],
    )
    summary = next(msg for _, msg in advice(data, now) if msg.startswith("resets:"))
    assert "7d" not in summary and "fable" in summary


def test_a_grant_keeps_a_capped_week_out_of_the_frozen_cache(now):
    capped = payload(now, [], seven=100)
    assert cc.account_is_terminal(capped)
    real_now = datetime.now(timezone.utc)
    with_grant = payload(real_now, [grant(real_now, "free", 4 * DAY, clears=FULL)], seven=100)
    assert not cc.account_is_terminal(with_grant)


# --- notifications ----------------------------------------------------------

def test_expiry_notifies_once_per_stage(monkeypatch):
    real_now = datetime.now(timezone.utc)
    sent = []
    monkeypatch.setattr(cc, "send_notification", lambda e, a, p, n: sent.append((e, a, p)))
    armed: dict = {}

    far = payload(real_now, [grant(real_now, "free", 3 * DAY, clears=FULL)])
    cc.handle_grant_notifications("work.credentials.json", far, armed, None)
    assert sent == []

    near = payload(real_now, [grant(real_now, "free", 30 * HOUR, clears=FULL)])
    cc.handle_grant_notifications("work.credentials.json", near, armed, None)
    cc.handle_grant_notifications("work.credentials.json", near, armed, None)
    assert [(e, a, p["stage"]) for e, a, p in sent] == [("grant", "work", "warn")]

    close = payload(real_now, [grant(real_now, "free", 2 * HOUR, clears=FULL)])
    cc.handle_grant_notifications("work.credentials.json", close, armed, None)
    assert [p["stage"] for _, _, p in sent] == ["warn", "urgent"]

    event, account, data = sent[-1]
    message = cc.format_notification_message(event, account, data)
    assert message.startswith("work: limit reset expires ") and "unused" in message
    assert "clears 7d 24%" in message
    assert cc.notification_event_id(event, account, data).endswith(":free:urgent")


def test_the_calendar_gets_claude_grants_in_the_banked_reset_shape(now):
    data = payload(
        now,
        [grant(now, "free", 2 * DAY, clears=FULL), grant(now, "fable", 88 * DAY, clears=SCOPED, left=3)],
    )
    inventory = cc.grant_inventory(data, now)
    assert inventory["available_count"] == 4
    assert inventory["credits"][0]["expires_at"] == data["cedar_ember"]["grants"][0]["ends_at"]
    assert cc.grant_inventory({"cedar_ember": None}, now) is None
