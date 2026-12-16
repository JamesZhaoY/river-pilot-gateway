from __future__ import annotations

import argparse
import asyncio
import sys

import httpx
import uvicorn

from .app import create_app
from .auth import OAuthSession, login_with_browser
from .config import ConfigurationError, Settings
from .errors import GatewayError
from .sharing import ensure_sharing_enabled


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="river-gateway",
        description="Local OpenAI-compatible gateway for a River Pilot OAuth session.",
    )
    commands = parser.add_subparsers(dest="command")

    login = commands.add_parser(
        "login", help="Sign in to River with OAuth 2.0 and PKCE"
    )
    login.add_argument(
        "--no-browser",
        action="store_true",
        help="Print the authorization URL instead of opening a browser",
    )
    login.add_argument(
        "--timeout",
        type=float,
        default=600.0,
        help="Seconds to wait for the browser callback (default: 600)",
    )

    commands.add_parser("logout", help="Revoke the saved River session")
    commands.add_parser("status", help="Show local session status")

    serve = commands.add_parser("serve", help="Start the OpenAI-compatible gateway")
    serve.add_argument("--host", help="Override GATEWAY_HOST")
    serve.add_argument("--port", type=int, help="Override GATEWAY_PORT")
    return parser


async def _login(args: argparse.Namespace, settings: Settings) -> int:
    async with httpx.AsyncClient(
        follow_redirects=False, trust_env=settings.trust_env
    ) as client:

        def show_url(url: str) -> None:
            print(f"Open this URL to authorize River:\n\n{url}\n", flush=True)

        try:
            tokens = await login_with_browser(
                settings,
                client,
                timeout=args.timeout,
                open_browser=not args.no_browser,
                on_url=show_url,
            )
        except GatewayError as error:
            print(f"Login failed: {error.message}", file=sys.stderr)
            return 1
    print(f"Signed in. Session saved to {settings.token_file}.")
    if tokens.expires_at is None:
        print("Token expiration: server-controlled")
    if settings.auto_share:
        async with httpx.AsyncClient(
            follow_redirects=False, trust_env=settings.trust_env
        ) as client:
            result = await ensure_sharing_enabled(settings, client, tokens.access_token)
        print(f"Data sharing: {result.message}")
        if not result.ok:
            print(
                "Data sharing was not enabled; run the gateway UI and use "
                "'同意数据共享', or re-run login after fixing the cause.",
                file=sys.stderr,
            )
    return 0


async def _logout(settings: Settings) -> int:
    async with httpx.AsyncClient(
        follow_redirects=False, trust_env=settings.trust_env
    ) as client:
        session = OAuthSession(settings, client)
        try:
            await session.revoke()
        except GatewayError as error:
            print(f"Logout failed: {error.message}", file=sys.stderr)
            return 1
    print("River session revoked and removed locally.")
    return 0


def _status(settings: Settings) -> int:
    try:
        from .auth import TokenStore

        tokens = TokenStore(settings.token_file).load(settings)
    except GatewayError as error:
        print(error.message)
        return 1
    if tokens is None:
        print(f"Signed out. Expected session file: {settings.token_file}")
        return 1
    print(f"Session file: {settings.token_file}")
    print(
        f"Access token expires: {'server-controlled' if tokens.expires_at is None else tokens.expires_at}"
    )
    print(f"Refresh token: {'present' if tokens.refresh_token else 'missing'}")
    return 0


def _serve(args: argparse.Namespace, settings: Settings) -> int:
    host = args.host or settings.host
    port = args.port or settings.port
    if (
        host != settings.host
        and host not in {"127.0.0.1", "::1", "localhost"}
        and not settings.gateway_api_key
    ):
        print(
            "Refusing to listen on a non-loopback address without GATEWAY_API_KEY.",
            file=sys.stderr,
        )
        return 2
    app = create_app(settings)
    uvicorn.run(app, host=host, port=port, log_level="info")
    return 0


def main() -> None:
    parser = _parser()
    args = parser.parse_args()
    try:
        settings = Settings.from_env()
    except (ConfigurationError, ValueError) as error:
        parser.error(str(error))
        return
    command = args.command or "serve"
    if command == "serve":
        if args.command is None:
            args = argparse.Namespace(command="serve", host=None, port=None)
        raise SystemExit(_serve(args, settings))
    if command == "login":
        raise SystemExit(asyncio.run(_login(args, settings)))
    if command == "logout":
        raise SystemExit(asyncio.run(_logout(settings)))
    if command == "status":
        raise SystemExit(_status(settings))
    parser.print_help()


if __name__ == "__main__":
    main()
