from __future__ import annotations

import asyncio
import base64
import hmac
import json
import os
import re
import tempfile
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Literal

import httpx

from .auth import (
    OAuthRefusedError,
    OAuthTransientError,
    TokenSet,
    TokenStore,
    _oauth_timeout,
    _token_error,
    build_token_set,
)
from .config import Settings
from .errors import GatewayError, ReauthenticationRequired
from .sharing import SharingResult, ensure_sharing_enabled

SwitchStrategy = Literal["priority", "round_robin"]
AccountStatus = Literal["healthy", "cooldown", "needs_reauth", "blocked", "disabled"]

DEFAULT_COOLDOWN_SECONDS = 300.0
MAX_SWITCH_EVENTS = 50
_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ms|s|m|h|d)", re.IGNORECASE)

SWITCHABLE_ERROR_CODES = frozenset(
    {
        "quota_exhausted",
        "capacity_exhausted",
        "rate_limit_exceeded",
        "blocked",
        "sharing_required",
        "terms_required",
        "reauth_required",
        "insufficient_quota",
    }
)


def decode_jwt_identity(access_token: str) -> str | None:
    """Best-effort read-only decode of JWT payload for display identity (email/sub)."""
    parts = access_token.split(".")
    if len(parts) != 3:
        return None
    segment = parts[1]
    padding = "=" * (-len(segment) % 4)
    try:
        raw = base64.urlsafe_b64decode(segment + padding)
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    for key in ("email", "preferred_username", "name", "username", "sub"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()[:128]
    return None


def _parse_int(value: str | None) -> int | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return int(float(text))
    except ValueError:
        return None


def parse_reset_seconds(value: str | None, now: float) -> float | None:
    """Parse reset header (duration like '1m30s', relative seconds, or epoch timestamp) into epoch."""
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        num = float(text)
    except ValueError:
        pass
    else:
        if num > 1_000_000_000:
            return num
        if num >= 0:
            return now + num
        return None

    total = 0.0
    matched = False
    for amount_str, unit in _DURATION_PART.findall(text):
        matched = True
        amount = float(amount_str)
        u = unit.lower()
        if u == "ms":
            total += amount / 1000.0
        elif u == "s":
            total += amount
        elif u == "m":
            total += amount * 60.0
        elif u == "h":
            total += amount * 3600.0
        elif u == "d":
            total += amount * 86400.0
    if matched:
        return now + total

    try:
        dt = parsedate_to_datetime(text)
        return dt.timestamp()
    except (TypeError, ValueError):
        return None


@dataclass(slots=True)
class QuotaSnapshot:
    requests_limit: int | None = None
    requests_remaining: int | None = None
    requests_reset_at: float | None = None
    tokens_limit: int | None = None
    tokens_remaining: int | None = None
    tokens_reset_at: float | None = None
    updated_at: float | None = None
    budget_requests: int | None = None
    budget_tokens: int | None = None

    def update_from_headers(self, headers: Mapping[str, str], now: float) -> bool:
        lower = {k.lower(): v for k, v in headers.items()}
        changed = False

        req_limit = _parse_int(
            lower.get("x-ratelimit-limit-requests")
            or lower.get("x-quota-limit-requests")
            or lower.get("x-river-quota-limit")
            or lower.get("x-ratelimit-limit")
            or lower.get("x-quota-limit")
        )
        req_rem = _parse_int(
            lower.get("x-ratelimit-remaining-requests")
            or lower.get("x-quota-remaining-requests")
            or lower.get("x-river-quota-remaining")
            or lower.get("x-ratelimit-remaining")
            or lower.get("x-quota-remaining")
        )
        req_reset = parse_reset_seconds(
            lower.get("x-ratelimit-reset-requests")
            or lower.get("x-quota-reset-requests")
            or lower.get("x-river-quota-reset")
            or lower.get("x-ratelimit-reset")
            or lower.get("x-quota-reset"),
            now,
        )

        tok_limit = _parse_int(
            lower.get("x-ratelimit-limit-tokens")
            or lower.get("x-quota-limit-tokens")
            or lower.get("x-river-tokens-limit")
        )
        tok_rem = _parse_int(
            lower.get("x-ratelimit-remaining-tokens")
            or lower.get("x-quota-remaining-tokens")
            or lower.get("x-river-tokens-remaining")
        )
        tok_reset = parse_reset_seconds(
            lower.get("x-ratelimit-reset-tokens")
            or lower.get("x-quota-reset-tokens")
            or lower.get("x-river-tokens-reset"),
            now,
        )

        if req_limit is not None:
            self.requests_limit = req_limit
            changed = True
        if req_rem is not None:
            self.requests_remaining = req_rem
            changed = True
        if req_reset is not None:
            self.requests_reset_at = req_reset
            changed = True
        if tok_limit is not None:
            self.tokens_limit = tok_limit
            changed = True
        if tok_rem is not None:
            self.tokens_remaining = tok_rem
            changed = True
        if tok_reset is not None:
            self.tokens_reset_at = tok_reset
            changed = True
        if changed:
            self.updated_at = now
        return changed

    def as_dict(self) -> dict[str, Any]:
        return {
            "requests_limit": self.requests_limit,
            "requests_remaining": self.requests_remaining,
            "requests_reset_at": self.requests_reset_at,
            "tokens_limit": self.tokens_limit,
            "tokens_remaining": self.tokens_remaining,
            "tokens_reset_at": self.tokens_reset_at,
            "updated_at": self.updated_at,
            "budget_requests": self.budget_requests,
            "budget_tokens": self.budget_tokens,
        }

    @classmethod
    def from_dict(cls, data: object) -> QuotaSnapshot:
        if not isinstance(data, dict):
            return cls()
        return cls(
            requests_limit=_opt_int(data.get("requests_limit")),
            requests_remaining=_opt_int(data.get("requests_remaining")),
            requests_reset_at=_opt_float(data.get("requests_reset_at")),
            tokens_limit=_opt_int(data.get("tokens_limit")),
            tokens_remaining=_opt_int(data.get("tokens_remaining")),
            tokens_reset_at=_opt_float(data.get("tokens_reset_at")),
            updated_at=_opt_float(data.get("updated_at")),
            budget_requests=_opt_int(data.get("budget_requests")),
            budget_tokens=_opt_int(data.get("budget_tokens")),
        )


@dataclass(slots=True)
class UsageStats:
    total_requests: int = 0
    success_requests: int = 0
    error_requests: int = 0
    rate_limit_hits: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "total_requests": self.total_requests,
            "success_requests": self.success_requests,
            "error_requests": self.error_requests,
            "rate_limit_hits": self.rate_limit_hits,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
        }

    @classmethod
    def from_dict(cls, data: object) -> UsageStats:
        if not isinstance(data, dict):
            return cls()
        return cls(
            total_requests=int(data.get("total_requests") or 0),
            success_requests=int(data.get("success_requests") or 0),
            error_requests=int(data.get("error_requests") or 0),
            rate_limit_hits=int(data.get("rate_limit_hits") or 0),
            prompt_tokens=int(data.get("prompt_tokens") or 0),
            completion_tokens=int(data.get("completion_tokens") or 0),
            total_tokens=int(data.get("total_tokens") or 0),
        )


@dataclass(slots=True)
class AccountRecord:
    id: str
    label: str
    tokens: TokenSet
    identity: str | None = None
    enabled: bool = True
    status: AccountStatus = "healthy"
    cooldown_until: float | None = None
    last_error_code: str | None = None
    last_error_message: str | None = None
    last_used_at: float | None = None
    created_at: float = field(default_factory=time.time)
    quota: QuotaSnapshot = field(default_factory=QuotaSnapshot)
    stats: UsageStats = field(default_factory=UsageStats)

    def effective_status(self, now: float) -> AccountStatus:
        if not self.enabled:
            return "disabled"
        if self.status == "cooldown":
            if self.cooldown_until is not None and now >= self.cooldown_until:
                return "healthy"
            return "cooldown"
        return self.status

    def is_available(self, now: float) -> bool:
        return self.effective_status(now) == "healthy"

    def remaining_percent(self, now: float) -> float | None:
        """Compute primary remaining quota percentage (0-100) for visualization."""
        status = self.effective_status(now)
        if status == "cooldown":
            return 0.0
        # Prefer upstream token quota, then upstream request quota, then local budgets
        if (
            self.quota.tokens_limit
            and self.quota.tokens_limit > 0
            and self.quota.tokens_remaining is not None
        ):
            return max(
                0.0,
                min(100.0, (self.quota.tokens_remaining / self.quota.tokens_limit) * 100.0),
            )
        if (
            self.quota.requests_limit
            and self.quota.requests_limit > 0
            and self.quota.requests_remaining is not None
        ):
            return max(
                0.0,
                min(
                    100.0,
                    (self.quota.requests_remaining / self.quota.requests_limit) * 100.0,
                ),
            )
        if self.quota.budget_tokens and self.quota.budget_tokens > 0:
            rem = max(0, self.quota.budget_tokens - self.stats.total_tokens)
            return max(0.0, min(100.0, (rem / self.quota.budget_tokens) * 100.0))
        if self.quota.budget_requests and self.quota.budget_requests > 0:
            rem = max(0, self.quota.budget_requests - self.stats.total_requests)
            return max(0.0, min(100.0, (rem / self.quota.budget_requests) * 100.0))
        return None

    def public_view(self, now: float, *, is_active: bool) -> dict[str, Any]:
        eff = self.effective_status(now)
        cooldown_remaining = (
            max(0.0, self.cooldown_until - now)
            if eff == "cooldown" and self.cooldown_until is not None
            else 0.0
        )
        pct = self.remaining_percent(now)
        quota_source = "none"
        if (
            self.quota.tokens_limit
            and self.quota.tokens_remaining is not None
        ) or (
            self.quota.requests_limit
            and self.quota.requests_remaining is not None
        ):
            quota_source = "upstream_headers"
        elif self.quota.budget_tokens or self.quota.budget_requests:
            quota_source = "local_budget"

        return {
            "id": self.id,
            "label": self.label,
            "identity": self.identity,
            "enabled": self.enabled,
            "is_active": is_active,
            "status": eff,
            "cooldown_until": self.cooldown_until if eff == "cooldown" else None,
            "cooldown_remaining_seconds": round(cooldown_remaining, 1),
            "last_error_code": self.last_error_code,
            "last_error_message": self.last_error_message,
            "last_used_at": self.last_used_at,
            "created_at": self.created_at,
            "has_refresh_token": bool(self.tokens.refresh_token),
            "token_expires_at": self.tokens.expires_at,
            "remaining_percent": round(pct, 1) if pct is not None else None,
            "quota_source": quota_source,
            "quota": self.quota.as_dict(),
            "stats": self.stats.as_dict(),
        }

    def as_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "identity": self.identity,
            "enabled": self.enabled,
            "status": self.status,
            "cooldown_until": self.cooldown_until,
            "last_error_code": self.last_error_code,
            "last_error_message": self.last_error_message,
            "last_used_at": self.last_used_at,
            "created_at": self.created_at,
            "tokens": self.tokens.as_json(),
            "quota": self.quota.as_dict(),
            "stats": self.stats.as_dict(),
        }

    @classmethod
    def from_json(cls, data: object, settings: Settings) -> AccountRecord | None:
        if not isinstance(data, dict):
            return None
        acc_id = data.get("id")
        if not isinstance(acc_id, str) or not acc_id:
            return None
        try:
            tokens = TokenSet.from_json(data.get("tokens"), settings)
        except GatewayError:
            return None
        label = data.get("label")
        identity = data.get("identity")
        if not isinstance(identity, str) or not identity:
            identity = decode_jwt_identity(tokens.access_token)
        if not isinstance(label, str) or not label.strip():
            label = identity or f"账号 {acc_id[-4:]}"
        status_raw = data.get("status", "healthy")
        status: AccountStatus = (
            status_raw
            if status_raw in {"healthy", "cooldown", "needs_reauth", "blocked", "disabled"}
            else "healthy"
        )
        return cls(
            id=acc_id,
            label=label.strip(),
            identity=identity,
            tokens=tokens,
            enabled=bool(data.get("enabled", True)),
            status=status,
            cooldown_until=_opt_float(data.get("cooldown_until")),
            last_error_code=_opt_str(data.get("last_error_code")),
            last_error_message=_opt_str(data.get("last_error_message")),
            last_used_at=_opt_float(data.get("last_used_at")),
            created_at=_opt_float(data.get("created_at")) or time.time(),
            quota=QuotaSnapshot.from_dict(data.get("quota")),
            stats=UsageStats.from_dict(data.get("stats")),
        )


@dataclass(slots=True)
class SwitchEvent:
    timestamp: float
    kind: Literal[
        "failover",
        "cooldown",
        "error",
        "login",
        "logout",
        "manual_switch",
        "sharing",
    ]
    from_account: str | None
    to_account: str | None
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "kind": self.kind,
            "from_account": self.from_account,
            "to_account": self.to_account,
            "reason": self.reason,
        }


def _opt_int(val: object) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return int(val)
    return None


def _opt_float(val: object) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    return None


def _opt_str(val: object) -> str | None:
    return val if isinstance(val, str) and val else None


class AccountStore:
    def __init__(self, path: Path, legacy_token_file: Path) -> None:
        self.path = path
        self.legacy_token_file = legacy_token_file

    def load(
        self, settings: Settings
    ) -> tuple[list[AccountRecord], str | None, SwitchStrategy]:
        accounts: list[AccountRecord] = []
        active_id: str | None = None
        strategy: SwitchStrategy = "priority"

        if self.path.is_file():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                raw = None
            if isinstance(raw, dict):
                raw_strategy = raw.get("strategy")
                if raw_strategy in {"priority", "round_robin"}:
                    strategy = raw_strategy
                raw_active = raw.get("active_account_id")
                if isinstance(raw_active, str) and raw_active:
                    active_id = raw_active
                for item in raw.get("accounts") or []:
                    rec = AccountRecord.from_json(item, settings)
                    if rec is not None:
                        accounts.append(rec)

        # Auto-import legacy auth.json if accounts.json has no accounts yet
        if not accounts and self.legacy_token_file.is_file():
            try:
                legacy = TokenStore(self.legacy_token_file).load(settings)
            except GatewayError:
                legacy = None
            if legacy is not None:
                identity = decode_jwt_identity(legacy.access_token)
                rec = AccountRecord(
                    id="default",
                    label=identity or "主账号",
                    identity=identity,
                    tokens=legacy,
                )
                accounts.append(rec)
                active_id = rec.id

        if accounts and not any(a.id == active_id for a in accounts):
            active_id = accounts[0].id
        return accounts, active_id, strategy

    def save(
        self,
        accounts: list[AccountRecord],
        active_id: str | None,
        strategy: SwitchStrategy,
    ) -> None:
        parent = self.path.parent
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(parent, 0o700)
        except OSError:
            pass
        payload = {
            "version": 1,
            "active_account_id": active_id,
            "strategy": strategy,
            "accounts": [a.as_json() for a in accounts],
        }
        descriptor, temporary = tempfile.mkstemp(
            prefix=".accounts-", suffix=".json", dir=str(parent)
        )
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        except BaseException:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
            raise


class AccountPool:
    """Manages multiple River OAuth accounts with automatic failover & quota tracking."""

    def __init__(
        self,
        settings: Settings,
        client: httpx.AsyncClient,
        *,
        store: AccountStore | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.settings = settings
        self.client = client
        self.store = store or AccountStore(
            settings.token_file.with_name("accounts.json"),
            settings.token_file,
        )
        self.clock = clock
        self.sleep = sleep
        self._accounts: list[AccountRecord] = []
        self._active_id: str | None = None
        self._strategy: SwitchStrategy = "priority"
        self._rr_cursor = 0
        self._loaded = False
        self._lock = asyncio.Lock()
        self._sharing_locks: dict[str, asyncio.Lock] = {}
        self._events: deque[SwitchEvent] = deque(maxlen=MAX_SWITCH_EVENTS)

    def _ensure_loaded(self) -> None:
        if not self._loaded:
            self._accounts, self._active_id, self._strategy = self.store.load(
                self.settings
            )
            self._loaded = True

    def reload(self) -> None:
        self._accounts, self._active_id, self._strategy = self.store.load(
            self.settings
        )
        self._loaded = True

    def _persist(self) -> None:
        self.store.save(self._accounts, self._active_id, self._strategy)
        # Keep legacy auth.json synced with the active account when present
        active = self._find_locked(self._active_id)
        if active is not None:
            try:
                TokenStore(self.settings.token_file).save(active.tokens)
            except OSError:
                pass
        elif not self._accounts:
            TokenStore(self.settings.token_file).delete()

    def _find_locked(self, account_id: str | None) -> AccountRecord | None:
        if not account_id:
            return None
        for acc in self._accounts:
            if acc.id == account_id:
                return acc
        return None

    def _record_event(
        self,
        kind: Literal[
            "failover",
            "cooldown",
            "error",
            "login",
            "logout",
            "manual_switch",
            "sharing",
        ],
        reason: str,
        *,
        from_account: str | None = None,
        to_account: str | None = None,
    ) -> None:
        self._events.appendleft(
            SwitchEvent(
                timestamp=self.clock(),
                kind=kind,
                from_account=from_account,
                to_account=to_account,
                reason=reason,
            )
        )

    def has_authenticated_account(self) -> bool:
        self._ensure_loaded()
        now = self.clock()
        return any(
            acc.enabled
            and acc.effective_status(now) in {"healthy", "cooldown"}
            and not acc.tokens.expiring(now)
            for acc in self._accounts
        ) or any(
            acc.enabled and acc.tokens.refresh_token is not None
            for acc in self._accounts
        )

    def snapshot(self) -> dict[str, Any]:
        self._ensure_loaded()
        now = self.clock()
        items = [
            acc.public_view(now, is_active=(acc.id == self._active_id))
            for acc in self._accounts
        ]
        healthy_count = sum(1 for item in items if item["status"] == "healthy")
        cooldown_count = sum(1 for item in items if item["status"] == "cooldown")
        error_count = sum(
            1 for item in items if item["status"] in {"needs_reauth", "blocked"}
        )
        total_requests = sum(a.stats.total_requests for a in self._accounts)
        total_tokens = sum(a.stats.total_tokens for a in self._accounts)

        # Aggregate remaining percentage across enabled accounts that have quota data
        pcts = [
            item["remaining_percent"]
            for item in items
            if item["enabled"] and item["remaining_percent"] is not None
        ]
        avg_remaining_pct = round(sum(pcts) / len(pcts), 1) if pcts else None

        active = next((item for item in items if item["is_active"]), None)
        return {
            "strategy": self._strategy,
            "active_account_id": self._active_id,
            "active_account_label": active["label"] if active else None,
            "summary": {
                "total": len(items),
                "healthy": healthy_count,
                "cooldown": cooldown_count,
                "error": error_count,
                "total_requests": total_requests,
                "total_tokens": total_tokens,
                "average_remaining_percent": avg_remaining_pct,
            },
            "accounts": items,
            "events": [e.as_dict() for e in self._events],
        }

    async def candidate_order(self) -> list[str]:
        """Return ordered list of enabled account IDs to try for an upstream request."""
        async with self._lock:
            self._ensure_loaded()
            now = self.clock()
            if not self._accounts:
                raise ReauthenticationRequired(
                    "No River account is signed in; add an account in the console or run `river-gateway login`."
                )

            # Auto-recover accounts whose cooldown has expired
            recovered = False
            for acc in self._accounts:
                if (
                    acc.status == "cooldown"
                    and acc.cooldown_until is not None
                    and now >= acc.cooldown_until
                ):
                    acc.status = "healthy"
                    acc.cooldown_until = None
                    recovered = True
            if recovered:
                self._persist()

            healthy = [a for a in self._accounts if a.is_available(now)]
            if not healthy:
                # If all enabled accounts are in cooldown, report earliest reset
                in_cooldown = [
                    a
                    for a in self._accounts
                    if a.enabled and a.effective_status(now) == "cooldown"
                ]
                if in_cooldown:
                    earliest = min(
                        (a.cooldown_until for a in in_cooldown if a.cooldown_until),
                        default=now + 60,
                    )
                    wait_sec = max(1, int(earliest - now))
                    raise GatewayError(
                        f"所有 River 账号均处于配额冷却中，预计 {wait_sec} 秒后恢复。",
                        status_code=429,
                        error_type="rate_limit_error",
                        code="all_accounts_exhausted",
                        headers={"retry-after": str(wait_sec)},
                    )
                raise ReauthenticationRequired(
                    "没有可用的 River 账号，请检查账号状态或重新登录。"
                )

            if self._strategy == "round_robin":
                start = self._rr_cursor % len(healthy)
                self._rr_cursor = (start + 1) % len(healthy)
                ordered = healthy[start:] + healthy[:start]
                self._active_id = ordered[0].id
                return [a.id for a in ordered]

            # Priority strategy: active account first (if healthy), then remaining healthy accounts
            ordered = []
            active = self._find_locked(self._active_id)
            if active is not None and active.is_available(now):
                ordered.append(active)
            for acc in healthy:
                if acc not in ordered:
                    ordered.append(acc)
            return [a.id for a in ordered]

    async def access_token_for(self, account_id: str) -> str:
        async with self._lock:
            self._ensure_loaded()
            acc = self._find_locked(account_id)
            if acc is None:
                raise ReauthenticationRequired()
            if acc.tokens.expiring(self.clock()):
                acc.tokens = await self._refresh_locked(acc)
                self._persist()
            return acc.tokens.access_token

    def _sharing_lock(self, account_id: str) -> asyncio.Lock:
        lock = self._sharing_locks.get(account_id)
        if lock is None:
            lock = asyncio.Lock()
            self._sharing_locks[account_id] = lock
        return lock

    async def enable_sharing(self, account_id: str) -> SharingResult:
        """Turn River data sharing on for one pooled account and log the outcome."""
        async with self._sharing_lock(account_id):
            async with self._lock:
                self._ensure_loaded()
                acc = self._find_locked(account_id)
                if acc is None:
                    raise GatewayError(
                        "Account not found.",
                        status_code=404,
                        code="account_not_found",
                    )
                label = acc.label
            token = await self.access_token_for(account_id)
            result = await ensure_sharing_enabled(
                self.settings, self.client, token
            )
            async with self._lock:
                self._ensure_loaded()
                acc = self._find_locked(account_id)
                if acc is None:
                    raise GatewayError(
                        "Account was removed while enabling data sharing.",
                        status_code=409,
                        code="account_removed",
                    )
                if not hmac.compare_digest(acc.tokens.access_token, token):
                    return SharingResult(
                        ok=False,
                        enabled=False,
                        changed=False,
                        offered=result.offered,
                        message="账号在开启数据共享期间重新登录，结果未确认，请重试",
                        title=result.title,
                        policy_url=result.policy_url,
                        version=result.version,
                        revision=result.revision,
                    )
                label = acc.label
                if result.ok and result.enabled:
                    self._record_event(
                        "sharing",
                        f"{label} 已同意并开启 River 数据共享",
                        to_account=label,
                    )
                elif not result.ok:
                    self._record_event(
                        "error",
                        f"{label} 开启 River 数据共享失败：{result.message}",
                        from_account=label,
                    )
                self._persist()
            return result

    async def refresh_after_for(self, account_id: str, rejected_token: str) -> str:
        async with self._lock:
            self._ensure_loaded()
            acc = self._find_locked(account_id)
            if acc is None:
                raise ReauthenticationRequired()
            if not hmac.compare_digest(acc.tokens.access_token, rejected_token):
                return acc.tokens.access_token
            acc.tokens = await self._refresh_locked(acc)
            self._persist()
            return acc.tokens.access_token

    async def _refresh_locked(self, acc: AccountRecord) -> TokenSet:
        if acc.tokens.refresh_token is None:
            acc.status = "needs_reauth"
            acc.last_error_code = "reauth_required"
            acc.last_error_message = "Missing refresh token; sign in again."
            self._persist()
            raise ReauthenticationRequired()
        form = {
            "grant_type": "refresh_token",
            "refresh_token": acc.tokens.refresh_token,
            "client_id": self.settings.client_id,
            "device_name": self.settings.device_name,
        }
        try:
            payload = await self._post_token_form(form)
        except OAuthRefusedError as error:
            acc.status = "needs_reauth"
            acc.last_error_code = "reauth_required"
            acc.last_error_message = error.message
            self._persist()
            raise
        return build_token_set(
            payload,
            settings=self.settings,
            now=self.clock(),
            previous_refresh_token=acc.tokens.refresh_token,
        )

    async def _post_token_form(self, form: dict[str, str]) -> dict[str, object]:
        last_error: OAuthTransientError | None = None
        for attempt in range(2):
            try:
                response = await self.client.post(
                    self.settings.token_endpoint,
                    data=form,
                    headers={"Accept": "application/json"},
                    timeout=_oauth_timeout(self.settings),
                )
            except httpx.RequestError as error:
                last_error = OAuthTransientError(
                    f"Could not reach the River OAuth service: {error}"
                )
            else:
                try:
                    payload = response.json()
                except ValueError:
                    payload = None
                if response.is_success and isinstance(payload, dict):
                    return payload
                error_code = _token_error(payload)
                if response.status_code in {400, 401} and error_code in {
                    "invalid_grant",
                    "invalid_client",
                    "unauthorized_client",
                    "invalid_token",
                }:
                    raise OAuthRefusedError(
                        "River refused the saved session; sign in again."
                    )
                if response.status_code < 500 and response.status_code not in {
                    408,
                    429,
                }:
                    raise OAuthRefusedError(
                        f"River OAuth rejected the request ({error_code})."
                    )
                last_error = OAuthTransientError(
                    f"River OAuth is temporarily unavailable (HTTP {response.status_code})."
                )
            if attempt == 0:
                await self.sleep(0.5)
        assert last_error is not None
        raise last_error

    async def record_response_headers(
        self,
        account_id: str,
        headers: Mapping[str, str],
        *,
        succeeded: bool = True,
        count_request: bool = True,
    ) -> None:
        async with self._lock:
            self._ensure_loaded()
            acc = self._find_locked(account_id)
            if acc is None:
                return
            now = self.clock()
            acc.quota.update_from_headers(headers, now)
            if count_request:
                acc.last_used_at = now
                acc.stats.total_requests += 1
                if succeeded:
                    acc.stats.success_requests += 1
                    if acc.status != "healthy" and acc.enabled:
                        acc.status = "healthy"
                        acc.cooldown_until = None
                    acc.last_error_code = None
                    acc.last_error_message = None
            self._persist()

    async def record_usage(
        self,
        account_id: str,
        *,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int | None = None,
    ) -> None:
        async with self._lock:
            self._ensure_loaded()
            acc = self._find_locked(account_id)
            if acc is None:
                return
            p = max(0, int(prompt_tokens or 0))
            c = max(0, int(completion_tokens or 0))
            t = max(0, int(total_tokens)) if total_tokens is not None else (p + c)
            if t == 0 and p == 0 and c == 0:
                return
            acc.stats.prompt_tokens += p
            acc.stats.completion_tokens += c
            acc.stats.total_tokens += t
            self._persist()

    async def record_account_failure(
        self,
        account_id: str,
        *,
        status_code: int,
        error_code: str,
        message: str,
        headers: Mapping[str, str],
        next_account_id: str | None = None,
    ) -> bool:
        """Record failure on account and return whether automatic failover should proceed."""
        async with self._lock:
            self._ensure_loaded()
            acc = self._find_locked(account_id)
            if acc is None:
                return False
            now = self.clock()
            acc.quota.update_from_headers(headers, now)
            acc.last_used_at = now
            acc.stats.total_requests += 1
            acc.stats.error_requests += 1
            acc.last_error_code = error_code
            acc.last_error_message = message[:300]

            normalized = error_code.lower()
            is_rate_limit = status_code == 429 or normalized in {
                "quota_exhausted",
                "capacity_exhausted",
                "rate_limit_exceeded",
                "insufficient_quota",
            }
            is_auth_fail = status_code == 401 or normalized == "reauth_required"
            is_blocked = normalized in {"blocked", "sharing_required", "terms_required"}

            should_switch = False
            if is_rate_limit:
                acc.stats.rate_limit_hits += 1
                acc.status = "cooldown"
                retry_after = parse_reset_seconds(headers.get("retry-after"), now)
                if retry_after is None:
                    retry_after = (
                        acc.quota.requests_reset_at
                        or acc.quota.tokens_reset_at
                        or (now + DEFAULT_COOLDOWN_SECONDS)
                    )
                acc.cooldown_until = max(now + 15.0, retry_after)
                should_switch = True
                self._record_event(
                    "cooldown",
                    f"{acc.label} 触发 {error_code}，进入冷却至 {int(acc.cooldown_until - now)}s 后",
                    from_account=acc.label,
                )
            elif is_auth_fail:
                acc.status = "needs_reauth"
                should_switch = True
            elif is_blocked:
                acc.status = "blocked"
                should_switch = True

            if should_switch and next_account_id:
                nxt = self._find_locked(next_account_id)
                if nxt is not None:
                    self._active_id = nxt.id
                    self._record_event(
                        "failover",
                        f"因 {error_code} 自动从 {acc.label} 切换至 {nxt.label}",
                        from_account=acc.label,
                        to_account=nxt.label,
                    )

            self._persist()
            return should_switch

    async def add_or_update_account(
        self,
        tokens: TokenSet,
        *,
        label: str | None = None,
        make_active: bool = True,
    ) -> AccountRecord:
        async with self._lock:
            self._ensure_loaded()
            identity = decode_jwt_identity(tokens.access_token)
            clean_label = (label or "").strip()

            # If an existing account has the same identity (email/sub), refresh it in place
            existing: AccountRecord | None = None
            if identity:
                for acc in self._accounts:
                    if acc.identity == identity:
                        existing = acc
                        break

            if existing is not None:
                existing.tokens = tokens
                if clean_label:
                    existing.label = clean_label
                existing.status = "healthy"
                existing.cooldown_until = None
                existing.last_error_code = None
                existing.last_error_message = None
                existing.enabled = True
                record = existing
            else:
                acc_id = f"acc_{uuid.uuid4().hex[:8]}"
                display = clean_label or identity or f"River 账号 #{len(self._accounts) + 1}"
                record = AccountRecord(
                    id=acc_id,
                    label=display,
                    identity=identity,
                    tokens=tokens,
                    created_at=self.clock(),
                )
                self._accounts.append(record)

            if make_active or self._active_id is None:
                self._active_id = record.id

            self._record_event(
                "login",
                f"账号 {record.label} 已完成 OAuth 授权",
                to_account=record.label,
            )
            self._persist()
            return record

    async def set_active(self, account_id: str) -> AccountRecord:
        async with self._lock:
            self._ensure_loaded()
            acc = self._find_locked(account_id)
            if acc is None:
                raise GatewayError("Account not found.", status_code=404, code="account_not_found")
            prev = self._find_locked(self._active_id)
            self._active_id = acc.id
            if not acc.enabled:
                acc.enabled = True
                if acc.status == "disabled":
                    acc.status = "healthy"
            self._record_event(
                "manual_switch",
                f"手动切换主账号至 {acc.label}",
                from_account=prev.label if prev else None,
                to_account=acc.label,
            )
            self._persist()
            return acc

    async def update_account(
        self,
        account_id: str,
        *,
        label: str | None = None,
        enabled: bool | None = None,
        budget_requests: int | None = None,
        budget_tokens: int | None = None,
        clear_budgets: bool = False,
        reset_cooldown: bool = False,
    ) -> AccountRecord:
        async with self._lock:
            self._ensure_loaded()
            acc = self._find_locked(account_id)
            if acc is None:
                raise GatewayError("Account not found.", status_code=404, code="account_not_found")
            if label is not None and label.strip():
                acc.label = label.strip()[:64]
            if enabled is not None:
                acc.enabled = enabled
                if enabled and acc.status == "disabled":
                    acc.status = "healthy"
            if clear_budgets:
                acc.quota.budget_requests = None
                acc.quota.budget_tokens = None
            else:
                if budget_requests is not None:
                    acc.quota.budget_requests = budget_requests if budget_requests > 0 else None
                if budget_tokens is not None:
                    acc.quota.budget_tokens = budget_tokens if budget_tokens > 0 else None
            if reset_cooldown:
                acc.status = "healthy"
                acc.cooldown_until = None
                acc.last_error_code = None
                acc.last_error_message = None
            self._persist()
            return acc

    async def set_strategy(self, strategy: SwitchStrategy) -> SwitchStrategy:
        async with self._lock:
            self._ensure_loaded()
            self._strategy = strategy
            self._persist()
            return self._strategy

    async def remove_account(self, account_id: str, *, revoke_remote: bool = True) -> None:
        async with self._lock:
            self._ensure_loaded()
            acc = self._find_locked(account_id)
            if acc is None:
                raise GatewayError("Account not found.", status_code=404, code="account_not_found")
            if revoke_remote:
                token = acc.tokens.refresh_token or acc.tokens.access_token
                hint = "refresh_token" if acc.tokens.refresh_token else "access_token"
                try:
                    await self.client.post(
                        self.settings.revocation_endpoint,
                        data={
                            "token": token,
                            "token_type_hint": hint,
                            "client_id": self.settings.client_id,
                        },
                        headers={"Accept": "application/json"},
                        timeout=_oauth_timeout(self.settings),
                    )
                except httpx.RequestError:
                    pass
            self._accounts = [a for a in self._accounts if a.id != account_id]
            if self._active_id == account_id:
                self._active_id = self._accounts[0].id if self._accounts else None
            self._record_event(
                "logout",
                f"移除账号 {acc.label}",
                from_account=acc.label,
            )
            self._persist()
