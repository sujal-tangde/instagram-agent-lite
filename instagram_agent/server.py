"""Entry point.

  instagram-agent                      # local stdio server (Claude Code / Claude Desktop on this machine)
  instagram-agent --transport http     # hosted server: MCP at /mcp + login page + OAuth + dashboard

No configuration is required. Everything has a default; see README "Configuration" for optional env vars.
"""

from __future__ import annotations

import argparse
import os
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

# Keep stderr readable: no HF progress bars / symlink nags (set before huggingface_hub is imported).
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

from mcp.server.mcpserver import MCPServer  # noqa: E402

from . import core, tools  # noqa: E402

SERVER_NAME = "instagram-agent-lite"


def _base_server(**kwargs) -> MCPServer:
    server = MCPServer(name=SERVER_NAME, instructions=tools.INSTRUCTIONS, log_level="WARNING", **kwargs)
    tools.register(server)
    return server


# --------------------------------------------------------------------------- stdio


def run_stdio() -> None:
    _base_server().run("stdio")


# --------------------------------------------------------------------------- http


def resolve_public_url(port: int) -> tuple[str, str]:
    """Public base URL of the hosted server, from IG_PUBLIC_URL or common PaaS variables."""
    candidates = [
        ("IG_PUBLIC_URL", "{}"),
        ("RENDER_EXTERNAL_URL", "{}"),             # Render
        ("RAILWAY_PUBLIC_DOMAIN", "https://{}"),   # Railway
        ("KOYEB_PUBLIC_DOMAIN", "https://{}"),     # Koyeb
        ("FLY_APP_NAME", "https://{}.fly.dev"),    # Fly.io
        ("WEBSITE_HOSTNAME", "https://{}"),        # Azure App Service
    ]
    for var, fmt in candidates:
        value = (os.environ.get(var) or "").strip()
        if value:
            url = fmt.format(value).rstrip("/")
            if "://" not in url:
                url = "https://" + url
            return url, var
    return f"http://localhost:{port}", "default"


def _oauth_capable(url: str) -> bool:
    p = urlparse(url)
    return p.scheme == "https" or p.hostname in ("localhost", "127.0.0.1", "::1")


def build_http_app(port: int):
    from mcp.server.auth.provider import ProviderTokenVerifier
    from mcp.server.auth.settings import (
        AuthSettings,
        ClientRegistrationOptions,
        RevocationOptions,
    )
    from mcp.server.transport_security import TransportSecuritySettings

    from .db import Store
    from .oauth import SCOPE, AgentOAuthProvider
    from .web import Web, register_routes, write_setup_hint

    public_url, source = resolve_public_url(port)
    db_path = os.environ.get("IG_DB_PATH") or str(core.STATE_DIR / "db.json")
    store = Store(Path(db_path))
    provider = AgentOAuthProvider(store, public_url)

    auth = AuthSettings(
        issuer_url=public_url,
        resource_server_url=f"{public_url}/mcp",
        validate_token_resource=False,  # dashboard API tokens are not audience-bound
        client_registration_options=ClientRegistrationOptions(
            enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]),
        revocation_options=RevocationOptions(enabled=True),
    )
    if _oauth_capable(public_url):
        server = _base_server(auth=auth, auth_server_provider=provider)
        oauth_note = "OAuth (claude.ai connectors) enabled"
    else:
        # OAuth issuers must be https: plain-http public URLs still accept dashboard API tokens.
        server = _base_server(auth=auth, token_verifier=ProviderTokenVerifier(provider))
        oauth_note = "OAuth DISABLED (public URL is not https); API tokens only"

    tools.FILE_BASE_URL = public_url
    register_routes(server, Web(store, provider, public_url, source))

    app = server.streamable_http_app(
        host="0.0.0.0",
        stateless_http=os.environ.get("IG_STATELESS_HTTP", "").lower() in ("1", "true", "yes"),
        # /mcp always requires a bearer token, so Host/Origin pinning is not needed and would break
        # deployments behind proxies/tunnels whose hostname we don't know in advance.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    core.log(f"public URL: {public_url} (from {source}) · {oauth_note}")
    core.log(f"auth DB: {db_path} · reels cache: {core.DATA_DIR}")
    write_setup_hint(store, public_url)
    return app


def _start_cache_janitor() -> None:
    max_age = float(os.environ.get("IG_CACHE_MAX_AGE_HOURS", "72"))
    if max_age <= 0:
        return

    def loop() -> None:
        while True:
            try:
                n, freed = core.cleanup_cache(max_age)
                if n:
                    core.log(f"cache cleanup: removed {n} reel(s), {freed / 1_048_576:.1f} MB")
            except Exception as e:  # noqa: BLE001
                core.log(f"cache cleanup failed: {e}")
            time.sleep(3600)

    threading.Thread(target=loop, name="cache-janitor", daemon=True).start()


def run_http(host: str, port: int) -> None:
    import uvicorn

    app = build_http_app(port)
    _start_cache_janitor()
    uvicorn.run(app, host=host, port=port, proxy_headers=True, forwarded_allow_ips="*",
                log_level=os.environ.get("IG_LOG_LEVEL", "info").lower(), timeout_keep_alive=75)


# --------------------------------------------------------------------------- CLI


def main() -> None:
    parser = argparse.ArgumentParser(prog="instagram-agent", description="Instagram reel context MCP server")
    parser.add_argument("--transport", choices=["stdio", "http"],
                        default=os.environ.get("IG_TRANSPORT", "stdio"),
                        help="stdio = local MCP subprocess (default); http = hosted server with login page")
    parser.add_argument("--host", default=os.environ.get("IG_HOST") or ("0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"),
                        help="HTTP bind address (default 127.0.0.1, or 0.0.0.0 when $PORT is set)")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT") or os.environ.get("IG_PORT") or 8000))
    args = parser.parse_args()
    if args.transport == "http":
        run_http(args.host, args.port)
    else:
        run_stdio()


if __name__ == "__main__":
    main()
