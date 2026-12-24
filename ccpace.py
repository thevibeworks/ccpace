#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["certifi", "httpx[socks]", "textual>=8.2,<9"]
# ///
# Version: 0.11.0
"""
ccpace - Claude and Codex usage bars, calendars, and alerts.
Bare ccpace (or --once) prints every account as bars and exits; --watch
keeps the bars live. --calendar and --accounts open the interactive calendar.
Claude usage comes from what Claude Code already has on this machine: ccpace
makes no request to Anthropic and uses no Claude token. Codex and Sub2API
usage come from their own endpoints.

Auth files are never written. Only a confirmed Sub2API action can spend a
banked reset.

examples:
  %(prog)s                       one glance: every account as bars
  %(prog)s --watch               live bars; r=refresh q=quit
  %(prog)s --calendar            interactive calendar
  %(prog)s --accounts            interactive accounts overview
  %(prog)s --provider sub2api --accounts   managed Codex accounts only
  %(prog)s --sub2api --accounts  include managed Codex accounts alongside local accounts
  %(prog)s --demo                the glance with synthetic accounts, no auth needed
  %(prog)s --calendar --demo     the calendar with synthetic accounts
  %(prog)s --json                structured provider-aware output
  %(prog)s --provider codex --codex-file ~/.codex/auth.work.json
  %(prog)s --refresh             have Claude Code take a fresh reading first
  %(prog)s --raw                 legacy Claude-only usage JSON
  %(prog)s -f ~/.claude/.credentials*.json --watch
  %(prog)s --watch --threshold 90
  %(prog)s --watch --ntfy https://ntfy.sh/mytopic
  %(prog)s --watch --bark https://api.day.app/YOURKEY
  BARK_KEY=... %(prog)s --watch --bark   # bark CLI env (BARK_SERVER/GROUP/ICON)
  CCPACE_TZ=America/New_York,Asia/Tokyo %(prog)s

Bars: █ usage and time both passed, ▓ usage ahead of time (hot), ▒ time
ahead of usage (headroom), ░ untouched. The row under 7d is the week's
ledger, one cell per 5h slot; DESIGN.md has the full grammar.

Calendar clock ticks are local wall time, independent of quota windows.
Blank cells have no measured or forecast value; 0.0 is measured zero.
Use 0/1/2/3 for Accounts/Calendar/History/Alerts, Enter for detail,
Escape to return, and Ctrl+PageUp/PageDown to cycle tabs. Single click
selects; double-click opens detail. Shift+wheel pans the displayed week.
Read the data and provider contracts in docs/data.md.

notifications: system notify is automatic; add channels with flags/env.
  --ntfy URL / CCPACE_NTFY       ntfy topic URL
  --bark [URL] / CCPACE_BARK     bark endpoint (<server>/KEY); bare --bark
                                 uses BARK_KEY on BARK_SERVER (bark CLI env)
  --notifier PATH / CCPACE_NOTIFIER  custom script, JSON on stdin:
    {"id": "...", "event": "threshold|full|delta|pace|reset",
     "account": "...", "data": {...}}
"""

from __future__ import annotations

import argparse
import functools
import glob as globlib
import hashlib
import json
import logging
import os
import platform
import random
import re
import select
import shutil
import signal
import ssl
import subprocess
import sys
import termios
import textwrap
import time
import tty
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal, NamedTuple

import certifi
import httpx

__version__ = "0.11.0"
PROG = "ccpace"
LOGGER = logging.getLogger(PROG)

EXIT_OK = 0
EXIT_RUNTIME = 1
EXIT_USAGE = 2
EXIT_CONFIG = 5
EXIT_INTERRUPT = 130

DEFAULT_WATCH_INTERVAL = 60 * 15
MIN_WATCH_INTERVAL = 60
WATCH_JITTER_FRAC = 0.10
DEFAULT_WATCH_THRESHOLD = 80
WAIT_MODE_CHECK_INTERVAL = 60
# How often the live views read what Claude Code left on disk. Local files, so
# the only cost is parsing the day's log again.
LOCAL_READ_SEC = 60
AGE_MARK_SEC = 1800  # past this a reading says how old it is
# Each number has its own clock: per-model limits move only when someone runs
# /usage, and whole sessions report no 5h. Past this, no advice is built by
# comparing one with the live 7d (the statusline's rule too).
ADVICE_MAX_AGE_SEC = 3600
NO_READING = "no usage recorded yet: run /usage in Claude Code, or ccpace --refresh"
RESET_POLL_GRACE = 5  # seconds past a window reset before the boundary re-poll fires
FORECAST_REBUILD_SEC = 3600
# forecast.cache is a SHARED derived cache in statusline's store, and the
# schema is the version of the MODEL, not of the file (see
# claude-code-statusline docs/api/state-dir.md, "The co-writer contract"):
#   2  envelope burn + the full key set (pct_per_window, scoped_*, cost)
# The rule cuts both ways. Reading, freshness is necessary and not
# sufficient: a cache whose schema is missing or lower gets rebuilt, however
# recently it was written. Writing, we merge into whatever is already there
# and never truncate keys we do not compute — for months this file rebuilt
# only the five fields it knew, which silently dropped statusline's exchange
# rate, its per-model profile and its price join every time ccpace ran.
FORECAST_SCHEMA = 2
# The walk's own floor, and statusline's: below two weeks a weekday profile
# is one observation per day and the projection swings with it. Both surfaces
# wait for the same evidence or they disagree about whether a forecast exists.
FORECAST_MIN_DAYS = 14
FORECAST_HALF_LIFE_DAYS = 14.0
# Burn is the rise of a monotone envelope, never the sum of raw positive
# deltas. An idle session reports the numbers it last saw, so a dip is almost
# always stale rather than refunded — summing deltas credits the fall and
# then the re-climb, counting the same burn twice. A real reset looks
# different: it sticks (>= CONFIRM samples) and it is deep (>= DROP points).
# Both signals, or the envelope holds.
FORECAST_RESET_CONFIRM = 2
FORECAST_RESET_DROP = 15
# hour_profile: 24 burn MULTIPLIERS by local hour, mean 1.0, published into
# the same shared cache. Claude Code can work around the clock; the human
# cannot, and a walk that burns flat through the night puts the dry-out at
# 03:00 — a false alarm at 11pm and a missed warning at 09:00. The floor is
# the hedge for the occasional overnight autonomous run: a rest hour projects
# a tenth of a uniform hour, never zero. REST_MULT_MAX is the reading rule
# both surfaces share (docs/statusline-interop.md): below it, you are asleep.
FORECAST_HOUR_FLOOR = 0.1
REST_MULT_MAX = 0.25
# A 5h ledger slot is a NIGHT when under half of it is waking time. Half a
# window is the break-even a reader can hold in their head: more asleep than
# awake and the slot is capacity you will not reach. Shared with statusline
# (docs/statusline-interop.md) so both surfaces dim the same cells.
REST_SLOT_AWAKE_MIN_SECS = 9000
# A 7d window younger than this has no evidence of its own: the profile
# describes the windows BEFORE it, and the recent-24h blend describes a day
# that sits on the far side of the reset.
SEVEN_DAY_YOUNG_SEC = 86400
# The scoped strand reading (see scoped_strand): the account pool and a
# model-scoped pool drain at different speeds toward the SAME wall, so the
# live ratio between them is this week's mix rate and needs no history at
# all. These are the bounds that keep that ratio honest, and statusline
# gates its own notice on the same ones — a shared READING RULE, with
# nothing behind it in the cache (docs/statusline-interop.md).
SCOPE_STRAND_MIN_PCT = 10  # under this the strand is rounding, not a fact
SCOPE_MIX_MIN_7D = 60  # which cap binds is a question only near the end
SCOPE_MIX_MIN_SCOPE = 5  # a model untouched this week is a different notice
# One wall, within a couple of minutes of clock skew. Anthropic could split
# the two resets someday; this gate is what stops the ratio from being read
# across two different weeks if they do.
SCOPE_SAME_WALL_SEC = 120
USAGE_LOG_MAX_BYTES = int(os.getenv("USAGE_LOG_MAX_BYTES", str(32 * 1024 * 1024)))

WINDOW_5H_SEC = 5 * 3600
WINDOW_7D_SEC = 7 * 86400
# pace = usage%/elapsed%; ratios are noise until the window has aged a bit
PACE_MIN_ELAPSED_FRAC = 0.05
PACE_WARN_RATIO = 1.15
PACE_WARN_MIN_UTIL = 10

# 7d window-budget strip: one cell per 5h window (7d = 33.6 -> 34 cells,
# the last a 3h stub); cells right of │ are countable as windows left
WEEK_STRIP_WIDTH = 34
WEEK_STRIP_MIN_COLS = 78
# bar column offset: tag(5) + space + util(3) + "% " = 11
ROW_BAR_INDENT = 11

@functools.cache
def tls_context() -> ssl.SSLContext:
    """The one TLS context every request uses, Claude and Codex alike.

    TLS client mode verifies the certificate chain and hostname. It leaves
    out VERIFY_X509_STRICT, which Python 3.13+ default contexts add and which
    rejects CLI proxy CAs whose roots predate the extra extension checks;
    the trust store is the explicitly configured one when there is one.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(
        cafile=os.getenv("SSL_CERT_FILE") or certifi.where(),
        capath=os.getenv("SSL_CERT_DIR"),
    )
    if extra := os.getenv("NODE_EXTRA_CA_CERTS"):
        context.load_verify_locations(cafile=extra)
    return context

MACOS_ALERT_SOUND = "Submarine"
RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
RED = "\033[31m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
BLUE = "\033[34m"
MAGENTA = "\033[35m"
CYAN = "\033[36m"

# --- utilities ---

def supports_color() -> bool:
    return hasattr(sys.stdout, "isatty") and sys.stdout.isatty()


def supports_unicode() -> bool:
    if not sys.stdout.isatty():
        return False
    encoding = sys.stdout.encoding or ""
    return "utf" in encoding.lower()


def check_keypress(timeout: float = 0) -> str | None:
    """Check for keypress without blocking. Returns key or None."""
    if not sys.stdin.isatty():
        return None

    old_settings = termios.tcgetattr(sys.stdin)
    try:
        tty.setcbreak(sys.stdin.fileno())
        if select.select([sys.stdin], [], [], timeout)[0]:
            return sys.stdin.read(1)
    finally:
        termios.tcsetattr(sys.stdin, termios.TCSADRAIN, old_settings)
    return None


def get_os() -> Literal["darwin", "linux"] | str:
    return platform.system().lower()


def parse_display_timezones() -> list[tuple[Any, str]]:
    """Parse CCPACE_TZ (or CLAUDE_TZ) env var. Returns [(tz_obj, label), ...]. Max 4 zones."""
    tz_spec = (os.getenv("CCPACE_TZ") or os.getenv("CLAUDE_TZ") or "").strip()
    if not tz_spec:
        return [(None, "local")]

    result = []
    for name in tz_spec.split(",")[:4]:
        name = name.strip()
        if not name:
            continue
        try:
            from zoneinfo import ZoneInfo

            parts = name.split("/")
            if len(parts) == 1:
                short_label = name[:6]
            else:
                city = parts[-1]
                CITY_ABBREVS = {
                    "New_York": "NY",
                    "Los_Angeles": "LA",
                    "Chicago": "CHI",
                    "Denver": "DEN",
                    "Phoenix": "PHX",
                    "Shanghai": "SHA",
                    "Hong_Kong": "HK",
                    "Singapore": "SG",
                }
                short_label = CITY_ABBREVS.get(city, city.replace("_", "")[:6])
            result.append((ZoneInfo(name), short_label))
        except ImportError:
            LOGGER.warning("zoneinfo not available, ignoring CCPACE_TZ")
            return [(None, "local")]
        except Exception as e:
            LOGGER.warning("invalid timezone %s: %s", name, e)

    return result if result else [(None, "local")]


DISPLAY_TZS = parse_display_timezones()


def format_multi_tz(dt: datetime, show_all: bool = True) -> str:
    """Format datetime with multi-TZ support.

    Multi-TZ format: "03/15 08:30 NY | Tokyo: 22:30+1 | UTC: 13:30"
    """
    if len(DISPLAY_TZS) == 1 or not show_all:
        tz, _ = DISPLAY_TZS[0]
        return dt.astimezone(tz).strftime("%m/%d %H:%M")

    primary_tz, primary_label = DISPLAY_TZS[0]
    primary_time = dt.astimezone(primary_tz)
    result = f"{primary_time.strftime('%m/%d %H:%M')} {primary_label}"

    for tz, label in DISPLAY_TZS[1:]:
        t = dt.astimezone(tz)
        day_diff = (t.date() - primary_time.date()).days
        suffix = (
            f"+{day_diff}" if day_diff > 0 else (f"{day_diff}" if day_diff < 0 else "")
        )
        result += f" | {label}: {t.strftime('%H:%M')}{suffix}"

    return result


def setup_logging(quiet: bool, verbose: int) -> None:
    level = logging.WARNING if quiet else logging.INFO
    if verbose >= 1:
        level = logging.DEBUG
    logging.basicConfig(
        level=level,
        format=(
            "%(levelname)s %(message)s"
            if not verbose
            else "%(levelname)s [%(name)s] %(message)s"
        ),
    )
    # -v: our debug + one httpx line per request; the httpcore transport
    # chatter (start_tls, send_request_headers, ...) only at -vv
    if verbose == 0:
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
    elif verbose == 1:
        logging.getLogger("httpx").setLevel(logging.INFO)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
    else:
        logging.getLogger("httpx").setLevel(logging.DEBUG)
        logging.getLogger("httpcore").setLevel(logging.DEBUG)


# --- Claude accounts: what Claude Code already knows ---
#
# ccpace makes no request to Anthropic and uses no token. Claude Code hears the
# account's usage with every response, and leaves it where ccpace can read it:
#
#   the shared store   usage.cache, written by claude-code-statusline from the
#                      `rate_limits` Claude Code hands it: 5h and 7d, live
#   .claude.json       `cachedUsageUtilization`, the whole reading Claude Code
#                      took the last time someone ran /usage: per-model weekly
#                      limits and extra usage as well
#
# `--refresh` is the last resort: it runs Claude Code's own /usage, so Claude
# Code makes the request, as itself, with its own login, backoff and locks.
#
# Up to 0.10 ccpace called the usage, profile and credits endpoints with Claude
# Code's token, and refreshed that token itself. Do not bring either back. The
# refresh token rotates: a second refresher that loses the race, or whose write
# is lost, leaves Claude Code holding a spent one, and Claude Code answers that
# by signing the user out.


class ClaudeLogin(NamedTuple):
    """A Claude credentials file and the account it belongs to. `uuid` is ""
    when the file does not say. Never a token."""

    path: Path
    uuid: str


def claude_config_dir() -> Path:
    return Path(os.getenv("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()


def claude_state() -> dict[str, Any]:
    """The two keys ccpace reads from Claude Code's state file: who is signed
    in, and its last full usage reading. {} when the file is missing or half
    written (Claude Code writes it in place on some mounts)."""
    config_dir = os.getenv("CLAUDE_CONFIG_DIR")
    path = claude_config_dir() / ".claude.json" if config_dir else Path.home() / ".claude.json"
    try:
        data = json.loads(path.read_text())
        return {
            key: data[key]
            for key in ("oauthAccount", "cachedUsageUtilization")
            if isinstance(data.get(key), dict)
        }
    except (OSError, ValueError, AttributeError):
        return {}


def discover_credential_files() -> list[Path]:
    """Use the active Claude credentials only; named accounts are opt-in."""
    path = claude_config_dir() / ".credentials.json"
    return [path] if path.is_file() else []


def read_claude_login(cred_file: Path) -> ClaudeLogin | None:
    """Whose credentials file this is. None when it holds no Claude login."""
    try:
        oauth = json.loads(cred_file.read_text()).get("claudeAiOauth")
    except (OSError, ValueError, AttributeError) as e:
        LOGGER.debug("cannot read %s (%s)", cred_file, type(e).__name__)
        return None
    if not isinstance(oauth, dict):
        return None
    uuid = oauth.get("accountUuid")
    return ClaudeLogin(cred_file, uuid if isinstance(uuid, str) else "")


def read_credential_meta(cred_file: Path) -> dict[str, str]:
    """The plan the CLI persists next to the token: subscriptionType
    ("max"/"pro"/...) and rateLimitTier ("default_claude_max_20x", ...).

    Claude Code keeps both current itself, so the tier chip follows an upgrade
    at once. Empty dict when absent (older files, setup-token credentials)."""
    try:
        oauth = json.loads(cred_file.read_text()).get("claudeAiOauth") or {}
    except (json.JSONDecodeError, OSError):
        return {}
    meta = {}
    for key in ("subscriptionType", "rateLimitTier"):
        if isinstance(oauth.get(key), str) and oauth[key]:
            meta[key] = oauth[key]
    return meta


def profile_with_credential_tier(profile: dict | None, cred_file: Path) -> dict | None:
    """Overlay the credential file's tier onto a profile (or synthesize one).

    The credentials file is rewritten by the CLI itself, so its rateLimitTier
    wins for the tier chip. With no profile at all a minimal one is
    synthesized so the account still renders with its tier."""
    meta = read_credential_meta(cred_file)
    if not meta:
        return profile
    merged = json.loads(json.dumps(profile)) if profile else {"_from_credentials": True}
    org = merged.setdefault("organization", {}) or {}
    merged["organization"] = org
    if tier := meta.get("rateLimitTier"):
        org["rate_limit_tier"] = tier
    if sub := meta.get("subscriptionType"):
        org.setdefault("organization_type", f"claude_{sub}")
        acct = merged.setdefault("account", {}) or {}
        merged["account"] = acct
        acct.setdefault("has_claude_max", sub == "max")
        acct.setdefault("has_claude_pro", sub == "pro")
    return merged


def expand_auth_paths(patterns: list[Path]) -> list[Path]:
    """Expand only explicitly supplied paths/globs, preserving order."""
    paths = []
    for pattern in patterns:
        path = Path(pattern).expanduser()
        if path.is_file() or not globlib.has_magic(str(path)):
            paths.append(path)
        else:
            matches = sorted(Path(p) for p in globlib.glob(str(path)))
            if not matches:
                raise SystemExit(f"{PROG}: error: no files match pattern: {pattern}")
            paths.extend(matches)
    return list(dict.fromkeys(paths))


def claude_logins(patterns: list[Path] | None, explicit: bool) -> list[ClaudeLogin]:
    """The Claude accounts to show: the files named with -f, else the one
    signed in here."""
    if explicit and patterns:
        logins = []
        for path in expand_auth_paths(patterns):
            if login := read_claude_login(path):
                logins.append(login)
            else:
                LOGGER.warning("no Claude login in %s", path)
        if not logins:
            raise SystemExit(f"{PROG}: error: no Claude login in the selected files")
        return logins

    # .claude.json names the login only where one home holds one account. A tag
    # means others share it, and then only the credentials or the store may say.
    named = "" if env_account_tag() else (claude_state().get("oauthAccount") or {}).get("accountUuid")
    for path in discover_credential_files():
        if login := read_claude_login(path):
            return [login if login.uuid else ClaudeLogin(path, named if isinstance(named, str) else "")]
    # No credentials file: macOS keeps the login in the Keychain (which ccpace
    # does not open), and a setup token leaves none. Claude Code's state file
    # and the store still say whose usage this is.
    default = claude_config_dir() / ".credentials.json"
    if isinstance(named, str) and named:
        return [ClaudeLogin(default, named)]
    if (account_dir("") / "usage.cache").is_file():
        return [ClaudeLogin(default, "")]
    raise SystemExit(
        f"{PROG}: error: no Claude account found\nSign in with Claude Code first (claude login)"
    )


def claude_profile(login: ClaudeLogin, state: dict[str, Any], *, save: bool = True) -> dict | None:
    """Who the account is, in the shape /api/oauth/profile used to give (the
    history partition, the tier chip and the subscription dates read it).

    oauthAccount in the state file is believed only when it names this login:
    a runner can mount one account's credentials over a shared home."""
    alias = get_alias_from_label(str(login.path))
    path = account_dir(alias) / "profile.cache"
    try:
        old = json.loads(path.read_text())
        known = (old.get("account") or {}).get("uuid") or ""
        old = old if isinstance(old.get("organization") or {}, dict) else None
    except (OSError, ValueError, AttributeError):
        old, known = None, ""
    # A directory's name for its account is good for the login that lives there,
    # not for any file that happens to be called .credentials.json.
    uuid = login.uuid or (known if alias or is_live(login) else "")
    profile = old if old and known == uuid else None
    who = state.get("oauthAccount") or {}
    if uuid and who.get("accountUuid") == uuid:
        fields = {
            "account": {
                "uuid": uuid,
                "email": who.get("emailAddress"),
                "full_name": who.get("fullName"),
                "display_name": who.get("displayName"),
                "has_claude_max": who.get("organizationType") == "claude_max",
                "has_claude_pro": who.get("organizationType") == "claude_pro",
            },
            "organization": {
                "uuid": who.get("organizationUuid"),
                "name": who.get("organizationName"),
                "organization_type": who.get("organizationType"),
                "billing_type": who.get("billingType"),
                "seat_tier": who.get("seatTier"),
                "rate_limit_tier": who.get("userRateLimitTier")
                or who.get("organizationRateLimitTier"),
                "has_extra_usage_enabled": who.get("hasExtraUsageEnabled"),
                "subscription_created_at": who.get("subscriptionCreatedAt"),
                "claude_code_trial_ends_at": who.get("claudeCodeTrialEndsAt"),
            },
        }
        profile = json.loads(json.dumps(profile or {}))
        for section, values in fields.items():
            profile[section] = (profile.get(section) or {}) | {
                k: v for k, v in values.items() if v is not None
            }
    elif uuid and not profile:
        profile = {"account": {"uuid": uuid}, "organization": {}}
    profile = profile_with_credential_tier(profile, login.path)
    if save and uuid and profile and profile != old and may_write(login, uuid):
        if known and known != uuid:
            disown_account_dir(path.parent, uuid)
        write_store_json(path, profile)
    return profile


def is_live(login: ClaudeLogin) -> bool:
    """Is this the login Claude Code itself uses here?"""
    live = claude_config_dir() / ".credentials.json"
    return login.path == live or login.path.expanduser().resolve() == live.resolve()


def may_write(login: ClaudeLogin, uuid: str) -> bool:
    """May this login's caches go in the store directory its file name maps to?

    Names collide: every `.credentials.json`, wherever it lies, maps to the
    store root. Only the live login takes a directory over from another. The
    rest write where the directory is already theirs or, for a file with a name
    of its own, nobody's; elsewhere they only look."""
    if not uuid:
        return False
    if is_live(login):
        return True
    alias = get_alias_from_label(str(login.path))
    owners = dir_owners(account_dir(alias))
    return owners == {uuid} or (bool(alias) and not owners)


def dir_owners(directory: Path) -> set[str]:
    """The accounts a store directory's caches name: one, once settled."""
    owners = {(read_store_usage(directory / "usage.cache") or {}).get("account_uuid")}
    try:
        owners.add((json.loads((directory / "profile.cache").read_text()).get("account") or {}).get("uuid"))
    except (OSError, ValueError, AttributeError):
        pass
    return {owner for owner in owners if isinstance(owner, str) and owner}


def disown_account_dir(directory: Path, uuid: str) -> None:
    """Another login lives here now: drop what the last one left that would be
    read as this one's. All of it is rebuilt; usage.jsonl rows name their owner
    and stay."""
    names = ["forecast.cache", "week.cache", "seven_seen", "stdin_seen"]
    if (read_store_usage(directory / "usage.cache") or {}).get("account_uuid") != uuid:
        names.append("usage.cache")
    for name in names:
        try:
            (directory / name).unlink(missing_ok=True)
        except OSError as e:
            LOGGER.debug("%s: %s", name, e)


def write_store_json(path: Path, value: dict) -> None:
    """tmp + rename: the statusline reads these files at any moment."""
    # pids repeat across the containers that share the store
    tmp = path.with_suffix(f"{path.suffix}.tmp.{os.getpid()}.{random.randrange(1 << 30)}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            f.write(json.dumps(value, separators=(",", ":")))
        tmp.replace(path)
    except OSError as e:
        tmp.unlink(missing_ok=True)
        LOGGER.debug("%s write failed: %s", path.name, e)


def read_store_usage(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not (at := epoch(data.get("fetched_at"))):
        return None
    clean = clean_usage(data) | {"fetched_at": at}
    for key in ("five_at", "seven_at", "detail_at"):
        clean.pop(key, None)
        if key in data:
            clean[key] = epoch(data[key])
    return clean


def epoch(value: Any) -> int:
    """A stored time, or 0 for anything arithmetic would choke on."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(value) if 0 < value < 253402214400 else 0


def clean_usage(data: dict) -> dict:
    """The sections every view does arithmetic on, with a wrong type read as
    "not reported". The store is shared and Claude Code's record undocumented:
    neither may take a view down."""

    def number(value: Any) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 1e6

    def reset(row: dict) -> dict:
        dt = parse_reset_dt(row["resets_at"]) if isinstance(row.get("resets_at"), str) else None
        return row if dt and dt.tzinfo else row | {"resets_at": None}

    data = dict(data)
    for key in ("five_hour", "seven_day", "seven_day_opus", "seven_day_sonnet"):
        section = data.get(key)
        if section is None:
            continue  # null and absent mean different things: keep which
        if isinstance(section, dict) and number(section.get("utilization")):
            data[key] = reset(section)
        else:
            del data[key]
    for key in ("extra_usage", "spend", "cedar_ember"):
        if not isinstance(data.get(key) or {}, dict):
            del data[key]
    if "limits" in data:
        rows = data["limits"] if isinstance(data["limits"], list) else []
        data["limits"] = [
            reset(row)
            for row in rows
            if isinstance(row, dict)
            and number(row.get("percent"))
            and isinstance(row.get("scope") or {}, dict)
            and isinstance((row.get("scope") or {}).get("model") or {}, dict)
        ]
    return data


OBSERVED_KEYS = {"session": "five_at", "weekly_all": "seven_at"}


def observed_at(data: dict, limit: str) -> int:
    """When this limit's number was read: each has its own clock. `limit` is a
    `limits[].kind`. 0 when nothing dates it apart from the reading."""
    return epoch(data.get(OBSERVED_KEYS.get(limit, "detail_at")))


def row_age(data: dict, limit: str, now: datetime) -> int:
    """How old one row is, when that is worth a mark the block's own badge does
    not already make; else 0."""
    at = observed_at(data, limit)
    age = int(now.timestamp() - at) if at else 0
    block = (data.get("_stale") or {}).get("age", 0)
    return age if age >= AGE_MARK_SEC and age > block + 60 else 0


def advisable(data: dict, now: datetime) -> dict:
    """The reading minus the numbers too old to reason from. At 100 an old
    number is still a wall. The 7d stays: it is the reading."""

    def aged(limit: str) -> bool:
        at = observed_at(data, limit)
        return bool(at) and now.timestamp() - at > ADVICE_MAX_AGE_SEC

    data = dict(data)
    five = data.get("five_hour")
    if five and aged("session") and (five.get("utilization") or 0) < 100:
        data["five_hour"] = {"utilization": 0, "resets_at": None}
    if data.get("limits") and aged("weekly_scoped"):
        data["limits"] = [
            row for row in data["limits"] if not row.get("scope") or row["percent"] >= 100
        ]
    return data


def store_usage(alias: str, uuid: str) -> dict | None:
    """The newest usage.cache for this account.

    Where a reading landed depends on which session heard it (an untagged host
    writes the root, a tagged container accounts/<tag>/), so with a uuid every
    directory of the store is searched for it. A cache that names another
    account is never shown, whatever directory it sits in."""
    own = account_dir(alias)
    dirs = [own]
    if uuid:
        dirs += sorted({p.parent for p in all_store_paths()} - {own})
    found = []
    for directory in dirs:
        data = read_store_usage(directory / "usage.cache")
        if not data:
            continue
        owner = data.get("account_uuid")
        if uuid and not owner:  # written before v3 of the contract
            try:
                profile = json.loads((directory / "profile.cache").read_text())
                owner = (profile.get("account") or {}).get("uuid")
            except (OSError, ValueError, AttributeError):
                owner = None
        if directory == own and (not uuid or not owner or owner == uuid):
            found.append(data)
        elif directory != own and owner == uuid:
            found.append(data)
    return max(found, key=lambda d: d["fetched_at"], default=None)


def adopt_claude_reading(
    login: ClaudeLogin,
    state: dict[str, Any],
    current: dict | None,
    profile: dict | None,
    log_dir: Path | None = None,
    save: bool = True,
) -> dict | None:
    """Claude Code's own full reading, merged over the store's when newer.

    The statusline's rule exactly (docs/api/state-dir.md there): each window
    keeps whichever observation is later, everything else has only this source
    and is dated `detail_at`. One reading is one record, dated when it was taken."""
    record = state.get("cachedUsageUtilization") or {}
    usage = record.get("utilization")
    uuid = login.uuid or ((profile or {}).get("account") or {}).get("uuid")
    if not uuid or record.get("accountUuid") != uuid or not isinstance(usage, dict):
        return current
    usage = clean_usage(usage)
    ms = record.get("fetchedAtMs")
    at = epoch(ms / 1000 if isinstance(ms, (int, float)) else 0)
    current = current or {}
    seen = current.get("fetched_at", 0)
    detail = current.get("detail_at", seen if current.get("limits") else 0)
    if at <= detail or at > time.time() + 300:
        return current or None
    merged = {**usage, "detail_at": at, "account_uuid": uuid}
    for key, clock in (("five_hour", "five_at"), ("seven_day", "seven_at")):
        was = current.get(clock, seen)
        if at < was and key in current:
            merged |= {key: current[key], clock: was}
        else:
            merged[clock] = at  # `key` as the reading has it; absent stays absent
    if at >= seen:
        merged |= {"fetched_at": at, "source": "claude-code"}
    else:
        merged |= {"fetched_at": seen, "source": current.get("source")}
    merged["limits"] = match_limits(usage.get("limits"), merged)
    if save and may_write(login, uuid):
        alias = get_alias_from_label(str(login.path))
        write_store_json(account_dir(alias) / "usage.cache", merged)
        log_usage_jsonl(str(login.path), usage, at, log_dir, profile)
    return merged


def match_limits(limits: Any, usage: dict) -> list:
    """`limits[]` with its 5h and 7d rows saying what five_hour and seven_day
    say: readers use either."""
    sections = {"session": usage.get("five_hour"), "weekly_all": usage.get("seven_day")}
    rows = []
    for row in limits if isinstance(limits, list) else []:
        section = sections.get(row.get("kind")) if isinstance(row, dict) else None
        if section and row.get("percent") != round(section.get("utilization") or 0):
            row = {k: v for k, v in row.items() if k != "percent_precise"} | {
                "percent": round(section.get("utilization") or 0),
                "resets_at": section.get("resets_at"),
            }
        rows.append(row)
    return rows


def claude_usage(
    login: ClaudeLogin,
    state: dict[str, Any],
    profile: dict | None = None,
    log_dir: Path | None = None,
    save: bool = True,
) -> dict | None:
    """The newest usage anyone on this machine has heard for the account, or
    None. `_stale` carries its age once that is worth saying."""
    alias = get_alias_from_label(str(login.path))
    uuid = login.uuid or ((profile or {}).get("account") or {}).get("uuid") or ""
    # a file that names no account may not answer for the store root's either
    data = store_usage(alias, uuid) if uuid or alias or is_live(login) else None
    data = adopt_claude_reading(login, state, data, profile, log_dir, save)
    if not data:
        return None
    data = dict(data)
    age = int(time.time() - data["fetched_at"])
    if age >= AGE_MARK_SEC:
        data["_stale"] = {"age": age, "code": "idle"}
    return data


def settled(data: dict, now: datetime) -> dict:
    """The reading as of now: a window whose reset has passed is over, so it
    reads empty rather than as its last number, and last week's per-model
    limits are gone. Nothing polls, so nothing else would clear them."""

    def over(value: Any) -> bool:
        reset = parse_reset_dt(value) if isinstance(value, str) else None
        return bool(reset and reset.tzinfo and reset <= now)

    data = dict(data)
    for key in ("five_hour", "seven_day"):
        if isinstance(section := data.get(key), dict) and over(section.get("resets_at")):
            data[key] = {"utilization": 0, "resets_at": None}
    if isinstance(data.get("limits"), list):
        data["limits"] = match_limits(
            [
                row
                for row in data["limits"]
                if isinstance(row, dict)
                and (not row.get("scope") or not over(row.get("resets_at")))
            ],
            data,
        )
    return data


# --- the last resort: Claude Code's own /usage ---

# `claude -p "/usage"` answers from the usage screen with no model call: 0
# turns, 0 tokens (measured on 2.1.357). An older CLI would send the text to
# the model as a prompt, so those are refused.
REFRESH_MIN_CLI = (2, 1, 273)
REFRESH_EVERY_SEC = 300
REFRESH_COMMAND = (
    "-p", "/usage", "--output-format", "json", "--setting-sources", "",
    "--strict-mcp-config", "--no-session-persistence", "--tools", "",
    "--max-budget-usd", "0.01",
)


def claim_refresh(uuid: str) -> int:
    """0 when this process may ask Claude Code now, else the seconds to wait.

    One ask per account per REFRESH_EVERY_SEC, across every ccpace, container
    and terminal that shares the store, whatever tag or file name the account
    goes by there: the claim is keyed on its (hashed) uuid at the store root. The claim is made before the ask and
    kept when it fails: a failing endpoint is the last thing to ask again."""
    name = f"refresh-{hashlib.sha256(uuid.encode()).hexdigest()[:16]}"
    stamp, lock = data_root() / f"{name}.stamp", data_root() / f"{name}.lock"
    data_root().mkdir(parents=True, exist_ok=True)
    try:
        if time.time() - lock.stat().st_mtime > 30:  # its holder died
            lock.unlink(missing_ok=True)
    except OSError:
        pass
    try:
        os.close(os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        return REFRESH_EVERY_SEC
    try:
        try:
            left = int(REFRESH_EVERY_SEC - (time.time() - float(stamp.read_text())))
        except (OSError, ValueError):
            left = 0
        if 0 < left <= REFRESH_EVERY_SEC:
            return left
        stamp.write_text(f"{int(time.time())}\n")
        return 0
    finally:
        lock.unlink(missing_ok=True)


def refresh_through_claude(login: ClaudeLogin) -> str:
    """Have Claude Code take a fresh reading. "" when it did, else why not."""
    active = next((a for p in discover_credential_files() if (a := read_claude_login(p))), None)
    active_uuid = active.uuid if active else (
        (claude_state().get("oauthAccount") or {}).get("accountUuid") or ""
    )
    if not login.uuid or login.uuid != active_uuid:
        return "Claude Code is signed in to another account here; run /usage where this one is"
    claude = shutil.which("claude")
    if not claude:
        return "no claude on PATH"
    try:
        reported = subprocess.run(
            [claude, "--version"], capture_output=True, text=True, timeout=10, check=False
        ).stdout
        match = re.match(r"\s*(\d+)\.(\d+)\.(\d+)", reported)
        if not match or tuple(map(int, match.groups())) < REFRESH_MIN_CLI:
            return f"needs Claude Code {'.'.join(map(str, REFRESH_MIN_CLI))} or newer"
        if left := claim_refresh(login.uuid):
            return f"asked less than {REFRESH_EVERY_SEC // 60} min ago; again in {left}s"
        before = (claude_state().get("cachedUsageUtilization") or {}).get("fetchedAtMs")
        done = subprocess.run(
            [claude, *REFRESH_COMMAND],
            capture_output=True, text=True, timeout=60, check=False, cwd=data_root(),
        )
    except (OSError, subprocess.SubprocessError) as e:
        return f"claude did not answer ({type(e).__name__})"
    after = (claude_state().get("cachedUsageUtilization") or {}).get("fetchedAtMs")
    if done.returncode or after == before:
        return "Claude Code returned no new reading"
    return ""


# --- usage monitoring ---

def format_bar(percent: int, width: int = 10, color: bool = True) -> str:
    """Format block progress bar."""
    if percent > 0:
        filled = min(width, max(1, percent * width // 100))
    else:
        filled = 0
    empty = width - filled

    if not color or not supports_color():
        return "█" * filled + "░" * empty

    if percent >= 80:
        color_code = RED
    elif percent >= 60:
        color_code = YELLOW
    else:
        color_code = GREEN

    return f"{color_code}{'█' * filled}{DIM}{'░' * empty}{RESET}"


def format_dual_bar(
    util: int,
    time_pct: int | None,
    pace: float | None = None,
    width: int = 10,
    color: bool = True,
) -> str:
    """Usage and window-elapsed merged into one bar.

    █ both passed | ▓ usage ahead of time (hot) | ▒ time ahead of usage
    (headroom) | ░ untouched. The seam marks the smaller of the two.
    """
    if time_pct is None:
        return format_bar(util, width, color)

    cu = min(width, max(1, util * width // 100)) if util > 0 else 0
    ct = min(width, max(1, time_pct * width // 100)) if time_pct > 0 else 0
    lo, hi = min(cu, ct), max(cu, ct)
    usage_leads = cu > ct
    body = "█" * lo
    gap = ("▓" if usage_leads else "▒") * (hi - lo)
    rest = "░" * (width - hi)

    if not color or not supports_color():
        return body + gap + rest

    if util >= 80:
        fill_color = RED
    elif util >= 60:
        fill_color = YELLOW
    else:
        fill_color = GREEN
    if usage_leads:
        gap_color = RED if (pace or 0) >= 1.5 else YELLOW
    else:
        gap_color = DIM
    return f"{fill_color}{body}{gap_color}{gap}{DIM}{rest}{RESET}"


def data_root() -> Path:
    """Shared store root (docs/data.md): statusline's home, by design.

    Same machine, same account, one history — ccpace and
    claude-code-statusline read and write the same record shape here.
    CCPACE_DATA_DIR overrides for isolation (tests, exotic setups).
    """
    if env := os.getenv("CCPACE_DATA_DIR"):
        return Path(env).expanduser()
    config_dir = os.getenv("CLAUDE_CONFIG_DIR")
    home = Path(config_dir).expanduser() if config_dir else Path.home() / ".claude"
    return home / "statusline"


def env_account_tag() -> str:
    """The account this session IS, when a runner says so — statusline's rule.

    The bare `.credentials.json` carries no identity of its own (tokens
    rotate; deva bind-mounts a different account's file over the same
    ~/.claude per container), so the runner names it:
      STATUSLINE_ACCOUNT   explicit label, wins always
      DEVA_AUTH_TAG        deva >= 0.18: auth-file-<stem> -> <stem>;
                           auth-default = single-account -> ""
      DEVA_AUTH_DETAILS    pre-0.18 deva: "credentials-file (/p/<stem>.credentials.json)"
    Sanitized exactly like statusline (filesystem charset, 24 chars, no
    dot-leading names) so both tools land in the same accounts/<tag>/.
    "" means untagged: the store root."""
    tag = ""
    if explicit := os.getenv("STATUSLINE_ACCOUNT"):
        tag = explicit
    elif (deva := os.getenv("DEVA_AUTH_TAG")) and deva != "auth-default":
        tag = deva.removeprefix("auth-file-")
    elif os.getenv("DEVA_AUTH_METHOD") == "credentials-file" and (
        details := os.getenv("DEVA_AUTH_DETAILS")
    ):
        inner = details.split("(", 1)[-1].rstrip(")").split()[-1]
        tag = get_alias_from_label(inner)
    tag = re.sub(r"[^A-Za-z0-9._-]", "", tag)[:24]
    return "" if tag.startswith(".") else tag


def store_tag(alias: str) -> str:
    """Directory key under accounts/ for a credential alias.

    A named file (`work.credentials.json`) is its own account: `work`.
    The default file (alias "") is whoever the runner says (env_account_tag),
    else the untagged single-account layout at the store root ("")."""
    return alias or env_account_tag()


def account_dir(alias: str) -> Path:
    """Where this account's caches and samples live (write target) — the
    same directory statusline uses for the same account, or the two tools
    never share a fetch."""
    tag = store_tag(alias)
    return data_root() / "accounts" / tag if tag else data_root()


def own_store_paths(alias: str, log_dir: Path | None = None) -> list[Path]:
    """The account's own JSONL stores, richest first: the shared store
    keyed by its tag, statusline's deva-tag variant (auth-file-<alias>),
    and the unscoped single-account layout."""
    root = data_root()
    paths = []
    if log_dir:
        paths.append(log_dir / "usage.jsonl")
    scopes = []
    if tag := store_tag(alias):
        scopes.append(f"accounts/{tag}")
    if alias:
        scopes.append(f"accounts/auth-file-{alias}")
    for scope in scopes + [""]:
        base = root / scope if scope else root
        paths.extend([base / "usage.jsonl.1", base / "usage.jsonl"])
    return [p for p in paths if p.is_file()]


def all_store_paths(log_dir: Path | None = None) -> list[Path]:
    """Every JSONL store under the data root: root + accounts/*/ (+ log_dir).

    History is keyed by account uuid, not by directory: the same account
    lands in different places depending on who fetched (host statusline
    untagged -> root; a deva-tagged container -> accounts/<tag>/; an
    older ccpace -> accounts/<alias>/). Reading them all and partitioning
    by uuid is the only layout-proof way to find a week's samples."""
    root = data_root()
    dirs = [root]
    try:
        dirs += sorted(d for d in (root / "accounts").iterdir() if d.is_dir())
    except OSError:
        pass
    paths = []
    if log_dir:
        paths.append(log_dir / "usage.jsonl")
    for base in dirs:
        paths.extend([base / "usage.jsonl.1", base / "usage.jsonl"])
    return [p for p in paths if p.is_file()]


class Corpus(NamedTuple):
    """What a history load actually read, so a number derived from it can
    say which samples it stands on. Published into forecast.cache as the
    `corpus` stamp (docs/data.md): two writers can agree on the model and
    still disagree on the corpus, and `schema` cannot tell them apart."""

    uuid: str
    files: int
    samples: int           # rows kept for this account
    dropped_no_uuid: int   # rows that carried no uuid; refused, not guessed
    dropped_other: int     # rows of other accounts in the same stores
    oldest: int            # epoch of the oldest kept row, 0 when none

    def stamp(self) -> dict:
        return {
            "uuid": self.uuid,
            "files": self.files,
            "samples": self.samples,
            "dropped_no_uuid": self.dropped_no_uuid,
            "oldest": self.oldest,
        }


def load_account_corpus(
    alias: str, account_uuid: str, log_dir: Path | None = None
) -> tuple[list[Sample], Corpus]:
    """The samples that belong to this account, wherever they were written,
    and an account of what was read to find them.

    With the account uuid (from its profile) every store is read and rows
    are partitioned by uuid — the docs/data.md contract for readers. A row
    without a uuid is dropped, and counted: thirteen of the ninety-three in
    one real store carry an email that would identify them, and guessing
    identity on a log that already proved it interleaves accounts is how a
    9000%/day burn rate gets manufactured. The drop is visible, never
    silent. Without a uuid (no profile yet) only the account's own stores
    are trusted, unpartitioned: narrower, but never another account's
    history."""
    if account_uuid:
        paths = all_store_paths(log_dir)
        rows = load_usage_samples(paths)
        kept = [r for r in rows if r.uuid == account_uuid]
        no_uuid = sum(1 for r in rows if not r.uuid)
    else:
        paths = own_store_paths(alias, log_dir)
        rows = load_usage_samples(paths)
        kept, no_uuid = rows, 0
    corpus = Corpus(
        account_uuid, len(paths), len(kept), no_uuid,
        len(rows) - len(kept) - no_uuid,
        int(min((r.ts for r in kept), default=0)),
    )
    return kept, corpus


def load_account_history(
    alias: str, account_uuid: str, log_dir: Path | None = None
) -> list[Sample]:
    """load_account_corpus for callers that only want the rows."""
    return load_account_corpus(alias, account_uuid, log_dir)[0]


# parsed stores, keyed by path -> (mtime, size, rows): watch mode re-reads
# a 20 MB history every frame otherwise; a store only ever grows/rotates
_SAMPLE_CACHE: dict[Path, tuple[float, int, list[Sample]]] = {}


class Sample(NamedTuple):
    """One observation of the quota, as the shared store records it.

    A plain tuple by inheritance, so readers that index positionally keep
    working; named, because five positional floats is how `seven_reset` got
    added and nothing noticed which one it was.

    `seven_reset` is 0.0 for rows that carried no 7d `resets_at` — the field
    is younger than the log. Everything that uses it treats 0.0 as "no
    window key here" rather than as a window. `five_reset` is 0.0 for rows
    of a plan with no 5h cap (`five_hour: null`).
    """

    ts: float
    five_reset: float
    util: float          # seven_day.utilization at ts
    uuid: str            # account uuid, "" when the row does not carry one
    seven_reset: float   # 7d resets_at, the window key the envelope needs


def load_usage_samples(
    paths: list[Path],
) -> list[Sample]:
    """Parse sample stores into Samples (see the class for the fields).

    Accepts both the store-v1/statusline shape ({"timestamp","five_hour",
    "seven_day","user":{...}}) and claudex's legacy {"ts","usage":{...}}
    rows; anything else is skipped rather than guessed at. uuid is ""
    when the row does not carry one — readers that aggregate MUST
    partition by uuid (docs/data.md): unscoped stores interleave
    accounts, and mixing them produces garbage burn rates.
    """
    out: list[tuple[float, float, float, str]] = []
    for path in paths:
        try:
            st = path.stat()
            hit = _SAMPLE_CACHE.get(path)
            if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
                out.extend(hit[2])
                continue
            rows: list[Sample] = []
            with path.open(encoding="utf-8") as f:
                for line in f:
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(row, dict):
                        continue  # parses, but is no row (statusline: `objects`)
                    body = row.get("usage") if isinstance(row.get("usage"), dict) else row
                    seven = body.get("seven_day") or {}
                    util = seven.get("utilization")
                    if util is None:
                        continue
                    if body.get("five_hour") is None:
                        # No 5h cap on this plan, or none reported: the row is keyed on its 7d
                        # period's 5h grid (build_window_history, docs/data.md).
                        five_reset = 0.0
                    else:
                        reset = parse_reset_dt((body.get("five_hour") or {}).get("resets_at"))
                        if not reset:
                            continue  # an idle 5h window echoes old numbers
                        five_reset = reset.timestamp()
                    ts = row.get("timestamp")
                    if ts is None:
                        stamp = parse_reset_dt(row.get("ts"))
                        ts = stamp.timestamp() if stamp else None
                    if ts is None:
                        continue
                    uuid = (row.get("user") or {}).get("uuid") or (
                        (row.get("account") or {}).get("account") or {}
                    ).get("uuid") or ""
                    # The 7d reset is the envelope's window key. The API
                    # jitters it (05:59:59 and 06:00:00 are one window), so
                    # round to the minute exactly as the writers do — an
                    # identity that wobbles is not an identity.
                    seven_reset = parse_reset_dt(seven.get("resets_at"))
                    rows.append(Sample(
                        float(ts), five_reset, float(util), uuid,
                        round(seven_reset.timestamp() / 60) * 60 if seven_reset else 0.0,
                    ))
            _SAMPLE_CACHE[path] = (st.st_mtime, st.st_size, rows)
            out.extend(rows)
        except OSError:
            continue
    return out


def window_period_start(entry: dict) -> float:
    """The 7d period's start on the 5-min grid the window keys use.

    `resets_at` is jittered by the API (15:59:59.76 one fetch, 16:00:00.47
    the next); a raw `reset - 7d` can land a hair AFTER slot 0's true start
    and floor that window to slot -1 — the first cell of the week silently
    lost. Snapping to the same grid the keys are rounded to keeps every
    slot boundary exact.
    """
    raw = (entry["reset_dt"] - timedelta(seconds=entry["length"])).timestamp()
    return float(round(raw / 300) * 300)


def build_window_history(
    samples: list[Sample], period_start: float, width: int
) -> tuple[dict[int, float], tuple[float, float] | None]:
    """Attribute observed 7d burn to fixed 5h slots of the current period.

    Slot i spans [period_start + i*5h, +5h). A 5h window instance is keyed
    by its reset time rounded to 5min (the API jitters it by microseconds,
    and 05:59:59/06:00:00 are one window, not two). A plan with no 5h cap
    has no such window; its samples are keyed on their own 7d period's 5h
    grid instead (docs/data.md). Cost is the 7d utilization delta observed
    inside that window. Returns (costs, span), where span is the store's
    own coverage — slots inside it with no samples are genuinely idle,
    slots outside it are unknown.
    """
    if not samples:
        return {}, None
    span = (min(s.ts for s in samples), max(s.ts for s in samples))

    by_window: dict[float, list[float]] = {}
    for sample in samples:
        if sample.five_reset:
            key = round(sample.five_reset / 300) * 300
        else:
            start = period_start
            if sample.seven_reset:
                start = round((sample.seven_reset - WINDOW_7D_SEC) / 300) * 300
                if sample.ts >= sample.seven_reset:
                    continue  # an echo of a period that already reset
                if start != period_start:
                    continue  # another period's grid, not this ledger (statusline: same rule)
            index = int((sample.ts - start) // WINDOW_5H_SEC)
            key = start + (index + 1) * WINDOW_5H_SEC
        by_window.setdefault(key, []).append(sample.util)

    costs: dict[int, float] = {}
    for key, utils in by_window.items():
        start = key - WINDOW_5H_SEC
        slot = int((start - period_start) // WINDOW_5H_SEC)
        if 0 <= slot < width:
            costs[slot] = costs.get(slot, 0.0) + (max(utils) - min(utils))
    return costs, span


# --- forecast ---

def seven_day_envelope(
    rows: list[Sample], now: datetime
) -> tuple[dict[int, float], float, float, dict[tuple[int, int], float]]:
    """Walk the 7d series as a monotone envelope; return (burn per local day,
    last 24h, last 48h, burn per local (day, hour)).

    Utilization inside one window only ever climbs. A sample below the
    running max is therefore one of two things, and they need opposite
    answers:

      stale   an idle session reporting the numbers it last saw. One sample,
              a small step back. Hold the envelope — crediting the fall and
              then the re-climb counts the same burn twice.
      reset   the counter really did go back to zero. It sticks, and it is a
              long fall. Re-baseline and credit nothing.

    The window key is a ONE-WAY hint: a newer 7d `resets_at` is certainly a
    new window, an unchanged one proves nothing (an observed 100 -> 0 reset
    left `resets_at` untouched). So a stale window is dropped outright and
    everything else falls to the two-signal test — sustained
    (FORECAST_RESET_CONFIRM samples) AND deep (FORECAST_RESET_DROP points).
    Both are cheap and independent, and the failure mode is a bounded
    UNDER-count, which costs a missed warning where the over-count cost a
    false alarm on every frame.

    The first sample is a BASELINE, not burn: it shows where the account
    already stood, not the climb to there.

    Every credited delta lands twice: on its local day, and on its local
    (day, hour). The hour is the rest signal — hours that never burn across
    weeks are hours you sleep — and it costs one dict write on a pass that
    already knows the timestamp.
    """
    tz = primary_tz() or datetime.now().astimezone().tzinfo
    now_ts = now.timestamp()
    daily: dict[int, float] = {}
    hourly: dict[tuple[int, int], float] = {}
    recent_24h = recent_48h = 0.0
    env: float | None = None
    window = 0.0
    low_n, low_min = 0, 0.0

    for sample in rows:
        util, key = sample.util, sample.seven_reset
        if key:
            if key < window:
                continue                      # a stale session's old window
            if key > window:                  # a new window: re-baseline
                window, env, low_n = key, util, 0
                continue
        if env is None:
            env = util
            continue
        if util < env:
            low_n += 1
            low_min = util if low_n == 1 else min(low_min, util)
            if low_n < FORECAST_RESET_CONFIRM or env - low_min < FORECAST_RESET_DROP:
                continue                      # stale, not a refund
            env, low_n = low_min, 0           # confirmed reset
        low_n = 0
        if util <= env:
            continue
        delta, env = util - env, util
        local = datetime.fromtimestamp(sample.ts, tz)
        day = local.date().toordinal()
        daily[day] = daily.get(day, 0.0) + delta
        hourly[(day, local.hour)] = hourly.get((day, local.hour), 0.0) + delta
        if now_ts - sample.ts <= 86400:
            recent_24h += delta
        if now_ts - sample.ts <= 2 * 86400:
            recent_48h += delta
    return daily, recent_24h, recent_48h, hourly


def weekday_burn_forecast(
    samples: list[Sample],
    account_uuid: str,
    now: datetime,
) -> dict | None:
    """Learn the account's weekday burn signature from the sample store.

    Daily burn is the rise of a monotone envelope (see seven_day_envelope),
    attributed to the local calendar day it happened on. Weekdays are
    EWMA-weighted with a 14-day half-life so plan changes fade instead of
    poisoning the profile. The same accounting statusline's forecast.cache
    uses — two surfaces, one model, or the numbers they print about the
    same week cannot both be true.

    `hour_profile` is the same weighted burn read the other way: 24 local
    hours normalized to mean 1.0, so the rate at hour h is
    `weekday_rate * mult[h]` and integrating a whole day still reproduces
    the weekday total exactly. Floored and renormalized HERE, at build time,
    because the cache is shared and two readers rounding their own way is
    two answers to one week. Omitted entirely when nothing was learned —
    readers gate on days_history, so there is no separate day gate here.

    One uuid rule, the same one load_account_corpus applies: with an
    account uuid, only rows that carry it. Unlabeled rows used to slip
    through here on the theory that alias-scoped dirs are single-account —
    they are not (the same store held twelve uuids), and two filters that
    disagree are a leak waiting for a caller that skips the first.
    """
    tz = primary_tz() or datetime.now().astimezone().tzinfo
    rows = sorted(
        (s for s in samples if not account_uuid or s.uuid == account_uuid),
        key=lambda s: s.ts,
    )
    if not rows:
        return None

    now_ts = now.timestamp()
    daily, recent_24h, recent_48h, hourly = seven_day_envelope(rows, now)
    if not daily:
        return None

    today = datetime.fromtimestamp(now_ts, tz).date().toordinal()
    weights: dict[int, float] = {}
    burns: dict[int, float] = {}
    for day, burn in daily.items():
        if day >= today:
            continue  # today is partial; never a training day
        dow = day % 7  # date.toordinal(): day 1 = Mon, so %7 -> 0=Sun..6=Sat
        w = 0.5 ** ((today - day) / FORECAST_HALF_LIFE_DAYS)
        weights[dow] = weights.get(dow, 0.0) + w
        burns[dow] = burns.get(dow, 0.0) + w * burn

    if not weights:
        # Every credited day was today, and today is never a training day. The
        # profile that falls out is seven -1s with days_history 0 — useless to
        # read and actively harmful to publish: this cache is SHARED, and an
        # empty profile stamped with a current timestamp silences the walk on
        # every surface that reads it until the hour turns. Nothing learned,
        # nothing written.
        return None

    profile = {
        str(d): round(burns[d] / weights[d], 2) if weights.get(d) else -1
        for d in range(7)
    }
    forecast = {
        "schema": FORECAST_SCHEMA,
        "computed_at": int(now_ts),
        "days_history": sum(1 for d in daily if d < today),
        "recent_24h": round(recent_24h, 2),
        "recent_48h": round(recent_48h, 2),
        "weekday_profile": profile,
    }

    hour_burn = [0.0] * 24
    for (day, hour), burn in hourly.items():
        if day >= today:
            continue  # same rule as the weekdays: today is partial
        hour_burn[hour] += 0.5 ** ((today - day) / FORECAST_HALF_LIFE_DAYS) * burn
    total = sum(hour_burn)
    if total > 0:
        # share of the week's burn * 24 = a multiplier on the daily mean;
        # floor first (a rest hour is a tenth of a uniform hour, not zero),
        # then scale the floored shape back to mean exactly 1
        mult = [max(b / total * 24, FORECAST_HOUR_FLOOR) for b in hour_burn]
        scale = 24 / sum(mult)
        forecast["hour_profile"] = {
            str(h): round(m * scale, 2) for h, m in enumerate(mult)
        }
    return forecast


def read_forecast_cache(alias: str) -> dict | None:
    """A shared profile someone already built, if it is one we can read.

    Freshness is necessary and not sufficient: the schema has to match too,
    or a partial write by a co-writer gets trusted for the rest of the hour.
    When it does match this is the interop win — statusline scans the whole
    log hourly and computes strictly more than ccpace does (the exchange
    rate, the per-model profile, the price join). Recomputing the overlap
    would cost a second full scan to arrive at the same weekday numbers.
    """
    path = account_dir(alias) / "forecast.cache"
    try:
        cached = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(cached, dict) or cached.get("schema") != FORECAST_SCHEMA:
        return None
    age = datetime.now(timezone.utc).timestamp() - cached.get("computed_at", 0)
    if age >= FORECAST_REBUILD_SEC or not isinstance(
        cached.get("weekday_profile"), dict
    ):
        return None
    return cached


def write_forecast_cache(alias: str, forecast: dict) -> None:
    """Publish the profile into the shared store — by MERGE, never by replace.

    statusline computes a superset of these fields off the same log: the
    cross-window exchange rate, the per-model weekly profile, the dollars a
    quota point costs. Writing this dict flat over the file dropped all of
    them every time ccpace ran, and the tools that read them said "still
    learning" until the next hourly rebuild. A writer owns the keys it
    computes and nothing else.

    The schema stamp is the claim that goes with it: the weekday numbers
    below this line are the envelope model. Do not stamp what you did not
    compute.
    """
    path = account_dir(alias) / "forecast.cache"
    owners = dir_owners(path.parent)
    if owners and owners != {(forecast.get("corpus") or {}).get("uuid")}:
        return  # another account's directory: a profile is one account's habits
    try:
        merged: dict = {}
        if path.is_file():
            prev = json.loads(path.read_text())
            if isinstance(prev, dict):
                if (
                    prev.get("schema") == FORECAST_SCHEMA
                    and forecast["computed_at"] - prev.get("computed_at", 0)
                    < FORECAST_REBUILD_SEC
                ):
                    return  # someone of our own schema got here first
                merged = prev
        merged.update(forecast)
        path.parent.mkdir(parents=True, exist_ok=True)
        write_store_json(path, merged)
    except (OSError, json.JSONDecodeError, ValueError):
        pass


def hour_multipliers(forecast: dict | None) -> list[float] | None:
    """The learned shape of a day, or None when there is nothing to trust.

    24 multipliers by local hour, already floored and normalized by whoever
    built them (see weekday_burn_forecast) — a reader only checks that what
    it got is that shape: all 24 keys, every value numeric in [0, 24], mean
    in [0.9, 1.1]. Anything else is a co-writer's dialect or a truncated
    write, and the answer is None, which every caller reads as flat.

    A bad hour shape NEVER silences the walk. The weekday guards decide
    whether a forecast exists at all; this one only decides whether the
    forecast knows when you sleep.
    """
    profile = (forecast or {}).get("hour_profile")
    if not isinstance(profile, dict):
        return None
    mult: list[float] = []
    for hour in range(24):
        value = profile.get(str(hour))
        if not isinstance(value, (int, float)) or not 0 <= value <= 24:
            return None
        mult.append(float(value))
    if not 0.9 <= sum(mult) / 24 <= 1.1:
        return None
    return mult


def local_hour_segments(
    start: datetime, end: datetime, tz
) -> Iterator[tuple[datetime, datetime, float]]:
    """Cut [start, end) at LOCAL hour boundaries; yield (utc, local, seconds).

    The step is measured in absolute seconds off the local clock's own
    minute, never by adding an hour to a wall clock: on a spring-forward day
    02:00 + 1h is 03:00 at the SAME instant, and a walk that steps by wall
    time stands still there forever. Segments are at most an hour, so a week
    is at most 169 of them.
    """
    cursor = start.astimezone(timezone.utc)
    stop = end.astimezone(timezone.utc)
    while cursor < stop:
        local = cursor.astimezone(tz)
        span = 3600 - (local.minute * 60 + local.second + local.microsecond / 1e6)
        segment_end = min(cursor + timedelta(seconds=span), stop)
        yield cursor, local, (segment_end - cursor).total_seconds()
        cursor = segment_end


def awake_seconds(mult: list[float], start: datetime, end: datetime) -> float:
    """How much of [start, end) you are likely to be awake for.

    An hour whose multiplier is under REST_MULT_MAX is rest, and rest is not
    runway. One implementation for every surface that asks: the budget's
    `~N awake` and the ledger's dim cells are two readings of this number,
    and two surfaces that disagree about how much of the week you are awake
    for is the same failure as disagreeing about how much of it is left.
    """
    tz = primary_tz() or datetime.now().astimezone().tzinfo
    return sum(
        seconds
        for _, local, seconds in local_hour_segments(start, end, tz)
        if mult[local.hour] >= REST_MULT_MAX
    )


def slot_is_rest(mult: list[float], start: datetime, end: datetime) -> bool:
    """Is this 5h ledger slot one you will sleep through?

    Classified by the slot's whole WALL SPAN, never by the hour it opens in:
    a slot that starts at 22:00 is most of an evening and a slot that starts
    at 02:00 is not, and both of them straddle the onset of the same night.
    Under REST_SLOT_AWAKE_MIN_SECS of waking time the slot is capacity that
    is on the grid without really being available.
    """
    return awake_seconds(mult, start, end) < REST_SLOT_AWAKE_MIN_SECS


def project_week(
    forecast: dict | None,
    entry: dict,
    now: datetime,
    access_end: datetime | None = None,
) -> tuple[float, datetime | None] | None:
    """Where the 7d pool lands, and when it dries if it does.

    Walks the rest of the window hour by local hour against the learned
    weekday profile, shaped by the learned hour profile and blending the
    last 24h over the first day so a hot streak escalates before the weekday
    average catches up. Returns `(landing_pct, dry_dt | None)` with the
    landing CAPPED AT 100, or None when the profile has no standing to speak.

    The hour shape is what keeps the dry-out honest. A flat walk spends the
    night at the daytime rate and puts the wall at 03:00 — a false alarm at
    11pm, a missed warning at 09:00. With `hour_profile` absent or invalid
    every multiplier is 1 and this is the day walk exactly, to the point
    where the tests assert it.

    The 24h blend rule is unchanged and now lands where it says it does:
    it is tested at the start of each SEGMENT, and a segment used to be a
    calendar day, so a blend that began at 15h ran to 39h. An hour segment
    ends it at 24h.

    The cap is the point. Utilization cannot exceed the pool: a projection
    of 177% is not a landing, it is a wall plus the burn that never happens
    — and printed as "lands ~177%" beside a budget line saying 61% it made
    the reader arbitrate between two numbers, neither of which was the
    fact. The fact is the DATE the pool runs out, which is what dry_dt is
    for.

    Silent when:
      - the profile is short of FORECAST_MIN_DAYS (a model with no data is
        decoration);
      - any weekday claims to average more than the whole pool per day —
        no real one can, so the profile came from a broken accountant and
        corrupt input earns silence, not a forecast;
      - the window is younger than SEVEN_DAY_YOUNG_SEC — the profile
        describes the windows before this one and the 24h blend describes
        a day on the far side of the reset;
      - nothing has been spent yet.

    When access ends before the reset the walk stops at the boundary the
    budget already stops at — one horizon per block, never two (the
    ledger's ┤, the budget's count and this projection describe one span).
    """
    if not forecast or forecast.get("days_history", 0) < FORECAST_MIN_DAYS:
        return None
    if entry["util"] <= 0 or entry["length"] - entry["remaining"] < SEVEN_DAY_YOUNG_SEC:
        return None
    profile = forecast.get("weekday_profile") or {}
    rates = [v for v in profile.values() if isinstance(v, (int, float))]
    if not rates or any(v > 100 for v in rates):
        return None
    known = [v for v in rates if v >= 0]
    if not known:
        return None
    fallback = sum(known) / len(known)
    recent_24h = min(100.0, max(0.0, float(forecast.get("recent_24h", 0) or 0)))

    tz = primary_tz() or datetime.now().astimezone().tzinfo
    mult = hour_multipliers(forecast) or [1.0] * 24
    horizon = entry["reset_dt"]
    if access_end is not None and access_end < horizon:
        horizon = access_end

    remaining = 100 - entry["util"]
    burned = 0.0
    dry: datetime | None = None
    for cursor, local, seconds in local_hour_segments(now, horizon, tz):
        rate = profile.get(str(local.date().toordinal() % 7), -1)
        if rate < 0:
            rate = fallback
        if (cursor - now).total_seconds() < 86400:
            rate = max(rate, recent_24h)
        rate *= mult[local.hour]
        step = rate * seconds / 86400
        if dry is None and rate > 0 and burned + step >= remaining:
            dry = (
                cursor + timedelta(seconds=(remaining - burned) / rate * 86400)
            ).astimezone(tz)
        burned += step
    return min(100.0, entry["util"] + burned), dry


# How long a provider response (Codex, Sub2API) is shared between processes
# before a forced refresh asks again.
SHARED_USAGE_FRESH_SEC = 60


# The strip's baseline: a window that ran and cost nothing. ▁ is the
# shortest bar of the same Block Elements run as ▂▃▄▅▆▇█, so the zero line
# and the bars share one font, one advance width and one baseline. It used
# to be ˍ (U+02CD MODIFIER LETTER LOW MACRON) — a spacing modifier LETTER,
# which terminals resolve through the text face while the bars fall back to
# the box-drawing one, and the seam showed on every row that held both.
# Burn therefore starts one rung up, at ▂; ▅ and above keep their old
# thresholds, so a fully burned window reads the height it always did.
LEDGER_BASE_GLYPH = "▁"


def burn_glyph(cost: float) -> str:
    """Height ∝ 7d points a window cost. Under a point is the baseline."""
    if cost < 1:
        return LEDGER_BASE_GLYPH
    for hi, glyph in ((2, "▂"), (4, "▃"), (7, "▄"), (11, "▅"),
                      (15, "▆"), (20, "▇")):
        if cost <= hi:
            return glyph
    return "█"


def format_window_ledger(
    entry: dict,
    costs: dict[int, float],
    span: tuple[float, float] | None,
    now: datetime,
    width: int = WEEK_STRIP_WIDTH,
    color: bool = True,
    access_end: datetime | None = None,
    forecast: dict | None = None,
) -> str:
    """The 7d period as its 5h windows: what each cost, and what is left.

    One cell per 5h slot on a fixed grid from the period start, a thin gap
    at each local midnight so days read as clusters:
      ▂▃▄▅▆▇█   a window that ran, height ∝ 7d points it burned
      ▁         a window that ran nothing (store was watching, saw no burn)
      ░         unknown — outside the sample store's coverage
      ▮         the window you are in now
      ▯         a window still ahead of you (the hollow of ▮: an empty slot)
      ▯ dim     ahead, but you will sleep through most of it
      ┤         access ends here — the strip stops, those windows are not yours
    Unknown and idle are deliberately different glyphs: drawing a gap in
    the record as an idle session is the one lie this surface must not
    tell.

    The night is the one refinement carried by tint alone, and it is the one
    case where that is honest: a dim ▯ is still a window ahead of you, so a
    reader who cannot see the tint loses nothing they could have acted on —
    it says only how likely that capacity is to be reachable. The future
    stops being one number and becomes a SHAPE. Gated on the same evidence
    the walk needs (a valid hour_profile and FORECAST_MIN_DAYS of history);
    unlearned, the row is byte-for-byte what it was. ▮ and every history
    cell are untouched — and no cell ahead is ever a verdict: the dry
    projection stays in the advice row, which states the exact time.

    The cells are a GRID anchored to the period start, not a row of your
    real 5h windows — those are anchored to the 5h reset, which is only in
    phase with the 7d one by coincidence, and 34 cells span 170h against a
    168h period besides. That grid is what makes the history readable (it
    is why a day's worth of windows lands under one day), and it is why the
    hollow run right of ▮ can sit one cell either side of the budget line's
    count. Measured across a full week of positions the gap is bounded at
    one and the two agree about three times in four. The SENTENCE owns the
    number: it comes from real clocks (windows_ahead), and this row does not
    re-derive it off a drawing. The dim cells sit under the same tolerance,
    and for the same reason: they are grid slots, `~N awake` is clocks.
    """
    period_start = window_period_start(entry)
    mult = None
    if (forecast or {}).get("days_history", 0) >= FORECAST_MIN_DAYS:
        mult = hour_multipliers(forecast)
    now_ts = now.timestamp()
    now_slot = int((now_ts - period_start) // WINDOW_5H_SEC)
    end_slot = None
    if access_end is not None and access_end < entry["reset_dt"]:
        # first fully-unusable slot; the slot containing the end is still
        # (partially) spendable, so it keeps its normal glyph
        off = access_end.timestamp() - period_start
        end_slot = max(int((off + WINDOW_5H_SEC - 1) // WINDOW_5H_SEC), now_slot + 1)

    cells: list[tuple[str, str]] = []  # (glyph, role)
    prev_day = None
    for i in range(width):
        # a thin gap where a local calendar day begins, in HISTORY only:
        # days read as clusters — and a day that held five windows shows
        # it — without a ruler; the run from ▮ on stays contiguous (a gap
        # right after the now-marker read as a phantom cell). Same rhythm
        # as claude-code-statusline's week row.
        if i < now_slot:
            day = datetime.fromtimestamp(period_start + i * WINDOW_5H_SEC).date()
            if prev_day is not None and day != prev_day:
                cells.append((" ", "gap"))
            prev_day = day
        if end_slot is not None and i >= end_slot:
            cells.append(("┤", "end"))
            break
        if i < now_slot:
            slot_start = period_start + i * WINDOW_5H_SEC
            if i in costs:
                glyph = burn_glyph(costs[i])
                # a sampled window under 1% and an idle one both mean "cost
                # me nothing" — one glyph, one tint, no colour-only meaning
                cells.append((glyph, "idle" if glyph == LEDGER_BASE_GLYPH else "burn"))
            elif span and span[0] <= slot_start + WINDOW_5H_SEC and slot_start <= span[1]:
                cells.append((LEDGER_BASE_GLYPH, "idle"))
            else:
                cells.append(("░", "unknown"))
        elif i == now_slot:
            cells.append(("▮", "now"))
        else:
            # A future cell is a slot, never a verdict. A dry projection
            # used to overwrite these as red × — and read, live, as
            # DELETED windows (statusline v0.39.0, same day the unfold
            # exposed the run). The wall already has an owner with better
            # gates and an exact time: the `7d dry ~...` advice row under
            # this ledger. Cells carry the shape; the sentence does the
            # warning.
            slot_start = period_start + i * WINDOW_5H_SEC
            rest = mult is not None and slot_is_rest(
                mult,
                datetime.fromtimestamp(slot_start, timezone.utc),
                datetime.fromtimestamp(slot_start + WINDOW_5H_SEC, timezone.utc),
            )
            cells.append(("▯", "rest" if rest else "future"))

    if not color or not supports_color():
        return "".join(g for g, _ in cells)

    tint = {
        "burn": GREEN if entry["util"] < 60 else (YELLOW if entry["util"] < 80 else RED),
        "idle": DIM,
        "unknown": DIM,
        "now": BOLD,
        "future": "",
        "rest": DIM,
        "end": YELLOW,
        "gap": "",
    }
    out, current = [], None
    for glyph, role in cells:
        if role != current:
            out.append(RESET + tint[role])
            current = role
        out.append(glyph)
    return "".join(out) + RESET


def format_stale_badge(stale: dict) -> str:
    """`(stale 12m · !429)` — statusline's !badge vocabulary; the next
    attempt is the next poll, which the watch footer already counts down."""
    code = str(stale.get("code") or "")

    def short(secs: int) -> str:
        return f"{secs}s" if secs < 60 else format_duration(secs)

    if code == "idle":
        # not a failure: no Claude Code session has heard from the API since
        # these numbers — the age says how long
        return f"(idle {short(int(stale.get('age', 0)))})"
    if code == "429":
        why = "!429"
    elif code in ("401", "403"):
        why = "!auth"
    elif code.startswith("5"):
        why = "!5xx"
    elif code == "000":
        why = "!net"
    else:
        why = "!"
    return f"(stale {short(int(stale.get('age', 0)))} · {why})"


def format_duration(seconds: int) -> str:
    """Format duration in human-readable format."""
    if seconds <= 0:
        return "expired"

    days = seconds // 86400
    hours = (seconds % 86400) // 3600
    mins = (seconds % 3600) // 60

    if days > 0:
        return f"{days}d {hours}h"
    elif hours > 0:
        return f"{hours}h {mins}m"
    else:
        return f"{mins}m"


def parse_reset_dt(value: str | None) -> datetime | None:
    """Parse ISO resets_at timestamp. Returns None on missing/invalid."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def no_five_hour_cap(data: dict) -> bool:
    """`five_hour: null` and no `session` limit: the plan has no 5h cap.
    An idle 5h window is an object whose `resets_at` is null, not this."""
    return (
        "five_hour" in data
        and data["five_hour"] is None
        and not any(
            isinstance(lim, dict) and lim.get("kind") == "session"
            for lim in data.get("limits") or []
        )
    )


def analyze_windows(data: dict, now: datetime) -> list[dict]:
    """Derive timing/pace metrics per rate-limit window.

    Window start is not in the API but is derivable: start = resets_at - length.
    pace = usage_fraction / elapsed_fraction (>1 means on track to cap early).
    cap_eta = linear projection of when utilization hits 100%.
    """
    windows: list[dict] = []

    def add(
        name: str, util: int, resets_at: str | None, length: int, active: bool = False
    ) -> None:
        reset_dt = parse_reset_dt(resets_at)
        if not reset_dt:
            return
        remaining = (reset_dt - now).total_seconds()
        if remaining <= 0 or remaining > length:
            return
        elapsed = length - remaining
        elapsed_frac = elapsed / length
        pace = None
        cap_eta = None
        if util > 0 and elapsed_frac >= PACE_MIN_ELAPSED_FRAC:
            pace = (util / 100) / elapsed_frac
            if util < 100:
                cap_eta = now + timedelta(seconds=(100 - util) * elapsed / util)
        windows.append(
            {
                "name": name,
                "util": util,
                "reset_dt": reset_dt,
                "length": length,
                "remaining": remaining,
                "elapsed_frac": elapsed_frac,
                "pace": pace,
                "cap_eta": cap_eta,
                "active": active,
            }
        )

    five = data.get("five_hour") or {}
    add(
        "5h", int(five.get("utilization", 0) or 0), five.get("resets_at"), WINDOW_5H_SEC
    )

    seven = data.get("seven_day") or {}
    add(
        "7d",
        int(seven.get("utilization", 0) or 0),
        seven.get("resets_at"),
        WINDOW_7D_SEC,
    )

    for lim in data.get("limits") or []:
        scope = lim.get("scope")
        if not scope:
            continue
        model = (scope.get("model") or {}).get("display_name") or lim.get("kind") or "??"
        kind = lim.get("kind") or ""
        length = (
            WINDOW_5H_SEC if ("five" in kind or "session" in kind) else WINDOW_7D_SEC
        )
        add(
            model,
            int(lim.get("percent", 0) or 0),
            lim.get("resets_at"),
            length,
            bool(lim.get("is_active")),
        )

    return windows


def format_cap_eta(dt: datetime, short: bool) -> str:
    """Format projected cap time; short (HH:MM) for 5h windows, weekday for 7d."""
    formatted = format_reset_short(dt) if short else format_reset_weekday(dt)
    return formatted.lstrip("@")


def windows_ahead(seven: dict, five: dict | None) -> int:
    """How many 5h windows are still AHEAD of the one you are in.

    The current window is where you are, not what you have left: the ledger
    already draws it as ▮ and the 5h row already prices it, so counting it
    again makes `▮ + 9` read as ten. What remains once it closes is
    (7d left - 5h left), and a partial window at the end of the week is
    still a window you can spend, so that divides up.

    Two properties fall out and both matter: the number holds still inside a
    window (both clocks tick down together, so their difference does not
    move) and it steps down by exactly one at each 5h rollover — a countdown
    you can trust rather than a reading that drifts mid-window. With no live
    5h window there is nothing to exclude and the whole 7d remainder is
    ahead. Same definition as statusline's `windows_ahead`; the two surfaces
    print this number beside each other and may not disagree.
    """
    rest = seven["remaining"] - (five["remaining"] if five else 0)
    if rest <= 0:
        return 0
    return int((rest + WINDOW_5H_SEC - 1) // WINDOW_5H_SEC)


def awake_windows(
    mult: list[float], now: datetime, start_sec: float, end_sec: float
) -> int:
    """How many of the windows ahead you are actually awake for.

    Same span `windows_ahead` counts — from the end of the window you are in
    to the end of the week — with the hours you sleep taken out of it: an
    hour whose multiplier is under REST_MULT_MAX is rest, and rest is not
    runway. Ceils for the same reason windows_ahead ceils: a partial window
    is still a window you can spend.

    This is what makes the ration honest. Dividing the headroom by calendar
    windows rations you across windows you sleep through, so the number the
    reader is asked to hit is lower than the one they can actually spend.
    Callers clamp it to windows_ahead (the two describe one horizon, and the
    awake count may never exceed the count it refines).
    """
    awake = awake_seconds(
        mult,
        now + timedelta(seconds=max(0.0, start_sec)),
        now + timedelta(seconds=end_sec),
    )
    return int((awake + WINDOW_5H_SEC - 1) // WINDOW_5H_SEC)


def scoped_strand(windows: list[dict], seven: dict) -> tuple[str, int, int] | None:
    """What a 7d point buys in the model-scoped pool, and what strands.

    Two pools, one wall: the account's 7d cap ends the week for every model,
    so a model-scoped weekly cap draining slower than the account's never
    empties. Live case: 7d at 81%, the scoped pool at 63% — that pool looks
    like it has 37 points left, and 22 of them expire.

    Both counters start at the same reset instant, so their ratio IS this
    week's mix rate (scoped points per 7d point) and the reading needs no
    history at all:

        mix       = scope / seven
        reachable = (100 - seven) * mix
        strand    = 100 * (seven - scope) / seven   == (100 - scope) - reachable

    Measured against corpus mining on the same week (dF/dS 0.77 vs a live
    ratio of 0.78): the ratio is the estimator, not an approximation of one.
    The pure-scope coupling — what a scoped point costs the account when you
    run only that model — is NOT published: n=22 and the band is wide enough
    to be fluent and wrong.

    Returns (name, reachable, scope headroom) for the pool worth naming, or
    None when the reading would not be honest: a wall further than
    SCOPE_SAME_WALL_SEC from the 7d's (two walls, two weeks, no ratio), a 7d
    window too young to have a mix yet, either pool capped (that is its own
    notice), a 7d under SCOPE_MIX_MIN_7D (nothing binds yet), a scope under
    SCOPE_MIX_MIN_SCOPE (an untouched model is the underuse question), or a
    strand under SCOPE_STRAND_MIN_PCT (two pools that drain together).

    Where no model is running, the deepest scoped pool answers — unless one
    declares itself active, which is a better claim than depth.
    """
    scoped = [w for w in windows if w["length"] == WINDOW_7D_SEC and w["name"] != "7d"]
    if not scoped:
        return None
    active = [w for w in scoped if w["active"]]
    pick = max(active or scoped, key=lambda w: w["util"])

    if seven["length"] - seven["remaining"] < SEVEN_DAY_YOUNG_SEC:
        return None
    if abs((pick["reset_dt"] - seven["reset_dt"]).total_seconds()) > SCOPE_SAME_WALL_SEC:
        return None
    scope, account = pick["util"], seven["util"]
    if scope >= 100 or account >= 100:
        return None
    if account < SCOPE_MIX_MIN_7D or scope < SCOPE_MIX_MIN_SCOPE:
        return None
    if round(100 * (account - scope) / account) < SCOPE_STRAND_MIN_PCT:
        return None
    return pick["name"], round((100 - account) * scope / account), 100 - scope


# --- limit-reset grants (payload section `cedar_ember`) ---
#
# claude.ai gives out limit resets as grants with an end date: "Free limit
# reset", model-launch resets. Each one clears the windows named in `clears`,
# `resets_left` times. When a grant ends, it is gone, used or not. ccpace only
# READS grants. Redeeming one is a click on claude.ai/settings/usage, and
# nothing in this file makes that call.
#
# `clears` names payload sections: `five_hour` is the 5h window and
# `seven_day` is the account's weekly pool. `seven_day_overage_included`
# matched the model-scoped weekly limit in every capture (13 vs Fable's 12.8),
# so it is drawn under that model's name. That mapping is an inference, not a
# documented contract.

GRANT_WARN_SEC = 48 * 3600  # an unused grant this close to its end is a wall row
GRANT_URGENT_SEC = 12 * 3600  # ...and earns a second, louder notification
GRANT_SCOPED_KEY = "seven_day_overage_included"
GRANT_REDEEM_AT = "claude.ai/settings/usage"


def live_grants(data: dict, now: datetime) -> list[dict]:
    """Grants that can still be spent: resets left, started, not ended, not
    paused. Soonest-ending first, each with its parsed `ends_dt`."""
    section = data.get("cedar_ember")
    if not isinstance(section, dict):
        return []
    grants = []
    for grant in section.get("grants") or []:
        if not isinstance(grant, dict) or grant.get("paused"):
            continue
        if int(grant.get("resets_left") or 0) <= 0:
            continue
        ends = parse_reset_dt(grant.get("ends_at"))
        starts = parse_reset_dt(grant.get("starts_at"))
        if not ends or ends <= now or (starts and starts > now):
            continue
        grants.append({**grant, "ends_dt": ends})
    return sorted(grants, key=lambda g: g["ends_dt"])


def grant_usable_now(data: dict, grant: dict, now: datetime) -> bool:
    """The server's own verdict, plus the account-wide cooldown it states."""
    cooldown = parse_reset_dt((data.get("cedar_ember") or {}).get("cooldown_until"))
    return grant.get("usable_now") is True and not (cooldown and cooldown > now)


def scoped_pool_name(data: dict) -> str:
    """The model behind `seven_day_overage_included`: the one scoped weekly
    limit's model, or plain `scoped` when there are none or several."""
    names = {
        ((lim.get("scope") or {}).get("model") or {}).get("display_name")
        for lim in data.get("limits") or []
        if isinstance(lim, dict) and lim.get("kind") == "weekly_scoped"
    }
    names.discard(None)
    return names.pop().lower() if len(names) == 1 else "scoped"


def grant_pool(data: dict, grant: dict) -> str:
    """The widest pool a grant clears, which is what it is worth spending on."""
    clears = grant.get("clears") or []
    if "seven_day" in clears:
        return "7d"
    if GRANT_SCOPED_KEY in clears:
        return scoped_pool_name(data)
    return "5h"


def grant_clears_text(data: dict, grant: dict) -> str:
    """What spending the grant now would hand back, from the grant's own
    `percent_used`. Pools at 0% are left out: clearing them buys nothing."""
    label = {"five_hour": "5h", "seven_day": "7d", GRANT_SCOPED_KEY: scoped_pool_name(data)}
    used = grant.get("percent_used") or {}
    parts = [
        f"{label.get(key, key)} {round(used[key])}%"
        for key in grant.get("clears") or []
        if isinstance(used.get(key), (int, float)) and used[key] > 0
    ]
    return f"clears {', '.join(parts)}" if parts else "nothing to clear yet"


def format_grant_end(dt: datetime, now: datetime) -> str:
    """A weekday inside the week, a date beyond it (`Mar 9`)."""
    if (dt - now).total_seconds() <= WINDOW_7D_SEC:
        return format_cap_eta(dt, False)
    t = dt.astimezone(primary_tz())
    return f"{t.strftime('%b')} {t.day}"


def grant_for_wall(grants: list[dict], key: str, at: datetime) -> list[dict]:
    """Grants that clear `key` and are still live at `at`, cheapest first.
    A grant that clears fewer pools is the one to spend, because the wider
    one is worth more on a later wall. Ties go to the one that ends first."""
    fits = [g for g in grants if key in (g.get("clears") or []) and g["ends_dt"] > at]
    return sorted(fits, key=lambda g: (len(g.get("clears") or []), g["ends_dt"]))


def seven_wall_tail(data: dict, grants: list[dict], wall: datetime, now: datetime) -> str:
    """What happens at the 7d wall. A grant that outlives the wall replaces
    the hard stop. A grant that ends before it is named, because it is gone
    by then."""
    if fits := grant_for_wall(grants, "seven_day", wall):
        left = sum(int(g.get("resets_left") or 0) for g in fits)
        return (
            f"; a limit reset clears it ({left} left, "
            f"until {format_grant_end(fits[0]['ends_dt'], now)})"
        )
    extra = data.get("extra_usage") or {}
    tail = "; then extra usage billing" if extra.get("is_enabled") else "; then hard stop until reset"
    if early := [g for g in grants if "seven_day" in (g.get("clears") or [])]:
        tail += f" · limit reset ends {format_grant_end(early[0]['ends_dt'], now)}, before the wall"
    return tail


def grant_expiry_advice(
    data: dict, grants: list[dict], seven: dict | None, now: datetime
) -> tuple[str, str] | None:
    """The soonest grant, when its end is close enough to lose it."""
    if not grants or (grants[0]["ends_dt"] - now).total_seconds() > GRANT_WARN_SEC:
        return None
    grant = grants[0]
    msg = f"limit reset expires ~{format_cap_eta(grant['ends_dt'], False)} unused"
    if seven and grant["ends_dt"] < seven["reset_dt"]:
        gap = (seven["reset_dt"] - grant["ends_dt"]).total_seconds()
        msg += f", {format_duration(int(gap))} before 7d reset"
    return ("warn", f"{msg} · {grant_clears_text(data, grant)} · {GRANT_REDEEM_AT}")


def grant_summary(data: dict, grants: list[dict], now: datetime) -> str | None:
    """One line for every grant: `resets: 7d ×1 until Tue 15 20:59 · fable ×3 until Mar 9`."""
    pools: dict[str, list[dict]] = {}
    for grant in grants:
        pools.setdefault(grant_pool(data, grant), []).append(grant)
    if not pools:
        return None
    mult = "×" if supports_unicode() else "x"
    parts = [
        f"{pool} {mult}{sum(int(g.get('resets_left') or 0) for g in group)} "
        f"until {format_grant_end(group[0]['ends_dt'], now)}"
        for pool, group in pools.items()
    ]
    return "resets: " + " · ".join(parts)


def grant_inventory(data: dict, now: datetime) -> dict | None:
    """Claude's grants in the calendar's banked-reset shape (the one Codex's
    `rate_limit_reset_credits` uses): one credit per reset left. None when
    the payload has no grant section at all, which is not the same as zero."""
    if not isinstance(data.get("cedar_ember"), dict):
        return None
    credits = [
        {"expires_at": g.get("ends_at"), "status": "available"}
        for g in live_grants(data, now)
        for _ in range(int(g.get("resets_left") or 0))
    ]
    return {"available_count": len(credits), "credits": credits}


def build_advice(
    data: dict,
    windows: list[dict],
    access: tuple[datetime, str] | None = None,
    projection: tuple[float, datetime | None] | None = None,
    now: datetime | None = None,
    forecast: dict | None = None,
) -> list[tuple[str, str]]:
    """Derive pace warnings and weekly budgeting hints from window metrics.

    access = (end, note) truncates the budget when paid access stops
    before the 7d reset — a stated trial end, or the derived sub period
    end assumed binding (see get_access_end). Windows you cannot spend
    are not budget. Returns [(level, message)] with level "warn" or "info".

    projection = project_week's (landing, dry) when the learned profile can
    speak. It is the SAME number the budget line lands on and the same one
    the dry warning is drawn from — one model per block. Without it the
    landing falls back to linear pace, which can only ever restate the week
    so far. Either way there is exactly one answer to "where does this end
    up" on screen, and the line says which model gave it.

    forecast = the same cache project_week walked. Only the hour shape is
    read here, and only to say how many of the windows ahead you are awake
    for — the ration is what you can SPEND, and you cannot spend a window
    you sleep through.
    """
    access_end, access_note = access if access else (None, "")
    now = now or datetime.now(timezone.utc)
    advice: list[tuple[str, str]] = []
    seven_warned = False
    seven = next((w for w in windows if w["name"] == "7d"), None)
    grants = live_grants(data, now)

    for w in windows:
        name, util, pace = w["name"], w["util"], w["pace"]
        if util >= 100:
            parts = [f"{name} capped"]
            # A spent session window is not an exhausted week. Claude Code
            # may offer /low-priority here, but eligibility and its separate
            # allowance do not exist in /api/oauth/usage, so ccpace states
            # only what it can prove: the weekly pool still behind the wall.
            if name == "5h" and seven and seven["util"] < 100:
                parts.append(f"{100 - seven['util']}% of 7d left")
            parts.append(f"back {format_reset_weekday(w['reset_dt'])}")
            # A grant that clears this wall beats waiting for it. Never
            # offered for 5h: that wall lifts within hours on its own.
            key = "seven_day" if name == "7d" else None if name == "5h" else GRANT_SCOPED_KEY
            if key and any(
                grant_usable_now(data, g, now) for g in grant_for_wall(grants, key, now)
            ):
                parts.append(f"a limit reset clears it now ({GRANT_REDEEM_AT})")
            advice.append(("warn", " · ".join(parts)))
            if name == "7d":
                seven_warned = True
            continue
        if (
            pace is not None
            and pace >= PACE_WARN_RATIO
            and util >= PACE_WARN_MIN_UTIL
            and w["cap_eta"] is not None
            and w["cap_eta"] < w["reset_dt"]
        ):
            short = w["length"] <= WINDOW_5H_SEC
            gap = (w["reset_dt"] - w["cap_eta"]).total_seconds()
            msg = (
                f"{name} pace {pace:.1f}x - cap ~{format_cap_eta(w['cap_eta'], short)}, "
                f"{format_duration(int(gap))} before reset"
            )
            if name == "7d":
                msg += seven_wall_tail(data, grants, w["cap_eta"], now)
                seven_warned = True
            advice.append(("warn", msg))

    # The learned walk speaks before linear pace: it can warn on a quiet
    # Friday about your heavy Tuesday, where pace can only ever measure the
    # week so far — and a week whose Tuesday burns 28%/day and whose Sunday
    # burns 6%/day is not a line. When it says the pool dries before the
    # reset, that is the fact worth a warn row: a DATE, not a percentage
    # above 100. Guarded by the same `seven_warned` flag the pace warning
    # uses, so the block never carries two walls for one window.
    if seven and projection and projection[1] is not None and not seven_warned:
        dry = projection[1]
        gap = (seven["reset_dt"] - dry).total_seconds()
        msg = (
            f"7d dry ~{format_cap_eta(dry, False)}, "
            f"{format_duration(int(gap))} before reset"
        )
        msg += seven_wall_tail(data, grants, dry, now)
        advice.append(("warn", msg))
        seven_warned = True

    # A grant about to end unused is a wall too: what it would hand back is
    # lost at a known time. The summary below names every other grant, so
    # the one this row is about is not printed twice.
    if expiring := grant_expiry_advice(data, grants, seven, now):
        advice.append(expiring)
    if summary := grant_summary(data, grants[1:] if expiring else grants, now):
        advice.append(("info", summary))

    # budget line: one frame, left to right — runway, the ration, the
    # landing; degrades when the week is nearly over
    if seven:
        # First, what the budget's headroom is worth in the OTHER pool. The
        # 7d cap ends the week for every model, so a scoped pool draining
        # slower than the account's has points on it that no amount of this
        # week's mix will reach. It sits above the budget line because it
        # qualifies the very headroom the budget then rations, and it is an
        # opportunity rather than a wall: the strand is what running that
        # model heavier would buy back.
        if mix := scoped_strand(windows, seven):
            name, reachable, scope_left = mix
            advice.append(
                (
                    "info",
                    f"{name}: ~{reachable}% of its {scope_left}% left reachable "
                    f"at this mix · heavier {name} extracts more",
                )
            )
        five = next((w for w in windows if w["name"] == "5h"), None)
        # windows AHEAD of the one you are in — the same definition
        # statusline folds into `...▯(✕N)`, so the two surfaces cannot print
        # different counts for the same week
        sessions_left = windows_ahead(seven, five)
        horizon_sec = seven["remaining"]
        capped_by_end = False
        if access_end and access_end < seven["reset_dt"]:
            until_end = (access_end - now).total_seconds()
            end_windows = max(0, int((until_end + WINDOW_5H_SEC - 1) // WINDOW_5H_SEC))
            if end_windows < sessions_left:
                sessions_left = end_windows
                horizon_sec = until_end
                capped_by_end = True
        headroom = 100 - seven["util"]
        if sessions_left <= 0:
            # the week ends inside the window you are in: nothing ahead of
            # it, nothing to divide the headroom across
            parts = ["budget: last window"]
            if headroom > 0:
                parts.append(f"{headroom}% left")
        else:
            plural = "window" if sessions_left == 1 else "windows"
            parts = [f"budget: ~{sessions_left} {plural} left"]
            # The runway counts clock windows; the ration divides by the ones
            # you are awake for, and the clause beside it names the
            # denominator so the line stays self-describing. `~0 awake` is
            # not a ration, it is a rest day: say the count and stop, rather
            # than divide by a zero or print a rate nobody can spend.
            ration_by = sessions_left
            mult = hour_multipliers(forecast)
            if mult and (forecast or {}).get("days_history", 0) >= FORECAST_MIN_DAYS:
                awake = min(
                    sessions_left,
                    awake_windows(
                        mult, now, five["remaining"] if five else 0, horizon_sec
                    ),
                )
                if awake == 0:
                    ration_by = 0
                elif awake < sessions_left:
                    parts.append(f"~{awake} awake")
                    ration_by = awake
            if headroom > 0 and ration_by > 0:
                parts.append(f"{headroom / ration_by:.1f}%/window stays even")
        if capped_by_end:
            # the quota outlives your access: say which boundary bit
            parts.append(access_note or f"access ends {format_cap_eta(access_end, False)}")
        # Where the week ends up, from ONE model, named so the reader knows
        # which. `N%/window stays even` above is a RATION — spend that much
        # per window and the pool lands exactly on 100 — and this is a
        # PREDICTION. Two different futures share the line, and without the
        # attribution the reader has to guess which is which.
        if not capped_by_end:
            if projection:
                parts.append(f"lands ~{projection[0]:.0f}% on your pattern")
            elif seven["pace"] is not None and not seven_warned:
                parts.append(f"lands ~{min(100.0, seven['pace'] * 100):.0f}% at this pace")
        advice.append(("info", " · ".join(parts)))

    return advice


def advice_segment_hot(seg: str) -> bool:
    """Should this budget-line segment stop the eye?

    Access boundaries always do; a landing projection only once it
    heads for >= 90% of the pool.
    """
    if seg.startswith(("period ends", "trial ends", "access ends", "sub ")):
        return True
    if seg.startswith("lands ~"):
        try:
            return float(seg.split("~")[1].split("%")[0]) >= 90
        except (IndexError, ValueError):
            return False
    return False


def validate_executable(path_str: str) -> Path | None:
    """Validate that path is an executable file."""
    try:
        path = Path(path_str).expanduser().resolve()
    except (RuntimeError, ValueError):
        return None

    if not path.exists() or not path.is_file():
        return None
    if not os.access(path, os.X_OK):
        return None
    return path


def run_notifier(
    cmd: list[str], input_data: bytes | None = None, timeout: int = 5
) -> bool:
    """Run notification command with optional stdin. Returns success."""
    try:
        proc = subprocess.run(
            cmd,
            input=input_data,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0:
            stderr = proc.stderr.decode(errors="replace")[:200]
            LOGGER.warning("notifier exited %d: %s", proc.returncode, stderr)
            return False
        return True
    except subprocess.TimeoutExpired:
        LOGGER.warning("notifier timeout after %ds", timeout)
        return False
    except OSError as e:
        LOGGER.warning("notifier exec failed: %s", e)
        return False


def has_command(cmd: str) -> bool:
    """Is `cmd` on PATH? (`command -v` is a shell builtin — exec'ing it
    raised FileNotFoundError and took the whole watch loop down on Linux.)"""
    return shutil.which(cmd) is not None


def notify_macos(title: str, message: str) -> None:
    """Send macOS notification."""
    # Try terminal-notifier
    if has_command("terminal-notifier"):
        if run_notifier(["terminal-notifier", "-title", title, "-message", message]):
            return

    # Fallback to osascript with sound
    # Escape quotes for AppleScript
    escaped_title = title.replace('"', '\\"').replace("\\", "\\\\")
    escaped_msg = message.replace('"', '\\"').replace("\\", "\\\\")

    # Add sound for critical alerts (full/reset)
    sound_name = os.getenv("CCPACE_MACOS_SOUND", MACOS_ALERT_SOUND)
    sound = (
        f' sound name "{sound_name}"'
        if "full" in message.lower() or "reset" in message.lower()
        else ""
    )
    run_notifier(
        [
            "osascript",
            "-e",
            f'display notification "{escaped_msg}" with title "{escaped_title}"{sound}',
        ]
    )


def notify_linux(title: str, message: str) -> None:
    """Send Linux notification."""
    if not has_command("notify-send"):
        return
    urgency = "critical" if "full" in message.lower() else "normal"
    icon = "dialog-warning" if "full" in title.lower() else "dialog-information"
    run_notifier(["notify-send", "-u", urgency, "-i", icon, title, message])


# push channels, set once from flags/env at startup: {"ntfy": url, "bark": url}
NOTIFY_CHANNELS: dict[str, str] = {}

# event -> (ntfy priority, bark level); the two services grade differently
EVENT_SEVERITY = {
    "full": ("urgent", "critical"),
    "threshold": ("high", "timeSensitive"),
    "pace": ("high", "timeSensitive"),
    "grant": ("high", "timeSensitive"),
    "reset": ("default", "active"),
    "delta": ("low", "passive"),
}


def notify_ntfy(url: str, title: str, message: str, event: str) -> None:
    """Push via ntfy: POST body to the topic URL (https://ntfy.sh/topic)."""
    priority, _ = EVENT_SEVERITY.get(event, ("default", "active"))
    try:
        httpx.post(
            url,
            content=message.encode(),
            headers={"Title": title, "Priority": priority, "Tags": "claude"},
            timeout=10,
            verify=tls_context(),
        ).raise_for_status()
    except httpx.HTTPError as e:
        LOGGER.warning("ntfy push failed: %s", e)


BARK_DEFAULT_SERVER = "https://api.day.app"


def resolve_bark_url(flag: str | None) -> str | None:
    """The bark endpoint (`<server>/<key>`) from, in order: an explicit
    URL (`--bark URL` / `CCPACE_BARK`), else the bark CLI's own env —
    `BARK_KEY` on `BARK_SERVER` (default api.day.app) — when `--bark`
    is given bare. None when nothing is configured."""
    if flag:
        return flag
    if key := os.getenv("BARK_KEY"):
        server = (os.getenv("BARK_SERVER") or BARK_DEFAULT_SERVER).rstrip("/")
        return f"{server}/{key}"
    return None


def notify_bark(url: str, title: str, message: str, event: str) -> None:
    """Push via bark: POST to <server>/KEY/title/body. `BARK_GROUP` and
    `BARK_ICON` (the bark CLI's env) ride along when set."""
    from urllib.parse import quote

    _, level = EVENT_SEVERITY.get(event, ("default", "active"))
    params = {"level": level, "group": os.getenv("BARK_GROUP") or PROG}
    if icon := os.getenv("BARK_ICON"):
        params["icon"] = icon
    try:
        httpx.post(
            f"{url.rstrip('/')}/{quote(title)}/{quote(message)}",
            params=params,
            timeout=10,
            verify=tls_context(),
        ).raise_for_status()
    except httpx.HTTPError as e:
        LOGGER.warning("bark push failed: %s", e)


def format_notification_message(event: str, account: str, data: dict) -> str:
    """Format human-readable notification message for system fallback."""
    if data.get("condition_id") and data.get("message"):
        return f"{account}: {data['message']}"
    window = data.get("window") or "quota"
    util = data.get("utilization", 0)
    reset = data.get("reset_time") or ""
    reset_part = f" · back {reset}" if reset else ""
    if event == "threshold":
        thresh = data.get("threshold", 0)
        return f"{account}: {window} {util}% · threshold {thresh}%{reset_part}"
    if event == "full":
        weekly = data.get("weekly_headroom")
        headroom = (
            f" · {weekly}% of 7d left"
            if window == "5h" and isinstance(weekly, int) and weekly > 0
            else ""
        )
        return f"{account}: {window} capped{headroom}{reset_part}"
    if event == "delta":
        delta = data.get("delta", 0)
        return f"{account}: {window} {util}% (+{delta}%){reset_part}"
    if event == "pace":
        window = data.get("window", "")
        pace = data.get("pace", 0)
        cap = data.get("cap_eta", "")
        return f"{account}: {window} pace {pace}x, cap ~{cap} before reset"
    if event == "reset":
        return f"{account}: quota reset at {data.get('reset_time', '')}"
    if event == "grant":
        return (
            f"{account}: limit reset expires {data.get('reset_time', '')} unused"
            f" · {data.get('clears', '')} · {GRANT_REDEEM_AT}"
        )
    return f"{account}: {event}"


def notification_event_id(event: str, account: str, data: dict) -> str:
    """Stable, inspectable identity for a notification condition.

    A custom notifier can dedupe `full` or `pace` across restarts by the
    window's reset instant. Delta and threshold events add the reading that
    caused them, so two real climbs inside one window remain distinct.
    """
    if data.get("transition_id"):
        return str(data["transition_id"])
    window = str(data.get("window") or "quota")
    reset = str(data.get("reset_at") or data.get("reset_time") or "unknown")
    parts = [event, account or "default", window, reset]
    if event in ("delta", "threshold"):
        parts.append(str(data.get("utilization", "unknown")))
    if event == "grant":
        parts += [str(data.get("grant_id") or "unknown"), str(data.get("stage") or "warn")]
    return ":".join(parts)


def send_notification(
    event: str,
    account: str,
    data: dict,
    notifier: str | None = None,
) -> None:
    """Fan out a notification to every configured channel.

    Events: "threshold", "full", "delta", "pace", "grant", "reset".
    Channels: ntfy/bark push (NOTIFY_CHANNELS, additive), then either a
    custom notifier script (JSON on stdin, replaces system notify) or
    the OS notification as the local channel.

    A notification is a side channel: whatever fails inside — a missing
    binary, a broken notifier, a dead push server — is logged, never
    raised into the watch loop.
    """
    try:
        _send_notification(event, account, data, notifier)
    except Exception as e:  # noqa: BLE001 — the loop must outlive its messengers
        LOGGER.warning("notification %s for %s failed: %s: %s", event, account, type(e).__name__, e)


def _send_notification(
    event: str,
    account: str,
    data: dict,
    notifier: str | None = None,
) -> None:
    payload = {
        "id": notification_event_id(event, account, data),
        "event": event,
        "account": account,
        "data": data,
    }
    title = f"{str(data.get('provider') or 'claude').title()} {event.title()}"
    message = format_notification_message(event, account, data)

    if url := NOTIFY_CHANNELS.get("ntfy"):
        notify_ntfy(url, title, message, event)
    if url := NOTIFY_CHANNELS.get("bark"):
        notify_bark(url, title, message, event)

    if notifier:
        notifier_path = validate_executable(notifier)
        if not notifier_path:
            LOGGER.warning("notifier not executable: %s", notifier)
            return

        input_bytes = (json.dumps(payload) + "\n").encode()
        LOGGER.debug("sending %s notification for %s", event, account)
        if run_notifier([str(notifier_path)], input_data=input_bytes, timeout=10):
            # debug, not info: a log line inside the watch frame reads as
            # account state; the notifier's own delivery is its receipt
            LOGGER.debug("notified: %s %s", event, account)
        else:
            LOGGER.warning("notifier failed: %s %s", event, account)
        return

    # System fallback
    os_name = get_os()
    if os_name == "darwin":
        notify_macos(title, message)
    elif os_name == "linux":
        notify_linux(title, message)


def print_row_tag(tag: str, use_color: bool) -> None:
    """Print the fixed-width row label column (see ROW_BAR_INDENT)."""
    if use_color:
        print(f"{DIM}{tag:<5}{RESET}", end=" ")
    else:
        print(f"{tag:<5}", end=" ")


def format_delta_col(delta: int, use_color: bool, dim: bool = False) -> str:
    """Pinned delta column: '+N%' or blank, so absence never shifts the row."""
    text = f"+{delta}%" if delta > 0 else ""
    padded = f"{text:>5s}"
    if use_color and text:
        return f"{DIM if dim else RED}{padded}{RESET}"
    return padded


def format_pace_col(pace: float | None, use_color: bool) -> str:
    """Pinned pace column: 'N.Nx' or blank."""
    text = f"{pace:.1f}x" if pace is not None else ""
    padded = f"{text:>5s}"
    if use_color and pace is not None:
        pace_color = RED if pace >= 1.5 else YELLOW if pace >= PACE_WARN_RATIO else DIM
        return f"{pace_color}{padded}{RESET}"
    return padded


def print_window_line(
    tag: str,
    util: int,
    use_color: bool,
    entry: dict | None = None,
    delta: int = 0,
    dim_delta: bool = False,
    age: int = 0,
) -> None:
    """Print one window row: tag, usage%, dual bar, remaining/reset, delta, pace.
    `age` marks a number read that long ago: `~2h 5m`, in place of its pace."""
    print_row_tag(tag, use_color)

    time_pct = int(entry["elapsed_frac"] * 100) if entry else None
    pace = entry["pace"] if entry else None
    # the number inherits the bar's temperature once it matters; calm
    # rows keep a plain figure so hot ones actually stand out
    # The endpoint has emitted 101 at the binding wall. Above 100 there is no
    # extra reading to communicate: the state is cap and the reset owns the
    # next decision. Keep the row's four-column grammar either way.
    util_txt = f"{'cap':>4}" if util >= 100 else f"{util:3d}%"
    if use_color and util >= 80:
        util_txt = f"{BOLD}{RED}{util_txt}{RESET}"
    elif use_color and util >= 60:
        util_txt = f"{YELLOW}{util_txt}{RESET}"
    line = f"{util_txt} {format_dual_bar(util, time_pct, pace, color=use_color)}"
    if entry:
        remain_str = format_duration(int(entry["remaining"]))
        if entry["length"] <= WINDOW_5H_SEC:
            reset_str = format_reset_short(entry["reset_dt"])
        else:
            reset_str = format_reset_weekday(entry["reset_dt"])
        when = f"{reset_str:<12s}"
        if use_color:
            when = f"{BOLD if util >= 100 else ''}{CYAN}{when}{RESET}"
        line += f"  {remain_str:<8s} {when}"
    else:
        line += f"  {'':8s} {'':12s}"
    line += f" {format_delta_col(delta, use_color, dim_delta)}"
    if age:
        mark = f"~{format_duration(age)}"
        line += f" {DIM}{mark}{RESET}" if use_color else f" {mark}"
    else:
        line += f" {format_pace_col(pace, use_color)}"
    print(line.rstrip())


def print_window_ledger_row(
    entry: dict,
    use_color: bool,
    alias: str = "",
    log_dir: Path | None = None,
    now: datetime | None = None,
    access_end: datetime | None = None,
    samples: list[Sample] | None = None,
    forecast: dict | None = None,
) -> None:
    """Print the 7d period's 5h windows as one row under the quota rows.

    Its own row, indented to the bar column: the quota rows answer "how
    much is left", this answers "where did it go, and what is still
    ahead". Keeping them separate lets each stay the shape its data
    actually is.

    The forecast is what lets the ahead-cells say which nights they are;
    without one they draw exactly as they always did.
    """
    now = now or datetime.now(timezone.utc)
    if samples is None:
        samples = load_account_history(alias, "", log_dir)
    period_start = window_period_start(entry)
    costs, span = build_window_history(samples, period_start, WEEK_STRIP_WIDTH)
    ledger = format_window_ledger(
        entry,
        costs,
        span,
        now,
        color=use_color,
        access_end=access_end,
        forecast=forecast,
    )
    print(" " * ROW_BAR_INDENT + ledger)


def print_no_session_line(tag: str, use_color: bool) -> None:
    print_row_tag(tag, use_color)
    print(f"     {format_bar(0, color=use_color)}  no session")


def fit_clauses(text: str, width: int) -> list[str]:
    """Break an advice sentence into lines of at most `width` columns: at
    its clauses first (`; ` keeps its `;`, ` · ` is dropped at the break),
    then between words. A width of 0 or less keeps the sentence whole."""
    if width <= 0 or len(text) <= width:
        return [text]
    parts = re.split(r"(; | · )", text)
    lines, line = [], parts[0]
    for sep, clause in zip(parts[1::2], parts[2::2]):
        if len(line) + len(sep) + len(clause) <= width:
            line += sep + clause
        else:
            lines.append(line + sep.strip() if sep == "; " else line)
            line = clause
    lines.append(line)
    return [
        short
        for line in lines
        for short in (textwrap.wrap(line, width) if len(line) > width else [line])
    ]


def print_block_rule(segs: list[tuple[str, str]], use_color: bool) -> None:
    """The block's header rule; segs are (plain, colored) pieces."""
    plain = " ".join(p for p, _ in segs)
    body = " ".join(c if use_color else p for p, c in segs)
    cols = shutil.get_terminal_size().columns
    rule_w = max(0, min(cols - 1, 78) - len(plain) - 4)
    h = "─" if supports_unicode() else "-"
    if use_color:
        print(f"\n{DIM}{h * 2}{RESET} {body} {DIM}{h * rule_w}{RESET}")
    else:
        print(f"\n{h * 2} {body} {h * rule_w}")


def format_usage_display(
    data: dict,
    label: str | None = None,
    prev_data: dict | None = None,
    profile: dict | None = None,
    log_dir: Path | None = None,
    now: datetime | None = None,
    history: tuple[list[Sample], dict | None] | None = None,
) -> None:
    """Format and print usage stats: one dual bar (usage + window-elapsed) per window.

    Three bands, each answering one question:
      quota rows  how much of THIS window is left — one grammar, one
                  alignment, no row shaped differently from its peers
      ledger      where the week went and what is still ahead, one cell
                  per 5h window (see format_window_ledger)
      notices     what to do about it

    Bar: █ both passed | ▓ usage ahead (hot) | ▒ time ahead (headroom) | ░ untouched.
    The ledger row needs WEEK_STRIP_MIN_COLS; narrow terminals keep the
    quota rows and drop it.

    `history` is None to read the account's samples and forecast from the
    shared store; a (samples, forecast) pair is drawn as given and the store
    is neither read nor written (the demo). `now` pins the clock.

    Format (wide):
        ── [20x] Alias · period ends ~Aug 11 ──────────────────────────
        5h     22% ██░░░░░░░░  4h 11m   @20:59        +3%  1.4x
        7d     80% ████████▓░  3d 20h   @Thu 23 23:59       1.8x
        fable  97% █████████▓  3d 20h   @Wed 22 23:59       2.2x
                   ▂▃▅▁▂▄█▃▁▁▂▅▄▃▁▂▃▅▄▂▁▃▄▅▃▂▮▯▯▯▯▯▯
         !  7d dry ~Thu 23 09:00, 2d 15h before reset; then extra usage billing
                   budget: ~18 windows left · 1.1%/window stays even
    """
    now = now or datetime.now(timezone.utc)
    use_color = supports_color()
    windows = analyze_windows(data, now)
    by_name = {w["name"]: w for w in windows}
    access = get_access_end(profile, now)
    # is the access end the binding boundary? then it must catch the eye
    access_bites = bool(
        access
        and (seven_w := by_name.get("7d"))
        and access[0] < seven_w["reset_dt"]
    )

    # Header doubles as the account splitter: a full-width rule with the
    # identity riding on it — zero extra rows (vertical density is
    # protected on the glance surface), but each account block
    # gets an unmistakable edge. Alias color = worst pace in the block,
    # so "is anything hot?" is answered before a single row is read.
    if label:
        alias = display_alias(label)
        segs: list[tuple[str, str]] = []  # (plain, colored)
        if tier_plain := get_account_tier_prefix(profile, False):
            segs.append((tier_plain, get_account_tier_prefix(profile, use_color)))
        worst_pace = max(
            (w["pace"] for w in windows if w["pace"] is not None), default=0.0
        )
        if worst_pace >= 1.5:
            alias_color = f"{BOLD}{RED}"
        elif worst_pace >= PACE_WARN_RATIO:
            alias_color = f"{BOLD}{YELLOW}"
        else:
            alias_color = BOLD
        segs.append((alias, f"{alias_color}{alias}{RESET}"))
        # provenance rides the rule too: numbers nobody has heard since a
        # while ago say how long
        if stale := data.get("_stale"):
            badge = format_stale_badge(stale)
            segs.append((badge, f"{YELLOW}{badge}{RESET}"))
        # sub/period note rides the rule; when it truncates the budget it
        # turns yellow — that date is now the number the block runs on
        if sub_note := get_sub_note(profile, now):
            note_color = YELLOW if access_bites else DIM
            segs.append((f"· {sub_note}", f"{note_color}· {sub_note}{RESET}"))
        print_block_rule(segs, use_color)
    else:
        print()

    def section_delta(section: str, util: int) -> int:
        if not prev_data:
            return 0
        prev = prev_data.get(section) or {}
        return util - int(prev.get("utilization", 0) or 0)

    # quota rows first, one grammar and one alignment for all of them:
    # 5h, 7d, then any model-scoped caps. Every row answers the same
    # question (how much of THIS window is left), so none of them gets a
    # different shape — the ledger below is where the other question lives.
    five = data.get("five_hour") or {}
    five_util = min(100, int(five.get("utilization", 0) or 0))
    entry = by_name.get("5h")
    if entry:
        print_window_line(
            "5h",
            five_util,
            use_color,
            entry=entry,
            delta=section_delta("five_hour", five_util),
            age=row_age(data, "session", now),
        )
    elif "five_hour" in data and not no_five_hour_cap(data):
        print_no_session_line("5h", use_color)

    seven = data.get("seven_day") or {}
    seven_util = min(100, int(seven.get("utilization", 0) or 0))
    seven_entry = by_name.get("7d")
    if seven_entry:
        print_window_line(
            "7d",
            seven_util,
            use_color,
            entry=seven_entry,
            delta=section_delta("seven_day", seven_util),
            age=row_age(data, "weekly_all", now),
        )
    else:
        print_no_session_line("7d", use_color)

    # legacy model windows (display only, no reset info)
    for section, tag in (("seven_day_sonnet", "so"), ("seven_day_opus", "op")):
        win = data.get(section)
        if win and win.get("utilization") is not None:
            util = int(win.get("utilization", 0) or 0)
            print_window_line(
                tag, util, use_color, delta=section_delta(section, util), dim_delta=True
            )

    # scoped limits (limits[] array; e.g. per-model weekly caps)
    prev_scoped = {}
    if prev_data:
        for lim in prev_data.get("limits") or []:
            scope = lim.get("scope")
            if scope:
                model = (scope.get("model") or {}).get("display_name") or lim.get("kind")
                prev_scoped[model] = int(lim.get("percent", 0) or 0)

    # these move only when someone runs /usage, so they carry their own age
    # unless the block's badge already says it
    scoped_age = row_age(data, "weekly_scoped", now)
    for lim in data.get("limits") or []:
        scope = lim.get("scope")
        if not scope:
            continue  # session/weekly_all already shown via five_hour/seven_day
        model = (scope.get("model") or {}).get("display_name") or lim.get("kind")
        util = min(100, int(lim.get("percent", 0) or 0))
        # the model name IS the label; a 2-char tag needed a suffix crutch
        tag = (model or "??").lower()[:5]
        print_window_line(
            tag,
            util,
            use_color,
            entry=by_name.get(model),
            delta=util - prev_scoped.get(model, util),
            dim_delta=True,
            age=scoped_age,
        )

    # extra usage credits (overage spend)
    extra = data.get("extra_usage") or {}
    if extra.get("is_enabled") or (extra.get("used_credits") or 0) > 0:
        util = int(extra.get("utilization", 0) or 0)
        used = extra.get("used_credits") or 0
        limit = extra.get("monthly_limit") or 0
        places = int(extra.get("decimal_places", 2) or 2)
        cur = extra.get("currency") or "USD"
        scale = 10**places
        print_row_tag("$$", use_color)
        bar = format_bar(util, color=use_color)
        print(f"{util:3d}% {bar}  {used / scale:.2f}/{limit / scale:.2f} {cur} extra")

    # one sample load feeds both consumers: the ledger draws where the
    # week went, the forecast projects where the rest of it goes. History
    # is the ACCOUNT's (partitioned by uuid across every store), not the
    # directory's — where a sample landed depends on who logged it.
    alias = get_alias_from_label(label) if label else ""
    acct_uuid = ((profile or {}).get("account") or {}).get("uuid") or ""
    corpus = None
    samples: list[Sample] = []
    forecast = None
    if history is not None:
        samples, forecast = history
    elif label:
        samples, corpus = load_account_corpus(alias, acct_uuid, log_dir)

    # The projection is built BEFORE the surfaces that read it, because both
    # of them are built around it: the budget line's landing and the dry
    # warning are two readings of one walk, not two lines that happen to be
    # adjacent. They used to be exactly that — a budget saying "heading ~61%"
    # off linear pace with a forecast under it saying "lands ~177%" off a
    # different model, on the same week, in the same breath. The ledger row
    # joined them when its ahead-cells learned which ones are nights.
    projection = None
    if seven_entry and samples and label:
        if history is None:
            forecast = read_forecast_cache(alias)
            if forecast and (forecast.get("corpus") or {}).get("uuid") not in (None, acct_uuid):
                forecast = None  # learned from whoever was signed in here before
            if not forecast:
                forecast = weekday_burn_forecast(samples, acct_uuid, now)
                if forecast:
                    if corpus:
                        forecast["corpus"] = corpus.stamp()
                    write_forecast_cache(alias, forecast)
        projection = project_week(
            forecast, seven_entry, now, access[0] if access else None
        )

    if seven_entry and shutil.get_terminal_size().columns >= WEEK_STRIP_MIN_COLS:
        print_window_ledger_row(
            seven_entry,
            use_color,
            now=now,
            access_end=access[0] if access else None,
            samples=samples,
            forecast=forecast,
        )

    advised = advisable(data, now)
    advice = build_advice(advised, analyze_windows(advised, now), access, projection, now, forecast)

    # advisor: pace warnings jut left for attention; the budget line sits
    # in the bar column, part of the block's reading order. Within it,
    # the segments that should stop the eye — a binding access end, a
    # landing projection at/near cap — surface in yellow; the rest stays dim.
    # A terminal narrower than a sentence gets it broken at its clauses, in
    # the same column, rather than wrapped mid-word under the rows; piped
    # output keeps one line per thought.
    width = shutil.get_terminal_size().columns - 1 if sys.stdout.isatty() else 0
    for level, msg in advice:
        if level == "warn":
            for i, line in enumerate(fit_clauses(msg, width - 4)):
                lead = " !  " if i == 0 else "    "
                if use_color:
                    print(f" {YELLOW}{lead[1:]}{line}{RESET}")
                else:
                    print(f"{lead}{line}")
        else:
            indent = " " * ROW_BAR_INDENT
            for line in fit_clauses(msg, width - ROW_BAR_INDENT):
                if use_color:
                    print(indent + f"{DIM} · {RESET}".join(
                        f"{YELLOW}{seg}{RESET}" if advice_segment_hot(seg)
                        else f"{DIM}{seg}{RESET}"
                        for seg in line.split(" · ")
                    ))
                else:
                    print(f"{indent}{line}")


def meter_tag(meter: Any) -> str:
    """The 5-column row tag of a provider meter. An extra limit's windows
    carry their span after a short name (`gpt5h`, `gpt7d`, `cod7d`), so
    a limit's 5h and 7d rows do not share a tag."""
    if base := {"session": "5h", "weekly_all": "7d"}.get(meter.key):
        return base
    label, _, span = meter.name.rpartition(" ")
    prefix = re.sub(r"[^a-z0-9]", "", label.lower())
    return prefix[: max(1, 5 - len(span))] + span if prefix else span[:5]


def format_meter_block(snapshot: Any, now: datetime) -> None:
    """Print a provider snapshot (a Codex account) in the same block grammar.

        ── [codex pro] work ──────────────────────────────────────────────
        5h     31% ███▒░░░░░░  2h 40m   @10:00              0.7x
        7d     64% ██████▒▒░░  18h 40m  @Wed 9 02:00        0.7x

    Rows only: no ledger, advice, or notifications. A failed refresh keeps
    the last rows, puts their age on the rule as Claude's blocks do
    (`(stale 3h 10m · !)`), and says why underneath. A window whose reset
    has passed has no current reading: `no session`, never the old number.
    """
    use_color = supports_color()
    rows = []
    for meter in snapshot.meters:
        tag = meter_tag(meter)
        entry = None
        if meter.timed and meter.reset > now.timestamp():
            entry = meter.entry(now)
            # same pace rule as analyze_windows: no reading on nothing spent
            if not meter.used or entry["elapsed_frac"] < PACE_MIN_ELAPSED_FRAC:
                entry["pace"] = None
        rows.append((tag, meter, entry))
    worst_pace = max((e["pace"] for _, _, e in rows if e and e["pace"]), default=0.0)
    alias_color = (
        f"{BOLD}{RED}" if worst_pace >= 1.5
        else f"{BOLD}{YELLOW}" if worst_pace >= PACE_WARN_RATIO
        else BOLD
    )
    chip = f"[{snapshot.provider} {snapshot.tier}]" if snapshot.tier else f"[{snapshot.provider}]"
    if snapshot.managed:
        chip = f"[{snapshot.provider_label} #{snapshot.managed.id} · Codex]"
    segs = [
        (chip, f"{DIM}{chip}{RESET}"),
        (snapshot.account, f"{alias_color}{snapshot.account}{RESET}"),
    ]
    if snapshot.error and snapshot.observed:
        badge = format_stale_badge(
            {"age": max(0.0, now.timestamp() - snapshot.observed), "code": snapshot.error}
        )
        segs.append((badge, f"{YELLOW}{badge}{RESET}"))
    if snapshot.managed and snapshot.managed.status != "active":
        segs.append((snapshot.managed.status, f"{YELLOW}{snapshot.managed.status}{RESET}"))
    count = snapshot.banked_count
    if count is not None or snapshot.managed:
        bank = f"{count} banked reset{'s' if count != 1 else ''}" if count is not None else "banked resets unknown"
        expiry = next(iter(snapshot.reset_expiries), None)
        color = CYAN if count else DIM
        if expiry is not None:
            left = expiry - now.timestamp()
            if left <= GRANT_WARN_SEC:
                color = YELLOW
            end = datetime.fromtimestamp(expiry, primary_tz())
            bank += f" · expires {end:%d %b %H:%M}" if left > 0 else " · verify expiry"
        if snapshot.stale(now):
            color = DIM
        separator = "──" if supports_unicode() else "--"
        segs.append((f"{separator} {bank}", f"{DIM}{separator}{RESET} {color}{bank}{RESET}"))
    print_block_rule(segs, use_color)
    for tag, meter, entry in rows:
        # a reading with no reset time is shown as is; one whose reset has
        # passed belongs to a window that is over
        undated = meter.reset is None and meter.used is not None and meter.state != "inactive"
        if entry or undated:
            print_window_line(tag, min(100, int(meter.used)), use_color, entry=entry)
        else:
            print_no_session_line(tag, use_color)
    if snapshot.error:
        note = f"{' ' * ROW_BAR_INDENT}{snapshot.error}"
        print(f"{DIM}{note}{RESET}" if use_color else note)


def print_codex_blocks(sources: Any, now: datetime) -> bool:
    """One block per Codex snapshot; False when one had nothing to show.

    The exit rule is Claude's: last numbers kept after a failed refresh,
    marked stale on the rule, count as shown; no numbers at all fail."""
    shown = True
    for source in sources:
        for snapshot in source.load():
            format_meter_block(snapshot, now)
            shown = shown and bool(snapshot.meters or not snapshot.error)
        if error := getattr(source, "error", ""):
            LOGGER.error("%s", error)
            shown = False
    return shown


def info_demo(source: Any) -> int:
    """The glance from synthetic snapshots: pinned clock, synthetic history,
    no credentials, provider requests, or store reads and writes."""
    now = source.now
    # the demo's plan labels, as the profile fields the tier chip reads
    tiers = {
        "max 20x": {"organization": {"rate_limit_tier": "default_claude_max_20x"}},
        "pro": {"account": {"has_claude_pro": True}},
    }
    for snapshot in source.load():
        if snapshot.provider != "claude":
            format_meter_block(snapshot, now)
            continue
        samples = [
            Sample(o.at, 0.0, o.meter.used, snapshot.uuid, round(o.meter.reset / 60) * 60)
            for o in snapshot.observations
            if o.meter.key == "weekly_all" and o.meter.timed
        ]
        data = dict(snapshot.payload)
        if snapshot.error:
            data["_stale"] = {"age": now.timestamp() - snapshot.observed, "code": snapshot.error}
        format_usage_display(
            data,
            snapshot.account,
            profile=tiers.get(snapshot.tier),
            now=now,
            history=(samples, snapshot.forecast),
        )
    print()
    return EXIT_OK


def info_profile(logins: list[ClaudeLogin]) -> int:
    """Who each Claude account is, from what Claude Code keeps on disk."""
    state = claude_state()
    found = {str(login.path): claude_profile(login, state, save=False) for login in logins}
    print(json.dumps(found if len(found) > 1 else next(iter(found.values())), indent=2))
    return EXIT_OK if any(found.values()) else EXIT_RUNTIME


def info_usage(
    logins: list[ClaudeLogin],
    raw: bool = False,
    log_dir: Path | None = None,
    no_log: bool = False,
    codex_sources: Any = (),
) -> int:
    """One glance: a block per Claude account, then the Codex blocks."""
    exit_code = EXIT_OK
    state = claude_state() if logins else {}
    readings = {}
    for login in logins:
        label = str(login.path)
        profile = claude_profile(login, state, save=not no_log)
        data = claude_usage(login, state, profile, log_dir, save=not no_log)
        if not data:
            LOGGER.error("%s: %s", display_alias(label), NO_READING)
            exit_code = EXIT_RUNTIME
        elif raw:
            readings[label] = {k: v for k, v in data.items() if not k.startswith("_")}
        else:
            format_usage_display(
                settled(data, datetime.now(timezone.utc)), label, profile=profile, log_dir=log_dir
            )
    if raw:
        if readings:
            print(json.dumps(readings, indent=2))
        return exit_code
    if not print_codex_blocks(codex_sources, datetime.now(timezone.utc)):
        exit_code = exit_code or EXIT_RUNTIME
    print()
    return exit_code


def move_cursor_home() -> None:
    if supports_color():
        print("\033[H\033[J", end="")


def get_max_utilization(data: dict, include_model_specific: bool = False) -> int:
    """Get maximum utilization percentage across all windows."""
    five = data.get("five_hour") or {}
    seven = data.get("seven_day") or {}
    five_util = int(five.get("utilization", 0) or 0)
    seven_util = int(seven.get("utilization", 0) or 0)
    if include_model_specific:
        sonnet = data.get("seven_day_sonnet") or {}
        opus = data.get("seven_day_opus") or {}
        sonnet_util = int(sonnet.get("utilization", 0) or 0)
        opus_util = int(opus.get("utilization", 0) or 0)
        scoped = [
            int(lim.get("percent", 0) or 0)
            for lim in data.get("limits") or []
            if lim.get("scope")
        ]
        return max(five_util, seven_util, sonnet_util, opus_util, *scoped)
    return max(five_util, seven_util)


def account_is_terminal(data: dict) -> bool:
    """Can this account's usage payload remain unchanged until the 7d reset?

    A 5h cap is bypassable when Claude Code offers lower-priority service,
    and a scoped cap still leaves other models. Neither is immutable account
    state. Only the aggregate weekly pool stops every included path, and even
    that is not terminal while paid usage can carry requests beyond it.
    """
    seven = data.get("seven_day") or {}
    weekly_spent = int(seven.get("utilization", 0) or 0) >= 100
    extra = data.get("extra_usage") or {}
    spend = data.get("spend") or {}
    paid_path = extra.get("is_enabled") is True or spend.get("enabled") is True
    # A live grant that clears the weekly pool can be spent on claude.ai at
    # any moment, so the payload is not frozen until the reset either.
    now = datetime.now(timezone.utc)
    reset_path = bool(grant_for_wall(live_grants(data, now), "seven_day", now))
    return weekly_spent and not paid_path and not reset_path


def terminal_reset(data: dict) -> datetime | None:
    """The wall that can make account_is_terminal true."""
    value = (data.get("seven_day") or {}).get("resets_at")
    dt = parse_reset_dt(value)
    return dt if dt and dt > datetime.now(timezone.utc) else None


def get_earliest_reset(data: dict) -> datetime | None:
    """Earliest upcoming reset across every window that can bind the account.

    Includes the model-scoped weekly limits (fable/opus/sonnet and any
    `limits[].scope`) so that when the binding window is one of those — not
    the plain 5h/7d — the watch loop still re-polls at the right boundary.
    """
    now = datetime.now(timezone.utc)
    resets = []

    candidates = [
        (data.get("five_hour") or {}).get("resets_at"),
        (data.get("seven_day") or {}).get("resets_at"),
        (data.get("seven_day_opus") or {}).get("resets_at"),
        (data.get("seven_day_sonnet") or {}).get("resets_at"),
    ]
    candidates += [
        lim.get("resets_at")
        for lim in (data.get("limits") or [])
        if lim.get("scope")
    ]

    for value in candidates:
        if not value:
            continue
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (ValueError, AttributeError):
            continue
        if dt > now:
            resets.append(dt)

    return min(resets) if resets else None


def handle_notifications(
    label: str,
    max_util: int,
    threshold: int,
    notified_threshold: dict,
    notified_full: dict,
    notifier: str | None,
    data: dict | None = None,
    profile: dict | None = None,
) -> list[tuple]:
    """Handle threshold and full quota notifications. Returns list of notification tuples."""
    messages = []
    account = get_alias_from_label(label)
    shown = display_alias(label)  # the on-screen line; payloads keep the store key
    timestamp = timestamp_now()
    tier = get_account_tier_label(profile)

    data = data or {}
    five = data.get("five_hour") or {}
    seven = data.get("seven_day") or {}
    five_util = int(five.get("utilization", 0) or 0)
    seven_util = int(seven.get("utilization", 0) or 0)
    windows = analyze_windows(data, datetime.now(timezone.utc))
    binding = max(
        windows,
        key=lambda w: (w["util"], bool(w["active"])),
        default=None,
    )
    window = binding["name"] if binding else "quota"
    utilization = min(100, binding["util"] if binding else max_util)
    reset_at = binding["reset_dt"].isoformat() if binding else ""
    reset_time = format_reset_local(binding["reset_dt"]) if binding else ""
    context = {
        "timestamp": timestamp,
        "tier": tier,
        "window": window,
        "utilization": utilization,
        "reset_at": reset_at,
        "reset_time": reset_time,
        "five_hour_utilization": five_util,
        "seven_day_utilization": seven_util,
        "weekly_headroom": max(0, 100 - seven_util),
        # Compatibility aliases from <=0.7.0. New consumers should use the
        # canonical names above; existing notifier hooks keep working.
        "five_util": five_util,
        "seven_util": seven_util,
        "reset_window": window,
    }

    if max_util >= threshold and label not in notified_threshold:
        send_notification(
            "threshold",
            account,
            {**context, "threshold": threshold},
            notifier,
        )
        notified_threshold[label] = True
        messages.append(("threshold", shown, {**context, "threshold": threshold}))
    elif max_util < threshold and label in notified_threshold:
        del notified_threshold[label]

    if max_util >= 100 and label not in notified_full:
        send_notification(
            "full",
            account,
            context,
            notifier,
        )
        notified_full[label] = True
        messages.append(("full", shown, context))
    elif max_util < 100 and label in notified_full:
        del notified_full[label]

    return messages


def get_alias_from_label(label: str) -> str:
    """Alias from a credential filename — the part that is not "credentials":
        work.credentials.json   -> work     (deva's <stem>.credentials.json)
        .credentials.work.json  -> work     (the README's .credentials*.json glob)
        .credentials.json       -> ""       (the `claude login` default)
    "" is the default account's key; use display_alias() for anything a
    human reads. (Splitting on the first dot, as before, made
    `.credentials.work.json` an alias of "" — two accounts sharing one
    usage.cache, each shown the other's numbers.)"""
    name = Path(label).name
    if name.endswith(".json"):
        name = name[:-5]
    parts = [p for p in name.split(".") if p and p != "credentials"]
    return parts[0] if parts else ""


def display_alias(label: str) -> str:
    """What a human calls this account: its alias, else the runner's tag
    for the default login, else `default`."""
    return get_alias_from_label(label) or env_account_tag() or "default"


def get_account_tier_sort_key(profile: dict | None) -> int:
    """Get sort key for account tier. Lower = higher priority.

    Order: 20x (0) > 5x (1) > max (2) > pro (3) > unknown (9)
    """
    if not profile:
        return 9

    org = profile.get("organization") or {}
    account = profile.get("account") or {}

    rate_tier = org.get("rate_limit_tier", "")
    org_type = org.get("organization_type", "")
    has_pro = account.get("has_claude_pro", False)

    if "20x" in rate_tier:
        return 0
    if "5x" in rate_tier:
        return 1
    if "max" in org_type:
        return 2
    if has_pro or org_type == "claude_pro":
        return 3
    return 9


def get_account_tier_label(profile: dict | None) -> str:
    """Get account tier label for notifications. Returns: 'max20x', 'max5x', 'max', 'pro', ''"""
    if not profile:
        return ""

    org = profile.get("organization") or {}
    account = profile.get("account") or {}

    rate_tier = org.get("rate_limit_tier", "")
    org_type = org.get("organization_type", "")
    has_pro = account.get("has_claude_pro", False)
    has_max = account.get("has_claude_max", False)

    if "20x" in rate_tier:
        return "max20x"
    if "5x" in rate_tier:
        return "max5x"
    if has_max or "max" in org_type:
        return "max"
    if has_pro or org_type == "claude_pro":
        return "pro"
    return ""


def get_account_tier_prefix(profile: dict | None, use_color: bool = False) -> str:
    """Get fixed-width account tier prefix with optional color.

    Returns: '[20x]', '[ 5x]', '[pro]' (5 chars fixed width)
    Colors: 20x=magenta, 5x=cyan, pro=dim
    """
    if not profile:
        return ""

    org = profile.get("organization") or {}
    account = profile.get("account") or {}

    rate_tier = org.get("rate_limit_tier", "")
    org_type = org.get("organization_type", "")
    has_pro = account.get("has_claude_pro", False)
    has_max = account.get("has_claude_max", False)

    if "20x" in rate_tier:
        label = "20x"
        color = MAGENTA if use_color else ""
    elif "5x" in rate_tier:
        label = " 5x"
        color = CYAN if use_color else ""
    elif has_pro or org_type == "claude_pro":
        label = "pro"
        color = DIM if use_color else ""
    elif has_max or "max" in org_type:
        label = "max"
        color = CYAN if use_color else ""
    else:
        return ""

    reset = RESET if use_color and color else ""
    return f"{color}[{label}]{reset}"


def get_trial_end(profile: dict | None) -> datetime | None:
    """A stated trial end — the one hard access end the API actually gives."""
    if not profile:
        return None
    org = profile.get("organization") or {}
    trial_end = org.get("claude_code_trial_ends_at")
    if not trial_end:
        return None
    try:
        return datetime.fromisoformat(trial_end.replace("Z", "+00:00"))
    except ValueError:
        return None


def derive_period_end(profile: dict | None, now: datetime) -> datetime | None:
    """Next monthly anniversary of subscription_created_at: the paid period end.

    No endpoint states a renewal, cancellation, or period end — re-verified
    2026-08-06: purchase-eligibility data only exists inside
    `credits_required` error payloads, and every billing-ish oauth path
    404s. Stripe bills monthly on the created_at anniversary, so this
    derivation is the end of the current paid period whether or not it
    renews. ~ marks it wherever it is shown.
    """
    if not profile:
        return None
    org = profile.get("organization") or {}
    created = org.get("subscription_created_at")
    if not created:
        return None
    try:
        anchor = datetime.fromisoformat(created.replace("Z", "+00:00"))
    except ValueError:
        return None
    tz = primary_tz() or datetime.now().astimezone().tzinfo
    anchor = anchor.astimezone(tz)
    now_tz = now.astimezone(tz)

    # next monthly anniversary of the subscription, clamped to month length
    year, month = now_tz.year, now_tz.month
    for _ in range(3):
        next_month_start = datetime(
            year + (month == 12), month % 12 + 1, 1, tzinfo=tz
        )
        days_in_month = (next_month_start - timedelta(days=1)).day
        candidate = now_tz.replace(
            year=year,
            month=month,
            day=min(anchor.day, days_in_month),
            hour=anchor.hour,
            minute=anchor.minute,
            second=0,
            microsecond=0,
        )
        if candidate > now_tz:
            return candidate
        month += 1
        if month > 12:
            month, year = 1, year + 1
    return None


def get_access_end(
    profile: dict | None, now: datetime
) -> tuple[datetime, str] | None:
    """End of paid access for budget math: (datetime, display note).

    A stated trial end wins; otherwise the derived period end is ASSUMED
    to be the end (operator ruling 2026-08-06, overriding the 08-04 scar:
    the API cannot say whether the sub renews, so the budget treats the
    derived boundary as binding rather than budgeting windows past a
    possible cancellation). The ~ in the note marks the assumption.
    """
    if trial_dt := get_trial_end(profile):
        return trial_dt, f"trial ends {trial_dt.strftime('%b')} {trial_dt.day}"
    if end := derive_period_end(profile, now):
        return end, f"period ends ~{end.strftime('%b')} {end.day}"
    return None


def get_sub_note(profile: dict | None, now: datetime) -> str:
    """Subscription note: 'period ends ~Aug 8', 'trial ends Aug 15', 'sub past_due'."""
    if not profile:
        return ""
    org = profile.get("organization") or {}
    if get_trial_end(profile) is None:
        status = org.get("subscription_status") or ""
        if status and status != "active":
            return f"sub {status}"
    access = get_access_end(profile, now)
    return access[1] if access else ""


def primary_tz():
    """The display timezone: first CCPACE_TZ zone, else the local zone."""
    return DISPLAY_TZS[0][0]


def display_zone():
    """primary_tz() with local time as a real zone (TZ, else /etc/localtime),
    for clocks whose tzinfo formats other instants: astimezone() alone pins
    today's offset, an hour off across a DST change. None when unreadable,
    which astimezone() takes as that fixed local offset."""
    return primary_tz() or _local_zone(os.getenv("TZ") or "")


@functools.lru_cache(maxsize=4)
def _local_zone(tz_env: str):
    from zoneinfo import ZoneInfo

    name = tz_env.removeprefix(":")
    try:
        if name and not name.startswith("/"):
            return ZoneInfo(name)
        with open(name or "/etc/localtime", "rb") as stream:
            return ZoneInfo.from_file(stream)
    except (OSError, ValueError, KeyError):  # KeyError: ZoneInfoNotFoundError
        return None


def format_reset_local(dt: datetime | None) -> str:
    """Format reset time in the display timezone. e.g. 'Tue 2, 14:59'"""
    if not dt:
        return ""
    t = dt.astimezone(primary_tz())
    return f"{t.strftime('%a')} {t.day}, {t.strftime('%H:%M')}"


def format_reset_short(dt: datetime | None) -> str:
    """Format reset as @HH:MM in the display timezone."""
    if not dt:
        return ""
    return "@" + dt.astimezone(primary_tz()).strftime("%H:%M")


def format_reset_weekday(dt: datetime | None) -> str:
    """Format reset as @Weekday D HH:MM in the display timezone."""
    if not dt:
        return ""
    t = dt.astimezone(primary_tz())
    return f"@{t.strftime('%a')} {t.day} {t.strftime('%H:%M')}"


def timestamp_now() -> str:
    """Current HH:MM in the display timezone (notification payloads)."""
    return datetime.now(primary_tz() or timezone.utc).astimezone(primary_tz()).strftime("%H:%M")


def get_smart_reset_info(data: dict) -> tuple[str, str]:
    """Get smart reset window and time.

    Returns (window_label, reset_time_str).
    Logic: show the earliest reset time (whichever window resets first).
    """
    five = data.get("five_hour") or {}
    seven = data.get("seven_day") or {}
    five_reset = five.get("resets_at")
    seven_reset = seven.get("resets_at")

    five_dt = None
    seven_dt = None

    if five_reset:
        try:
            five_dt = datetime.fromisoformat(five_reset.replace("Z", "+00:00"))
        except (ValueError, AttributeError):
            pass

    if seven_reset:
        try:
            seven_dt = datetime.fromisoformat(seven_reset.replace("Z", "+00:00"))
        except (ValueError, AttributeError):
            pass

    # Return earliest reset
    if five_dt and seven_dt:
        if five_dt <= seven_dt:
            return "5h", format_reset_local(five_dt)
        return "7d", format_reset_local(seven_dt)
    elif five_dt:
        return "5h", format_reset_local(five_dt)
    elif seven_dt:
        return "7d", format_reset_local(seven_dt)

    return "", ""


def handle_delta_notification(
    label: str,
    data: dict,
    prev_data: dict | None,
    notifier: str | None,
    profile: dict | None = None,
) -> tuple[str, int] | None:
    """Send notification on 5h usage increase. Returns (account, delta) or None."""
    if not prev_data:
        return None

    five = data.get("five_hour") or {}
    prev_five = prev_data.get("five_hour") or {}
    five_util = min(100, int(five.get("utilization", 0) or 0))
    five_prev = min(100, int(prev_five.get("utilization", 0) or 0))
    five_delta = five_util - five_prev

    if five_delta <= 0:
        return None

    seven = data.get("seven_day") or {}
    prev_seven = prev_data.get("seven_day") or {}
    seven_util = int(seven.get("utilization", 0) or 0)
    seven_prev = int(prev_seven.get("utilization", 0) or 0)

    account = get_alias_from_label(label)
    timestamp = timestamp_now()
    tier = get_account_tier_label(profile)
    reset_dt = parse_reset_dt(five.get("resets_at"))

    send_notification(
        "delta",
        account,
        {
            "timestamp": timestamp,
            "tier": tier,
            "window": "5h",
            "utilization": five_util,
            "previous_utilization": five_prev,
            "delta": five_delta,
            "reset_at": reset_dt.isoformat() if reset_dt else "",
            "reset_time": format_reset_local(reset_dt) if reset_dt else "",
            "seven_day_utilization": seven_util,
            "previous_seven_day_utilization": seven_prev,
            "weekly_headroom": max(0, 100 - seven_util),
            # Compatibility aliases from <=0.7.0.
            "five_util": five_util,
            "five_prev": five_prev,
            "five_delta": five_delta,
            "seven_util": seven_util,
            "seven_prev": seven_prev,
            "reset_window": "5h",
        },
        notifier,
    )
    return (account, five_delta)


def handle_pace_notifications(
    label: str,
    data: dict,
    notified_pace: dict,
    notifier: str | None,
    profile: dict | None = None,
) -> None:
    """Notify once per window instance when pace projects a cap before reset."""
    now = datetime.now(timezone.utc)
    account = get_alias_from_label(label)
    armed = notified_pace.setdefault(label, {})

    for w in analyze_windows(data, now):
        pace = w["pace"]
        if (
            pace is None
            or pace < PACE_WARN_RATIO
            or w["util"] < PACE_WARN_MIN_UTIL
            or w["util"] >= 100
            or w["cap_eta"] is None
            or w["cap_eta"] >= w["reset_dt"]
        ):
            continue
        reset_iso = w["reset_dt"].isoformat()
        if armed.get(w["name"]) == reset_iso:
            continue
        short = w["length"] <= WINDOW_5H_SEC
        send_notification(
            "pace",
            account,
            {
                "timestamp": timestamp_now(),
                "tier": get_account_tier_label(profile),
                "window": w["name"],
                "utilization": w["util"],
                "pace": round(pace, 2),
                "cap_eta": format_cap_eta(w["cap_eta"], short),
                "reset_at": reset_iso,
                "reset_time": format_reset_local(w["reset_dt"]),
            },
            notifier,
        )
        armed[w["name"]] = reset_iso


def handle_grant_notifications(
    label: str,
    data: dict,
    notified_grants: dict,
    notifier: str | None,
    profile: dict | None = None,
) -> None:
    """Notify when an unused limit-reset grant nears its end: once inside
    GRANT_WARN_SEC, once more inside GRANT_URGENT_SEC.

    Driven by the clock, not by a fresh fetch. A grant ends while the account
    sits idle, and idle is exactly when ccpace serves the cache. Once per
    grant and stage per run: a grant that is spent or ends drops out of
    live_grants, so nothing fires for it again.
    """
    now = datetime.now(timezone.utc)
    account = get_alias_from_label(label)
    armed = notified_grants.setdefault(label, set())
    seven = data.get("seven_day") or {}

    for grant in live_grants(data, now):
        left = (grant["ends_dt"] - now).total_seconds()
        if left > GRANT_WARN_SEC:
            continue
        stage = "urgent" if left <= GRANT_URGENT_SEC else "warn"
        ends_iso = grant["ends_dt"].isoformat()
        key = (str(grant.get("id") or ""), ends_iso, stage)
        if key in armed:
            continue
        send_notification(
            "grant",
            account,
            {
                "timestamp": timestamp_now(),
                "tier": get_account_tier_label(profile),
                "window": "reset",
                "utilization": int(seven.get("utilization", 0) or 0),
                "reset_at": ends_iso,
                "reset_time": format_reset_local(grant["ends_dt"]),
                "stage": stage,
                "grant_id": grant.get("id"),
                "grant_label": grant.get("label"),
                "resets_left": int(grant.get("resets_left") or 0),
                "clears": grant_clears_text(data, grant),
            },
            notifier,
        )
        armed.add(key)


def rotate_usage_log(log_file: Path) -> None:
    """32 MiB cap, single .1 backup, mkdir lock — statusline's contract
    exactly, so either writer can rotate without eating the other's
    history. Readers read .1 then current."""
    try:
        if not log_file.is_file() or log_file.stat().st_size < USAGE_LOG_MAX_BYTES:
            return
        lock = Path(str(log_file) + ".rotate.lock")
        try:
            lock.mkdir()
        except FileExistsError:
            # someone else is rotating, or died at it: the next one rotates
            if time.time() - lock.stat().st_mtime >= 60:
                lock.rmdir()
            return
        try:
            # Measured again under the lock: another writer may have rotated
            # since, and moving its new log over .1 would lose the history.
            if log_file.stat().st_size >= USAGE_LOG_MAX_BYTES:
                log_file.replace(Path(str(log_file) + ".1"))
        finally:
            lock.rmdir()
    except OSError:
        pass


def log_usage_jsonl(
    label: str,
    usage: dict,
    at: int,
    log_dir: Path | None = None,
    account: dict | None = None,
) -> None:
    """Append a store-v1 "usage" record (docs/data.md), dated `at`: when the
    reading was taken, not when ccpace found it.

    The shape is claude-code-statusline's record — typed, epoch timestamp, raw
    sections verbatim — so both tools share one history. Only
    adopt_claude_reading logs: a reading served from the store is already in
    it, and the log records observations, not echoes.
    """
    target = log_dir if log_dir else account_dir(get_alias_from_label(label))
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError:
        return

    acct = (account or {}).get("account") or {}
    org = (account or {}).get("organization") or {}
    entry = {
        "type": "usage",
        "timestamp": at,
        "source": f"{PROG}/{__version__}",
        "session_id": None,
        "user": {
            "email": acct.get("email", ""),
            "name": acct.get("full_name") or acct.get("display_name") or "",
            "uuid": acct.get("uuid", ""),
            "display_name": acct.get("display_name", ""),
            "subscriptions": {
                "claude_pro": bool(acct.get("has_claude_pro")),
                "claude_max": bool(acct.get("has_claude_max")),
            },
        },
        "organization": {
            "name": org.get("name", ""),
            "type": org.get("organization_type", ""),
            "billing_type": org.get("billing_type", ""),
            "rate_limit_tier": org.get("rate_limit_tier", ""),
        },
        "five_hour": usage.get("five_hour"),
        "seven_day": usage.get("seven_day"),
        "seven_day_opus": usage.get("seven_day_opus"),
        "extra_usage": usage.get("extra_usage"),
        "limits": usage.get("limits") or [],
        "model": None,
        "predicted_end": None,
    }

    log_file = target / "usage.jsonl"
    rotate_usage_log(log_file)
    try:
        with log_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, separators=(",", ":")) + "\n")
    except OSError as e:
        LOGGER.debug("failed to write usage log: %s", e)


def jittered(interval: int) -> int:
    """Interval with +/-10% noise: fleet watchers must not synchronize
    their polls into API-visible spikes."""
    spread = int(interval * WATCH_JITTER_FRAC)
    return max(MIN_WATCH_INTERVAL, interval + random.randint(-spread, spread))


def countdown_sleep(
    interval: int,
    earliest_reset: datetime | None,
    is_wait_mode: bool = False,
    reset_account: str | None = None,
) -> str:
    """Sleep with real-time countdown display.

    Returns the reason it ended: "quit", "refresh" (user pressed r), or
    "timeout" (interval elapsed).

    Keys: 'r' = refresh immediately, 'q' = quit

    Layout: the stable facts (reset countdown, keys) read left; the
    per-second tickers (clock, refresh counter) sit dimmed at the right
    edge, out of the reading path but still the freshness proof.
    """
    primary_tz, _ = DISPLAY_TZS[0]
    use_color = supports_color()
    verb = "check" if is_wait_mode else "refresh"
    for i in range(interval):
        elapsed = i + 1
        refresh_remain = interval - elapsed
        clock = datetime.now(primary_tz).strftime("%H:%M:%S")

        left_parts = []
        if earliest_reset:
            reset_remain = int(
                (earliest_reset - datetime.now(timezone.utc)).total_seconds()
            )
            account_info = f" ({reset_account})" if reset_account else ""
            left_parts.append(f"reset {format_duration(reset_remain)}{account_info}")
        left_parts.append("r=refresh q=quit")
        left = " | ".join(left_parts)
        right = f"{clock} {verb} {refresh_remain}s"

        # every frame spans exactly cols-1 cells, overwriting the last —
        # no trailing pad (one extra char here wraps and scrolls the frame)
        cols = shutil.get_terminal_size().columns
        pad = cols - len(left) - len(right) - 1
        if pad >= 2:
            if use_color:
                msg = f"{left}{' ' * pad}{DIM}{right}{RESET}"
            else:
                msg = f"{left}{' ' * pad}{right}"
        else:
            msg = f"{left} | {right}"[: max(0, cols - 1)].ljust(max(0, cols - 1))

        sys.stdout.write(f"\r{msg}")
        sys.stdout.flush()

        key = check_keypress(timeout=1)
        if key:
            key_lower = key.lower()
            if key_lower == "r":
                sys.stdout.write("\r" + " " * (shutil.get_terminal_size().columns - 1) + "\r")
                sys.stdout.flush()
                LOGGER.debug("manual refresh triggered")
                return "refresh"
            elif key_lower == "q":
                sys.stdout.write("\r" + " " * (shutil.get_terminal_size().columns - 1) + "\r")
                sys.stdout.flush()
                LOGGER.debug("quit requested")
                return "quit"

    sys.stdout.write("\r" + " " * (shutil.get_terminal_size().columns - 1) + "\r")
    sys.stdout.flush()
    return "timeout"


def print_watch_footer(
    all_terminal: bool,
    earliest_global_reset: datetime | None,
    earliest_reset_account: str | None,
    terminal_count: int,
    total_count: int,
    interval: int,
    notifier: str | None,
    notified_threshold: dict,
    notified_full: dict,
    use_color: bool,
) -> str:
    """Print watch mode footer with status.

    Returns the reason the sleep ended: "quit", "refresh", or "timeout".

    Chrome-free by design: the live countdown line (with its clock) is the
    freshness proof; config never changes between refreshes, so it prints
    once at startup, not per frame.
    """
    print()

    now = datetime.now(timezone.utc)
    if terminal_count > 0:
        if use_color:
            print(
                f"{DIM}Weekly cap: {terminal_count}/{total_count} without a paid path{RESET}"
            )
        else:
            print(f"Weekly cap: {terminal_count}/{total_count} without a paid path")

    if all_terminal and earliest_global_reset:
        remaining = int((earliest_global_reset - now).total_seconds())
        reset_local = format_multi_tz(earliest_global_reset)

        symbol = "⏳" if supports_unicode() else "~"
        if use_color:
            print(f"{YELLOW}{symbol} All weekly pools spent. Next reset: {reset_local}{RESET}")
        else:
            print(f"{symbol} All weekly pools spent. Next reset: {reset_local}")

        sleep_time = min(WAIT_MODE_CHECK_INTERVAL, remaining)
        status = countdown_sleep(
            sleep_time,
            earliest_global_reset,
            is_wait_mode=True,
            reset_account=earliest_reset_account,
        )
        if status == "quit":
            return "quit"

        if datetime.now(timezone.utc) >= earliest_global_reset:
            send_notification(
                "reset",
                earliest_reset_account or "all",
                {
                    "timestamp": timestamp_now(),
                    "reset_time": format_multi_tz(earliest_global_reset),
                },
                notifier,
            )
            notified_threshold.clear()
            notified_full.clear()
            symbol = "✓" if supports_unicode() else "+"
            if use_color:
                print(f"{GREEN}{symbol} Reset notification sent{RESET}")
            else:
                print(f"{symbol} Reset notification sent")
        return status
    else:
        # Cap the sleep at the next window reset so the refresh lands ON the
        # boundary, not up to `interval` seconds late. Without this the reset
        # countdown ticks past zero and the account renders stale (100% for a
        # window that already rolled) until the next full-interval poll.
        sleep_time = interval
        if earliest_global_reset:
            secs = int((earliest_global_reset - now).total_seconds())
            if 0 < secs < interval:
                sleep_time = secs + RESET_POLL_GRACE
        return countdown_sleep(
            sleep_time, earliest_global_reset, reset_account=earliest_reset_account
        )


def info_usage_watch(
    logins: list[ClaudeLogin],
    threshold: int,
    interval: int,
    notifier: str | None,
    log_dir: Path | None = None,
    no_log: bool = False,
    codex_sources: Any = (),
) -> int:
    """Watch mode: redraw the bars and notify on threshold, pace and reset.

    Claude is read from local files every LOCAL_READ_SEC. `interval` paces the
    providers that take a request; each source holds itself to it.

    Codex accounts are drawn after the Claude blocks each cycle, display
    only: their alerts belong to the calendar's journal, not this loop."""
    # Both ends must be a terminal: the frames need stdout, and the 1 s key
    # poll is also the loop's sleep, which returns at once without a tty stdin.
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        LOGGER.error("watch mode requires interactive terminal (not a pipe/redirect)")
        return EXIT_USAGE

    interval = max(MIN_WATCH_INTERVAL, interval)
    cycle = min(interval, LOCAL_READ_SEC) if logins else jittered(interval)
    use_color = supports_color()
    notified_threshold = {}
    notified_full = {}
    notified_pace = {}
    notified_grants: dict[str, set] = {}
    previous_data = {}
    seen: dict[str, tuple] = {}  # which reading each account last showed
    force = False

    # config is not state: say it once, then let the frames speak
    watching = (
        "watching accounts including Sub2API"
        if any(getattr(s, "streams_accounts", False) for s in codex_sources)
        else f"watching {len(logins) + len(codex_sources)} account(s)"
    )
    paced = f" | providers every {interval}s" if codex_sources else ""
    config_line = f"{watching}{paced} | threshold {threshold}% | r=refresh q=quit"
    if use_color:
        print(f"{DIM}{config_line}{RESET}")
    else:
        print(config_line)

    try:
        first_iteration = True
        while True:
            if first_iteration:
                first_iteration = False
            else:
                move_cursor_home()

            now = datetime.now(timezone.utc)
            all_terminal = True
            terminal_count = 0
            earliest_global_reset = None
            earliest_reset_account = None
            success_count = 0
            notification_messages = []
            failed_accounts = []

            state = claude_state() if logins else {}
            profiles = {
                str(login.path): claude_profile(login, state, save=not no_log) for login in logins
            }
            # tier (20x > 5x > max > pro), then alias name
            logins = sorted(
                logins,
                key=lambda login: (
                    get_account_tier_sort_key(profiles[str(login.path)]),
                    get_alias_from_label(str(login.path)).lower(),
                ),
            )

            for login in logins:
                label = str(login.path)
                profile = profiles[label]
                data = claude_usage(login, state, profile, log_dir, save=not no_log)
                if not data:
                    all_terminal = False
                    failed_accounts.append(f"{display_alias(label)} ({NO_READING})")
                    continue
                success_count += 1
                data = settled(data, now)
                reading = (data.get("fetched_at"), data.get("detail_at"))
                moved = seen.get(label) != reading
                seen[label] = reading

                prev_data = previous_data.get(label)
                format_usage_display(data, label, prev_data, profile, log_dir)
                if moved:
                    previous_data[label] = data

                # Threshold/full notices are limit-specific. Terminal ACCOUNT
                # state is narrower: only the aggregate week with no paid path
                # stops the account until its reset.
                max_util = get_max_utilization(data, include_model_specific=True)
                terminal = account_is_terminal(data)
                if terminal:
                    terminal_count += 1
                else:
                    all_terminal = False

                msgs = handle_notifications(
                    label,
                    max_util,
                    threshold,
                    notified_threshold,
                    notified_full,
                    notifier,
                    data,
                    profile,
                )
                notification_messages.extend(msgs)

                if moved:
                    handle_delta_notification(label, data, prev_data, notifier, profile)
                    handle_pace_notifications(
                        label, data, notified_pace, notifier, profile
                    )
                handle_grant_notifications(
                    label, data, notified_grants, notifier, profile
                )

                reset_time = terminal_reset(data) if terminal else get_earliest_reset(data)
                if reset_time and (
                    not earliest_global_reset or reset_time < earliest_global_reset
                ):
                    earliest_global_reset = reset_time
                    earliest_reset_account = display_alias(label)

            for source in codex_sources:
                for snapshot in source.load(force):
                    format_meter_block(snapshot, now)
                    all_terminal = False
                    label = (f"{snapshot.provider_label} #{snapshot.managed.id}"
                             if snapshot.managed else snapshot.provider)
                    if snapshot.error and not snapshot.meters:
                        failed_accounts.append(f"{label} {snapshot.account}")
                        continue
                    success_count += 1
                    for meter in snapshot.meters:
                        if meter.timed and meter.reset > now.timestamp():
                            reset_time = datetime.fromtimestamp(meter.reset, timezone.utc)
                            if not earliest_global_reset or reset_time < earliest_global_reset:
                                earliest_global_reset = reset_time
                                earliest_reset_account = f"{label} {snapshot.account}"
                if error := getattr(source, "error", ""):
                    failed_accounts.append(error)

            if notification_messages:
                print()
                symbol = "⚠" if supports_unicode() else "!"
                for ntype, account, event_data in notification_messages:
                    message = format_notification_message(ntype, account, event_data)
                    color = RED if ntype == "full" else YELLOW
                    shown = (
                        f"{color}{symbol} {message}{RESET}"
                        if use_color
                        else f"{symbol} {message}"
                    )
                    print(shown)

            if failed_accounts:
                print()
                symbol = "✗" if supports_unicode() else "X"
                failed_str = ", ".join(failed_accounts)
                if use_color:
                    print(f"{RED}{symbol} Failed: {failed_str}{RESET}")
                else:
                    print(f"{symbol} Failed: {failed_str}")

            if success_count == 0:
                # Nothing to show yet; looking again costs nothing.
                print()
                status = countdown_sleep(cycle, None)
            else:
                status = print_watch_footer(
                    all_terminal,
                    earliest_global_reset,
                    earliest_reset_account,
                    terminal_count,
                    len(logins),
                    cycle,
                    notifier,
                    notified_threshold,
                    notified_full,
                    use_color,
                )
            if status == "quit":
                break
            # `r` is the human saying "ask now": providers skip their pacing
            force = status == "refresh"

    except KeyboardInterrupt:
        pass

    print("\nMonitoring stopped.")
    return EXIT_OK


# --- cli ---

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=PROG,
        description=__doc__.split("\n", 2)[1],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )

    p.add_argument(
        "-f",
        "--file",
        type=Path,
        action="append",
        dest="files",
        nargs="+",
        metavar="PATH",
        help="select Claude or Codex auth files by contents (repeatable; globs ok); "
        "explicit file options disable automatic account discovery",
    )
    p.add_argument(
        "-w", "--watch", action="store_true", help="live bars, r=refresh q=quit"
    )
    p.add_argument(
        "--calendar", nargs="?", const="calendar", choices=("calendar", "grid", "timeline"),
        metavar="VIEW", help="interactive calendar (old layout names are aliases)",
    )
    p.add_argument(
        "--accounts", action="store_true", help="interactive accounts overview"
    )
    p.add_argument(
        "--demo", nargs="?", const="mixed",
        choices=("mixed", "weekly", "scoped", "stale", "cold", "reset", "credits", "rebase", "weekly-only", "fleet"),
        help="synthetic accounts (the glance, or the calendar with --calendar/--accounts); "
        "no credentials, network, writes, or notifications",
    )
    p.add_argument("--theme", choices=("spectrum", "quiet", "paper"),
                   help="calendar palette (env CCPACE_THEME)")
    p.add_argument("--provider", choices=("all", "claude", "codex", "sub2api"), default="all",
                   help="provider filter (default: all local accounts)")
    p.add_argument("--sub2api", action="store_true",
                   help="also load managed Codex accounts from the scoped Sub2API key")
    p.add_argument("--codex-file", dest="codex_files", type=Path, action="append", nargs="+", metavar="PATH",
                   help="select only these Codex OAuth files; default: valid CODEX_HOME/auth.json only")
    p.add_argument("--once", action="store_true", help="print one glance and exit (the default)")
    p.add_argument("--json", action="store_true", help="provider-aware account snapshots as JSON")
    p.add_argument(
        "--interval",
        type=int,
        default=DEFAULT_WATCH_INTERVAL,
        metavar="SEC",
        help=f"how often to ask Codex and Sub2API (default {DEFAULT_WATCH_INTERVAL}s, min "
        f"{MIN_WATCH_INTERVAL}s; env CCPACE_INTERVAL). Claude takes no request",
    )
    p.add_argument(
        "--threshold",
        type=int,
        default=DEFAULT_WATCH_THRESHOLD,
        metavar="PCT",
        help=f"notify at utilization %% (default {DEFAULT_WATCH_THRESHOLD}; "
        "env CCPACE_THRESHOLD)",
    )
    p.add_argument(
        "--ntfy",
        metavar="URL",
        help="ntfy topic URL for push notifications (env CCPACE_NTFY)",
    )
    p.add_argument(
        "--bark",
        nargs="?",
        const="",
        default=None,
        metavar="URL",
        help="bark push: --bark URL (<server>/KEY; env CCPACE_BARK), or bare "
        "--bark to use the bark CLI's env (BARK_KEY on BARK_SERVER, "
        "BARK_GROUP/BARK_ICON honored)",
    )
    p.add_argument(
        "--notifier",
        metavar="PATH",
        help="custom notifier script, JSON on stdin (env CCPACE_NOTIFIER)",
    )
    p.add_argument(
        "--log-dir",
        metavar="DIR",
        help="override sample-store dir (default: shared store, docs/data.md)",
    )
    p.add_argument(
        "--no-log", action="store_true", help="do not write usage samples"
    )
    p.add_argument(
        "--refresh",
        action="store_true",
        help="first have Claude Code take a fresh reading: runs its own /usage "
        f"(no model call), at most once per {REFRESH_EVERY_SEC // 60} min per account",
    )
    p.add_argument("--profile", action="store_true", help="show the local account profile JSON")
    p.add_argument(
        "--raw", dest="raw", action="store_true", help="legacy Claude usage JSON (use --json for all providers)"
    )
    p.add_argument(
        "-q", "--quiet", action="store_true", help="suppress non-error output"
    )
    p.add_argument(
        "-v",
        "--verbose",
        action="count",
        default=0,
        help="increase verbosity (-v debug, -vv HTTP transport)",
    )
    p.add_argument("-V", "--version", action="version", version=f"{PROG} {__version__}")
    return p


def refresh_claude(fleet: Any, wanted: bool) -> None:
    """`--refresh`: one ask per Claude account in the fleet, with the reason
    said out loud when it did not happen."""
    if not wanted:
        return
    for source in getattr(fleet, "sources", []):
        for login in getattr(source, "logins", []):
            if note := refresh_through_claude(login):
                LOGGER.warning("refresh: %s", note)


def env_int(name: str, fallback: int) -> int:
    if raw := os.getenv(name):
        try:
            return int(raw)
        except ValueError:
            LOGGER.warning("invalid %s: %s", name, raw)
    return fallback


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    setup_logging(args.quiet, args.verbose)
    signal.signal(signal.SIGINT, lambda *_: sys.exit(EXIT_INTERRUPT))
    # an exception, not the default kill: the watch's key poll restores the
    # terminal from cbreak in its finally
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(128 + signal.SIGTERM))

    tui = bool(args.calendar or args.accounts)
    if args.provider == "sub2api" and (args.files or args.codex_files):
        parser.error("use --sub2api to combine Sub2API with local auth files")
    if args.sub2api and args.provider in ("claude", "codex"):
        parser.error("--sub2api combines managed accounts with the default provider selection")
    if (tui or args.demo or args.watch) and (args.raw or args.profile):
        parser.error(
            "--watch/--calendar/--accounts/--demo cannot be combined with --raw or --profile"
        )
    if args.refresh and (args.demo or args.provider in ("codex", "sub2api")):
        parser.error("--refresh asks Claude Code; it needs a live Claude account")
    if args.watch and args.demo:
        parser.error("--watch reads live accounts; use --calendar --demo for an interactive demo")
    cred_files = None
    if args.files:
        flattened = []
        for item in args.files:
            if isinstance(item, list):
                flattened.extend(item)
            else:
                flattened.append(item)
        cred_files = flattened if flattened else None
    explicit_file = args.files is not None

    if url := args.ntfy or os.getenv("CCPACE_NTFY"):
        NOTIFY_CHANNELS["ntfy"] = url
    if args.bark is not None or os.getenv("CCPACE_BARK"):
        url = resolve_bark_url(args.bark or os.getenv("CCPACE_BARK"))
        if url:
            NOTIFY_CHANNELS["bark"] = url
        else:
            LOGGER.error("--bark: no endpoint — pass a URL, or set BARK_KEY (and BARK_SERVER)")
            return EXIT_USAGE
    notifier = args.notifier or os.getenv("CCPACE_NOTIFIER")

    log_dir = Path(args.log_dir).expanduser() if args.log_dir else None

    if tui and not (args.once or args.json):
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            LOGGER.error("calendar requires an interactive terminal")
            return EXIT_USAGE
        # The script entry point and the packaged entry point share one core.
        sys.modules.setdefault("ccpace", sys.modules[__name__])
        try:
            from ccpace_calendar import DemoSource
            from ccpace_providers import build_source
            from ccpace_tui import CalendarApp
        except ImportError as e:
            LOGGER.error("calendar requires the full ccpace package or checkout: %s", e)
            return EXIT_RUNTIME
        if args.demo:
            source = DemoSource(args.demo)
        else:
            source = build_source(args, notifier)
            refresh_claude(source, args.refresh)
            if not source.sources:
                LOGGER.error("no accounts found; sign in with Claude/Codex or pass --codex-file PATH")
                return EXIT_RUNTIME
        theme = args.theme or os.getenv("CCPACE_THEME")
        if theme and theme not in ("spectrum", "quiet", "paper"):
            parser.error("CCPACE_THEME must be spectrum, quiet, or paper")
        CalendarApp(source, theme=theme, view="accounts" if args.accounts else "calendar").run()
        return EXIT_OK

    if args.json:
        sys.modules.setdefault("ccpace", sys.modules[__name__])
        from ccpace_calendar import DemoSource
        from ccpace_providers import build_source, snapshot_json
        source = DemoSource(args.demo) if args.demo else build_source(args, notify=False)
        refresh_claude(source, args.refresh)
        snapshots = source.load()
        result = {"schema": 1, "accounts": [snapshot_json(s, source.now) for s in snapshots]}
        if errors := getattr(source, "errors", []):
            result["errors"] = errors
        print(json.dumps(result))
        return EXIT_OK if snapshots and any(not s.error for s in snapshots) else EXIT_RUNTIME

    if not (args.raw or args.profile):
        # The glance (bare, --once) and the live bars (--watch): plain ANSI,
        # no Textual. Discovery and -f routing are the calendar's.
        sys.modules.setdefault("ccpace", sys.modules[__name__])
        from ccpace_calendar import DemoSource, LiveSource
        from ccpace_providers import build_source
        if args.demo:
            return info_demo(DemoSource(args.demo))
        fleet = build_source(args, notify=False)
        refresh_claude(fleet, args.refresh)
        claude = next((s.logins for s in fleet.sources if isinstance(s, LiveSource)), [])
        codex = [s for s in fleet.sources if not isinstance(s, LiveSource)]
        if not claude and not codex:
            LOGGER.error("no accounts found; sign in with Claude/Codex or pass -f PATH")
            return EXIT_RUNTIME
        if args.watch and not args.once:
            return info_usage_watch(
                claude,
                env_int("CCPACE_THRESHOLD", args.threshold),
                env_int("CCPACE_INTERVAL", args.interval),
                notifier,
                log_dir,
                no_log=args.no_log,
                codex_sources=codex,
            )
        return info_usage(claude, False, log_dir, args.no_log, codex_sources=codex)

    claude_only = "--raw and --profile support Claude accounts only; use --json or --once for Codex"
    if args.codex_files or args.provider in ("codex", "sub2api") or args.sub2api:
        parser.error(claude_only)
    if explicit_file:
        sys.modules.setdefault("ccpace", sys.modules[__name__])
        from ccpace_providers import selected_auth_files
        cred_files, codex_paths = selected_auth_files(cred_files)
        if codex_paths:
            parser.error(claude_only)
    logins = claude_logins(cred_files, explicit_file)
    if args.profile:
        return info_profile(logins)
    if args.refresh:
        for login in logins:
            if note := refresh_through_claude(login):
                LOGGER.warning("refresh: %s", note)
    return info_usage(logins, args.raw, log_dir, args.no_log)


if __name__ == "__main__":
    raise SystemExit(main())
