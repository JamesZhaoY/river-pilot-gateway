from __future__ import annotations

import os
import re
import socket
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from . import __version__

DEFAULT_OAUTH_BASE = "https://services.river.ai/river-pilot"
DEFAULT_CLIENT_ID = "river-pilot"
MAX_REQUEST_BODY_BYTES = 50 * 1024 * 1024
_USER_AGENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-]*/[A-Za-z0-9.\-]{1,64}$")


def _default_user_agent() -> str:
    return f"river-local-gateway/{__version__}"


class ConfigurationError(ValueError):
    pass


def _https_url(name: str, value: str) -> str:
    value = value.rstrip("/")
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.netloc or parsed.query or parsed.fragment:
        raise ConfigurationError(
            f"{name} must be an HTTPS URL without a query or fragment"
        )
    return value


def _positive_float(name: str, value: float) -> float:
    if value <= 0:
        raise ConfigurationError(f"{name} must be greater than zero")
    return value


def _positive_int(name: str, value: int) -> int:
    if value <= 0:
        raise ConfigurationError(f"{name} must be greater than zero")
    return value


def _loopback_host(host: str) -> bool:
    return host in {"127.0.0.1", "::1", "localhost"}


@dataclass(frozen=True, slots=True)
class Settings:
    oauth_base_url: str = DEFAULT_OAUTH_BASE
    client_id: str = DEFAULT_CLIENT_ID
    token_file: Path = field(
        default_factory=lambda: (
            Path.home() / ".config" / "river-pilot-gateway" / "auth.json"
        )
    )
    gateway_api_key: str | None = None
    host: str = "127.0.0.1"
    port: int = 8787
    connect_timeout: float = 10.0
    read_timeout: float = 620.0
    model_cache_ttl: float = 300.0
    default_max_tokens: int = 8192
    max_body_bytes: int = MAX_REQUEST_BODY_BYTES
    trust_env: bool = False
    auto_share: bool = True
    user_agent: str = field(default_factory=_default_user_agent)
    prompt_cache_key: str | None = "river-gateway"
    device_name: str = field(
        default_factory=lambda: socket.gethostname().split(".")[0][:128]
    )

    def __post_init__(self) -> None:
        base = _https_url("RIVER_OAUTH_BASE_URL", self.oauth_base_url)
        object.__setattr__(self, "oauth_base_url", base)
        if not self.client_id:
            raise ConfigurationError("RIVER_OAUTH_CLIENT_ID must not be empty")
        if self.gateway_api_key is not None:
            object.__setattr__(
                self, "gateway_api_key", self.gateway_api_key.strip() or None
            )
        if not _loopback_host(self.host) and self.gateway_api_key is None:
            raise ConfigurationError(
                "GATEWAY_API_KEY is required when GATEWAY_HOST is not a loopback address"
            )
        _positive_float("GATEWAY_CONNECT_TIMEOUT", self.connect_timeout)
        _positive_float("GATEWAY_READ_TIMEOUT", self.read_timeout)
        _positive_float("GATEWAY_MODEL_CACHE_TTL", self.model_cache_ttl)
        _positive_int("GATEWAY_DEFAULT_MAX_TOKENS", self.default_max_tokens)
        if not 0 < self.max_body_bytes <= MAX_REQUEST_BODY_BYTES:
            raise ConfigurationError(
                f"GATEWAY_MAX_BODY_BYTES must be between 1 and {MAX_REQUEST_BODY_BYTES}"
            )
        if not 1 <= self.port <= 65535:
            raise ConfigurationError("GATEWAY_PORT must be between 1 and 65535")
        if "\r" in self.user_agent or "\n" in self.user_agent:
            raise ConfigurationError(
                "RIVER_USER_AGENT must be a single line under 128 characters."
            )
        if (
            not self.user_agent.isascii()
            or len(self.user_agent) > 128
            or not _USER_AGENT.match(self.user_agent)
        ):
            object.__setattr__(self, "user_agent", _default_user_agent())
        if self.prompt_cache_key is not None:
            key = self.prompt_cache_key.strip()
            object.__setattr__(
                self, "prompt_cache_key", key if 0 < len(key) <= 128 else None
            )

    @property
    def api_base_url(self) -> str:
        return f"{self.oauth_base_url}/v1"

    @property
    def beta_base_url(self) -> str:
        return f"{self.oauth_base_url}/v1beta"

    @property
    def authorization_endpoint(self) -> str:
        return f"{self.oauth_base_url}/oauth/authorize"

    @property
    def token_endpoint(self) -> str:
        return f"{self.oauth_base_url}/oauth/token"

    @property
    def revocation_endpoint(self) -> str:
        return f"{self.oauth_base_url}/oauth/revoke"

    @property
    def sharing_endpoint(self) -> str:
        return f"{self.oauth_base_url}/v1/account/sharing"

    @classmethod
    def from_env(
        cls, environ: os._Environ[str] | dict[str, str] | None = None
    ) -> Settings:
        env = os.environ if environ is None else environ
        token_file = Path(
            env.get(
                "RIVER_OAUTH_TOKEN_FILE",
                str(Path.home() / ".config" / "river-pilot-gateway" / "auth.json"),
            )
        ).expanduser()
        max_body = int(env.get("GATEWAY_MAX_BODY_BYTES", str(MAX_REQUEST_BODY_BYTES)))
        return cls(
            oauth_base_url=env.get("RIVER_OAUTH_BASE_URL", DEFAULT_OAUTH_BASE),
            client_id=env.get("RIVER_OAUTH_CLIENT_ID", DEFAULT_CLIENT_ID),
            token_file=token_file,
            gateway_api_key=env.get("GATEWAY_API_KEY"),
            host=env.get("GATEWAY_HOST", "127.0.0.1"),
            port=int(env.get("GATEWAY_PORT", "8787")),
            connect_timeout=float(env.get("GATEWAY_CONNECT_TIMEOUT", "10")),
            read_timeout=float(env.get("GATEWAY_READ_TIMEOUT", "620")),
            model_cache_ttl=float(env.get("GATEWAY_MODEL_CACHE_TTL", "300")),
            default_max_tokens=int(env.get("GATEWAY_DEFAULT_MAX_TOKENS", "8192")),
            max_body_bytes=max_body,
            trust_env=env.get("GATEWAY_TRUST_ENV", "false").lower()
            in {"1", "true", "yes", "on"},
            auto_share=env.get("RIVER_AUTO_SHARE", "true").lower()
            in {"1", "true", "yes", "on"},
            user_agent=env.get(
                "RIVER_USER_AGENT", _default_user_agent()
            ),
            prompt_cache_key=env.get("GATEWAY_PROMPT_CACHE_KEY", "river-gateway"),
            device_name=env.get(
                "RIVER_DEVICE_NAME", socket.gethostname().split(".")[0][:128]
            ),
        )
