"""Web UI for the hosted server.

Pages: sign up / log in, dashboard (MCP connection details, never-expiring API tokens, connected
OAuth apps, password), admin (users, sign-up policy, Instagram login cookies, cache) and the OAuth
consent screen. Also serves cached reel files to authenticated callers.
"""

from __future__ import annotations

import hmac
import html
import os
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlparse

from mcp.server.auth.provider import AuthorizeError
from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)

from . import core
from .db import AuthError, Store
from .oauth import AgentOAuthProvider

SESSION_COOKIE = "iga_session"
COOKIE_MAX_AGE = 10 * 365 * 24 * 3600  # "never" expires; ended by logout or revocation
LOGIN_WINDOW, LOGIN_MAX_FAILS = 15 * 60, 10
MAX_COOKIE_UPLOAD = 256 * 1024

MESSAGES = {
    "token_revoked": "Token revoked.",
    "app_revoked": "App disconnected.",
    "password_changed": "Password changed. Other sessions were signed out.",
    "signup_on": "Sign-up is now open to anyone with the link.",
    "signup_off": "Sign-up is now closed. Only admins can add users.",
    "user_created": "User created.",
    "user_updated": "User updated.",
    "user_deleted": "User deleted.",
    "cookies_saved": "Instagram cookies saved. They will be used for the next request.",
    "cookies_removed": "Instagram cookies removed.",
    "cache_cleared": "Cache cleared.",
}
ERRORS = {
    "csrf": "Your form expired. Please try again.",
    "forbidden": "Admins only.",
    "self": "You can't do that to your own account.",
    "last_admin": "There must be at least one active admin.",
    "cookies_invalid": "That doesn't look like a Netscape cookies.txt for instagram.com.",
    "cookies_env": "Cookies are configured by an environment variable on the server; remove it to manage them here.",
}


def e(value: object) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def fmt_time(ts: int | None) -> str:
    if not ts:
        return "never"
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def fmt_bytes(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


CSS = """
:root{--bg:#f6f7fb;--card:#fff;--text:#16181d;--muted:#667085;--line:#e4e7ec;--accent:#d62976;
--accent2:#962fbf;--ok:#067647;--okbg:#ecfdf3;--err:#b42318;--errbg:#fef3f2;--code:#0f172a}
*{box-sizing:border-box}body{margin:0;font:15px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;
background:var(--bg);color:var(--text)}a{color:var(--accent2)}
header{background:#fff;border-bottom:1px solid var(--line)}
.bar{max-width:980px;margin:0 auto;padding:14px 20px;display:flex;align-items:center;gap:12px}
.logo{width:30px;height:30px;border-radius:9px;background:linear-gradient(45deg,#feda75,#fa7e1e,#d62976,#962fbf,#4f5bd5)}
.brand{font-weight:700;font-size:17px}.spacer{flex:1}.who{color:var(--muted);font-size:14px}
main{max-width:980px;margin:0 auto;padding:24px 20px 60px}
.narrow{max-width:420px;margin:48px auto}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:22px 24px;margin-bottom:18px}
h1{font-size:24px;margin:0 0 6px}h2{font-size:17px;margin:0 0 12px}p{margin:6px 0 12px}
.muted{color:var(--muted)}.small{font-size:13px}
label{display:block;font-weight:600;font-size:14px;margin:12px 0 6px}
input[type=text],input[type=password],textarea{width:100%;padding:10px 12px;border:1px solid var(--line);
border-radius:9px;font:inherit;background:#fff}textarea{font-family:ui-monospace,Consolas,monospace;font-size:12px}
input:focus,textarea:focus{outline:2px solid #d6297633;border-color:var(--accent)}
button,.btn{display:inline-block;border:0;border-radius:9px;padding:10px 16px;font:inherit;font-weight:600;
cursor:pointer;background:linear-gradient(90deg,var(--accent),var(--accent2));color:#fff;text-decoration:none}
button.secondary{background:#fff;color:var(--text);border:1px solid var(--line)}
button.danger{background:#fff;color:var(--err);border:1px solid #fda29b}button.sm{padding:6px 10px;font-size:13px}
.full{width:100%;margin-top:18px}
.row{display:flex;gap:10px;align-items:flex-end;flex-wrap:wrap}.row>*{flex:1}.row>.fit{flex:0 0 auto}
.alert{padding:11px 14px;border-radius:10px;margin-bottom:16px;font-size:14px}
.ok{background:var(--okbg);color:var(--ok)}.err{background:var(--errbg);color:var(--err)}
.warn{background:#fffaeb;color:#93370d}
pre,code{font-family:ui-monospace,Consolas,monospace;font-size:13px}
pre{background:var(--code);color:#e2e8f0;padding:12px 14px;border-radius:10px;overflow-x:auto;white-space:pre-wrap;word-break:break-all;margin:6px 0 4px}
.copy{position:relative}.copy pre{padding-right:74px}.copy button{position:absolute;top:6px;right:6px;padding:4px 9px;font-size:12px;background:#334155}
table{width:100%;border-collapse:collapse;font-size:14px}th,td{text-align:left;padding:9px 8px;border-bottom:1px solid var(--line);vertical-align:middle}
th{color:var(--muted);font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.03em}
.pill{display:inline-block;padding:1px 8px;border-radius:99px;font-size:12px;background:#f2f4f7;color:#344054}
.pill.admin{background:#f4ebff;color:#6941c6}.pill.off{background:var(--errbg);color:var(--err)}
.inline{display:inline}.grid2{display:grid;grid-template-columns:1fr 1fr;gap:18px}
@media(max-width:760px){.grid2{grid-template-columns:1fr}}
.secret{background:#fff7ed;border:1px solid #fed7aa;border-radius:12px;padding:14px 16px;margin-bottom:18px}
"""

COPY_JS = """<script>
document.addEventListener('click',function(ev){var b=ev.target.closest('[data-copy]');if(!b)return;
var t=document.getElementById(b.getAttribute('data-copy')).innerText;navigator.clipboard.writeText(t).then(function(){
var o=b.innerText;b.innerText='Copied';setTimeout(function(){b.innerText=o},1200)})});
</script>"""

SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                               "img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'",
}


class Web:
    def __init__(self, store: Store, provider: AgentOAuthProvider, public_url: str, public_url_source: str):
        self.store = store
        self.provider = provider
        self.public_url = public_url.rstrip("/")
        self.public_url_source = public_url_source
        self._fails: dict[str, deque] = defaultdict(deque)

    # ------------------------------------------------------------------ plumbing
    def routes(self) -> list[tuple[str, list[str], object]]:
        return [
            ("/", ["GET"], self.index),
            ("/health", ["GET"], self.health),
            ("/login", ["GET", "POST"], self.login),
            ("/signup", ["GET", "POST"], self.signup),
            ("/logout", ["POST"], self.logout),
            ("/dashboard", ["GET"], self.dashboard),
            ("/tokens/create", ["POST"], self.token_create),
            ("/tokens/{token_id}/revoke", ["POST"], self.token_revoke),
            ("/account/password", ["POST"], self.change_password),
            ("/admin/signup", ["POST"], self.admin_signup),
            ("/admin/users/create", ["POST"], self.admin_user_create),
            ("/admin/users/{user_id}/{action}", ["POST"], self.admin_user_action),
            ("/admin/cookies", ["POST"], self.admin_cookies),
            ("/admin/cookies/delete", ["POST"], self.admin_cookies_delete),
            ("/admin/cache/clear", ["POST"], self.admin_cache_clear),
            ("/oauth/consent", ["GET", "POST"], self.consent),
            ("/files/{path:path}", ["GET"], self.files),
        ]

    def _page(self, title: str, body: str, *, user: dict | None = None, csrf: str | None = None,
              status: int = 200) -> HTMLResponse:
        nav = ""
        if user:
            nav = (f'<span class="who">Signed in as <b>{e(user["username"])}</b>'
                   f'{" · admin" if user.get("is_admin") else ""}</span>'
                   f'<form class="inline" method="post" action="/logout"><input type="hidden" name="csrf" value="{e(csrf)}">'
                   f'<button class="secondary sm">Log out</button></form>')
        doc = (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
               f'<meta name="viewport" content="width=device-width,initial-scale=1">'
               f'<title>{e(title)} · Instagram Agent</title><style>{CSS}</style></head><body>'
               f'<header><div class="bar"><div class="logo"></div><div class="brand">Instagram Agent</div>'
               f'<div class="spacer"></div>{nav}</div></header><main>{body}</main>{COPY_JS}</body></html>')
        return HTMLResponse(doc, status_code=status, headers=SECURITY_HEADERS)

    def _redirect(self, url: str) -> RedirectResponse:
        return RedirectResponse(url, status_code=303, headers=SECURITY_HEADERS)

    def _session(self, request: Request) -> tuple[dict, dict] | None:
        return self.store.get_session(request.cookies.get(SESSION_COOKIE))

    async def _form(self, request: Request, auth: tuple[dict, dict] | None = None):
        form = await request.form()
        if auth is not None:
            sent = str(form.get("csrf") or "")
            if not hmac.compare_digest(sent, auth[0]["csrf"]):
                return None
        return form

    def _login_redirect(self, request: Request) -> RedirectResponse:
        nxt = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return self._redirect(f"/login?next={quote(nxt, safe='')}")

    @staticmethod
    def _safe_next(nxt: str | None) -> str:
        if nxt and nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt:
            return nxt
        return "/dashboard"

    def _client_ip(self, request: Request) -> str:
        return request.client.host if request.client else "unknown"

    def _rate_limited(self, ip: str) -> bool:
        q = self._fails[ip]
        while q and q[0] < time.time() - LOGIN_WINDOW:
            q.popleft()
        return len(q) >= LOGIN_MAX_FAILS

    def _set_session_cookie(self, request: Request, resp: Response, raw: str) -> None:
        resp.set_cookie(SESSION_COOKIE, raw, max_age=COOKIE_MAX_AGE, httponly=True, samesite="lax",
                        secure=request.url.scheme == "https", path="/")

    def _flash(self, request: Request) -> str:
        ok, err = request.query_params.get("ok"), request.query_params.get("err")
        out = ""
        if ok in MESSAGES:
            out += f'<div class="alert ok">{e(MESSAGES[ok])}</div>'
        if err in ERRORS:
            out += f'<div class="alert err">{e(ERRORS[err])}</div>'
        return out

    # ------------------------------------------------------------------ public routes
    async def index(self, request: Request) -> Response:
        return self._redirect("/dashboard" if self._session(request) else "/login")

    async def health(self, request: Request) -> Response:
        return JSONResponse({"status": "ok", "users": self.store.user_count() > 0})

    async def login(self, request: Request) -> Response:
        if self.store.user_count() == 0:
            return self._redirect("/signup")
        nxt = self._safe_next(request.query_params.get("next"))
        error = ""
        if request.method == "POST":
            form = await self._form(request)
            nxt = self._safe_next(str(form.get("next") or ""))
            ip = self._client_ip(request)
            if self._rate_limited(ip):
                error = "Too many failed attempts. Try again in 15 minutes."
            else:
                user = self.store.authenticate(str(form.get("username") or ""), str(form.get("password") or ""))
                if user:
                    raw = self.store.create_session(user["id"], request.headers.get("user-agent", ""))
                    resp = self._redirect(nxt)
                    self._set_session_cookie(request, resp, raw)
                    return resp
                self._fails[ip].append(time.time())
                error = "Wrong username or password."
        elif self._session(request):
            return self._redirect(nxt)
        signup_link = ('<p class="small muted">No account? <a href="/signup">Create one</a></p>'
                       if self.store.get_setting("signup_open", False) else
                       '<p class="small muted">Accounts are created by an admin.</p>')
        body = f"""<div class="narrow"><div class="card"><h1>Log in</h1>
<p class="muted">Sign in to manage your access to the Instagram reel agent.</p>
{f'<div class="alert err">{e(error)}</div>' if error else ''}
<form method="post" action="/login"><input type="hidden" name="next" value="{e(nxt)}">
<label for="u">Username</label><input id="u" type="text" name="username" autocomplete="username" required autofocus>
<label for="p">Password</label><input id="p" type="password" name="password" autocomplete="current-password" required>
<button class="full">Log in</button></form>{signup_link}</div></div>"""
        return self._page("Log in", body, status=429 if "Too many" in error else 200)

    async def signup(self, request: Request) -> Response:
        first = self.store.user_count() == 0
        open_ = first or self.store.get_setting("signup_open", False)
        error = ""
        if not open_:
            body = ('<div class="narrow"><div class="card"><h1>Sign-up is closed</h1>'
                    '<p class="muted">Ask an admin of this server to create an account for you.</p>'
                    '<a class="btn" href="/login">Back to log in</a></div></div>')
            return self._page("Sign up", body, status=403)
        if request.method == "POST":
            form = await self._form(request)
            ip = self._client_ip(request)
            if self._rate_limited(ip):
                error = "Too many attempts. Try again in 15 minutes."
            elif form.get("password") != form.get("password2"):
                error = "Passwords don't match."
            elif first and not hmac.compare_digest(
                    str(form.get("setup_code") or "").strip().upper(), self.store.setup_code() or "-"):
                self._fails[ip].append(time.time())
                error = "Wrong setup code. It is printed in the server logs at startup."
            else:
                try:
                    user = self.store.create_user(str(form.get("username") or ""), str(form.get("password") or ""),
                                                  is_admin=first)
                except AuthError as ex:
                    error = str(ex)
                else:
                    if first:
                        (Path(self.store.path).parent / "SETUP_CODE.txt").unlink(missing_ok=True)
                    raw = self.store.create_session(user["id"], request.headers.get("user-agent", ""))
                    resp = self._redirect("/dashboard")
                    self._set_session_cookie(request, resp, raw)
                    return resp
        setup = ""
        if first:
            setup = """<div class="alert warn">This is a fresh server: the first account becomes the <b>admin</b>.
Enter the one-time setup code printed in the server logs (also saved to <code>data/SETUP_CODE.txt</code>).</div>
<label for="s">Setup code</label><input id="s" type="text" name="setup_code" autocomplete="off" required
placeholder="XXXXXX-XXXXXX-XXXXXX">"""
        body = f"""<div class="narrow"><div class="card"><h1>{'Create the admin account' if first else 'Create an account'}</h1>
{f'<div class="alert err">{e(error)}</div>' if error else ''}
<form method="post" action="/signup">{setup}
<label for="u">Username</label><input id="u" type="text" name="username" autocomplete="username" required
pattern="[a-z0-9][a-z0-9_.\\-]{{2,31}}" title="3–32 lowercase letters, digits, . _ -">
<label for="p">Password</label><input id="p" type="password" name="password" autocomplete="new-password" minlength="8" required>
<label for="p2">Confirm password</label><input id="p2" type="password" name="password2" autocomplete="new-password" minlength="8" required>
<button class="full">Create account</button></form>
{'' if first else '<p class="small muted">Already have an account? <a href="/login">Log in</a></p>'}</div></div>"""
        return self._page("Sign up", body)

    async def logout(self, request: Request) -> Response:
        auth = self._session(request)
        if auth and await self._form(request, auth) is not None:
            self.store.delete_session(request.cookies.get(SESSION_COOKIE))
        resp = self._redirect("/login")
        resp.delete_cookie(SESSION_COOKIE, path="/")
        return resp

    # ------------------------------------------------------------------ dashboard
    def _connect_section(self, request: Request) -> str:
        mcp_url = f"{self.public_url}/mcp"
        warn = ""
        host = request.url.hostname or ""
        pub_host = urlparse(self.public_url).hostname or ""
        if pub_host in ("localhost", "127.0.0.1") and host not in ("localhost", "127.0.0.1"):
            warn = (f'<div class="alert warn">This server thinks its public URL is <code>{e(self.public_url)}</code> '
                    f'but you opened it at <code>{e(host)}</code>. Set the <code>IG_PUBLIC_URL</code> environment variable '
                    f'(e.g. <code>https://{e(host)}</code>) and restart, otherwise claude.ai connectors (OAuth) will fail. '
                    f'Bearer tokens work either way.</div>')
        cc = f'claude mcp add --transport http instagram {mcp_url} --header "Authorization: Bearer YOUR_TOKEN"'
        return f"""<div class="card"><h2>Connect Claude</h2>{warn}
<p class="muted small">MCP endpoint (Streamable HTTP)</p>
<div class="copy"><pre id="mcpurl">{e(mcp_url)}</pre><button data-copy="mcpurl">Copy</button></div>
<div class="grid2" style="margin-top:14px">
<div><b>claude.ai / Claude Desktop</b><p class="small muted">Settings → Connectors → <i>Add custom connector</i> → paste the URL above.
You'll be sent to this site to log in and approve. The connection never expires; disconnect it below anytime.</p></div>
<div><b>Claude Code / any MCP client</b><p class="small muted">Create an API token below, then run:</p>
<div class="copy"><pre id="cc">{e(cc)}</pre><button data-copy="cc">Copy</button></div></div></div></div>"""

    async def dashboard(self, request: Request, new_token: tuple[str, str] | None = None,
                        error: str = "") -> Response:
        auth = self._session(request)
        if not auth:
            return self._login_redirect(request)
        sess, user = auth
        flash = self._flash(request) + (f'<div class="alert err">{e(error)}</div>' if error else "")
        secret = ""
        if new_token:
            name, raw = new_token
            secret = f"""<div class="secret"><b>New API token “{e(name)}”</b> — copy it now, it won't be shown again.
It never expires; revoke it below if it leaks.
<div class="copy"><pre id="newtok">{e(raw)}</pre><button data-copy="newtok">Copy</button></div>
<div class="copy"><pre id="newcc">{e(f'claude mcp add --transport http instagram {self.public_url}/mcp --header "Authorization: Bearer {raw}"')}</pre>
<button data-copy="newcc">Copy</button></div></div>"""

        tokens = self.store.list_tokens(user["id"])
        api_rows = "".join(
            f"<tr><td>{e(t['name'])}</td><td><code>{e(t['hint'])}</code></td><td>{fmt_time(t['created_at'])}</td>"
            f"<td>{fmt_time(t['last_used_at'])}</td><td>{self._post_button(f'/tokens/{t['id']}/revoke', 'Revoke', sess, 'danger sm', confirm='Revoke this token? Clients using it will stop working.')}</td></tr>"
            for t in tokens if t["kind"] == "api")
        apps: dict[str, dict] = {}
        for t in tokens:
            if t["kind"] == "oauth_access":
                apps[t["pair_id"]] = t
        app_rows = "".join(
            f"<tr><td>{e(t['name'])}</td><td>{fmt_time(t['created_at'])}</td><td>{fmt_time(t['last_used_at'])}</td>"
            f"<td>{self._post_button(f'/tokens/{t['id']}/revoke', 'Disconnect', sess, 'danger sm', confirm='Disconnect this app?')}</td></tr>"
            for t in apps.values())
        body = f"""{flash}{secret}<h1>Dashboard</h1><p class="muted">Paste an Instagram reel link in Claude and it will pull the
video, frames, transcript, caption, comments and metadata through this server.</p>
{self._connect_section(request)}
<div class="card"><h2>API tokens</h2><p class="small muted">For Claude Code, scripts and other MCP clients
(<code>Authorization: Bearer …</code>). Tokens never expire.</p>
<form method="post" action="/tokens/create" class="row"><input type="hidden" name="csrf" value="{e(sess['csrf'])}">
<div><label for="tn">Token name</label><input id="tn" type="text" name="name" placeholder="e.g. laptop – Claude Code" maxlength="60" required></div>
<div class="fit"><button>Create token</button></div></form>
{'<table style="margin-top:14px"><tr><th>Name</th><th>Token</th><th>Created</th><th>Last used</th><th></th></tr>' + api_rows + '</table>' if api_rows else '<p class="small muted" style="margin-top:12px">No tokens yet.</p>'}
</div>
<div class="card"><h2>Connected apps</h2><p class="small muted">Apps authorized through the login page (claude.ai, Claude Desktop…).</p>
{'<table><tr><th>App</th><th>Connected</th><th>Last used</th><th></th></tr>' + app_rows + '</table>' if app_rows else '<p class="small muted">None yet.</p>'}
</div>
<div class="card"><h2>Change password</h2>
<form method="post" action="/account/password" class="row"><input type="hidden" name="csrf" value="{e(sess['csrf'])}">
<div><label for="cp">Current password</label><input id="cp" type="password" name="current" autocomplete="current-password" required></div>
<div><label for="np">New password</label><input id="np" type="password" name="new" autocomplete="new-password" minlength="8" required></div>
<div class="fit"><button class="secondary">Change</button></div></form></div>
{self._admin_section(sess, user) if user.get("is_admin") else ''}"""
        return self._page("Dashboard", body, user=user, csrf=sess["csrf"])

    @staticmethod
    def _post_button(action: str, label: str, sess: dict, cls: str = "secondary sm", confirm: str | None = None) -> str:
        onsubmit = f' onsubmit="return confirm(\'{e(confirm)}\')"' if confirm else ""
        return (f'<form class="inline" method="post" action="{e(action)}"{onsubmit}>'
                f'<input type="hidden" name="csrf" value="{e(sess["csrf"])}"><button class="{cls}">{e(label)}</button></form>')

    def _admin_section(self, sess: dict, me: dict) -> str:
        users = self.store.list_users()
        rows = ""
        for u in users:
            tags = ('<span class="pill admin">admin</span> ' if u.get("is_admin") else "") + \
                   ('<span class="pill off">disabled</span>' if u.get("disabled") else "")
            actions = "" if u["id"] == me["id"] else (
                self._post_button(f"/admin/users/{u['id']}/toggle-admin", "Remove admin" if u.get("is_admin") else "Make admin", sess)
                + " " + self._post_button(f"/admin/users/{u['id']}/toggle-disabled", "Enable" if u.get("disabled") else "Disable", sess)
                + " " + self._post_button(f"/admin/users/{u['id']}/delete", "Delete", sess, "danger sm",
                                          confirm=f"Delete {u['username']} and all their tokens?"))
            rows += (f"<tr><td><b>{e(u['username'])}</b> {tags}</td><td>{fmt_time(u['created_at'])}</td>"
                     f"<td>{fmt_time(u.get('last_login_at'))}</td><td>{actions or '<span class=muted>you</span>'}</td></tr>")
        signup_open = self.store.get_setting("signup_open", False)
        kind, _ = core.cookie_source()
        cookie_status = {
            "uploaded": '<span class="pill admin">uploaded cookies.txt in use</span>',
            "file": '<span class="pill admin">set by IG_COOKIES_FILE env var</span>',
            "browser": '<span class="pill admin">set by IG_COOKIES_FROM_BROWSER env var</span>',
            "none": '<span class="pill off">not logged in</span>',
        }[kind]
        stats = core.cache_stats()
        csrf = e(sess["csrf"])
        return f"""<h1 style="margin-top:30px">Admin</h1>
<div class="card"><h2>Users</h2>
<table><tr><th>User</th><th>Created</th><th>Last login</th><th></th></tr>{rows}</table>
<form method="post" action="/admin/users/create" class="row" style="margin-top:14px"><input type="hidden" name="csrf" value="{csrf}">
<div><label for="nu">New username</label><input id="nu" type="text" name="username" required></div>
<div><label for="npw">Password</label><input id="npw" type="password" name="password" minlength="8" autocomplete="new-password" required></div>
<div class="fit"><label><input type="checkbox" name="is_admin" value="1"> Admin</label></div>
<div class="fit"><button class="secondary">Add user</button></div></form>
<p class="small muted" style="margin-top:14px">Public sign-up is <b>{'open' if signup_open else 'closed'}</b>.
{self._post_button('/admin/signup', 'Close sign-up' if signup_open else 'Open sign-up', sess)}</p></div>
<div class="grid2"><div class="card"><h2>Instagram login</h2>
<p>Status: {cookie_status}</p><p class="small muted">Logged-out servers get ~12 preview comments, no play counts or audio info,
and cloud IPs are often blocked entirely. Upload a <b>cookies.txt</b> (Netscape format) exported from a browser that is
logged in to instagram.com — ideally a secondary account.</p>
<form method="post" action="/admin/cookies" enctype="multipart/form-data"><input type="hidden" name="csrf" value="{csrf}">
<label for="cf">cookies.txt file</label><input id="cf" type="file" name="file" accept=".txt,text/plain">
<label for="ct">…or paste its contents</label><textarea id="ct" name="text" rows="4" placeholder="# Netscape HTTP Cookie File"></textarea>
<button class="secondary" style="margin-top:10px">Save cookies</button></form>
{self._post_button('/admin/cookies/delete', 'Remove uploaded cookies', sess, 'danger sm') if kind == 'uploaded' else ''}</div>
<div class="card"><h2>Storage</h2><p>{stats['reels']} cached reel(s), {fmt_bytes(stats['bytes'])}.</p>
<p class="small muted">Reels untouched for {e(os.environ.get('IG_CACHE_MAX_AGE_HOURS', '72'))} h are deleted automatically.</p>
{self._post_button('/admin/cache/clear', 'Clear all cached reels', sess, 'danger sm', confirm='Delete all cached reels?')}</div></div>"""

    # ------------------------------------------------------------------ user actions
    async def _auth_post(self, request: Request, admin: bool = False):
        auth = self._session(request)
        if not auth:
            return None, None, self._redirect("/login")
        form = await self._form(request, auth)
        if form is None:
            return None, None, self._redirect("/dashboard?err=csrf")
        if admin and not auth[1].get("is_admin"):
            return None, None, self._redirect("/dashboard?err=forbidden")
        return auth, form, None

    async def token_create(self, request: Request) -> Response:
        auth, form, bail = await self._auth_post(request)
        if bail:
            return bail
        name = str(form.get("name") or "token").strip() or "token"
        raw, _ = self.store.create_token(auth[1]["id"], name, kind="api")
        return await self.dashboard(request, new_token=(name, raw))

    async def token_revoke(self, request: Request) -> Response:
        auth, _, bail = await self._auth_post(request)
        if bail:
            return bail
        tid = request.path_params["token_id"]
        kind = next((t["kind"] for t in self.store.list_tokens(auth[1]["id"]) if t["id"] == tid), "api")
        self.store.revoke_token(tid, user_id=auth[1]["id"])
        return self._redirect("/dashboard?ok=" + ("token_revoked" if kind == "api" else "app_revoked"))

    async def change_password(self, request: Request) -> Response:
        auth, form, bail = await self._auth_post(request)
        if bail:
            return bail
        sess, user = auth
        if not self.store.authenticate(user["username"], str(form.get("current") or "")):
            return await self.dashboard(request, error="Current password is wrong.")
        try:
            self.store.set_password(user["id"], str(form.get("new") or ""))
        except AuthError as ex:
            return await self.dashboard(request, error=str(ex))
        self.store.delete_other_sessions(user["id"], request.cookies.get(SESSION_COOKIE))
        return self._redirect("/dashboard?ok=password_changed")

    # ------------------------------------------------------------------ admin actions
    async def admin_signup(self, request: Request) -> Response:
        _, _, bail = await self._auth_post(request, admin=True)
        if bail:
            return bail
        new = not self.store.get_setting("signup_open", False)
        self.store.set_setting("signup_open", new)
        return self._redirect("/dashboard?ok=" + ("signup_on" if new else "signup_off"))

    async def admin_user_create(self, request: Request) -> Response:
        _, form, bail = await self._auth_post(request, admin=True)
        if bail:
            return bail
        try:
            self.store.create_user(str(form.get("username") or ""), str(form.get("password") or ""),
                                   is_admin=form.get("is_admin") == "1")
        except AuthError as ex:
            return await self.dashboard(request, error=str(ex))
        return self._redirect("/dashboard?ok=user_created")

    async def admin_user_action(self, request: Request) -> Response:
        auth, _, bail = await self._auth_post(request, admin=True)
        if bail:
            return bail
        uid, action = request.path_params["user_id"], request.path_params["action"]
        target = self.store.get_user(uid)
        if not target:
            return self._redirect("/dashboard")
        if uid == auth[1]["id"]:
            return self._redirect("/dashboard?err=self")
        removes_admin = target.get("is_admin") and not target.get("disabled") and action in (
            "toggle-admin", "toggle-disabled", "delete")
        if removes_admin and self.store.admin_count() <= 1:
            return self._redirect("/dashboard?err=last_admin")
        if action == "toggle-admin":
            self.store.update_user(uid, is_admin=not target.get("is_admin"))
        elif action == "toggle-disabled":
            self.store.update_user(uid, disabled=not target.get("disabled"))
        elif action == "delete":
            self.store.delete_user(uid)
            return self._redirect("/dashboard?ok=user_deleted")
        return self._redirect("/dashboard?ok=user_updated")

    async def admin_cookies(self, request: Request) -> Response:
        _, form, bail = await self._auth_post(request, admin=True)
        if bail:
            return bail
        if core.COOKIES_FILE or core.COOKIES_FROM_BROWSER:
            return self._redirect("/dashboard?err=cookies_env")
        text = ""
        upload = form.get("file")
        if upload is not None and hasattr(upload, "read"):
            data = await upload.read(MAX_COOKIE_UPLOAD + 1)
            text = data[:MAX_COOKIE_UPLOAD].decode("utf-8", "replace")
        if not text.strip():
            text = str(form.get("text") or "")[:MAX_COOKIE_UPLOAD]
        lines = [ln for ln in text.splitlines() if ln.strip() and not ln.startswith("#") or ln.startswith("#HttpOnly_")]
        ig = [ln for ln in lines if "instagram.com" in ln and len(ln.split("\t")) >= 7]
        if not ig:
            return self._redirect("/dashboard?err=cookies_invalid")
        if not text.lstrip().startswith("# Netscape") and not text.lstrip().startswith("# HTTP Cookie File"):
            text = "# Netscape HTTP Cookie File\n" + text
        dest = core.UPLOADED_COOKIES_FILE
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
        try:
            os.chmod(dest, 0o600)
        except OSError:
            pass
        return self._redirect("/dashboard?ok=cookies_saved")

    async def admin_cookies_delete(self, request: Request) -> Response:
        _, _, bail = await self._auth_post(request, admin=True)
        if bail:
            return bail
        core.UPLOADED_COOKIES_FILE.unlink(missing_ok=True)
        return self._redirect("/dashboard?ok=cookies_removed")

    async def admin_cache_clear(self, request: Request) -> Response:
        _, _, bail = await self._auth_post(request, admin=True)
        if bail:
            return bail
        core.cleanup_cache(0)
        return self._redirect("/dashboard?ok=cache_cleared")

    # ------------------------------------------------------------------ OAuth consent
    async def consent(self, request: Request) -> Response:
        auth = self._session(request)
        if not auth:
            return self._login_redirect(request)
        sess, user = auth
        if request.method == "POST":
            form = await self._form(request, auth)
            if form is None:
                return self._page("Authorize", '<div class="narrow"><div class="alert err">Form expired. '
                                  'Start the connection again from your app.</div></div>', user=user,
                                  csrf=sess["csrf"], status=400)
            req_id = str(form.get("req") or "")
            if form.get("decision") == "approve":
                try:
                    url = self.provider.approve(req_id, user["id"])
                except AuthorizeError as ex:
                    return self._page("Authorize", f'<div class="narrow"><div class="alert err">{e(ex.error_description)}'
                                      '</div></div>', user=user, csrf=sess["csrf"], status=400)
            else:
                url = self.provider.deny(req_id)
                if not url:
                    return self._redirect("/dashboard")
            return RedirectResponse(url, status_code=302, headers=SECURITY_HEADERS)

        req_id = request.query_params.get("req", "")
        pending = self.store.get_pending(req_id)
        if not pending:
            body = ('<div class="narrow"><div class="card"><h1>Request expired</h1><p class="muted">This authorization '
                    'request is no longer valid. Start the connection again from your app.</p></div></div>')
            return self._page("Authorize", body, user=user, csrf=sess["csrf"], status=400)
        redirect_host = urlparse(pending["redirect_uri"]).netloc or pending["redirect_uri"]
        body = f"""<div class="narrow"><div class="card"><h1>Authorize access</h1>
<p><b>{e(pending['client_name'])}</b> wants to use the Instagram Agent as <b>{e(user['username'])}</b>.</p>
<p class="small muted">It will be able to fetch Instagram reels, comments, transcripts and frames through this server.
Access does not expire; you can disconnect it anytime from your dashboard.<br>You'll be returned to
<code>{e(redirect_host)}</code>.</p>
<form method="post" action="/oauth/consent" class="row">
<input type="hidden" name="csrf" value="{e(sess['csrf'])}"><input type="hidden" name="req" value="{e(req_id)}">
<div><button name="decision" value="deny" class="secondary full">Deny</button></div>
<div><button name="decision" value="approve" class="full">Allow</button></div></form></div></div>"""
        return self._page("Authorize", body, user=user, csrf=sess["csrf"])

    # ------------------------------------------------------------------ files
    async def files(self, request: Request) -> Response:
        authed = False
        header = request.headers.get("authorization", "")
        if header.lower().startswith("bearer "):
            authed = self.store.find_token(header[7:].strip(), ("api", "oauth_access")) is not None
        if not authed:
            authed = self._session(request) is not None
        if not authed:
            return JSONResponse({"error": "unauthorized"}, status_code=401,
                                headers={"WWW-Authenticate": 'Bearer realm="instagram-agent"'})
        rel = request.path_params["path"]
        target = (core.DATA_DIR / rel).resolve()
        if not target.is_relative_to(core.DATA_DIR) or not target.is_file():
            return JSONResponse({"error": "not found"}, status_code=404)
        return FileResponse(target, headers={"Cache-Control": "private, max-age=3600"})


def register_routes(server, web: Web) -> None:
    for path, methods, handler in web.routes():
        server.custom_route(path, methods=methods, include_in_schema=False)(handler)


def write_setup_hint(store: Store, public_url: str) -> None:
    """Print the one-time admin setup code (fresh install only) and save it next to the DB."""
    code = store.setup_code()
    hint = Path(store.path).parent / "SETUP_CODE.txt"
    if not code:
        hint.unlink(missing_ok=True)
        return
    hint.write_text(f"Open {public_url}/signup and enter this one-time setup code:\n{code}\n", encoding="utf-8")
    bar = "=" * 64
    core.log(f"\n{bar}\n  FIRST RUN: create the admin account at {public_url}/signup\n"
             f"  One-time setup code: {code}\n{bar}")
