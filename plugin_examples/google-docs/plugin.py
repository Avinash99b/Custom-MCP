"""Google Docs connector plugin (Google OAuth 2.0 authorization code + PKCE).

The host loads this module as the isolated package ``mcp_plugin_google_docs``
and resolves ``GoogleDocsPlugin`` from the manifest entry ``plugin:GoogleDocsPlugin``.
It advertises only ``oauth`` auth and reads/edits Google Docs documents with the
Google Docs API v1. Document listing/search uses the Google Drive v3 files list
with the read-only Drive scope.

The core drives the OAuth flow:

1. ``connect()`` reports ``oauth_required`` until a valid access token is stored.
2. ``get_oauth_sign_in_url(state)`` mints a PKCE ``code_verifier``, stores it in
   scoped data under ``pkce:{state}`` with a 600 second TTL, and returns the
   Google authorize URL carrying the S256 ``code_challenge``.
3. ``on_oauth_result(code, state)`` exchanges the code (plus verifier and the
   core-stored client secret) for tokens and stores the derived values in
   **secrets** under non-reserved names.
4. ``refresh()`` rotates the stored refresh token and reports ``connected``.

No token, verifier, code, or client secret is ever copied into a tool result, a
log line, or plugin data. Every upstream HTTP call goes through the single
module-level :func:`_http_request` helper so a test can monkeypatch one symbol.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import secrets as _secrets
import time
from typing import Any
from urllib.parse import urlencode

import requests

from mcp_plugin_sdk import (
    AuthMode,
    ConnectResult,
    MCPPlugin,
    PluginContext,
    Status,
    Tool,
    ToolResult,
)

#: Reserved scoped keys the core writes before calling ``on_oauth_credentials_set``.
CORE_OAUTH_CLIENT_ID = "core.oauth_client_id"
CORE_OAUTH_CLIENT_SECRET = "core.oauth_client_secret"

#: Non-reserved scoped secret keys holding the derived OAuth material.
ACCESS_TOKEN_KEY = "google_docs_access_token"
REFRESH_TOKEN_KEY = "google_docs_refresh_token"
EXPIRES_AT_KEY = "google_docs_expires_at"

#: Scoped data key prefix for the per-state PKCE verifier and its TTL.
PKCE_PREFIX = "pkce:"
PKCE_TTL_SECONDS = 600

#: Scoped data key recording what ``on_oauth_credentials_set`` observed.
CREDENTIALS_HOOK_KEY = "oauth_credentials_hook"

#: Scopes requested at sign-in. ``documents`` allows reading and editing Docs;
#: ``drive.readonly`` backs the document list/search tool.
DOCUMENTS_SCOPE = "https://www.googleapis.com/auth/documents"
DRIVE_READONLY_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
SCOPES = (DOCUMENTS_SCOPE, DRIVE_READONLY_SCOPE)

#: Environment variables overriding the Google endpoints (used by tests).
AUTHORIZE_URL_ENV = "CUSTOM_MCP_GOOGLE_DOCS_AUTHORIZE_URL"
TOKEN_URL_ENV = "CUSTOM_MCP_GOOGLE_DOCS_TOKEN_URL"
API_BASE_URL_ENV = "CUSTOM_MCP_GOOGLE_DOCS_API_BASE_URL"
DRIVE_BASE_URL_ENV = "CUSTOM_MCP_GOOGLE_DOCS_DRIVE_BASE_URL"

DEFAULT_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
DEFAULT_TOKEN_URL = "https://oauth2.googleapis.com/token"
DEFAULT_API_BASE_URL = "https://docs.googleapis.com"
DEFAULT_DRIVE_BASE_URL = "https://www.googleapis.com"

#: Short timeout so a stuck worker thread is bounded.
HTTP_TIMEOUT = 5.0

#: Page size bounds for ``list_documents``.
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100

#: Batch update request cap so one tool call cannot send an unbounded payload.
MAX_BATCH_REQUESTS = 100

#: PKCE verifier length (RFC 7636 allows 43-128 characters).
_VERIFIER_BYTES = 64

#: OAuth token-endpoint error code meaning the grant/refresh token is dead and
#: the owner must sign in again (other 4xx codes are client/config errors).
_REVOKED_REFRESH_ERRORS = frozenset({"invalid_grant"})

_NOT_FOUND = "not_found"
_AUTH_EXPIRED = "auth_expired"
_UPSTREAM_UNAVAILABLE = "upstream_unavailable"
_RATE_LIMITED = "rate_limited"
_INVALID_ARGUMENTS = "invalid_arguments"
_UPSTREAM_ERROR = "upstream_error"

#: Google Docs ids are opaque URL-safe tokens; anything else is refused so an
#: argument can never reshape the upstream URL path.
_DOCUMENT_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,256}")

#: Google Docs documents MIME type used by the Drive list query.
_GOOGLE_DOCS_MIME_TYPE = "application/vnd.google-apps.document"

#: Bound recursive text extraction so a pathological upstream tree cannot blow
#: the worker stack.
_MAX_EXTRACT_DEPTH = 10


def _authorize_url() -> str:
    """Return the Google authorize endpoint (environment overridable)."""
    return os.environ.get(AUTHORIZE_URL_ENV, DEFAULT_AUTHORIZE_URL)


def _token_url() -> str:
    """Return the Google token endpoint (environment overridable)."""
    return os.environ.get(TOKEN_URL_ENV, DEFAULT_TOKEN_URL)


def _api_base_url() -> str:
    """Return the Google Docs API base URL without a trailing slash."""
    return os.environ.get(API_BASE_URL_ENV, DEFAULT_API_BASE_URL).rstrip("/")


def _drive_base_url() -> str:
    """Return the Google Drive API base URL without a trailing slash."""
    return os.environ.get(DRIVE_BASE_URL_ENV, DEFAULT_DRIVE_BASE_URL).rstrip("/")


def _http_request(
    method: str,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    data: dict[str, str] | None = None,
    json: Any = None,
    headers: dict[str, str] | None = None,
    timeout: float = HTTP_TIMEOUT,
) -> requests.Response:
    """Perform one upstream HTTP call.

    Every network call in this plugin funnels through this single helper so a
    test can monkeypatch it without touching ``requests`` itself.
    """
    return requests.request(
        method,
        url,
        params=params,
        data=data,
        json=json,
        headers=headers,
        timeout=timeout,
    )


def _code_challenge(verifier: str) -> str:
    """Return the RFC 7636 S256 challenge for ``verifier`` (unpadded base64url)."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _extract_document_text(document: dict[str, Any]) -> str:
    """Return the plain text of a Docs API document body, tables included."""
    body = document.get("body")
    if not isinstance(body, dict):
        return ""
    parts: list[str] = []
    _collect_content(body.get("content"), parts, 0)
    return "".join(parts)


def _collect_content(content: Any, parts: list[str], depth: int) -> None:
    if depth > _MAX_EXTRACT_DEPTH or not isinstance(content, list):
        return
    for element in content:
        if not isinstance(element, dict):
            continue
        paragraph = element.get("paragraph")
        if isinstance(paragraph, dict):
            elements = paragraph.get("elements")
            if isinstance(elements, list):
                for item in elements:
                    if not isinstance(item, dict):
                        continue
                    text_run = item.get("textRun")
                    if isinstance(text_run, dict):
                        text = text_run.get("content")
                        if isinstance(text, str):
                            parts.append(text)
        table = element.get("table")
        if isinstance(table, dict):
            rows = table.get("rows")
            if isinstance(rows, list):
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    cells = row.get("tableCells")
                    if isinstance(cells, list):
                        for cell in cells:
                            if isinstance(cell, dict):
                                _collect_content(cell.get("content"), parts, depth + 1)
        toc = element.get("tableOfContents")
        if isinstance(toc, dict):
            _collect_content(toc.get("content"), parts, depth + 1)


def _document_end_index(document: dict[str, Any]) -> int:
    """Return the insert index that appends at the end of the document body."""
    body = document.get("body")
    if not isinstance(body, dict):
        return 1
    content = body.get("content")
    if not isinstance(content, list):
        return 1
    end_indexes: list[int] = []
    for element in content:
        if not isinstance(element, dict):
            continue
        end_index = element.get("endIndex")
        if isinstance(end_index, int) and not isinstance(end_index, bool) and end_index > 1:
            end_indexes.append(end_index)
    if not end_indexes:
        return 1
    # Every structural element's endIndex is exclusive; inserting one position
    # earlier places text before the final section/paragraph newline.
    return max(1, max(end_indexes) - 1)


def _escape_drive_query_term(value: str) -> str:
    """Escape a Drive query string literal for single-quoted ``contains``."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


# --- JSON Schemas (a fresh object per call, never a shared nested dict) ------


def _empty_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {},
        "required": [],
        "additionalProperties": False,
    }


def _document_id_property(description: str = "Google Docs document id.") -> dict[str, Any]:
    return {
        "type": "string",
        "minLength": 1,
        "maxLength": 256,
        "pattern": "^[A-Za-z0-9_-]{1,256}$",
        "description": description,
    }


def _list_documents_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "maxLength": 256,
                "description": "Optional document name substring to search for.",
            },
            "pageSize": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_PAGE_SIZE,
                "default": DEFAULT_PAGE_SIZE,
                "description": f"Maximum documents to return (capped at {MAX_PAGE_SIZE}).",
            },
            "pageToken": {
                "type": "string",
                "minLength": 1,
                "maxLength": 2048,
                "description": "Optional nextPageToken from a previous list_documents call.",
            },
        },
        "required": [],
        "additionalProperties": False,
    }


def _get_document_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "documentId": _document_id_property(),
        },
        "required": ["documentId"],
        "additionalProperties": False,
    }


def _create_document_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "title": {
                "type": "string",
                "minLength": 1,
                "maxLength": 500,
                "description": "Title for the new document.",
            },
        },
        "required": ["title"],
        "additionalProperties": False,
    }


def _append_text_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "documentId": _document_id_property(),
            "text": {
                "type": "string",
                "minLength": 1,
                "description": "Text to append at the end of the document body.",
            },
        },
        "required": ["documentId", "text"],
        "additionalProperties": False,
    }


def _insert_text_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "documentId": _document_id_property(),
            "index": {
                "type": "integer",
                "minimum": 1,
                "description": "1-based character index where the text is inserted.",
            },
            "text": {
                "type": "string",
                "minLength": 1,
                "description": "Text to insert at the index.",
            },
        },
        "required": ["documentId", "index", "text"],
        "additionalProperties": False,
    }


def _replace_text_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "documentId": _document_id_property(),
            "search": {
                "type": "string",
                "minLength": 1,
                "description": "Text to search for across the document.",
            },
            "replace": {
                "type": "string",
                "description": "Replacement text (may be empty to delete matches).",
            },
            "matchCase": {
                "type": "boolean",
                "default": True,
                "description": "Whether the search is case-sensitive.",
            },
        },
        "required": ["documentId", "search", "replace"],
        "additionalProperties": False,
    }


def _delete_range_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "documentId": _document_id_property(),
            "startIndex": {
                "type": "integer",
                "minimum": 1,
                "description": "Start index of the range to delete (inclusive).",
            },
            "endIndex": {
                "type": "integer",
                "minimum": 2,
                "description": "End index of the range to delete (exclusive).",
            },
        },
        "required": ["documentId", "startIndex", "endIndex"],
        "additionalProperties": False,
    }


def _batch_update_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "documentId": _document_id_property(),
            "requests": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_BATCH_REQUESTS,
                "items": {"type": "object"},
                "description": (
                    "Raw Google Docs API batchUpdate request objects, e.g. "
                    "[{\"insertText\": {\"location\": {\"index\": 1}, \"text\": \"Hi\"}}]."
                ),
            },
        },
        "required": ["documentId", "requests"],
        "additionalProperties": False,
    }


class GoogleDocsPlugin(MCPPlugin):
    """A Google Docs read/edit connector backed by a stored OAuth access token."""

    def __init__(self, ctx: PluginContext) -> None:
        super().__init__(ctx)
        self._statuses: dict[str, Status] = {}

    # --- required methods ---------------------------------------------------

    def auth_methods(self) -> list[AuthMode]:
        return [AuthMode.OAUTH]

    def list_tools(self) -> list[Tool]:
        return [
            Tool(
                name="whoami",
                description=(
                    "Report the auth mode and whether a token is present. Never "
                    "returns any part of a token."
                ),
                input_schema=_empty_schema(),
            ),
            Tool(
                name="list_documents",
                description=(
                    "List or search Google Docs documents (id, name, modified time, link, owners)."
                ),
                input_schema=_list_documents_schema(),
            ),
            Tool(
                name="get_document",
                description=(
                    "Fetch a Google Docs document by id, including its full API structure and "
                    "extracted plain text."
                ),
                input_schema=_get_document_schema(),
            ),
            Tool(
                name="create_document",
                description="Create a new Google Docs document with the given title.",
                input_schema=_create_document_schema(),
            ),
            Tool(
                name="append_text",
                description="Append text to the end of a document's body.",
                input_schema=_append_text_schema(),
            ),
            Tool(
                name="insert_text",
                description="Insert text at a specific 1-based character index in a document.",
                input_schema=_insert_text_schema(),
            ),
            Tool(
                name="replace_text",
                description="Replace every occurrence of a search string in a document.",
                input_schema=_replace_text_schema(),
            ),
            Tool(
                name="delete_range",
                description=(
                    "DESTRUCTIVE: permanently delete a content range from a document. "
                    "This cannot be undone."
                ),
                input_schema=_delete_range_schema(),
            ),
            Tool(
                name="batch_update",
                description=(
                    "DESTRUCTIVE: apply raw Google Docs API batchUpdate requests to a document. "
                    "Can insert, format, replace or delete content and cannot be undone."
                ),
                input_schema=_batch_update_schema(),
            ),
        ]

    def connect(self) -> ConnectResult:
        if self._has_valid_token():
            self._statuses[self.ctx.account_id] = Status.CONNECTED
            return ConnectResult(
                status=Status.CONNECTED,
                message="Connected with the stored Google token.",
            )
        if self._refresh_token() is not None:
            status, reason = self._refresh_outcome()
            if status is Status.CONNECTED:
                return ConnectResult(
                    status=Status.CONNECTED,
                    message="Refreshed the stored Google token.",
                )
            if reason == "transient":
                # Transient token-endpoint failure: report auth_expired so the
                # health scheduler keeps retrying the refresh instead of hiding
                # the plugin behind a non-probed oauth_required state.
                self._statuses[self.ctx.account_id] = Status.AUTH_EXPIRED
                return ConnectResult(
                    status=Status.AUTH_EXPIRED,
                    message="The Google token endpoint is unavailable.",
                )
            if reason == "client_error":
                # Re-signing in cannot fix a bad OAuth client configuration.
                self._statuses[self.ctx.account_id] = Status.ERROR
                return ConnectResult(
                    status=Status.ERROR,
                    message="Google rejected the OAuth client configuration.",
                )
            # ``invalid_grant``: stale tokens were cleared; sign in again.
        self._statuses[self.ctx.account_id] = Status.OAUTH_REQUIRED
        return ConnectResult(
            status=Status.OAUTH_REQUIRED, message="Google OAuth sign-in required."
        )

    def ping(self) -> Status:
        if self._has_valid_token():
            self._statuses[self.ctx.account_id] = Status.CONNECTED
            return Status.CONNECTED
        if self._refresh_token() is not None:
            self._statuses[self.ctx.account_id] = Status.AUTH_EXPIRED
            return Status.AUTH_EXPIRED
        self._statuses[self.ctx.account_id] = Status.NOT_CONNECTED
        return Status.NOT_CONNECTED

    def invoke_tool(self, name: str, args: dict[str, Any]) -> ToolResult:
        if name == "whoami":
            return self._whoami_result()
        if name == "list_documents":
            return self._list_documents_result(args)
        if name == "get_document":
            return self._get_document_result(args)
        if name == "create_document":
            return self._create_document_result(args)
        if name == "append_text":
            return self._append_text_result(args)
        if name == "insert_text":
            return self._insert_text_result(args)
        if name == "replace_text":
            return self._replace_text_result(args)
        if name == "delete_range":
            return self._delete_range_result(args)
        if name == "batch_update":
            return self._batch_update_result(args)
        return ToolResult.failure(_NOT_FOUND, f"Unknown tool: {name}")

    # --- optional hooks -----------------------------------------------------

    def on_oauth_credentials_set(
        self, client_id: str, client_secret: str | None
    ) -> None:
        """Record what the core stored before this hook ran.

        Neither the client id nor the secret is copied into the record; only
        presence/matching booleans are kept.
        """
        stored = self.ctx.secrets.get(CORE_OAUTH_CLIENT_ID)
        self.ctx.storage.set(
            CREDENTIALS_HOOK_KEY,
            {
                "stored": stored is not None,
                "matched": stored == client_id,
                "has_secret": client_secret is not None,
            },
        )

    def get_oauth_sign_in_url(self, state: str) -> str:
        """Mint a PKCE verifier for ``state`` and return the authorize URL."""
        verifier = _secrets.token_urlsafe(_VERIFIER_BYTES)
        self.ctx.storage.set(f"{PKCE_PREFIX}{state}", verifier, ttl=PKCE_TTL_SECONDS)
        params = {
            "response_type": "code",
            "client_id": self._client_id() or "",
            "redirect_uri": self.ctx.callback_url,
            "state": state,
            "scope": " ".join(SCOPES),
            "code_challenge": _code_challenge(verifier),
            "code_challenge_method": "S256",
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "true",
        }
        return f"{_authorize_url()}?{urlencode(params)}"

    def on_oauth_result(self, code: str, state: str) -> ConnectResult:
        """Exchange the authorization code (plus verifier) for tokens."""
        verifier = self._pkce_verifier(state)
        if verifier is None:
            return ConnectResult(
                status=Status.AUTH_EXPIRED,
                message="The Google sign-in expired or was not started.",
            )

        payload = {
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": self.ctx.callback_url,
            "client_id": self._client_id() or "",
        }
        client_secret = self._client_secret()
        if client_secret is not None:
            payload["client_secret"] = client_secret

        try:
            response = _http_request(
                "POST",
                _token_url(),
                data=payload,
                headers={"Accept": "application/json"},
                timeout=HTTP_TIMEOUT,
            )
            status_code = int(response.status_code)
        except requests.RequestException:
            return ConnectResult(
                status=Status.ERROR, message="The Google token endpoint is unavailable."
            )

        self._delete_pkce(state)
        if not 200 <= status_code < 300:
            if status_code in (400, 401, 403):
                return ConnectResult(
                    status=Status.AUTH_EXPIRED,
                    message="Google rejected the authorization code.",
                )
            return ConnectResult(
                status=Status.ERROR,
                message=f"Google returned an unexpected status ({status_code}).",
            )

        body = _decode_payload(response)
        if body is None or not _valid_token(body.get("access_token")):
            return ConnectResult(
                status=Status.ERROR,
                message="Google returned an invalid token response.",
            )

        self._apply_token_payload(body, rotated=False)
        self._statuses[self.ctx.account_id] = Status.CONNECTED
        return ConnectResult(
            status=Status.CONNECTED, message="Connected with the Google OAuth token."
        )

    def refresh(self) -> Status:
        """Rotate the stored refresh token, or report an expired auth.

        Only an explicit ``invalid_grant`` clears the dead tokens and reports
        ``auth_expired`` (the owner must sign in again). A rejected client
        configuration or a transient endpoint failure reports ``error`` so the
        caller does not mislabel it as a revoked grant.
        """
        status, _reason = self._refresh_outcome()
        return status

    def _refresh_outcome(self) -> tuple[Status, str]:
        """Attempt a refresh, returning ``(status, reason)`` for connect()."""
        refresh_token = self._refresh_token()
        if refresh_token is None:
            self._statuses[self.ctx.account_id] = Status.AUTH_EXPIRED
            return Status.AUTH_EXPIRED, "invalid_grant"

        payload = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": self._client_id() or "",
        }
        client_secret = self._client_secret()
        if client_secret is not None:
            payload["client_secret"] = client_secret

        try:
            response = _http_request(
                "POST",
                _token_url(),
                data=payload,
                headers={"Accept": "application/json"},
                timeout=HTTP_TIMEOUT,
            )
            status_code = int(response.status_code)
        except requests.RequestException:
            self._statuses[self.ctx.account_id] = Status.ERROR
            return Status.ERROR, "transient"

        body = _decode_payload(response)
        if not 200 <= status_code < 300:
            error_code = _token_error_code(body)
            if status_code in (400, 401, 403):
                if error_code in _REVOKED_REFRESH_ERRORS:
                    self._clear_tokens()
                    self._statuses[self.ctx.account_id] = Status.AUTH_EXPIRED
                    return Status.AUTH_EXPIRED, "invalid_grant"
                self._statuses[self.ctx.account_id] = Status.ERROR
                return Status.ERROR, "client_error"
            # 429 / 5xx: transient.
            self._statuses[self.ctx.account_id] = Status.ERROR
            return Status.ERROR, "transient"

        if body is None or not _valid_token(body.get("access_token")):
            self._statuses[self.ctx.account_id] = Status.ERROR
            return Status.ERROR, "transient"

        self._apply_token_payload(body, rotated=True)
        self._statuses[self.ctx.account_id] = Status.CONNECTED
        return Status.CONNECTED, "connected"

    def _clear_tokens(self) -> None:
        for key in (ACCESS_TOKEN_KEY, REFRESH_TOKEN_KEY, EXPIRES_AT_KEY):
            self.ctx.secrets.delete(key)

    def on_disconnect(self) -> None:
        """Drop derived token material so a reconnect needs a fresh sign-in."""
        self._clear_tokens()
        self._statuses[self.ctx.account_id] = Status.NOT_CONNECTED

    # --- stored credential helpers -----------------------------------------

    def _access_token(self) -> str | None:
        return _secret_string(self.ctx.secrets.get(ACCESS_TOKEN_KEY))

    def _refresh_token(self) -> str | None:
        return _secret_string(self.ctx.secrets.get(REFRESH_TOKEN_KEY))

    def _client_id(self) -> str | None:
        return _secret_string(self.ctx.secrets.get(CORE_OAUTH_CLIENT_ID))

    def _client_secret(self) -> str | None:
        return _secret_string(self.ctx.secrets.get(CORE_OAUTH_CLIENT_SECRET))

    def _has_valid_token(self) -> bool:
        return self._access_token() is not None and not self._is_expired()

    def _is_expired(self) -> bool:
        expires_at = self.ctx.secrets.get(EXPIRES_AT_KEY)
        if isinstance(expires_at, (int, float)) and not isinstance(expires_at, bool):
            return float(expires_at) <= time.time()
        return False

    def _pkce_verifier(self, state: str) -> str | None:
        return _secret_string(self.ctx.storage.get(f"{PKCE_PREFIX}{state}"))

    def _delete_pkce(self, state: str) -> None:
        self.ctx.storage.delete(f"{PKCE_PREFIX}{state}")

    def _apply_token_payload(self, payload: dict[str, Any], *, rotated: bool) -> None:
        """Persist derived token material without ever logging it.

        During a rotation the new refresh token is written first so the
        long-lived credential is never left stale relative to the access token.
        """
        access = payload.get("access_token")
        refresh = payload.get("refresh_token")
        if rotated:
            if _valid_token(refresh):
                self.ctx.secrets.set(REFRESH_TOKEN_KEY, refresh)
            if _valid_token(access):
                self.ctx.secrets.set(ACCESS_TOKEN_KEY, access)
        else:
            if _valid_token(access):
                self.ctx.secrets.set(ACCESS_TOKEN_KEY, access)
            if _valid_token(refresh):
                self.ctx.secrets.set(REFRESH_TOKEN_KEY, refresh)

        expires_in = payload.get("expires_in")
        if isinstance(expires_in, (int, float)) and not isinstance(expires_in, bool):
            self.ctx.secrets.set(EXPIRES_AT_KEY, time.time() + float(expires_in))

    # --- Google API plumbing ------------------------------------------------

    def _api_call(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, ToolResult | None]:
        """Call a Google API endpoint; return ``(body, None)`` or ``(None, failure)``."""
        access = self._access_token()
        if access is None:
            return None, ToolResult.failure(
                _AUTH_EXPIRED, "No Google access token is stored."
            )

        try:
            response = _http_request(
                method,
                url,
                params=params,
                json=json_body,
                headers={
                    "Authorization": f"Bearer {access}",
                    "Accept": "application/json",
                },
                timeout=HTTP_TIMEOUT,
            )
            status_code = int(response.status_code)
        except requests.RequestException:
            return None, ToolResult.failure(
                _UPSTREAM_UNAVAILABLE, "The Google API is unavailable.", retryable=True
            )

        if 200 <= status_code < 300:
            body = _decode_payload(response)
            if body is None:
                return None, ToolResult.failure(
                    _UPSTREAM_UNAVAILABLE,
                    "The Google API returned an invalid response.",
                    retryable=True,
                )
            return body, None
        return None, _map_status(status_code)

    def _docs_call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, ToolResult | None]:
        return self._api_call(
            method,
            f"{_api_base_url()}{path}",
            params=params,
            json_body=json_body,
        )

    def _drive_call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, ToolResult | None]:
        return self._api_call(
            method,
            f"{_drive_base_url()}{path}",
            params=params,
        )

    # --- tool results -------------------------------------------------------

    def _whoami_result(self) -> ToolResult:
        access = self._access_token()
        return ToolResult.success(
            {
                "mode": AuthMode.OAUTH.value,
                "connected": self._has_valid_token(),
                "token_present": access is not None,
                "refreshable": self._refresh_token() is not None,
            }
        )

    def _list_documents_result(self, args: dict[str, Any]) -> ToolResult:
        query = _optional_arg_str(args, "query")
        page_size = _bounded_page_size(args)
        page_token = _optional_arg_str(args, "pageToken")
        drive_query = f"mimeType='{_GOOGLE_DOCS_MIME_TYPE}' and trashed=false"
        if query is not None:
            drive_query = (
                f"{drive_query} and name contains '{_escape_drive_query_term(query)}'"
            )

        params: dict[str, Any] = {
            "q": drive_query,
            "pageSize": page_size,
            "fields": (
                "nextPageToken, "
                "files(id, name, modifiedTime, webViewLink, owners(displayName))"
            ),
            "orderBy": "modifiedTime desc",
        }
        if page_token is not None:
            params["pageToken"] = page_token

        body, failure = self._drive_call("GET", "/drive/v3/files", params=params)
        if failure is not None:
            return failure
        assert body is not None

        documents: list[dict[str, Any]] = []
        raw = body.get("files")
        if isinstance(raw, list):
            for item in raw:
                if not isinstance(item, dict):
                    continue
                documents.append(
                    {
                        "id": item.get("id"),
                        "name": item.get("name"),
                        "modifiedTime": item.get("modifiedTime"),
                        "webViewLink": item.get("webViewLink"),
                        "owners": _owner_names(item.get("owners")),
                    }
                )
        result: dict[str, Any] = {"documents": documents}
        next_page = body.get("nextPageToken")
        if isinstance(next_page, str):
            result["nextPageToken"] = next_page
        return ToolResult.success(result)

    def _get_document_result(self, args: dict[str, Any]) -> ToolResult:
        document_id, failure = _document_id_arg(args)
        if failure is not None:
            return failure
        assert document_id is not None

        body, failure = self._docs_call("GET", f"/v1/documents/{document_id}")
        if failure is not None:
            return failure
        assert body is not None

        payload = dict(body)
        payload["text"] = _extract_document_text(body)
        return ToolResult.success(payload)

    def _create_document_result(self, args: dict[str, Any]) -> ToolResult:
        title = _arg_str(args, "title")
        if title is None:
            return ToolResult.failure(
                _INVALID_ARGUMENTS, "A non-empty 'title' argument is required."
            )

        body, failure = self._docs_call(
            "POST", "/v1/documents", json_body={"title": title}
        )
        if failure is not None:
            return failure
        assert body is not None
        return ToolResult.success(
            {
                "documentId": body.get("documentId"),
                "title": body.get("title"),
                "revisionId": body.get("revisionId"),
            }
        )

    def _append_text_result(self, args: dict[str, Any]) -> ToolResult:
        document_id, failure = _document_id_arg(args)
        if failure is not None:
            return failure
        assert document_id is not None
        text = _arg_str(args, "text")
        if text is None:
            return ToolResult.failure(
                _INVALID_ARGUMENTS, "A non-empty 'text' argument is required."
            )

        document, failure = self._docs_call("GET", f"/v1/documents/{document_id}")
        if failure is not None:
            return failure
        assert document is not None
        index = _document_end_index(document)

        return self._run_batch_update(
            document_id,
            [{"insertText": {"location": {"index": index}, "text": text}}],
            extra={"index": index},
        )

    def _insert_text_result(self, args: dict[str, Any]) -> ToolResult:
        document_id, failure = _document_id_arg(args)
        if failure is not None:
            return failure
        assert document_id is not None
        index = args.get("index")
        if isinstance(index, bool) or not isinstance(index, int) or index < 1:
            return ToolResult.failure(
                _INVALID_ARGUMENTS, "'index' must be an integer of at least 1."
            )
        text = _arg_str(args, "text")
        if text is None:
            return ToolResult.failure(
                _INVALID_ARGUMENTS, "A non-empty 'text' argument is required."
            )

        return self._run_batch_update(
            document_id,
            [{"insertText": {"location": {"index": index}, "text": text}}],
            extra={"index": index},
        )

    def _replace_text_result(self, args: dict[str, Any]) -> ToolResult:
        document_id, failure = _document_id_arg(args)
        if failure is not None:
            return failure
        assert document_id is not None
        search = _arg_str(args, "search")
        if search is None:
            return ToolResult.failure(
                _INVALID_ARGUMENTS, "A non-empty 'search' argument is required."
            )
        replace = args.get("replace")
        if not isinstance(replace, str):
            return ToolResult.failure(
                _INVALID_ARGUMENTS, "'replace' must be a string."
            )
        match_case = args.get("matchCase", True)
        if not isinstance(match_case, bool):
            return ToolResult.failure(
                _INVALID_ARGUMENTS, "'matchCase' must be a boolean."
            )

        request = {
            "replaceAllText": {
                "containsText": {"text": search, "matchCase": match_case},
                "replaceText": replace,
            }
        }
        result = self._run_batch_update(document_id, [request])
        if not result.ok or result.result is None:
            return result
        result.result["occurrencesChanged"] = _occurrences_changed(
            result.result.get("replies")
        )
        return result

    def _delete_range_result(self, args: dict[str, Any]) -> ToolResult:
        document_id, failure = _document_id_arg(args)
        if failure is not None:
            return failure
        assert document_id is not None
        start_index = args.get("startIndex")
        end_index = args.get("endIndex")
        if (
            isinstance(start_index, bool)
            or not isinstance(start_index, int)
            or start_index < 1
        ):
            return ToolResult.failure(
                _INVALID_ARGUMENTS, "'startIndex' must be an integer of at least 1."
            )
        if (
            isinstance(end_index, bool)
            or not isinstance(end_index, int)
            or end_index < 2
            or end_index <= start_index
        ):
            return ToolResult.failure(
                _INVALID_ARGUMENTS,
                "'endIndex' must be an integer greater than 'startIndex'.",
            )

        request = {
            "deleteContentRange": {
                "range": {"startIndex": start_index, "endIndex": end_index}
            }
        }
        return self._run_batch_update(document_id, [request])

    def _batch_update_result(self, args: dict[str, Any]) -> ToolResult:
        document_id, failure = _document_id_arg(args)
        if failure is not None:
            return failure
        assert document_id is not None
        raw_requests = args.get("requests")
        if (
            not isinstance(raw_requests, list)
            or not raw_requests
            or len(raw_requests) > MAX_BATCH_REQUESTS
        ):
            return ToolResult.failure(
                _INVALID_ARGUMENTS,
                f"'requests' must be a non-empty array of at most {MAX_BATCH_REQUESTS} objects.",
            )
        if any(not isinstance(item, dict) or not item for item in raw_requests):
            return ToolResult.failure(
                _INVALID_ARGUMENTS,
                "Every item in 'requests' must be a non-empty object.",
            )
        requests = [dict(item) for item in raw_requests]
        return self._run_batch_update(document_id, requests)

    def _run_batch_update(
        self,
        document_id: str,
        requests: list[dict[str, Any]],
        *,
        extra: dict[str, Any] | None = None,
    ) -> ToolResult:
        body, failure = self._docs_call(
            "POST",
            f"/v1/documents/{document_id}:batchUpdate",
            json_body={"requests": requests},
        )
        if failure is not None:
            return failure
        assert body is not None
        replies = body.get("replies")
        result: dict[str, Any] = {
            "documentId": body.get("documentId", document_id),
            "replies": replies if isinstance(replies, list) else [],
        }
        if extra:
            result.update(extra)
        return ToolResult.success(result)


def _map_status(status_code: int) -> ToolResult:
    """Map an upstream HTTP status to the structured failure contract."""
    if status_code in (401, 403):
        return ToolResult.failure(
            _AUTH_EXPIRED, "Google rejected the access token. Sign in again."
        )
    if status_code == 404:
        return ToolResult.failure(
            _NOT_FOUND, "The requested Google Docs resource was not found."
        )
    if status_code == 429:
        return ToolResult.failure(
            _RATE_LIMITED, "The Google API rate limit was hit.", retryable=True
        )
    if status_code >= 500:
        return ToolResult.failure(
            _UPSTREAM_UNAVAILABLE, "The Google API is unavailable.", retryable=True
        )
    return ToolResult.failure(
        _UPSTREAM_ERROR, f"The Google API returned an unexpected status ({status_code})."
    )


def _document_id_arg(args: dict[str, Any]) -> tuple[str | None, ToolResult | None]:
    document_id = _arg_str(args, "documentId")
    if document_id is None:
        return None, ToolResult.failure(
            _INVALID_ARGUMENTS, "A non-empty 'documentId' argument is required."
        )
    if _DOCUMENT_ID_PATTERN.fullmatch(document_id) is None:
        return None, ToolResult.failure(
            _INVALID_ARGUMENTS,
            "'documentId' must be a Google Docs id (letters, digits, '-' or '_').",
        )
    return document_id, None


def _bounded_page_size(args: dict[str, Any]) -> int:
    """Return a sane, bounded page size for ``list_documents``."""
    value = args.get("pageSize", DEFAULT_PAGE_SIZE)
    if isinstance(value, bool) or not isinstance(value, int):
        return DEFAULT_PAGE_SIZE
    return max(1, min(value, MAX_PAGE_SIZE))


def _owner_names(owners: Any) -> list[str]:
    names: list[str] = []
    if isinstance(owners, list):
        for owner in owners:
            if isinstance(owner, dict):
                name = owner.get("displayName")
                if isinstance(name, str) and name:
                    names.append(name)
    return names


def _occurrences_changed(replies: Any) -> int:
    if not isinstance(replies, list) or not replies:
        return 0
    first = replies[0]
    if not isinstance(first, dict):
        return 0
    replace_reply = first.get("replaceAllText")
    if not isinstance(replace_reply, dict):
        return 0
    count = replace_reply.get("occurrencesChanged")
    if isinstance(count, int) and not isinstance(count, bool):
        return count
    return 0


def _arg_str(args: dict[str, Any], key: str) -> str | None:
    """Return a non-blank string argument, or ``None``."""
    value = args.get(key)
    if isinstance(value, str) and value.strip():
        return value
    return None


def _optional_arg_str(args: dict[str, Any], key: str) -> str | None:
    """Return an optional non-blank string argument, or ``None``."""
    value = args.get(key)
    if value is None:
        return None
    if isinstance(value, str) and value.strip():
        return value
    return None


def _secret_string(value: Any) -> str | None:
    """Return a non-empty string value, or ``None`` for anything else."""
    if isinstance(value, str) and value:
        return value
    return None


def _valid_token(value: Any) -> bool:
    """Whether ``value`` looks like a usable non-empty token string."""
    return isinstance(value, str) and bool(value)


def _token_error_code(body: Any) -> str:
    """Return the OAuth ``error`` code from a token error body, lower-cased."""
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, str):
            return error.strip().lower()
    return ""


def _decode_payload(response: requests.Response) -> dict[str, Any] | None:
    """Return a JSON object body, or ``None`` when it is missing/malformed."""
    try:
        payload = response.json()
    except ValueError:
        return None
    if isinstance(payload, dict):
        return payload
    return None
