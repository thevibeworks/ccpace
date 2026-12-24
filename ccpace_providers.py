"""Account-scoped provider collectors. Codex credentials are read, never switched."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import math
import os
import secrets
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path

import httpx

import ccpace as cc
from ccpace_calendar import (
    AlertJournal,
    LiveSource,
    Meter,
    Observation,
    Snapshot,
    timestamp,
)

CODEX_BASE = "https://chatgpt.com/backend-api/wham/"


def number(value):
    return (
        float(value)
        if isinstance(value, (float, int))
        and not isinstance(value, bool)
        and math.isfinite(value)
        else None
    )


def codex_meters(payload: dict) -> list[Meter]:
    result = []
    groups = [("", "", payload.get("rate_limit"))]
    if payload.get("code_review_rate_limit"):
        groups.append(("code-review", "Code review", payload["code_review_rate_limit"]))
    for item in payload.get("additional_rate_limits") or []:
        if isinstance(item, dict):
            name = str(item.get("limit_name") or item.get("metered_feature") or "Model")
            groups.append(
                (str(item.get("metered_feature") or name), name, item.get("rate_limit"))
            )
    for group, label, limits in groups:
        if not isinstance(limits, dict):
            continue
        for slot in ("primary_window", "secondary_window"):
            window = limits.get(slot)
            if not isinstance(window, dict):
                continue
            duration, used = (
                number(window.get("limit_window_seconds")),
                number(window.get("used_percent")),
            )
            if duration is None or duration <= 0 or used is None or used < 0:
                continue
            role = (
                "session"
                if duration == 18000
                else "weekly_all"
                if duration == 604800
                else slot
            )
            key = role if not group else f"codex:{group}:{role}"
            if any(m.key == key for m in result):
                key += f":{slot}"
            span = (
                "5h"
                if duration == 18000
                else "7d"
                if duration == 604800
                else f"{duration / 3600:g}h"
            )
            name = (
                f"{label} {span}"
                if label
                else "7d all"
                if role == "weekly_all"
                else span
            )
            reset = timestamp(window.get("reset_at"))
            if reset is None and (fetched := timestamp(payload.get("fetched_at"))):
                after = number(window.get("reset_after_seconds"))
                if after is not None and after > 0:
                    reset = timestamp(fetched + after)
            result.append(
                Meter(
                    key,
                    name,
                    used,
                    reset,
                    int(duration),
                    "active"
                    if reset is not None
                    else "inactive"
                    if used == 0
                    else "unavailable",
                )
            )
    return result


def atomic_json(path: Path, value):
    temp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    try:
        with os.fdopen(
            os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w"
        ) as stream:
            json.dump(value, stream, separators=(",", ":"))
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def codex_files(explicit=None):
    if explicit:
        return list(dict.fromkeys(p.resolve() for p in cc.expand_auth_paths(explicit)))
    root = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex").expanduser()
    path = root / "auth.json"
    try:
        read_codex_auth(path)
    except (OSError, ValueError):
        return []
    return [path]


def read_codex_auth(path):
    """Validate the local OAuth shape without contacting a provider."""
    auth = json.loads(path.read_text())
    tokens = auth.get("tokens") if isinstance(auth, dict) else None
    if not isinstance(tokens, dict):
        raise ValueError("OAuth token and account ID required")
    token, account_id = tokens.get("access_token"), tokens.get("account_id")
    if not all(
        isinstance(value, str) and value.strip() for value in (token, account_id)
    ):
        raise ValueError("OAuth token and account ID required")
    return tokens


def selected_auth_files(patterns):
    """Route generic -f inputs by schema, never by private naming conventions."""
    claude, codex = [], []
    for path in cc.expand_auth_paths(patterns):
        try:
            auth = json.loads(path.read_text())
        except (OSError, ValueError) as error:
            raise SystemExit(
                f"{cc.PROG}: error: cannot read auth file {path} ({type(error).__name__})"
            ) from None
        is_claude = isinstance(auth, dict) and isinstance(
            auth.get("claudeAiOauth"), dict
        )
        is_codex = isinstance(auth, dict) and (
            "tokens" in auth or "OPENAI_API_KEY" in auth
        )
        if is_claude == is_codex:
            raise SystemExit(
                f"{cc.PROG}: error: ambiguous or unrecognized auth format in {path}"
            )
        (claude if is_claude else codex).append(path)
    return claude, codex


def user_identity(tokens):
    for token in (tokens.get("access_token"), tokens.get("id_token")):
        if not isinstance(token, str) or token.count(".") != 2:
            continue
        try:
            part = token.split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
            auth = claims.get("https://api.openai.com/auth") or {}
            identity = auth.get("chatgpt_user_id") or claims.get("sub")
            if isinstance(identity, str) and identity:
                return identity
        except (ValueError, TypeError, AttributeError):
            continue
    return None


def codex_history(root, owner, provider):
    result = []
    for path in (root / "usage.jsonl.1", root / "usage.jsonl"):
        try:
            with path.open() as stream:
                for line in stream:
                    try:
                        row = json.loads(line)
                        if (
                            row.get("account") == owner
                            and row.get("provider") == provider
                            and number(row.get("timestamp")) is not None
                        ):
                            result.extend(
                                Observation(row["timestamp"], m)
                                for m in codex_meters(row["usage"])
                            )
                    except (ValueError, KeyError, TypeError, AttributeError):
                        continue
        except OSError:
            continue
    return result


def codex_snapshot(cache, root, now, *, account, source_id, interval):
    owner, provider = cache["account"], cache["provider"]
    data = cache["usage"]
    readings = codex_history(root, owner, provider)
    limits = codex_meters(data)
    readings.extend(Observation(cache["timestamp"], m) for m in limits)
    samples = [
        cc.Sample(o.at, 0, o.meter.used, owner, round(o.meter.reset / 60) * 60)
        for o in readings
        if o.meter.key == "weekly_all" and o.meter.timed
    ]
    forecast = cc.weekday_burn_forecast(samples, owner, now) if samples else None
    credits = data.get("credits") or {}
    return Snapshot(
        account,
        owner,
        str(data.get("plan_type") or ""),
        data,
        cache["timestamp"],
        readings,
        forecast,
        max_age=max(120, interval * 2),
        provider=provider,
        source_id=source_id,
        limits=limits,
        reset_inventory=data.get("rate_limit_reset_credits"),
        credit_balance=str(credits["balance"])
        if isinstance(credits, dict) and credits.get("balance") is not None
        else None,
    )


def record_codex_usage(root, cache, no_log):
    atomic_json(root / "usage.cache", cache)
    if not no_log:
        log = root / "usage.jsonl"
        if log.exists() and log.stat().st_size >= cc.USAGE_LOG_MAX_BYTES:
            log.replace(root / "usage.jsonl.1")
        with os.fdopen(
            os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600),
            "a",
        ) as stream:
            stream.write(json.dumps(cache, separators=(",", ":")) + "\n")


def shared_for(cache, now, interval, force):
    """How long a provider's last response answers for a new request.

    The poll interval, however often a view redraws and however many ccpace
    processes share the store. A minute when the user asked (`r`), or when a
    window has reset since the response: that is when its numbers are wrong."""
    at = cache.get("timestamp", 0)
    reset = any(
        m.reset is not None and at < m.reset <= now.timestamp()
        for m in codex_meters(cache["usage"])
    )
    return cc.SHARED_USAGE_FRESH_SEC if force or reset else interval * (1 - cc.WATCH_JITTER_FRAC)


class Paced:
    """A source that takes a request. It asks once per `interval` however often
    a view redraws, failures included; `r` or a window reset since the last ask
    makes it due at once. Views tick with +/-10% jitter, so a tick a little early
    counts: refusing it would wait for the next and halve the rate."""

    asked_at = 0.0

    def due(self, snapshots, now, force):
        reset = any(
            m.reset is not None and self.asked_at < m.reset <= now
            for s in snapshots
            for m in s.meters
        )
        if not (force or reset or now - self.asked_at >= self.interval * (1 - cc.WATCH_JITTER_FRAC)):
            return False
        self.asked_at = now
        return True


class CodexSource(Paced):
    def __init__(self, path: Path, *, interval=900, no_log=False, client=None):
        self.path = path
        self.account = (
            path.name.removesuffix(".json").removeprefix("auth.")
            if path.name != "auth.json"
            else "default"
        )
        self.source_id = hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:24]
        self.interval, self.no_log, self.client = max(60, interval), no_log, client
        self.previous = None
        self.shown = []
        self.retry_at = 0.0

    def load(self, force=False):
        now = datetime.now(timezone.utc).astimezone(cc.display_zone())
        if self.due(self.shown, now.timestamp(), force):
            self.shown = self._load(now, force)
        return self.shown

    def _load(self, now, force):
        owner = ""
        try:
            tokens = read_codex_auth(self.path)
            token, account_id = tokens["access_token"], tokens["account_id"]
            # Team members can share a workspace while owning separate allowances.
            # JWT claims provide routing identity, not a substitute for server auth.
            owner = hashlib.sha256(
                json.dumps(
                    [account_id, user_identity(tokens) or self.source_id]
                ).encode()
            ).hexdigest()
            root = cc.data_root() / "providers" / "codex" / "accounts" / owner[:24]
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
            with (root / "usage.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    cache = json.loads((root / "usage.cache").read_text())
                    if (
                        cache.get("account") != owner
                        or cache.get("provider") != "codex"
                        or not isinstance(cache.get("usage"), dict)
                        or number(cache.get("timestamp")) is None
                    ):
                        cache = None
                except (OSError, ValueError, AttributeError):
                    cache = None
                fresh = (
                    cache
                    and 0
                    <= now.timestamp() - cache.get("timestamp", 0)
                    < shared_for(cache, now, self.interval, force)
                )
                if cache:
                    self.previous = codex_snapshot(
                        cache,
                        root,
                        now,
                        account=self.account,
                        source_id=self.source_id,
                        interval=self.interval,
                    )
                if now.timestamp() < self.retry_at and not fresh:
                    raise ValueError("Rate limited; retry after cooldown")
                if not fresh:
                    owned_client = self.client is None
                    client = self.client or httpx.Client(
                        verify=cc.tls_context(), timeout=20, follow_redirects=False
                    )
                    try:
                        headers = {
                            "Authorization": f"Bearer {token}",
                            "ChatGPT-Account-Id": account_id,
                            "Accept": "application/json",
                            "User-Agent": f"ccpace/{cc.__version__}",
                        }
                        response = client.get(CODEX_BASE + "usage", headers=headers)
                        if response.status_code in (401, 403):
                            raise ValueError(
                                "Sign in again through the source of this Codex auth file"
                            )
                        if response.status_code == 429:
                            retry = response.headers.get("Retry-After", "60")
                            self.retry_at = now.timestamp() + (
                                int(retry) if retry.isdigit() else 60
                            )
                            raise ValueError("Rate limited; retry after cooldown")
                        response.raise_for_status()
                        payload = response.json()
                        if (
                            not isinstance(payload, dict)
                            or payload.get("account_id", account_id) != account_id
                        ):
                            raise ValueError(
                                "Usage account does not match the selected auth file"
                            )
                        # Persist quota fields only; no tokens, email, or provider identity.
                        data = {
                            key: payload[key]
                            for key in (
                                "plan_type",
                                "rate_limit",
                                "code_review_rate_limit",
                                "additional_rate_limits",
                                "credits",
                                "spend_control",
                                "rate_limit_reached_type",
                                "rate_limit_reset_credits",
                            )
                            if key in payload
                        }
                        inventory = data.get("rate_limit_reset_credits")
                        if not isinstance(inventory, dict):
                            try:
                                extra = client.get(
                                    CODEX_BASE + "rate-limit-reset-credits",
                                    headers=headers,
                                )
                                inventory = (
                                    extra.json() if extra.status_code == 200 else None
                                )
                            except (httpx.HTTPError, ValueError):
                                inventory = None
                        if isinstance(inventory, dict):
                            data["rate_limit_reset_credits"] = {
                                "available_count": inventory.get("available_count"),
                                "credits": [
                                    {
                                        "expires_at": item.get("expires_at"),
                                        "status": item.get("status"),
                                    }
                                    for item in inventory.get("credits") or []
                                    if isinstance(item, dict)
                                ],
                            }
                        cache = {
                            "schema": 1,
                            "provider": "codex",
                            "account": owner,
                            "timestamp": datetime.now(timezone.utc).timestamp(),
                            "usage": data,
                        }
                        record_codex_usage(root, cache, self.no_log)
                    finally:
                        if owned_client:
                            client.close()
                self.previous = codex_snapshot(
                    cache,
                    root,
                    now,
                    account=self.account,
                    source_id=self.source_id,
                    interval=self.interval,
                )
                return [self.previous]
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            httpx.HTTPError,
        ) as error:
            # Keep exception text bounded and never include request/credential objects.
            message = (
                str(error)
                if isinstance(error, ValueError)
                else f"Usage unavailable ({type(error).__name__})"
            )
            if self.previous and self.previous.uuid == owner:
                return [replace(self.previous, error=message)]
            return [
                Snapshot(
                    self.account,
                    owner,
                    "",
                    {},
                    0,
                    error=message,
                    provider="codex",
                    source_id=self.source_id,
                    limits=[],
                )
            ]


class FleetSource:
    demo = False

    def __init__(
        self, sources, *, interval=900, threshold=90, notifier=None, notify=True
    ):
        self.sources, self.interval, self.threshold = (
            sources,
            max(60, interval),
            threshold,
        )
        self.journal = AlertJournal(cc.data_root() / "calendar-alerts.json", notifier)
        self.snapshots = []
        self._grouped = {}
        self.notify = notify
        # Claude is local files: read them every minute. The rest pace themselves.
        self.read_every = (
            min(self.interval, cc.LOCAL_READ_SEC)
            if any(isinstance(s, LiveSource) for s in sources)
            else self.interval
        )

    @property
    def now(self):
        return datetime.now(timezone.utc).astimezone(cc.display_zone())

    @property
    def errors(self):
        return [s.error for s in self.sources if getattr(s, "error", "")]

    def load(self, force=False, on_update=None):
        grouped = dict(self._grouped)
        lock = threading.Lock()

        def publish(index, snapshots):
            # Claude publishes individual accounts from its source thread too.
            # Serialize delivery so an older partial batch cannot overwrite one
            # that includes a newer observation from another provider.
            with lock:
                grouped[index] = list(snapshots)
                self.snapshots = self._merge(grouped)
                if on_update:
                    on_update(self.snapshots)

        def collect(index, source):
            if isinstance(source, LiveSource) or getattr(
                source, "streams_accounts", False
            ):
                return source.load(force, on_update=lambda rows: publish(index, rows))
            return source.load(force)

        with ThreadPoolExecutor(max_workers=min(4, max(1, len(self.sources)))) as pool:
            jobs = {
                pool.submit(collect, index, source): index
                for index, source in enumerate(self.sources)
            }
            for future in as_completed(jobs):
                index = jobs[future]
                try:
                    snapshots = future.result()
                except Exception:
                    source = self.sources[index]
                    if hasattr(source, "error"):
                        source.error = "Provider refresh failed"
                    snapshots = [
                        replace(s, error="Provider refresh failed")
                        for s in grouped.get(index, getattr(source, "snapshots", []))
                    ]
                publish(index, snapshots)
        self._grouped = grouped
        try:
            if self.notify:
                self.journal.update(self.snapshots, self.now, self.threshold)
        except (OSError, ValueError, KeyError, TypeError):
            cc.LOGGER.warning("Calendar alerts unavailable; observations retained")
        return self.snapshots

    def _merge(self, grouped):
        # Prefer fresh evidence when two credential sources identify the same pool.
        now = self.now
        unique = {}
        for index in sorted(grouped):
            for snapshot in grouped[index]:
                previous = unique.get(snapshot.identity)
                if (
                    previous is None
                    or (previous.stale(now) and not snapshot.stale(now))
                    or (
                        previous.stale(now) == snapshot.stale(now)
                        and snapshot.observed > previous.observed
                    )
                ):
                    unique[snapshot.identity] = snapshot
        snapshots = list(unique.values())
        labels = Counter((s.provider, s.account) for s in snapshots)
        return [
            replace(s, account=f"{s.account} [{s.uuid[:6] or s.source_id[:6]}]")
            if labels[(s.provider, s.account)] > 1 and not s.managed
            else s
            for s in snapshots
        ]


def build_source(args, notifier=None, *, notify=True):
    sources = []
    interval = cc.env_int("CCPACE_INTERVAL", args.interval)
    selected = [p for group in args.files or [] for p in group]
    explicit, paths = selected_auth_files(selected)
    paths.extend(p for group in args.codex_files or [] for p in group)
    selected_files = args.files is not None or args.codex_files is not None
    if args.provider in ("claude", "all") and (explicit or not selected_files):
        try:
            logins = cc.claude_logins(explicit, bool(explicit))
        except SystemExit:
            if explicit:
                raise
            logins = []
        if logins:
            sources.append(
                LiveSource(
                    logins,
                    interval=interval,
                    no_log=args.no_log,
                    log_dir=Path(args.log_dir).expanduser() if args.log_dir else None,
                    notify=False,
                )
            )
    if args.provider in ("codex", "all") and (paths or not selected_files):
        sources.extend(
            CodexSource(path, interval=interval, no_log=args.no_log)
            for path in codex_files(paths)
        )
    if args.provider == "sub2api" or args.sub2api:
        from ccpace_sub2api import Sub2APIError, Sub2APISource

        try:
            sources.append(
                Sub2APISource.configured(interval=interval, no_log=args.no_log)
            )
        except Sub2APIError as error:
            raise SystemExit(f"{cc.PROG}: {error}") from None
    return FleetSource(
        sources,
        interval=interval,
        threshold=cc.env_int("CCPACE_THRESHOLD", args.threshold),
        notifier=notifier,
        notify=notify,
    )


def snapshot_json(snapshot, now):
    limits = []
    for meter in snapshot.meters:
        row = asdict(meter)
        row["observed_at"] = row.pop("observed") or snapshot.observed or None
        if meter.reset is not None and meter.reset <= now.timestamp():
            row["state"] = "ended"  # its last number, not a current one
        limits.append(row)
    if snapshot.limits is None and cc.no_five_hour_cap(snapshot.payload):
        # The views draw no 5h meter for a plan without a 5h cap; --json keeps
        # its v0.10 shape, where `five_hour: null` is an inactive session entry.
        idle = asdict(Meter("session", "5h", None, None, cc.WINDOW_5H_SEC, "inactive"))
        del idle["observed"]
        limits.insert(0, idle | {"observed_at": snapshot.observed or None})
    return {
        "provider": snapshot.provider,
        "account": snapshot.account,
        "identity": snapshot.identity,
        "plan": snapshot.tier,
        "observed_at": snapshot.observed or None,
        "stale": snapshot.stale(now),
        "error": snapshot.error or None,
        "limits": limits,
        "reset_inventory": snapshot.reset_inventory,
        "credit_balance": snapshot.credit_balance,
        **({"sub2api": asdict(snapshot.managed)} if snapshot.managed else {}),
    }
