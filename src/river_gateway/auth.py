from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import os
import secrets
import tempfile
import time
import webbrowser
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from .config import Settings
from .errors import GatewayError, ReauthenticationRequired

EXPIRY_MARGIN_SECONDS = 60


class OAuthTransientError(GatewayError):
    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            status_code=503,
            error_type="api_connection_error",
            code="oauth_unavailable",
        )


class OAuthRefusedError(ReauthenticationRequired):
    pass


def _base64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _pkce_pair() -> tuple[str, str]:
    verifier = _base64url(secrets.token_bytes(64))
    challenge = _base64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def _token_error(payload: object) -> str:
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, str):
            return error
    return "unknown_error"


def _oauth_timeout(settings: Settings) -> httpx.Timeout:
    read_timeout = min(settings.read_timeout, 30.0)
    return httpx.Timeout(
        read_timeout,
        connect=settings.connect_timeout,
        write=settings.connect_timeout,
        pool=settings.connect_timeout,
    )


@dataclass(frozen=True, slots=True)
class TokenSet:
    access_token: str
    refresh_token: str | None
    expires_at: float | None
    token_type: str = "Bearer"
    issuer: str = ""
    client_id: str = ""

    def expiring(self, now: float) -> bool:
        return (
            self.expires_at is not None
            and self.expires_at <= now + EXPIRY_MARGIN_SECONDS
        )

    def as_json(self) -> dict[str, object]:
        return {
            "version": 1,
            "issuer": self.issuer,
            "client_id": self.client_id,
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_at": self.expires_at,
            "token_type": self.token_type,
        }

    @classmethod
    def from_json(cls, value: object, settings: Settings) -> TokenSet:
        if not isinstance(value, dict):
            raise ReauthenticationRequired("River session file is invalid.")
        if value.get("issuer") not in {"", None, settings.oauth_base_url}:
            raise ReauthenticationRequired("River session belongs to another issuer.")
        if value.get("client_id") not in {"", None, settings.client_id}:
            raise ReauthenticationRequired("River session belongs to another client.")
        access = value.get("access_token")
        refresh = value.get("refresh_token")
        expires_at = value.get("expires_at")
        token_type = value.get("token_type", "Bearer")
        if (
            not isinstance(access, str)
            or not access
            or (refresh is not None and not isinstance(refresh, str))
            or (expires_at is not None and not isinstance(expires_at, (int, float)))
            or not isinstance(token_type, str)
            or not token_type.lower() == "bearer"
        ):
            raise ReauthenticationRequired("River session file is invalid.")
        return cls(
            access_token=access,
            refresh_token=refresh or None,
            expires_at=float(expires_at) if expires_at is not None else None,
            token_type=token_type,
            issuer=settings.oauth_base_url,
            client_id=settings.client_id,
        )


class TokenStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self, settings: Settings) -> TokenSet | None:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as error:
            raise ReauthenticationRequired(
                f"Cannot read River session file: {error}"
            ) from error
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as error:
            raise ReauthenticationRequired(
                "River session file is not valid JSON."
            ) from error
        return TokenSet.from_json(value, settings)

    def save(self, tokens: TokenSet) -> None:
        parent = self.path.parent
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(parent, 0o700)
        except OSError:
            pass
        descriptor, temporary = tempfile.mkstemp(
            prefix=".auth-", suffix=".json", dir=str(parent)
        )
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(tokens.as_json(), handle, ensure_ascii=True, indent=2)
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

    def delete(self) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


class OAuthSession:
    def __init__(
        self,
        settings: Settings,
        client: httpx.AsyncClient,
        *,
        store: TokenStore | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.settings = settings
        self.client = client
        self.store = store or TokenStore(settings.token_file)
        self.clock = clock
        self.sleep = sleep
        self._current: TokenSet | None = None
        self._loaded = False
        self._lock = asyncio.Lock()

    async def access_token(self) -> str:
        async with self._lock:
            current = self._current_locked()
            if current is None:
                raise ReauthenticationRequired()
            if current.expiring(self.clock()):
                current = await self._refresh_locked(current)
            return current.access_token

    async def refresh_after(self, rejected_token: str) -> str:
        async with self._lock:
            current = self._current_locked()
            if current is None:
                raise ReauthenticationRequired()
            if not hmac.compare_digest(current.access_token, rejected_token):
                return current.access_token
            refreshed = await self._refresh_locked(current)
            return refreshed.access_token

    def status(self) -> TokenSet | None:
        if not self._loaded:
            self._current = self.store.load(self.settings)
            self._loaded = True
        return self._current

    def reload(self) -> TokenSet | None:
        self._current = self.store.load(self.settings)
        self._loaded = True
        return self._current

    def _current_locked(self) -> TokenSet | None:
        if not self._loaded:
            self._current = self.store.load(self.settings)
            self._loaded = True
        return self._current

    def _replace(self, tokens: TokenSet) -> None:
        self.store.save(tokens)
        self._current = tokens
        self._loaded = True

    async def _refresh_locked(self, current: TokenSet) -> TokenSet:
        if current.refresh_token is None:
            raise ReauthenticationRequired()
        form = {
            "grant_type": "refresh_token",
            "refresh_token": current.refresh_token,
            "client_id": self.settings.client_id,
            "device_name": self.settings.device_name,
        }
        payload = await self._post_token_form(form)
        refreshed = build_token_set(
            payload,
            settings=self.settings,
            now=self.clock(),
            previous_refresh_token=current.refresh_token,
        )
        self._replace(refreshed)
        return refreshed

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
                        "River refused the saved session; run `river-gateway login` again."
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

    async def revoke(self) -> None:
        async with self._lock:
            current = self._current_locked()
            if current is None:
                return
            token = current.refresh_token or current.access_token
            hint = "refresh_token" if current.refresh_token else "access_token"
            try:
                response = await self.client.post(
                    self.settings.revocation_endpoint,
                    data={
                        "token": token,
                        "token_type_hint": hint,
                        "client_id": self.settings.client_id,
                    },
                    headers={"Accept": "application/json"},
                    timeout=_oauth_timeout(self.settings),
                )
            except httpx.RequestError as error:
                raise OAuthTransientError(
                    f"Could not reach the River OAuth service: {error}"
                ) from error
            if not response.is_success:
                raise OAuthTransientError(
                    f"River could not end the session (HTTP {response.status_code})."
                )
            self.store.delete()
            self._current = None
            self._loaded = True


def build_token_set(
    payload: dict[str, object],
    *,
    settings: Settings,
    now: float,
    previous_refresh_token: str | None = None,
) -> TokenSet:
    access = payload.get("access_token")
    refresh = payload.get("refresh_token")
    expires_in = payload.get("expires_in")
    token_type = payload.get("token_type", "Bearer")
    if (
        not isinstance(access, str)
        or not access
        or (refresh is not None and not isinstance(refresh, str))
        or (
            expires_in is not None
            and (not isinstance(expires_in, int) or expires_in <= 0)
        )
        or not isinstance(token_type, str)
        or not token_type.lower() == "bearer"
    ):
        raise OAuthTransientError("River OAuth returned an invalid token response.")
    return TokenSet(
        access_token=access,
        refresh_token=(refresh or previous_refresh_token),
        expires_at=now + expires_in if expires_in is not None else None,
        token_type=token_type,
        issuer=settings.oauth_base_url,
        client_id=settings.client_id,
    )


@dataclass(frozen=True, slots=True)
class AuthorizationRequest:
    url: str
    redirect_uri: str
    state: str
    verifier: str


def make_authorization_request(settings: Settings, port: int) -> AuthorizationRequest:
    verifier, challenge = _pkce_pair()
    state = _base64url(secrets.token_bytes(32))
    redirect_uri = f"http://127.0.0.1:{port}/auth/callback"
    query = urlencode(
        {
            "response_type": "code",
            "client_id": settings.client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
        }
    )
    return AuthorizationRequest(
        url=f"{settings.authorization_endpoint}?{query}",
        redirect_uri=redirect_uri,
        state=state,
        verifier=verifier,
    )


async def complete_authorization(
    settings: Settings,
    client: httpx.AsyncClient,
    store: TokenStore,
    request: AuthorizationRequest,
    code: str,
) -> TokenSet:
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": request.redirect_uri,
        "client_id": settings.client_id,
        "code_verifier": request.verifier,
        "device_name": settings.device_name,
    }
    last_error: OAuthTransientError | None = None
    for attempt in range(2):
        try:
            response = await client.post(
                settings.token_endpoint,
                data=form,
                headers={"Accept": "application/json"},
                timeout=_oauth_timeout(settings),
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
                tokens = build_token_set(payload, settings=settings, now=time.time())
                store.save(tokens)
                return tokens
            error_code = _token_error(payload)
            if response.status_code in {400, 401}:
                raise OAuthRefusedError(
                    f"River did not accept the OAuth callback ({error_code})."
                )
            last_error = OAuthTransientError(
                f"River OAuth is temporarily unavailable (HTTP {response.status_code})."
            )
        if attempt == 0:
            await asyncio.sleep(0.5)
    assert last_error is not None
    raise last_error


def _callback_response(status: str, title: str, detail: str) -> bytes:
    body = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        f"<title>{html.escape(title)}</title></head><body>"
        f"<h1>{html.escape(title)}</h1><p>{html.escape(detail)}</p>"
        "</body></html>"
    ).encode()
    headers = (
        f"HTTP/1.1 {status}\r\n"
        "Content-Type: text/html; charset=utf-8\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n"
        "Cache-Control: no-store\r\n\r\n"
    ).encode("ascii")
    return headers + body


async def login_with_browser(
    settings: Settings,
    client: httpx.AsyncClient,
    *,
    port: int = 0,
    timeout: float = 600.0,
    open_browser: bool = True,
    on_url: Callable[[str], None] | None = None,
) -> TokenSet:
    callback_result: asyncio.Future[str] = asyncio.get_running_loop().create_future()
    authorization = make_authorization_request(settings, 0)

    async def handle_client(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            try:
                request_line = await reader.readline()
                while True:
                    line = await reader.readline()
                    if line in {b"\r\n", b"\n", b""}:
                        break
            except (asyncio.LimitOverrunError, ValueError):
                writer.write(
                    _callback_response(
                        "400 Bad Request", "Invalid callback", "Bad request."
                    )
                )
                await writer.drain()
                return
            parts = request_line.decode("ascii", errors="replace").strip().split()
            if len(parts) < 2:
                writer.write(
                    _callback_response(
                        "400 Bad Request", "Invalid callback", "Bad request."
                    )
                )
                await writer.drain()
                return
            parsed = urlsplit(parts[1])
            if parsed.path != "/auth/callback":
                writer.write(
                    _callback_response("404 Not Found", "Not found", "Not found.")
                )
                await writer.drain()
                return
            if callback_result.done():
                writer.write(
                    _callback_response(
                        "409 Conflict",
                        "Already handled",
                        "This callback was already used.",
                    )
                )
                await writer.drain()
                return
            query = parse_qs(parsed.query, keep_blank_values=True)
            state = (query.get("state") or [""])[0]
            issuer = (query.get("iss") or [None])[0]
            error = (query.get("error") or [None])[0]
            code = (query.get("code") or [""])[0]
            if not hmac.compare_digest(state, authorization.state):
                callback_result.set_exception(
                    OAuthRefusedError("OAuth callback state did not match this login.")
                )
                writer.write(
                    _callback_response(
                        "400 Bad Request",
                        "Sign-in rejected",
                        "OAuth state did not match.",
                    )
                )
                await writer.drain()
                return
            if issuer is not None and issuer != settings.oauth_base_url:
                callback_result.set_exception(
                    OAuthRefusedError("OAuth callback issuer did not match River.")
                )
                writer.write(
                    _callback_response(
                        "400 Bad Request",
                        "Sign-in rejected",
                        "OAuth issuer did not match.",
                    )
                )
                await writer.drain()
                return
            if error is not None or not code:
                callback_result.set_exception(
                    OAuthRefusedError(
                        f"River sign-in was not completed ({error or 'missing code'})."
                    )
                )
                writer.write(
                    _callback_response(
                        "400 Bad Request",
                        "Sign-in cancelled",
                        "You can close this tab.",
                    )
                )
                await writer.drain()
                return
            writer.write(
                _callback_response(
                    "200 OK",
                    "River sign-in complete",
                    "You can close this tab and return to the terminal.",
                )
            )
            await writer.drain()
            if not callback_result.done():
                callback_result.set_result(code)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass

    server = await asyncio.start_server(handle_client, "127.0.0.1", port)
    actual_port = server.sockets[0].getsockname()[1]
    authorization = make_authorization_request(settings, actual_port)
    if open_browser:
        opened = await asyncio.to_thread(webbrowser.open, authorization.url)
        if not opened and on_url is not None:
            on_url(authorization.url)
    elif on_url is not None:
        on_url(authorization.url)
    try:
        code = await asyncio.wait_for(callback_result, timeout)
    except TimeoutError as error:
        raise OAuthRefusedError(
            "River login timed out before the browser callback."
        ) from error
    finally:
        server.close()
        await server.wait_closed()
    return await complete_authorization(
        settings,
        client,
        TokenStore(settings.token_file),
        authorization,
        code,
    )
