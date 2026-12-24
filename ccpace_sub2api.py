"""Sub2API's scoped OpenAI OAuth API. Polling only issues GETs."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import httpx

import ccpace as cc
from ccpace_calendar import ManagedAccount, Snapshot, timestamp
from ccpace_providers import (
    Paced,
    codex_meters,
    codex_snapshot,
    number,
    record_codex_usage,
    shared_for,
)


class Sub2APIError(Exception):
    """Only display-safe messages may cross the collector boundary."""


_ACCOUNT_LABEL = re.compile(r"SUB2API_LABEL_([1-9][0-9]*)")


def settings() -> dict[str, str]:
    """Read only the scoped settings. Never source shell code or search ancestors."""
    keys = (
        "SUB2API_ADMSC",
        "SUB2API_BASE_URL",
        "SUB2API_LABEL",
        "SUB2API_LABELS_ORIGIN",
    )
    path = os.getenv("CCPACE_ENV_FILE")
    file = Path(path).expanduser() if path else Path(__file__).with_name(".env")
    values = {}
    try:
        for line in file.read_text(encoding="utf-8").splitlines():
            name, _, value = line.strip().removeprefix("export ").partition("=")
            if name.strip() in keys or _ACCOUNT_LABEL.fullmatch(name.strip()):
                value = value.strip()
                if value[:1] in ("'", '"') and value.endswith(value[0]):
                    value = value[1:-1]
                values[name.strip()] = value
    except FileNotFoundError:
        if path:
            raise Sub2APIError("CCPACE_ENV_FILE was not found") from None
    except (OSError, UnicodeError):
        raise Sub2APIError("Cannot read Sub2API settings") from None
    values.update(
        {
            key: value.strip()
            for key, value in os.environ.items()
            if key in keys or _ACCOUNT_LABEL.fullmatch(key)
        }
    )
    return values


def _label(value, fallback):
    """A short plain label, never an email address, credential or control sequence."""
    if not isinstance(value, str) or re.search(
        r"@|://|(?:^|\s)(adm_sc_|admin-|sk-)", value
    ):
        return fallback
    return "".join(c for c in value if c.isprintable()).strip()[:64] or fallback


def _account(item, label, labels):
    if item.get("platform") != "openai" or item.get("type") != "oauth":
        return None
    account_id = item.get("id")
    if type(account_id) is not int or account_id <= 0:
        raise Sub2APIError("Invalid Sub2API account ID")
    status = item.get("status")
    schedulable = item.get("schedulable")
    remote = item.get("name")
    name = labels.get(str(account_id)) or _label(remote, f"Codex #{account_id}")
    # A local label can hide a rename. Keep a comparison value in memory only.
    fingerprint = hashlib.sha256(str(remote).encode()).digest()
    managed = ManagedAccount(
        account_id,
        label,
        status if status in ("active", "inactive", "error") else "unknown",
        schedulable if isinstance(schedulable, bool) else None,
        bool(item.get("is_shadow") or item.get("parent_account_id")),
    )
    return name, managed, fingerprint


def _limits(raw):
    limits = {}
    if isinstance(raw, dict):
        for key in ("primary_window", "secondary_window"):
            window = raw.get(key)
            if not isinstance(window, dict):
                continue
            limits[key] = {
                field: window[field]
                for field in (
                    "used_percent",
                    "limit_window_seconds",
                    "reset_after_seconds",
                )
                if number(window.get(field)) is not None
            }
            limits[key]["reset_at"] = timestamp(window.get("reset_at"))
    return limits


def quota_usage(raw):
    """Project the response, including nested fields, before caching or displaying it."""
    usage = {
        "fetched_at": timestamp(raw.get("fetched_at")) or time.time(),
        "plan_type": _label(raw.get("plan_type"), ""),
        "rate_limit": _limits(raw.get("rate_limit")),
        "additional_rate_limits": [],
    }
    groups = raw.get("additional_rate_limits")
    for group in groups if isinstance(groups, list) else []:
        if isinstance(group, dict):
            usage["additional_rate_limits"].append(
                {
                    "limit_name": _label(group.get("limit_name"), ""),
                    "metered_feature": _label(group.get("metered_feature"), ""),
                    "rate_limit": _limits(group.get("rate_limit")),
                }
            )
    banked = raw.get("rate_limit_reset_credits")
    if isinstance(banked, dict):
        count = banked.get("available_count")
        if type(count) is int and count >= 0:
            credits = banked.get("credits")
            usage["rate_limit_reset_credits"] = {
                "available_count": count,
                "credits": [
                    {"expires_at": timestamp(credit.get("expires_at"))}
                    for credit in (credits if isinstance(credits, list) else [])
                    if isinstance(credit, dict)
                ],
            }
    paid = raw.get("credits")
    if isinstance(paid, dict) and re.fullmatch(
        r"-?\d+(\.\d+)?", str(paid.get("balance"))
    ):
        usage["credits"] = {"balance": str(paid["balance"])}
    if not codex_meters(usage) and "rate_limit_reset_credits" not in usage:
        raise Sub2APIError("Quota data unavailable")
    return usage


def reset_blocked(row: Snapshot, now: datetime) -> str:
    """Give the reason a reset cannot be offered, or an empty string."""
    if not row.managed or row.provider != "sub2api":
        return "Local accounts are read-only"
    if row.managed.shadow or row.managed.status != "active":
        return "Only an active primary account can use a reset"
    if row.stale(now) or any(
        m.reset and m.reset <= now.timestamp() for m in row.meters
    ):
        return "Refresh usage before applying a reset"
    if not row.banked_count:
        return "No confirmed banked resets"
    if any(expiry <= now.timestamp() for expiry in row.reset_expiries):
        return "Refresh the expired reset inventory"
    if not any(m.used and m.used > 0 for m in row.meters):
        return "No reported usage to reset"
    return ""


class Sub2APISource(Paced):
    streams_accounts = True

    @classmethod
    def configured(cls, **options):
        config = settings()
        source = cls(
            config.get("SUB2API_BASE_URL", ""),
            config.get("SUB2API_ADMSC", ""),
            label=config.get("SUB2API_LABEL", ""),
            **options,
        )
        if config.get("SUB2API_LABELS_ORIGIN", "").rstrip("/") == source.origin:
            source._labels = {
                match[1]: _label(value, "")
                for key, value in config.items()
                if (match := _ACCOUNT_LABEL.fullmatch(key))
            }
        return source

    def __init__(
        self, url, key, *, label="", interval=900, no_log=False, transport=None
    ):
        try:
            origin = httpx.URL(url)
        except httpx.InvalidURL:
            raise Sub2APIError("Invalid SUB2API_BASE_URL") from None
        if (
            origin.scheme != "https"
            or not origin.host
            or origin.userinfo
            or origin.query
            or origin.fragment
            or origin.path != "/"
        ):
            raise Sub2APIError("Set SUB2API_BASE_URL to an HTTPS origin")
        if not re.fullmatch(r"adm_sc_[A-Za-z0-9_-]+", key):
            raise Sub2APIError("Set SUB2API_ADMSC to a scoped Sub2API key")
        self.origin = str(origin).rstrip("/")
        self.label = _label(label, "Sub2API")
        self._labels = {}
        self._name_fingerprints = {}
        self._key, self._transport = key, transport
        self.interval, self.no_log = max(60, interval), no_log
        self.snapshots = []
        self.error = ""
        self.retry_at = {}

    def _client(self):
        return httpx.Client(
            base_url=self.origin + "/api/v1/admin/",
            headers={"x-api-key": self._key, "User-Agent": f"ccpace/{cc.__version__}"},
            verify=cc.tls_context(),
            timeout=30,
            follow_redirects=False,
            transport=self._transport,
        )

    def _request(self, client, path, *, params=None, consume=False):
        if time.time() < self.retry_at.get(path, 0):
            raise Sub2APIError("Rate limited (429)")
        try:
            response = (
                client.post(path, timeout=90)
                if consume
                else client.get(path, params=params)
            )
            if response.status_code == 429:
                retry = response.headers.get("Retry-After", "")
                delay = int(retry) if retry.isdigit() and len(retry) <= 9 else 60
                self.retry_at[path] = time.time() + max(60, delay)
            if response.status_code in (401, 403):
                raise Sub2APIError(
                    f"Check scoped key permissions ({response.status_code})"
                )
            if response.status_code != 200:
                raise Sub2APIError(f"Sub2API HTTP {response.status_code}")
            envelope = response.json()
            if (
                isinstance(envelope, dict)
                and envelope.get("code") == 0
                and isinstance(data := envelope.get("data"), dict)
            ):
                return data
        except httpx.HTTPError:
            raise Sub2APIError("Sub2API connection failed") from None
        except ValueError:
            pass
        raise Sub2APIError("Invalid Sub2API response")

    def _accounts(self, client):
        found = {}
        page = 1
        while True:
            data = self._request(
                client,
                "accounts",
                params={
                    "platform": "openai",
                    "type": "oauth",
                    "page_size": 100,
                    "page": page,
                },
            )
            items = data.get("items")
            if not isinstance(items, list) or data.get("page", page) != page:
                raise Sub2APIError("Invalid Sub2API account list")
            for item in items:
                if not isinstance(item, dict):
                    raise Sub2APIError("Invalid Sub2API account")
                if account := _account(item, self.label, self._labels):
                    found[account[1].id] = account
            pages = data.get("pages")
            if pages is None:
                size = data.get("page_size") or 100
                pages = (data.get("total", len(items)) + size - 1) // size
            if type(pages) is not int or pages < 0:
                raise Sub2APIError("Invalid Sub2API account page count")
            if page >= pages:
                return list(found.values())
            if not items or page > 1000:
                raise Sub2APIError("Incomplete Sub2API account list")
            page += 1

    def _owner(self, account_id):
        return hashlib.sha256(f"{self.origin}/{account_id}".encode()).hexdigest()

    def _root(self, owner):
        return cc.data_root() / "providers" / "sub2api" / "accounts" / owner[:24]

    def _quota(self, client, account_id):
        raw = self._request(client, f"openai/accounts/{account_id}/quota")
        return quota_usage(raw)

    def _snapshot(self, row, cache, now):
        result = codex_snapshot(
            cache,
            self._root(row.uuid),
            now,
            account=row.account,
            source_id=row.source_id,
            interval=self.interval,
        )
        return replace(result, managed=row.managed)

    def _collect(self, client, row, force):
        root = self._root(row.uuid)
        now = datetime.now(UTC)
        try:
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
            with (root / "usage.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    cache = json.loads((root / "usage.cache").read_text())
                    if (
                        cache.get("provider") == "sub2api"
                        and cache.get("account") == row.uuid
                        and timestamp(cache.get("timestamp"))
                        and isinstance(cache.get("usage"), dict)
                    ):
                        row = self._snapshot(row, cache, now)
                        if (
                            0
                            <= now.timestamp() - row.observed
                            < shared_for(cache, now, self.interval, force)
                        ):
                            return row
                except (OSError, AttributeError, TypeError, ValueError):
                    pass
                data = self._quota(client, row.managed.id)
                cache = {
                    "schema": 1,
                    "provider": "sub2api",
                    "account": row.uuid,
                    "timestamp": data["fetched_at"],
                    "usage": data,
                }
                record_codex_usage(root, cache, self.no_log)
                return self._snapshot(row, cache, now)
        except Sub2APIError as error:
            return replace(row, error=str(error))
        except (OSError, TypeError, ValueError, AttributeError, OverflowError):
            return replace(row, error="Quota unavailable")

    def load(self, force=False, on_update=None):
        if not self.due(self.snapshots, time.time(), force):
            return self.snapshots
        self.error = ""
        with self._client() as client:
            try:
                accounts = self._accounts(client)
            except (Sub2APIError, ValueError, TypeError, ArithmeticError) as error:
                reason = (
                    str(error)
                    if isinstance(error, Sub2APIError)
                    else "Invalid account list"
                )
                self.error = f"{self.label} · {reason}"
                self.snapshots = [replace(row, error=reason) for row in self.snapshots]
                return self.snapshots
            if not accounts:
                self.error = f"{self.label} · No OpenAI OAuth accounts visible. Check scoped key access."
                self.snapshots = []
                return []
            previous = {row.uuid: row for row in self.snapshots}
            rows = []
            for name, account, _ in accounts:
                owner = self._owner(account.id)
                prior = previous.get(owner)
                rows.append(
                    replace(prior, account=name, managed=account)
                    if prior
                    else Snapshot(
                        name,
                        owner,
                        "",
                        {},
                        0,
                        provider="sub2api",
                        limits=[],
                        managed=account,
                        source_id=owner[:24],
                        error="Loading",
                    )
                )
            if on_update:
                on_update(list(rows))
            # Rebuilding a large terminal table on every response can otherwise
            # block the collector. Send the first completed row immediately.
            publish_at = 0
            with ThreadPoolExecutor(max_workers=min(4, len(rows))) as pool:
                jobs = {
                    pool.submit(self._collect, client, row, force): i
                    for i, row in enumerate(rows)
                }
                for job in as_completed(jobs):
                    index = jobs[job]
                    rows[index] = job.result()
                    if on_update and time.monotonic() >= publish_at:
                        on_update(list(rows))
                        publish_at = time.monotonic() + 0.15
            self._name_fingerprints = {a.id: digest for _, a, digest in accounts}
            self.snapshots = rows
            return rows

    def apply_reset(self, row: Snapshot) -> str:
        """One confirmed operation. Never replay a POST, even on ambiguous failure."""
        if reason := reset_blocked(row, datetime.now(UTC)):
            raise Sub2APIError(reason)
        ident = row.managed.id
        if row.uuid != self._owner(ident) or not any(row is s for s in self.snapshots):
            raise Sub2APIError("Account changed. Review the refreshed row.")
        root = self._root(row.uuid)
        with self._client() as client, (root / "usage.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not any(row is s for s in self.snapshots):
                raise Sub2APIError("Review the refreshed account before trying again.")
            # Even a failed preflight must re-read this account on the next poll.
            # Claim the last observation while holding the interprocess lock.
            # A second open dashboard must not submit the same confirmation.
            try:
                (root / "usage.cache").unlink()
            except FileNotFoundError:
                raise Sub2APIError(
                    "Refresh this account before trying again."
                ) from None
            self.snapshots = [
                replace(s, error="Checking reset") if s is row else s
                for s in self.snapshots
            ]
            # Bind confirmation to the same server, numeric ID, label and inventory.
            account = _account(
                self._request(client, f"accounts/{ident}"), self.label, self._labels
            )
            if account != (
                row.account,
                row.managed,
                self._name_fingerprints.get(ident),
            ):
                raise Sub2APIError("Account changed. Review the refreshed row.")
            usage = self._quota(client, ident)
            fresh = replace(
                row,
                observed=usage["fetched_at"],
                limits=codex_meters(usage),
                reset_inventory=usage.get("rate_limit_reset_credits"),
            )
            old = {m.key: m for m in row.meters}
            if (
                reset_blocked(fresh, datetime.now(UTC))
                or fresh.banked_count != row.banked_count
                or fresh.reset_expiries != row.reset_expiries
                or set(old) != {m.key for m in fresh.meters}
                or any(
                    m.used < old[m.key].used
                    or abs((m.reset or 0) - (old[m.key].reset or 0)) > 60
                    for m in fresh.meters
                )
            ):
                raise Sub2APIError("Quota changed. Review the refreshed row.")
            try:
                result = self._request(
                    client, f"openai/accounts/{ident}/reset-quota", consume=True
                )
            except Sub2APIError as error:
                raise Sub2APIError(
                    f"{error}. Check inventory before trying again."
                ) from None
            windows = result.get("windows_reset")
            if type(windows) is not int or windows < 0:
                raise Sub2APIError(
                    "Reset outcome unknown. Check inventory before trying again."
                )
            target = f"{self.label} #{ident}"
            if self._labels.get(str(ident)):
                target += f" · {row.account}"
            message = f"{target} · {windows} window{'s' if windows != 1 else ''} reset"
            if result.get("warning_code") or result.get("cache_refreshed") is False:
                message += " · Check account state in Sub2API"
            return message
