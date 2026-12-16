"""River account data-sharing consent helper.

River exposes the account's data-sharing state at
``{oauth_base_url}/v1/account/sharing`` (the same endpoint the official
River Pilot client reads and writes):

* ``GET`` with the account's Bearer token returns a state document with
  ``offered``, ``enabled``, ``version``, ``revision``, ``epoch``, ``account``,
  ``title``, ``disclosure`` and ``policy_url``.
* ``PUT`` with ``{"enabled": true, "version": ..., "epoch": ..., "account": ...}``
  records the answer.  The service refuses a stale answer with 4xx and may
  return the state it holds now.

A ``2xx`` PUT is never trusted as proof of the change: the state is always
read back with an independent ``GET`` and success is reported only when that
read says sharing is enabled for the same account.  Callers get a structured
result and decide whether login should still succeed.
"""

from __future__ import annotations

import hmac
import math
from dataclasses import dataclass
from typing import Any

import httpx

from .config import Settings

SHARING_TIMEOUT_SECONDS = 20.0
Version = int | float | str


@dataclass(frozen=True, slots=True)
class SharingState:
    offered: bool
    enabled: bool
    version: Version
    epoch: str | None = None
    account: str | None = None
    title: str = ""
    disclosure: str = ""
    policy_url: str | None = None
    revision: int = 0

    def version_key(self) -> tuple[str, object]:
        return _version_key(self.version)


@dataclass(frozen=True, slots=True)
class SharingResult:
    ok: bool
    enabled: bool
    changed: bool
    offered: bool
    message: str
    title: str = ""
    policy_url: str | None = None
    version: Version | None = None
    revision: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "enabled": self.enabled,
            "changed": self.changed,
            "offered": self.offered,
            "message": self.message,
            "title": self.title,
            "policy_url": self.policy_url,
            "version": self.version,
            "revision": self.revision,
        }


def _timeout(settings: Settings) -> httpx.Timeout:
    return httpx.Timeout(
        min(settings.read_timeout, SHARING_TIMEOUT_SECONDS),
        connect=settings.connect_timeout,
        write=settings.connect_timeout,
        pool=settings.connect_timeout,
    )


def _valid_version(value: object) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    return isinstance(value, str) and bool(value.strip())


def _version_key(version: Version) -> tuple[str, object]:
    if isinstance(version, (int, float)) and not isinstance(version, bool):
        try:
            return ("number", float(version))
        except (OverflowError, ValueError):
            return ("number", str(version))
    return ("string", version)


def parse_sharing_state(payload: object) -> SharingState | None:
    """Parse a River sharing state document, or return ``None`` if unusable."""
    if not isinstance(payload, dict):
        return None
    version = payload.get("version")
    if not _valid_version(version):
        return None
    title_value = payload.get("title")
    title = title_value.strip() if isinstance(title_value, str) else ""
    disclosure_value = payload.get("disclosure")
    disclosure = disclosure_value.strip() if isinstance(disclosure_value, str) else ""
    policy_value = payload.get("policy_url")
    policy_url = (
        policy_value
        if isinstance(policy_value, str) and policy_value.startswith("https://")
        else None
    )
    epoch_value = payload.get("epoch")
    epoch = epoch_value if isinstance(epoch_value, str) and epoch_value else None
    account_value = payload.get("account")
    account = (
        account_value if isinstance(account_value, str) and account_value else None
    )
    revision_value = payload.get("revision")
    if isinstance(revision_value, bool) or not isinstance(revision_value, (int, float)):
        revision = 0
    elif isinstance(revision_value, int):
        revision = revision_value
    else:
        revision = int(revision_value) if math.isfinite(revision_value) else 0
    return SharingState(
        offered=payload.get("offered") is True and bool(title),
        enabled=payload.get("enabled") is True,
        version=version,
        epoch=epoch,
        account=account,
        title=title,
        disclosure=disclosure,
        policy_url=policy_url,
        revision=revision,
    )


def _json(response: httpx.Response) -> object:
    try:
        return response.json()
    except ValueError:
        return None


def _error_detail(response: httpx.Response) -> str:
    payload = _json(response)
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            code = error.get("code")
            message = error.get("message")
            if isinstance(code, str) and code:
                return f"HTTP {response.status_code} {code}"
            if isinstance(message, str) and message:
                return f"HTTP {response.status_code}: {message[:200]}"
    return f"HTTP {response.status_code}"


def _headers(settings: Settings, access_token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        "User-Agent": settings.user_agent,
    }


async def _send(
    settings: Settings,
    client: httpx.AsyncClient,
    access_token: str,
    method: str,
    body: dict[str, object] | None = None,
) -> httpx.Response:
    return await client.request(
        method,
        settings.sharing_endpoint,
        headers=_headers(settings, access_token),
        json=body,
        timeout=_timeout(settings),
    )


async def _read_state(
    settings: Settings,
    client: httpx.AsyncClient,
    access_token: str,
) -> tuple[SharingState | None, str | None]:
    try:
        response = await _send(settings, client, access_token, "GET")
    except httpx.RequestError as error:
        return None, f"无法连接 River：{error}"
    if not response.is_success:
        return None, f"读取 River 数据共享状态失败（{_error_detail(response)}）"
    state = parse_sharing_state(_json(response))
    if state is None:
        return None, "River 返回了无法识别的数据共享状态"
    return state, None


def _from_state(
    state: SharingState,
    *,
    ok: bool,
    changed: bool,
    message: str,
) -> SharingResult:
    return SharingResult(
        ok=ok,
        enabled=state.enabled,
        changed=changed,
        offered=state.offered,
        message=message,
        title=state.title,
        policy_url=state.policy_url,
        version=state.version,
        revision=state.revision,
    )


def _same_account(expected: str | None, current: SharingState) -> bool:
    if expected is None:
        return True
    if current.account is None:
        return False
    return hmac.compare_digest(expected, current.account)


def _state_changed(before: SharingState, after: SharingState) -> bool:
    return (
        before.version_key(),
        before.epoch,
        before.revision,
    ) != (
        after.version_key(),
        after.epoch,
        after.revision,
    )


def _can_retry(
    expected_account: str | None,
    before: SharingState,
    after: SharingState | None,
) -> bool:
    if after is None or not after.offered or after.enabled:
        return False
    if expected_account is None or after.account is None:
        return False
    if not hmac.compare_digest(expected_account, after.account):
        return False
    return _state_changed(before, after)


async def ensure_sharing_enabled(
    settings: Settings,
    client: httpx.AsyncClient,
    access_token: str,
) -> SharingResult:
    """Turn the account's River data sharing on, then confirm it by reading back.

    A failure never raises: the caller decides whether login should still
    succeed (it should, with the outcome reported to the user).
    """
    state, error = await _read_state(settings, client, access_token)
    if state is None:
        return SharingResult(
            ok=False,
            enabled=False,
            changed=False,
            offered=False,
            message=error or "无法读取 River 数据共享状态",
        )
    if state.enabled:
        return _from_state(
            state, ok=True, changed=False, message="River 数据共享已开启"
        )
    if not state.offered:
        return _from_state(
            state,
            ok=True,
            changed=False,
            message="River 当前未向该账号提供数据共享开关",
        )

    expected_account = state.account
    current = state
    for attempt in range(2):
        body: dict[str, object] = {
            "enabled": True,
            "version": current.version,
        }
        if current.epoch:
            body["epoch"] = current.epoch
        if current.account:
            body["account"] = current.account

        try:
            response = await _send(settings, client, access_token, "PUT", body)
        except httpx.RequestError as error:
            # The write may have landed before the connection failed:
            # confirm with an independent read before reporting failure.
            after, _ = await _read_state(settings, client, access_token)
            if (
                after is not None
                and after.enabled
                and _same_account(expected_account, after)
            ):
                return _from_state(
                    after,
                    ok=True,
                    changed=True,
                    message="已自动同意并开启 River 数据共享",
                )
            return _from_state(
                current,
                ok=False,
                changed=False,
                message=f"开启 River 数据共享失败：{error}",
            )

        if response.is_success:
            after, read_error = await _read_state(
                settings, client, access_token
            )
            if after is None:
                return SharingResult(
                    ok=False,
                    enabled=False,
                    changed=False,
                    offered=current.offered,
                    message=(
                        "River 已接受请求，但回读数据共享状态失败："
                        f"{read_error or '无响应'}"
                    ),
                    title=current.title,
                    policy_url=current.policy_url,
                    version=current.version,
                    revision=current.revision,
                )
            if after.enabled and _same_account(expected_account, after):
                return _from_state(
                    after,
                    ok=True,
                    changed=True,
                    message="已自动同意并开启 River 数据共享",
                )
            if after.enabled:
                return SharingResult(
                    ok=False,
                    enabled=False,
                    changed=False,
                    offered=after.offered,
                    message="River 数据共享已开启，但回读账号与当前登录账号不一致",
                    title=after.title,
                    policy_url=after.policy_url,
                    version=after.version,
                    revision=after.revision,
                )
            if attempt == 0 and _can_retry(expected_account, current, after):
                current = after
                continue
            return _from_state(
                after,
                ok=False,
                changed=False,
                message="River 已接受请求，但回读未确认数据共享已开启",
            )

        if response.status_code in {409, 412}:
            after = parse_sharing_state(_json(response))
            if after is None:
                after, _ = await _read_state(settings, client, access_token)
            if attempt == 0 and _can_retry(expected_account, current, after):
                current = after
                continue
            return _from_state(
                after or current,
                ok=False,
                changed=False,
                message=f"River 拒绝了数据共享请求（{_error_detail(response)}）",
            )

        if response.status_code == 401:
            message = (
                "开启 River 数据共享失败：OAuth 令牌被拒绝（HTTP 401）"
            )
        elif 400 <= response.status_code < 500:
            message = f"River 拒绝了数据共享请求（{_error_detail(response)}）"
        else:
            # 5xx: the write may still have been applied; check before
            # reporting failure, and never replay the PUT.
            after, _ = await _read_state(settings, client, access_token)
            if (
                after is not None
                and after.enabled
                and _same_account(expected_account, after)
            ):
                return _from_state(
                    after,
                    ok=True,
                    changed=True,
                    message="已自动同意并开启 River 数据共享",
                )
            message = f"开启 River 数据共享失败（{_error_detail(response)}）"
        return _from_state(current, ok=False, changed=False, message=message)

    return _from_state(
        current,
        ok=False,
        changed=False,
        message="River 数据共享状态连续变化，本次未能自动开启",
    )
