from __future__ import annotations

import copy
import html.parser
import ipaddress
import json
import socket
import time
from collections import Counter
from typing import Any
from urllib.parse import urldefrag, urljoin, urlparse, urlsplit

import httpx

from agent_control.config import HttpRequestAdapterConfig, SecretVaultConfig
from agent_control.schemas import Capability, RiskLevel, ToolCallRequest, ToolCallResult, ToolResultStatus
from agent_control.storage.redaction import redact_payload
from agent_control.storage.secrets import SecretVault, SecretVaultError
from agent_control.tools.contracts import HttpRequestInput, HttpRequestOutput
from agent_control.tools.spec import (
    UNTRUSTED_EXTERNAL,
    Adapters,
    Definitions,
    RegistryDeps,
    ToolDefinition,
    capability_enabled,
    failed_result,
    same_output_schema,
)


_SENSITIVE_PATTERNS = ("token", "api_key", "secret", "password", "authorization", "cookie", "set-cookie")


class HttpRequestAdapter:
    """Policy-gated direct HTTP/REST client for allowlisted API calls."""

    def __init__(
        self,
        config: HttpRequestAdapterConfig,
        secrets_config: SecretVaultConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config
        self.secrets = SecretVault(secrets_config)
        self._transport = transport

    async def execute(self, request: ToolCallRequest) -> ToolCallResult:
        if not self.config.enabled:
            return failed_result(request, "http.request adapter is disabled")
        operation = str(request.input.get("operation") or "request")
        if operation != "request":
            return failed_result(request, f"unsupported HTTP operation: {operation}")
        try:
            output = await self._request(request)
        except Exception as exc:
            return failed_result(request, f"HTTP request failed: {exc}")
        output["operation"] = operation
        output["terminal_output"] = [_terminal_output(output)]
        return ToolCallResult(request_id=request.id, status=ToolResultStatus.SUCCEEDED, output=output)

    async def _request(self, request: ToolCallRequest) -> dict[str, Any]:
        url = str(request.input["url"]).strip()
        method = str(request.input.get("method") or "GET").upper()
        _require_allowed_url(url, self.config, method=method)
        headers = {str(key): str(value) for key, value in dict(request.input.get("headers") or {}).items()}
        headers.setdefault("User-Agent", self.config.user_agent)
        query = dict(request.input.get("query") or {})
        json_body = copy.deepcopy(request.input.get("json_body"))
        body = request.input.get("body")
        injected_values = self._inject_secrets(
            dict(request.input.get("secret_refs") or {}),
            headers=headers,
            query=query,
            json_body=json_body,
        )
        max_response_chars = min(
            int(request.input.get("max_response_chars") or self.config.max_response_chars),
            self.config.max_response_chars,
        )
        _check_body_size(json_body=json_body, body=body, max_chars=self.config.max_body_chars)
        timeout = min(int(request.input.get("timeout_seconds") or request.timeout_seconds or self.config.timeout_seconds), self.config.timeout_seconds)
        start = time.perf_counter()
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            transport=self._transport,
        ) as client:
            response = await client.request(
                method,
                url,
                params=query,
                headers=headers,
                json=json_body if json_body is not None else None,
                content=str(body).encode("utf-8") if body is not None else None,
            )
            # A read follows a redirect (most public sites redirect "www.site.org" to a language or https page), one hop at a time,
            # and every hop passes the same host check as the first request, so a public page cannot send it to this computer.
            hops = 0
            while method in {"GET", "HEAD"} and response.status_code in _REDIRECTS and hops < _MAX_REDIRECTS:
                location = response.headers.get("location")
                if not location:
                    break
                url = urljoin(str(response.url), location)
                _require_allowed_url(url, self.config, method=method)
                response = await client.request(method, url, headers=headers)
                hops += 1
        elapsed_ms = int((time.perf_counter() - start) * 1000)
        text = response.text
        truncated = len(text) > max_response_chars
        if truncated:
            text = text[:max_response_chars]
        parsed_json = None
        if bool(request.input.get("parse_json", True)):
            try:
                parsed_json = response.json()
            except ValueError:
                parsed_json = None
        page_title, readable = (None, "")
        if parsed_json is None and _looks_like_html(response.headers.get("content-type", ""), text):
            page_title, readable = html_digest(text)
        summary = f"HTTP {method} {url} returned {response.status_code}."
        if page_title:
            summary += f' The page title is exactly: "{page_title}".'
        if readable:
            summary += f" The page text starts: {readable}"
        if counted := json_counts(parsed_json):
            summary += f" Counted: {counted}."
        output = {
            "url": url,
            "method": method,
            "status_code": response.status_code,
            "ok": response.is_success,
            "headers": dict(response.headers),
            "json": parsed_json,
            "text": text,
            "truncated": truncated,
            "elapsed_ms": elapsed_ms,
            "page_title": page_title,
            "summary": summary,
        }
        return redact_payload(output, _SENSITIVE_PATTERNS, injected_values)

    def _inject_secrets(
        self,
        secret_refs: dict[str, Any],
        *,
        headers: dict[str, str],
        query: dict[str, Any],
        json_body: Any,
    ) -> list[str]:
        injected: list[str] = []
        for target, spec in secret_refs.items():
            secret, rendered = self._render_secret(spec)
            injected.append(secret)
            _apply_secret(str(target), rendered, headers=headers, query=query, json_body=json_body)
        return injected

    def _render_secret(self, spec: Any) -> tuple[str, str]:
        if isinstance(spec, str):
            secret = self.secrets.get_ref(spec)
            return secret, secret
        if not isinstance(spec, dict):
            raise SecretVaultError("secret_refs values must be a reference string or object")
        ref = spec.get("ref")
        if not isinstance(ref, str):
            service = spec.get("service")
            key = spec.get("key")
            if not isinstance(service, str) or not isinstance(key, str):
                raise SecretVaultError("secret_refs object requires 'ref' or both 'service' and 'key'")
            ref = f"{service}.{key}"
        secret = self.secrets.get_ref(ref)
        template = str(spec.get("template") or "{secret}")
        return secret, template.replace("{secret}", secret)


_READABLE_EXCERPT_CHARS = 1500
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_MAX_REDIRECTS = 5
_SKIPPED_TAGS = frozenset({"script", "style", "noscript", "template", "svg", "head"})


#: The parts of a page around what it is about. A link there leads through the site, not to one of the things the page lists.
_AROUND_THE_PAGE = frozenset({"nav", "header", "footer", "aside"})


class _Digest(html.parser.HTMLParser):
    """The <title>, the visible text and the links of a page, without scripts, styles and markup."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self.text_parts: list[str] = []
        self.links: list[str] = []
        self.links_around: list[str] = []
        self._in_title = False
        self._skip_depth = 0
        self._around = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "title":
            self._in_title = True
        elif tag in _SKIPPED_TAGS and tag != "head":
            self._skip_depth += 1
        elif tag in _AROUND_THE_PAGE:
            self._around += 1
        elif tag == "a" and (href := dict(attrs).get("href")):
            (self.links_around if self._around else self.links).append(href)

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        elif tag in _SKIPPED_TAGS and tag != "head" and self._skip_depth:
            self._skip_depth -= 1
        elif tag in _AROUND_THE_PAGE and self._around:
            self._around -= 1

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
        elif not self._skip_depth and data.strip():
            self.text_parts.append(data)


def _digest(markup: str) -> _Digest | None:
    digest = _Digest()
    try:
        digest.feed(markup)
        digest.close()
    except Exception:  # noqa: BLE001 - a page that will not parse is still returned whole in `text`
        return None
    return digest


def html_digest(markup: str) -> tuple[str | None, str]:
    """The exact <title> of a page and the start of its visible text. Both empty when the markup cannot be read."""
    digest = _digest(markup)
    if digest is None:
        return None, ""
    title = " ".join("".join(digest.title_parts).split()) or None
    excerpt = " ".join(" ".join(digest.text_parts).split())[:_READABLE_EXCERPT_CHARS]
    return title, excerpt


def html_text(markup: str) -> str:
    """All the visible text of a page, its title first."""
    digest = _digest(markup)
    return "" if digest is None else "\n".join(" ".join(part.split()) for part in ("".join(digest.title_parts), *digest.text_parts) if part.strip())


def html_links(markup: str, url: str) -> list[str]:
    """The pages of the same site that a page links to, once each, in their order. The menu and the footer count only when there is nothing else."""
    digest = _digest(markup)
    if digest is None:
        return []
    for hrefs in (digest.links, digest.links_around):
        found: dict[str, None] = {}
        for href in hrefs:
            link = urldefrag(urljoin(url, href.strip())).url
            if urlsplit(link).scheme in {"http", "https"} and urlsplit(link).netloc == urlsplit(url).netloc and link != urldefrag(url).url:
                found[link] = None
        if found:
            return list(found)
    return []


def json_counts(value: Any) -> str:
    """How many things each list of a JSON answer holds, and how many of each kind: "orders 60 (state: open 27, shipped 33)".

    "How many orders are open?" got 26 for 27 (live 12/22): the model had the list and counted in its head, and the end of a long list is not even in front of it.
    """
    lists: list[tuple[str, list[Any]]] = []

    def look(name: str, item: Any, depth: int) -> None:
        if isinstance(item, list) and len(item) > 1:
            lists.append((name, item))
        elif isinstance(item, dict) and depth < 3:
            for key, inner in item.items():
                look(str(key), inner, depth + 1)

    look("items", value, 0)
    said = []
    for name, items in lists[:4]:
        rows = [item for item in items if isinstance(item, dict)]
        kinds = []
        for key in dict.fromkeys(key for row in rows for key in row):
            values = Counter(str(row[key]) for row in rows if isinstance(row.get(key), (str, bool)))
            if 1 < len(values) <= 8 and sum(values.values()) > len(values):  # a field that sorts the rows, not one that names each of them
                kinds.append(f"{key}: " + ", ".join(f"{kind[:40]} {count}" for kind, count in values.most_common()))
        said.append(f"{name} {len(items)}" + (f" ({'; '.join(kinds[:4])})" if kinds else ""))
    return "; ".join(said)


def _looks_like_html(content_type: str, text: str) -> bool:
    return "html" in content_type.lower() or text.lstrip()[:15].lower().startswith(("<!doctype html", "<html"))


def _is_public_address(address: str) -> bool:
    """Whether an address is somewhere on the public internet (not this computer, not its network)."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    return not (
        ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified
        or getattr(ip, "is_site_local", False)
    )


def _resolves_only_to_public_addresses(host: str, *, resolver=None) -> bool:
    """Every address the name resolves to must be public: one private answer is enough to refuse (DNS rebinding, internal names)."""
    try:
        return _is_public_address(str(ipaddress.ip_address(host.strip("[]"))))  # a literal address needs no lookup
    except ValueError:
        pass
    try:
        infos = (resolver or socket.getaddrinfo)(host, None)
    except OSError:
        return False
    addresses = {str(info[4][0]) for info in infos}
    return bool(addresses) and all(_is_public_address(address) for address in addresses)


def _require_allowed_url(url: str, config: HttpRequestAdapterConfig, *, method: str = "GET") -> None:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("http.request only supports absolute http:// or https:// URLs")
    if "@" in parsed.netloc:
        # Embedded userinfo (user:pass@host) makes the string before "@" look
        # like a host without being one - urlparse correctly resolves
        # .hostname past it, but a naive allowed_url_prefixes string-prefix
        # check does not, so "https://api.example.com@attacker.com/x" reads
        # as prefixed by "https://api.example.com" while actually connecting
        # to attacker.com. No legitimate use needs this here (secret_refs
        # already covers auth); reject outright.
        raise ValueError("http.request does not support URLs with embedded userinfo (user:pass@host)")
    host = parsed.hostname.lower()
    netloc = parsed.netloc.lower()
    blocked = {item.lower() for item in config.blocked_hosts}
    if host in blocked or netloc in blocked:
        raise ValueError(f"HTTP host is blocked: {host}")
    if not config.allowed_hosts and not config.allowed_url_prefixes and not config.allow_public_reads:
        raise ValueError("no HTTP allowlist is configured")
    normalized_url = url.lower()
    if any(_prefix_matches(normalized_url, host, prefix) for prefix in config.allowed_url_prefixes):
        return
    if any(_host_matches(host, netloc, allowed) for allowed in config.allowed_hosts):
        return
    if config.allow_public_reads and method.upper() in {"GET", "HEAD"}:
        if _resolves_only_to_public_addresses(host):
            return
        raise ValueError(f"HTTP host is not a public website (it is this computer or its network, or it could not be found): {host}")
    raise ValueError(f"HTTP host is not allowlisted: {host}")


def _prefix_matches(normalized_url: str, host: str, prefix: str) -> bool:
    """A URL matches an allowed prefix only when the literal prefix matches
    *and* the URL's own parsed host equals the prefix's parsed host.

    A bare string-prefix check alone would let
    "https://api.example.com.attacker.com/x" match the prefix
    "https://api.example.com" - the character sequence lines up even though
    the real host is an attacker-controlled subdomain of a different domain.
    """
    prefix = prefix.lower()
    if not normalized_url.startswith(prefix):
        return False
    prefix_host = urlparse(prefix).hostname
    return prefix_host is not None and prefix_host == host


def _host_matches(host: str, netloc: str, allowed: str) -> bool:
    allowed = allowed.lower().strip()
    if not allowed:
        return False
    if ":" in allowed:
        return netloc == allowed
    if allowed.startswith("*."):
        suffix = allowed[1:]
        return host.endswith(suffix) and host != allowed[2:]
    return host == allowed


def _check_body_size(*, json_body: Any, body: Any, max_chars: int) -> None:
    if max_chars <= 0 and (json_body is not None or body is not None):
        raise ValueError("request bodies are disabled for http.request")
    if json_body is not None:
        size = len(json.dumps(json_body, ensure_ascii=False, default=str))
    elif body is not None:
        size = len(str(body))
    else:
        size = 0
    if size > max_chars:
        raise ValueError(f"HTTP request body exceeds configured limit of {max_chars} characters")


def _apply_secret(
    target: str,
    value: str,
    *,
    headers: dict[str, str],
    query: dict[str, Any],
    json_body: Any,
) -> None:
    target = target.strip()
    if target.startswith("headers."):
        headers[target.removeprefix("headers.")] = value
        return
    if target.startswith("header."):
        headers[target.removeprefix("header.")] = value
        return
    if target.startswith("query."):
        query[target.removeprefix("query.")] = value
        return
    if target.startswith("json."):
        if json_body is None:
            raise ValueError("json secret target requires json_body")
        _set_nested_json_value(json_body, target.removeprefix("json."), value)
        return
    raise ValueError(f"unsupported secret injection target: {target}")


def _set_nested_json_value(payload: Any, dotted_path: str, value: str) -> None:
    if not isinstance(payload, dict):
        raise ValueError("json secret injection requires json_body to be an object")
    current = payload
    parts = [part for part in dotted_path.split(".") if part]
    if not parts:
        raise ValueError("json secret injection target cannot be empty")
    for part in parts[:-1]:
        child = current.setdefault(part, {})
        if not isinstance(child, dict):
            raise ValueError(f"json secret injection path is not an object: {part}")
        current = child
    current[parts[-1]] = value


def _terminal_output(output: dict[str, Any]) -> dict[str, Any]:
    return {
        "instance_id": "local-worker",
        "terminal_id": "http-request",
        "content": output.get("summary") or f"HTTP request returned {output.get('status_code')}",
        "command_id": None,
        "is_final": True,
        "exit_code": 0 if output.get("ok") else 1,
        "source": "http_request",
    }




def register(deps: RegistryDeps, definitions: Definitions, adapters: Adapters) -> None:
    settings = deps.settings
    allowlist = [*settings.adapters.http_request.allowed_hosts, *settings.adapters.http_request.allowed_url_prefixes]
    public_reads = settings.adapters.http_request.allow_public_reads
    enabled = (
        capability_enabled(settings, Capability.NETWORK_HTTP)
        and settings.adapters.http_request.enabled
        and (bool(allowlist) or public_reads)
    )
    definitions.append(
        ToolDefinition(
            name="http.request",
            group="web",
            provides=('api', 'rest', 'http', 'endpoint', 'webhook', 'json', 'request', 'call', 'service',),
            capability=Capability.NETWORK_HTTP,
            enabled=enabled,
            description=(
                "call allowlisted HTTP/REST APIs with optional secret injection; "
                + ("any public website for GET and HEAD; " if public_reads else "")
                + f"allowed targets: {', '.join(allowlist) or ('any public website (read only)' if public_reads else '<none configured>')}"
            ),
            operations=("request",),
            input_schema=HttpRequestInput,
            output_schema=HttpRequestOutput,
            operation_output_schemas=same_output_schema(("request",), HttpRequestOutput),
            default_operation="request",
            operation_egress=("request",),
            operation_content_trust={"request": UNTRUSTED_EXTERNAL},
            risk_resolver=_http_required_risk,
            approval_resolver=lambda value: bool(value.get("secret_refs")),
            examples=(
                {"operation": "request", "method": "GET", "url": "https://api.example.com/status"},
                {
                    "operation": "request",
                    "method": "GET",
                    "url": "https://api.example.com/user",
                    "secret_refs": {"headers.Authorization": {"ref": "example.token", "template": "Bearer {secret}"}},
                },
            ),
        )
    )
    if settings.adapters.http_request.enabled:
        adapters["http.request"] = HttpRequestAdapter(settings.adapters.http_request, settings.secrets)


def _http_required_risk(value: dict[str, Any]) -> RiskLevel:
    if value.get("secret_refs"):
        return RiskLevel.HIGH
    method = str(value.get("method") or "GET").upper()
    return RiskLevel.LOW if method in {"GET", "HEAD"} else RiskLevel.HIGH
