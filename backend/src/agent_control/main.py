from threading import Lock
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, Header, Request, Response
from fastapi.responses import PlainTextResponse

from agent_control.admin import create_admin_router
from agent_control.config import AppSettings, is_loopback_host, load_settings
from agent_control.storage import Database, Repositories
from agent_control.tools.vscode_bridge import (
    VSCodeBridgeStore,
    VSCodeHeartbeat,
    VSCodeTerminalCommand,
    VSCodeTerminalOutput,
    VSCodeWorkspaceState,
    require_vscode_bridge_token,
)

app = FastAPI(title="YBM Backend")
vscode_store = VSCodeBridgeStore()


def _request_host(request: Request) -> str:
    value = (request.headers.get("host") or "").strip().lower()
    if value.startswith("["):
        closing = value.find("]")
        return value[1:closing] if closing != -1 else value
    return value.split(":", 1)[0] if value.count(":") == 1 else value


def _is_trusted_host(hostname: str, settings: AppSettings) -> bool:
    if not hostname:
        return False
    if is_loopback_host(hostname):
        return True
    configured = (settings.server.host or "").strip().lower()
    if configured in {"0.0.0.0", "::", ""}:
        # An explicit wildcard bind already means "reachable on every
        # interface" - there is no single expected hostname left to pin
        # against, so require_admin's admin-token requirement for a
        # non-loopback host is the control that applies here instead.
        return True
    if hostname == configured:
        return True
    public_host = urlparse(settings.server.public_base_url or "").hostname
    return bool(public_host) and hostname == public_host.lower()


@app.middleware("http")
async def restrict_host(request: Request, call_next) -> Response:
    """Reject a request whose Host header doesn't name this server.

    `admin.py`'s `_origin_is_trusted` compares a browser's Origin header
    against the Host header on the *same* request - which stops ordinary
    cross-origin fetches, but not DNS rebinding. A rebound name resolves to
    127.0.0.1 for the actual TCP connection while the browser still sends
    matching `Origin: http://rebound.example` and `Host: rebound.example`
    headers - same-origin by that check's own definition, yet the request
    still lands on a loopback-bound, token-less admin API. Pinning the Host
    header itself to a name this install actually expects - independent of
    whatever Origin claims - is the check that closes that gap; the two are
    complementary; neither replaces the other.
    """
    settings = load_settings()
    if not _is_trusted_host(_request_host(request), settings):
        # A plain Response here, not `raise HTTPException`: this function is
        # a raw Starlette middleware, which sits OUTSIDE the ExceptionMiddleware
        # that normally turns HTTPException into a real HTTP response for a
        # route handler. Raised from here it would instead hit
        # ServerErrorMiddleware and come back as an opaque 500.
        return PlainTextResponse("request Host header does not match this server", status_code=400)
    return await call_next(request)


@app.middleware("http")
async def security_headers(request: Request, call_next) -> Response:
    response = await call_next(request)
    # The console is same-origin and ships no inline scripts. Inline styles
    # remain necessary for graph/layout measurements; everything else is
    # restricted to the local origin. Artifact responses set an even tighter
    # sandbox policy and are preserved by setdefault.
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; "
        "media-src 'self' blob:; object-src 'none'; base-uri 'self'; "
        "form-action 'self'; frame-ancestors 'none'",
    )
    response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), geolocation=(), microphone=(self)")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    return response


_database_cache: dict[str, Database] = {}
_database_cache_lock = Lock()


def get_repositories() -> Repositories:
    """Settings are re-loaded every call on purpose: several admin routes
    write config.yaml and immediately expect the next read to see it (see
    test_admin.py's `_admin_client` docstring), and re-parsing YAML plus
    already-loaded env vars is cheap. The Database is different - schema
    never changes at runtime regardless of what settings say, so
    `Database.initialize()` replaying 13 `CREATE TABLE IF NOT EXISTS`
    statements plus a `PRAGMA table_info` per additive migration on every
    single admin API call (the console polls several of them continuously)
    bought nothing but lock contention against storage/database.py's WAL
    writer. Cached per database_url - a fresh, unseen URL (a new install, or
    a test's own tmp_path database) still gets a real Database + initialize()
    exactly once.
    """
    settings = load_settings()
    url = settings.storage.database_url
    database = _database_cache.get(url)
    if database is None:
        with _database_cache_lock:
            database = _database_cache.get(url)
            if database is None:
                database = Database(url)
                database.initialize()
                _database_cache[url] = database
    return Repositories.for_database(database)


app.include_router(create_admin_router(load_settings, get_repositories, vscode_store))


@app.get("/health")
def health() -> dict[str, str]:
    settings = load_settings()
    return {"status": "ok", "instance": settings.identity.instance_name}


def _vscode_auth(token: str | None = Header(default=None, alias="X-Agent-Control-Token")) -> None:
    settings = load_settings()
    require_vscode_bridge_token(settings.adapters.vscode, settings.server.host, token)


@app.post("/vscode/heartbeat", dependencies=[Depends(_vscode_auth)])
def vscode_heartbeat(heartbeat: VSCodeHeartbeat) -> VSCodeHeartbeat:
    return vscode_store.update_heartbeat(heartbeat)


@app.post("/vscode/state", dependencies=[Depends(_vscode_auth)])
def vscode_state(state: VSCodeWorkspaceState) -> VSCodeWorkspaceState:
    return vscode_store.update_state(state)


@app.get("/vscode/state", dependencies=[Depends(_vscode_auth)])
def get_vscode_state() -> VSCodeWorkspaceState | None:
    return vscode_store.state


@app.post("/vscode/terminal-output", dependencies=[Depends(_vscode_auth)])
def vscode_terminal_output(output: VSCodeTerminalOutput) -> VSCodeTerminalOutput:
    return vscode_store.add_terminal_output(output)


@app.get("/vscode/terminal-output", dependencies=[Depends(_vscode_auth)])
def get_vscode_terminal_output(command_id: str | None = None) -> dict[str, list[dict]]:
    outputs = vscode_store.list_terminal_outputs(command_id)
    return {"outputs": [output.model_dump(mode="json") for output in outputs]}


@app.post("/vscode/terminal-commands", dependencies=[Depends(_vscode_auth)])
def enqueue_vscode_terminal_command(command: VSCodeTerminalCommand) -> VSCodeTerminalCommand:
    return vscode_store.enqueue_terminal_command(command)


@app.get("/vscode/terminal-commands", dependencies=[Depends(_vscode_auth)])
def take_vscode_terminal_commands(instance_id: str | None = None) -> list[VSCodeTerminalCommand]:
    return vscode_store.take_terminal_commands(instance_id)
