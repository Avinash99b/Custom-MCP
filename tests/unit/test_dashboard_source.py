"""Source-level assertions for the static dashboard.

The browser assets must stay CSP-compatible and must never parse server data as
HTML or persist credentials client-side. These checks are intentionally textual
so they run without a browser.
"""

from __future__ import annotations

import re
from pathlib import Path

STATIC_DIR = (
    Path(__file__).resolve().parents[2] / "src" / "custom_mcp" / "static"
)
APP_JS = STATIC_DIR / "app.js"
INDEX_HTML = STATIC_DIR / "index.html"

#: Substrings that would either violate the CSP or risk injecting server data.
BANNED_IN_SOURCE = (
    "innerHTML",
    "outerHTML",
    "insertAdjacentHTML",
    "document.write",
    "eval(",
    "new Function",
    "localStorage",
    "sessionStorage",
    "document.cookie",
)

#: Element ids the dashboard script depends on (and the integration test checks).
REQUIRED_IDS = (
    "app-header",
    "session-status",
    "logout",
    "refresh-plugins",
    "error-banner",
    "toast",
    "count-total",
    "count-connected",
    "count-not-connected",
    "count-problem",
    "count-attention",
    "attention",
    "import-file",
    "import-button",
    "plugin-grid",
    "empty-state",
    "detail-dialog",
    "detail-title",
    "detail-slug",
    "detail-close",
    "detail-manifest",
    "detail-status",
    "detail-load-state",
    "detail-auth-mode",
    "detail-endpoint",
    "detail-copy-endpoint",
    "detail-callback",
    "detail-copy-callback",
    "detail-multiplex",
    "detail-multiplex-error",
    "detail-tools",
    "detail-secrets",
    "detail-warnings",
    "detail-logs",
    "detail-refresh-logs",
    "detail-connect",
    "detail-sign-in",
    "detail-disconnect",
    "detail-reload",
    "detail-remove",
    "settings-section",
    "backup-warning",
    "backup-plugins",
    "backup-download",
    "backup-select-all",
    "backup-select-none",
    "restore-file",
    "restore-mode",
    "restore-slugs",
    "restore-button",
    "restore-results",
    "restore-summary",
    "restore-result-list",
    "connect-dialog",
    "connect-form",
    "connect-mode",
    "connect-account",
    "connect-key-field",
    "connect-key",
    "connect-info",
    "connect-submit",
    "connect-cancel",
)

_HANDLER_ATTR = re.compile(r"\son[a-z]+\s*=")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_app_js_has_no_banned_constructs() -> None:
    source = _read(APP_JS)
    for token in BANNED_IN_SOURCE:
        assert token not in source, f"app.js must not contain {token!r}"


def test_index_html_has_no_banned_constructs() -> None:
    source = _read(INDEX_HTML)
    for token in BANNED_IN_SOURCE:
        assert token not in source, f"index.html must not contain {token!r}"


def test_sources_have_no_absolute_urls() -> None:
    for path in (APP_JS, INDEX_HTML):
        source = _read(path)
        assert "http://" not in source, f"{path.name} must not use absolute URLs"
        assert "https://" not in source, f"{path.name} must not use absolute URLs"


def test_index_html_has_no_inline_script_or_style() -> None:
    source = _read(INDEX_HTML)
    assert "<script>" not in source
    assert "<style" not in source
    assert _HANDLER_ATTR.search(source) is None, "no inline event handler attributes"


def test_index_html_references_static_assets() -> None:
    source = _read(INDEX_HTML)
    assert '<script src="/static/app.js"' in source
    assert 'href="/static/styles.css"' in source


def test_index_html_declares_required_ids() -> None:
    source = _read(INDEX_HTML)
    for element_id in REQUIRED_IDS:
        assert f'id="{element_id}"' in source, f"missing element id {element_id!r}"


def test_app_js_is_strict_iife() -> None:
    source = _read(APP_JS)
    assert '"use strict";' in source
    assert "(function () {" in source


def test_app_js_uses_text_content_not_html() -> None:
    source = _read(APP_JS)
    assert "textContent" in source


def test_index_html_settings_has_plaintext_warning() -> None:
    source = _read(INDEX_HTML)
    assert "plaintext" in source.lower(), "backup warning must mention plaintext"
    assert (
        "Backup and restore are not available yet" not in source
    ), "the settings placeholder must be removed"


def test_app_js_drives_backup_and_restore_endpoints() -> None:
    source = _read(APP_JS)
    assert "/api/backup" in source
    assert "/api/restore" in source


def test_sign_in_handler_posts_empty_oauth_credentials_and_guards_redirect() -> None:
    source = _read(APP_JS)
    match = re.search(r"async function doSignIn\(\) \{(.*?)\n  \}\n", source, re.S)
    assert match is not None, "missing doSignIn handler"
    handler = match.group(1)
    assert re.search(
        r'JSON\.stringify\(\s*\{\s*mode:\s*"oauth",\s*credentials:\s*\{\s*\}\s*\}\s*\)',
        handler,
    ), "Sign In must post mode=oauth with empty credentials"
    assert r"/^https?:\/\//i" in handler, "redirect_url must be an absolute http(s) URL"
    assert "window.location.assign(redirectUrl)" in handler
    assert "routeSlug() === slug" in handler
    assert "currentSlug === slug" in handler
    assert "reportActionError(err)" in handler
    # The stale-route guard must run BEFORE any redirect navigation.
    assert handler.index("routeSlug() !== slug") < handler.index(
        "window.location.assign(redirectUrl)"
    ), "stale responses must not navigate the browser"
    assert 'status === "connected"' in handler, (
        "success toast must depend on the returned status"
    )


def test_sign_in_button_is_shown_only_for_oauth_plugins() -> None:
    source = _read(APP_JS)
    assert 'indexOf("oauth") !== -1' in source
    assert 'byId("detail-sign-in").hidden' in source or "signIn.hidden = !supportsOauth" in source
    assert "signIn.disabled = true" in source


def test_connect_dialog_reports_stored_oauth_credentials() -> None:
    source = _read(APP_JS)
    match = re.search(
        r"function openConnectDialog\(\) \{(.*?)\n  \}\n", source, re.S
    )
    assert match is not None, "missing openConnectDialog"
    body = match.group(1)
    assert "core.oauth_client_id" in body
    assert "lastDetail.secret_names" in body
    assert "connectInfo.textContent" in body
    assert "OAuth client credentials are already stored" in body
    assert "client id" in body and "secret" in body


def test_oauth_dialog_supports_reusing_another_accounts_credentials() -> None:
    source = _read(APP_JS)
    index = _read(INDEX_HTML)
    styles = _read(STATIC_DIR / "styles.css")
    assert 'id="connect-oauth-source"' in index
    assert "populateOAuthSourceOptions" in source
    assert "reuse_from" in source
    assert "core.oauth_client_id" in source
    assert "[hidden]" in styles and "display: none !important" in styles


def test_connect_dialog_can_target_a_specific_account() -> None:
    source = _read(APP_JS)
    index = _read(INDEX_HTML)
    assert 'id="connect-account"' in index
    assert "populateConnectAccountOptions" in source
    assert 'selectedAccountSelect.value' in source
    assert '/accounts/" +' in source or '"/accounts/"' in source


def test_detail_accounts_are_above_tools_and_facts() -> None:
    index = _read(INDEX_HTML)
    accounts = index.index('id="detail-accounts"')
    add_account = index.index('id="detail-add-account"')
    facts = index.index('class="facts"')
    tools = index.index('id="detail-tools"')
    logs = index.index('id="detail-logs"')
    error = index.index('id="detail-error"')
    assert error < accounts < facts < tools < logs
    assert error < add_account < tools


def test_detail_rendering_is_batched_cached_and_lazy() -> None:
    source = _read(APP_JS)
    assert "createDocumentFragment" in source, "batch inserts with DocumentFragment"
    assert "cachedRender" in source, "fingerprint detail sections to skip rebuilds"
    assert 'el("details"' in source and 'el("summary"' in source
    assert "toolSchemaNode" in source
    assert "schemaValue" in source
    # The pretty JSON schema text must only be built when the details element opens.
    tools_match = re.search(r"(function toolSchemaNode\(.*?\n  \}\n)", source, re.S)
    assert tools_match is not None, "missing toolSchemaNode"
    body = tools_match.group(1)
    assert "addEventListener(\"toggle\"" in body
    assert "JSON.stringify" not in body, "schema JSON must be serialized lazily"


def test_css_avoids_backdrop_blur_and_adds_containment() -> None:
    styles = _read(STATIC_DIR / "styles.css")
    assert "backdrop-filter" not in styles
    assert "content-visibility" in styles
    assert "contain-intrinsic-size" in styles
