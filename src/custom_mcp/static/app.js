"use strict";

// Custom MCP dashboard.
//
// Renders server data exclusively with DOM APIs and textContent so nothing the
// server returns is ever parsed as HTML. The page runs under the enforced CSP
// (`default-src 'self'; frame-ancestors 'none'`), so it uses no inline scripts,
// no inline styles, no inline event handlers, no external origins and no
// `eval`. The session secret and any plugin credentials are never written to
// browser storage APIs or persisted cookies.
(function () {
  var STATUS_LABELS = {
    connected: "Connected",
    not_connected: "Not connected",
    oauth_required: "OAuth required",
    auth_expired: "Auth expired",
    error: "Error",
  };
  var LOAD_LABELS = {
    loading: "Loading",
    loaded: "Loaded",
    load_failed: "Load failed",
    unloading: "Unloading",
  };

  var lastDetail = null;
  var currentSlug = null;
  var connectSlug = null;
  var connectAccountId = "default";
  var connectRequestedAccount = null;
  var connectDialogToken = null;
  var accountEditSlug = null;
  var accountEditId = null;
  var accountDialogToken = null;
  var toastTimer = null;
  var renderTokens = {};
  var lastPlugins = [];
  var backupSelection = {};
  var detailCache = {};
  var examplesSelection = {};
  var lastExamples = null;
  var examplesInstallBusy = false;
  var repoSettingsToken = null;
  var repoSettingsBusy = false;

  // Every asynchronous render gets a token; a response only renders when it is
  // still the newest request of its kind *and* (for plugin views) the route still
  // names the same slug. This prevents a slow, stale detail response from
  // overwriting the view or the lifecycle-action target after navigation.
  function nextToken(name) {
    var next = (renderTokens[name] || 0) + 1;
    renderTokens[name] = next;
    return next;
  }

  function tokenIsCurrent(name, token) {
    return renderTokens[name] === token;
  }

  function routeSlug() {
    var match = currentPath().match(/^\/plugins\/([^/]+)$/);
    return match ? safeDecode(match[1]) : null;
  }

  function byId(id) {
    return document.getElementById(id);
  }

  // --- DOM helpers (no HTML parsing, ever) --------------------------------

  function append(node, children) {
    if (children === undefined || children === null || children === false) {
      return;
    }
    var list = Array.isArray(children) ? children : [children];
    for (var i = 0; i < list.length; i += 1) {
      var child = list[i];
      if (child === undefined || child === null || child === false) {
        continue;
      }
      if (typeof child === "string" || typeof child === "number") {
        node.appendChild(document.createTextNode(String(child)));
      } else {
        node.appendChild(child);
      }
    }
  }

  function el(tag, props, children) {
    var node = document.createElement(tag);
    if (props) {
      var keys = Object.keys(props);
      for (var i = 0; i < keys.length; i += 1) {
        var key = keys[i];
        var value = props[key];
        if (value === undefined || value === null) {
          continue;
        }
        if (key === "text") {
          node.textContent = String(value);
        } else if (key === "class") {
          node.className = String(value);
        } else if (key === "value") {
          node.value = value;
        } else if (key === "on") {
          var events = Object.keys(value);
          for (var j = 0; j < events.length; j += 1) {
            node.addEventListener(events[j], value[events[j]]);
          }
        } else {
          node.setAttribute(key, String(value));
        }
      }
    }
    append(node, children);
    return node;
  }

  function clear(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function fragment() {
    return document.createDocumentFragment();
  }

  function fingerprint(value) {
    try {
      var serialized = JSON.stringify(value === undefined ? null : value);
      return typeof serialized === "string" ? serialized : null;
    } catch (err) {
      return null;
    }
  }

  // Rebuild a detail section only when its data actually changed. Fingerprints
  // are reset on route changes/loading so stale nodes never leak across plugins.
  function cachedRender(key, value, render) {
    var print = fingerprint(value);
    if (print !== null && detailCache[key] === print) {
      return false;
    }
    render();
    detailCache[key] = print;
    return true;
  }

  function resetDetailCache() {
    detailCache = {};
  }

  function setHidden(id, hidden) {
    var node = byId(id);
    if (node) {
      node.hidden = hidden;
    }
  }

  // Temporarily mark a button busy while a user-initiated request runs.
  function setButtonBusy(id, busy, busyLabel) {
    var node = byId(id);
    if (!node) {
      return null;
    }
    if (busy) {
      var previous = node.textContent;
      node.disabled = true;
      node.setAttribute("aria-busy", "true");
      if (busyLabel) {
        node.textContent = busyLabel;
      }
      return previous;
    }
    node.disabled = false;
    node.setAttribute("aria-busy", "false");
    return null;
  }

  function clearButtonBusy(id, previous) {
    var node = byId(id);
    if (!node) {
      return;
    }
    node.disabled = false;
    node.setAttribute("aria-busy", "false");
    if (typeof previous === "string") {
      node.textContent = previous;
    }
  }

  // --- notifications ------------------------------------------------------

  function showToast(message, isError) {
    var toast = byId("toast");
    toast.textContent = message;
    toast.hidden = false;
    if (isError) {
      toast.classList.add("error");
    } else {
      toast.classList.remove("error");
    }
    if (toastTimer !== null) {
      window.clearTimeout(toastTimer);
    }
    toastTimer = window.setTimeout(function () {
      toast.hidden = true;
    }, 5000);
  }

  function showError(message) {
    var banner = byId("error-banner");
    banner.textContent = message;
    banner.hidden = false;
  }

  function clearError() {
    var banner = byId("error-banner");
    banner.textContent = "";
    banner.hidden = true;
  }

  function reportActionError(err) {
    var message = err && err.message ? err.message : "Something went wrong.";
    showError(message);
    showToast(message, true);
    var detailError = byId("detail-error");
    if (detailError) {
      detailError.textContent = message;
      detailError.hidden = false;
    }
  }

  // --- API ----------------------------------------------------------------

  function ApiError(message, status, code) {
    this.name = "ApiError";
    this.message = message;
    this.status = status;
    this.code = code || null;
  }
  ApiError.prototype = Object.create(Error.prototype);
  ApiError.prototype.constructor = ApiError;

  async function apiFetch(path, options) {
    var opts = options || {};
    var headers = { Accept: "application/json" };
    if (opts.headers) {
      var extra = Object.keys(opts.headers);
      for (var i = 0; i < extra.length; i += 1) {
        headers[extra[i]] = opts.headers[extra[i]];
      }
    }
    var init = { method: opts.method || "GET", headers: headers };
    if (opts.body !== undefined) {
      init.body = opts.body;
    }

    var response;
    try {
      response = await fetch(path, init);
    } catch (err) {
      throw new ApiError("Network error. Please try again.", 0, null);
    }

    var data = null;
    var text = "";
    try {
      text = await response.text();
    } catch (err) {
      text = "";
    }
    if (text) {
      try {
        data = JSON.parse(text);
      } catch (err) {
        data = null;
      }
    }

    if (!response.ok) {
      var message = "Request failed (" + response.status + ").";
      var code = null;
      if (data && data.error) {
        if (data.error.message) {
          message = data.error.message;
        }
        code = data.error.code || null;
      }
      throw new ApiError(message, response.status, code);
    }
    return data;
  }

  // --- session ------------------------------------------------------------

  function redirectToLogin() {
    window.location.replace("/login");
  }

  async function guardSession() {
    try {
      var data = await apiFetch("/api/session");
      if (!data || data.authenticated !== true) {
        redirectToLogin();
        return false;
      }
      byId("session-status").textContent = "Signed in.";
      return true;
    } catch (err) {
      redirectToLogin();
      return false;
    }
  }

  async function doLogout() {
    try {
      await apiFetch("/logout", { method: "POST" });
    } catch (err) {
      // Leave the session guard to redirect regardless.
    } finally {
      redirectToLogin();
    }
  }

  // --- summaries, counts and grid -----------------------------------------

  function statusLabel(status) {
    return STATUS_LABELS[status] || String(status || "Unknown");
  }

  function loadLabel(state) {
    return LOAD_LABELS[state] || String(state || "Unknown");
  }

  function safeToken(value) {
    return String(value || "").replace(/[^a-z0-9_-]/gi, "-");
  }

  function needsAttention(summary) {
    if (!summary) {
      return false;
    }
    if (summary.load_state === "load_failed") {
      return true;
    }
    if (summary.status === "error" || summary.status === "auth_expired") {
      return true;
    }
    if (summary.load_error) {
      return true;
    }
    if (summary.last_error) {
      return true;
    }
    if (Array.isArray(summary.warnings) && summary.warnings.length > 0) {
      return true;
    }
    return false;
  }

  function renderCard(summary) {
    var slug = summary.slug || "";
    var display = summary.display_name || summary.name || slug;
    var toolNames = Array.isArray(summary.tool_names) ? summary.tool_names : [];
    var authMode = summary.auth_mode || "none selected";
    return el("article", { class: "plugin-card" }, [
      el("div", { class: "card-head" }, [
        el("h2", { text: display }),
        el("span", {
          class: "badge status-" + safeToken(summary.status),
          text: statusLabel(summary.status),
        }),
      ]),
      el("p", { class: "muted", text: slug }),
      el("p", { text: "Version " + (summary.version || "unknown") }),
      el("p", { text: summary.description || "No description." }),
      el("div", { class: "card-meta" }, [
        el("span", {
          class: "badge load-" + safeToken(summary.load_state),
          text: loadLabel(summary.load_state),
        }),
        el("span", { text: "Auth: " + authMode }),
        el("span", { text: "Tools: " + String(toolNames.length) }),
      ]),
      el("div", { class: "card-actions" }, [
        el("button", {
          type: "button",
          text: "Open",
          on: {
            click: function () {
              setHash("#/plugins/" + encodeURIComponent(slug));
            },
          },
        }),
      ]),
    ]);
  }

  function renderSummaries(plugins) {
    var list = Array.isArray(plugins) ? plugins : [];
    var connected = 0;
    var notConnected = 0;
    var problem = 0;
    var attention = 0;
    var attentionSlugs = [];
    var i;

    for (i = 0; i < list.length; i += 1) {
      var summary = list[i] || {};
      if (summary.status === "connected") {
        connected += 1;
      }
      if (summary.status === "not_connected") {
        notConnected += 1;
      }
      if (summary.status === "error" || summary.status === "auth_expired") {
        problem += 1;
      }
      if (needsAttention(summary)) {
        attention += 1;
        attentionSlugs.push(summary.slug || "unknown");
      }
    }

    byId("count-total").textContent = String(list.length);
    byId("count-connected").textContent = String(connected);
    byId("count-not-connected").textContent = String(notConnected);
    byId("count-problem").textContent = String(problem);
    byId("count-attention").textContent = String(attention);

    var attentionEl = byId("attention");
    if (attention > 0) {
      attentionEl.textContent =
        attention + " plugin(s) need attention: " + attentionSlugs.join(", ");
      attentionEl.hidden = false;
    } else {
      attentionEl.textContent = "";
      attentionEl.hidden = true;
    }

    var grid = byId("plugin-grid");
    clear(grid);
    var gridFragment = fragment();
    for (i = 0; i < list.length; i += 1) {
      gridFragment.appendChild(renderCard(list[i] || {}));
    }
    grid.appendChild(gridFragment);
    byId("empty-state").hidden = list.length !== 0;

    lastPlugins = list;
    renderBackupPlugins(list);
  }

  async function loadSummaries() {
    var token = nextToken("summaries");
    try {
      var data = await apiFetch("/api/plugins");
      if (!tokenIsCurrent("summaries", token)) {
        return;
      }
      clearError();
      renderSummaries(data && data.plugins);
    } catch (err) {
      if (!tokenIsCurrent("summaries", token)) {
        return;
      }
      reportActionError(err);
    }
  }

  // --- detail dialog ------------------------------------------------------

  function renderDetailFacts(detail) {
    cachedRender(
      "facts",
      [
        detail.status,
        detail.load_state,
        detail.auth_mode,
        detail.load_error,
        detail.last_error,
        detail.installed_at,
        detail.last_ping_at,
      ],
      function () {
        byId("detail-status").textContent = statusLabel(detail.status);
        byId("detail-load-state").textContent = loadLabel(detail.load_state);
        byId("detail-auth-mode").textContent = detail.auth_mode || "None selected";
        byId("detail-load-error").textContent = detail.load_error || "None";
        byId("detail-last-error").textContent = detail.last_error || "None";
        byId("detail-installed").textContent = detail.installed_at || "Unknown";
        byId("detail-last-ping").textContent = detail.last_ping_at || "Never";
      }
    );
  }

  function renderManifest(manifest) {
    cachedRender("manifest", manifest || null, function () {
      var container = byId("detail-manifest");
      clear(container);
      if (!manifest || typeof manifest !== "object") {
        append(container, el("dd", { class: "muted", text: "Manifest unavailable." }));
        return;
      }
      var fields = [
        ["Name", manifest.name],
        ["Display name", manifest.display_name],
        ["Version", manifest.version],
        ["Description", manifest.description],
        ["Entry point", manifest.entry],
        [
          "Auth modes",
          Array.isArray(manifest.auth_modes)
            ? manifest.auth_modes.join(", ")
            : manifest.auth_modes,
        ],
        ["Min core version", manifest.min_core_version],
      ];
      var manifestFragment = fragment();
      for (var i = 0; i < fields.length; i += 1) {
        var value = fields[i][1];
        if (value === undefined || value === null || value === "") {
          continue;
        }
        append(manifestFragment, el("dt", { text: fields[i][0] }));
        append(manifestFragment, el("dd", { text: String(value) }));
      }
      container.appendChild(manifestFragment);
    });
  }

  function renderUrl(id, value) {
    byId(id).textContent = value || "Unavailable";
  }

  function schemaValue(schema) {
    var pretty = "{}";
    try {
      pretty = JSON.stringify(schema, null, 2);
    } catch (err) {
      pretty = "{}";
    }
    return pretty;
  }

  // Schemas are often the largest part of a plugin detail payload. Keep each
  // schema collapsed and only build its <pre> JSON text when it is opened.
  function toolSchemaNode(schema) {
    var details = el("details", { class: "tool-schema" });
    details.appendChild(el("summary", { text: "Input schema" }));
    var built = false;
    details.addEventListener("toggle", function () {
      if (!details.open || built) {
        return;
      }
      built = true;
      details.appendChild(el("pre", { text: schemaValue(schema) }));
    });
    return details;
  }

  function toolNode(tool) {
    var item = tool || {};
    var schema = item.input_schema === undefined ? {} : item.input_schema;
    return el("div", { class: "tool" }, [
      el("h4", { text: item.name || "unnamed" }),
      el("p", { text: item.description || "No description." }),
      toolSchemaNode(schema),
    ]);
  }

  function renderTools(tools) {
    var list = Array.isArray(tools) ? tools : [];
    cachedRender("tools", list, function () {
      var container = byId("detail-tools");
      clear(container);
      if (list.length === 0) {
        append(container, el("p", { class: "muted", text: "No tools reported." }));
        return;
      }
      var toolsFragment = fragment();
      for (var i = 0; i < list.length; i += 1) {
        toolsFragment.appendChild(toolNode(list[i]));
      }
      container.appendChild(toolsFragment);
    });
  }

  function renderStringList(id, values, emptyText) {
    var list = Array.isArray(values) ? values : [];
    cachedRender("list:" + id, [emptyText, list], function () {
      var container = byId(id);
      clear(container);
      if (list.length === 0) {
        append(container, el("li", { class: "muted", text: emptyText }));
        return;
      }
      var listFragment = fragment();
      for (var i = 0; i < list.length; i += 1) {
        append(listFragment, el("li", { text: String(list[i]) }));
      }
      container.appendChild(listFragment);
    });
  }

  function renderLogs(logs) {
    var list = Array.isArray(logs) ? logs : [];
    cachedRender("logs", list, function () {
      var container = byId("detail-logs");
      clear(container);
      if (list.length === 0) {
        append(container, el("p", { class: "muted", text: "No logs." }));
        return;
      }
      var logsFragment = fragment();
      for (var i = 0; i < list.length; i += 1) {
        var entry = list[i] || {};
        append(
          logsFragment,
          el("div", { class: "log-row" }, [
            el("span", { class: "badge", text: String(entry.level || "info") }),
            el("span", { class: "log-time", text: String(entry.timestamp || "") }),
            el("span", { class: "log-message", text: String(entry.message || "") }),
          ])
        );
      }
      container.appendChild(logsFragment);
    });
  }

  function renderAccounts(accounts, emptyText) {
    var container = byId("detail-accounts");
    if (!container) {
      return;
    }
    var list = Array.isArray(accounts) ? accounts : [];
    cachedRender("accounts", list, function () {
      clear(container);
      if (list.length === 0) {
        append(
          container,
          el("p", { class: "muted", text: emptyText || "No accounts." })
        );
        return;
      }
      var accountsFragment = fragment();
      for (var i = 0; i < list.length; i += 1) {
        (function (account) {
          var id = String(account.id || account.account_id || "default");
          var keys = Array.isArray(account.secret_names)
            ? account.secret_names
            : [];
          var note = account.note ? " — " + account.note : "";
          var actions = [];
          actions.push(
            el("button", {
              type: "button",
              class: "secondary",
              text: "Edit",
              on: { click: function () { openAccountDialog(account); } },
            })
          );
          actions.push(
            el("button", {
              type: "button",
              text: "Connect",
              on: {
                click: function () {
                  connectRequestedAccount = id;
                  openConnectDialog();
                },
              },
            })
          );
          actions.push(
            el("button", {
              type: "button",
              class: "secondary",
              text: "Disconnect",
              on: { click: function () { doAccountDisconnect(id); } },
            })
          );
          if (id !== "default") {
            actions.push(
              el("button", {
                type: "button",
                class: "danger",
                text: "Delete",
                on: { click: function () { doAccountDelete(id); } },
              })
            );
          }
          append(
            accountsFragment,
            el("div", { class: "account-row" }, [
              el("div", { class: "account-info" }, [
                el("div", { class: "account-identity" }, [
                  el("strong", { text: account.label || id }),
                  el("span", { class: "muted", text: " (" + id + ")" + note }),
                ]),
                el("div", { class: "account-meta muted" }, [
                  el("span", { text: "Status: " + statusLabel(account.status) }),
                  el("span", {
                    text:
                      "Credential keys: " +
                      (keys.length ? keys.join(", ") : "none"),
                  }),
                ]),
              ]),
              el("div", { class: "action-row account-actions" }, actions),
            ])
          );
        })(list[i]);
      }
      container.appendChild(accountsFragment);
    });
  }

  function openAccountDialog(account) {
    if (!currentSlug || !lastDetail || lastDetail.slug !== currentSlug) {
      return;
    }
    accountEditSlug = currentSlug;
    accountEditId = account && account.id ? String(account.id) : null;
    byId("account-dialog-title").textContent = accountEditId
      ? "Edit account"
      : "Add account";
    byId("account-id").value = accountEditId || "";
    byId("account-id").disabled = accountEditId !== null;
    byId("account-label").value =
      account && account.label ? String(account.label) : "";
    byId("account-note").value = account && account.note ? String(account.note) : "";
    byId("account-form-error").textContent = "";
    byId("account-form-error").hidden = true;
    accountDialogToken = nextToken("accountDialog");
    showDialog("account-dialog");
  }

  async function submitAccountForm(event) {
    event.preventDefault();
    var slug = accountEditSlug;
    var token = accountDialogToken;
    if (!slug || routeSlug() !== slug || !tokenIsCurrent("accountDialog", token)) {
      return;
    }
    var errorNode = byId("account-form-error");
    errorNode.hidden = true;
    var payload = {
      label: byId("account-label").value,
      note: byId("account-note").value,
    };
    try {
      if (accountEditId) {
        await apiFetch(
          "/api/plugins/" + encodeURIComponent(slug) + "/accounts/" +
            encodeURIComponent(accountEditId),
          {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          }
        );
      } else {
        payload.id = byId("account-id").value;
        await apiFetch(
          "/api/plugins/" + encodeURIComponent(slug) + "/accounts",
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          }
        );
      }
      if (tokenIsCurrent("accountDialog", token)) {
        closeDialog("account-dialog");
      }
      await refreshDetail(slug);
      await loadSummaries();
      showToast("Account saved.");
    } catch (err) {
      if (tokenIsCurrent("accountDialog", token)) {
        errorNode.textContent = err.message || "Could not save account.";
        errorNode.hidden = false;
      }
    }
  }

  async function doAccountDisconnect(accountId) {
    var slug = currentSlug;
    if (!slug || routeSlug() !== slug) {
      return;
    }
    try {
      await apiFetch(
        "/api/plugins/" + encodeURIComponent(slug) + "/accounts/" +
          encodeURIComponent(accountId) + "/disconnect",
        { method: "POST" }
      );
      await refreshDetail(slug);
      await loadSummaries();
      showToast("Disconnected account " + accountId + ".");
    } catch (err) {
      reportActionError(err);
    }
  }

  async function doAccountDelete(accountId) {
    var slug = currentSlug;
    if (!slug || routeSlug() !== slug) {
      return;
    }
    if (!window.confirm("Delete account " + accountId + " and all of its credentials and data?")) {
      return;
    }
    try {
      await apiFetch(
        "/api/plugins/" + encodeURIComponent(slug) + "/accounts/" +
          encodeURIComponent(accountId),
        { method: "DELETE" }
      );
      await refreshDetail(slug);
      await loadSummaries();
      showToast("Deleted account " + accountId + ".");
    } catch (err) {
      reportActionError(err);
    }
  }

  function renderDetail(detail) {
    lastDetail = detail;
    currentSlug = detail.slug || currentSlug;
    var title = detail.slug || "Plugin";
    if (detail.manifest && detail.manifest.display_name) {
      title = detail.manifest.display_name;
    } else if (detail.manifest && detail.manifest.name) {
      title = detail.manifest.name;
    }
    byId("detail-title").textContent = title;
    byId("detail-slug").textContent = detail.slug || "";
    renderDetailFacts(detail);
    var multiplex = byId("detail-multiplex");
    if (multiplex) {
      multiplex.checked = detail.multiplex_enabled !== false;
      multiplex.disabled = false;
    }
    var multiplexError = byId("detail-multiplex-error");
    if (multiplexError) {
      multiplexError.textContent = "";
      multiplexError.hidden = true;
    }
    renderManifest(detail.manifest);
    renderUrl("detail-endpoint", detail.endpoint_url || detail.endpoint);
    renderUrl("detail-callback", detail.callback_url);
    var signIn = byId("detail-sign-in");
    if (signIn) {
      var supportsOauth =
        Array.isArray(detail.auth_methods) &&
        detail.auth_methods.indexOf("oauth") !== -1;
      signIn.hidden = !supportsOauth;
      signIn.disabled = !supportsOauth;
    }
    renderTools(detail.tools);
    renderAccounts(detail.accounts);
    renderStringList(
      "detail-secrets",
      detail.secret_names,
      "No stored credentials."
    );
    renderStringList("detail-warnings", detail.warnings, "No warnings.");
    renderLogs(detail.logs);
  }

  function renderDetailLoading(slug) {
    // Bind the visible dialog to the route's slug immediately so a stale,
    // still-visible detail can never be acted on for a different plugin.
    lastDetail = null;
    resetDetailCache();
    byId("detail-title").textContent = slug;
    byId("detail-slug").textContent = slug;
    byId("detail-status").textContent = "Loading";
    byId("detail-load-state").textContent = "Loading";
    byId("detail-auth-mode").textContent = "Loading";
    byId("detail-load-error").textContent = "None";
    byId("detail-last-error").textContent = "None";
    byId("detail-installed").textContent = "Loading";
    byId("detail-last-ping").textContent = "Loading";
    var multiplex = byId("detail-multiplex");
    if (multiplex) {
      multiplex.checked = true;
      multiplex.disabled = true;
    }
    var multiplexError = byId("detail-multiplex-error");
    if (multiplexError) {
      multiplexError.textContent = "";
      multiplexError.hidden = true;
    }
    var manifest = byId("detail-manifest");
    clear(manifest);
    append(manifest, el("dd", { class: "muted", text: "Loading manifest…" }));
    renderUrl("detail-endpoint", "");
    renderUrl("detail-callback", "");
    renderTools([]);
    renderAccounts([], "Loading accounts…");
    renderStringList("detail-secrets", [], "Loading");
    renderStringList("detail-warnings", [], "Loading");
    renderLogs([]);
    var detailError = byId("detail-error");
    detailError.textContent = "";
    detailError.hidden = true;
    var signIn = byId("detail-sign-in");
    if (signIn) {
      signIn.hidden = true;
      signIn.disabled = true;
    }
    // Do not cache the loading placeholders: the real detail must always render.
    resetDetailCache();
  }

  function showDialog(id) {
    var dialog = byId(id);
    if (dialog && !dialog.open) {
      dialog.showModal();
    }
  }

  function closeDialog(id) {
    var dialog = byId(id);
    if (dialog && dialog.open) {
      dialog.close();
    }
  }

  async function refreshDetail(slug) {
    // Only refresh if this slug is still the route; an old action's completion
    // must not invalidate the current route's pending detail request.
    if (routeSlug() !== slug) {
      return;
    }
    var renderToken = nextToken("detail");
    try {
      var detail = await apiFetch("/api/plugins/" + encodeURIComponent(slug));
      if (!tokenIsCurrent("detail", renderToken) || routeSlug() !== slug) {
        return;
      }
      renderDetail(detail);
    } catch (err) {
      if (!tokenIsCurrent("detail", renderToken) || routeSlug() !== slug) {
        return;
      }
      reportActionError(err);
    }
  }

  async function openDetail(slug, oauthResult) {
    // Two independent authorities: the newest detail *fetch* (opener or
    // refresher) may render data, while only the newest navigation for the route
    // may open the dialog. So a late refresh can render fresher data without
    // suppressing the dialog, and a late opener can open the dialog without
    // overwriting fresher data.
    var renderToken = nextToken("detail");
    var openToken = nextToken("detailOpen");
    clearError();
    var detailError = byId("detail-error");
    detailError.textContent = "";
    detailError.hidden = true;
    try {
      var detail = await apiFetch("/api/plugins/" + encodeURIComponent(slug));
      if (routeSlug() !== slug) {
        return;
      }
      if (tokenIsCurrent("detail", renderToken)) {
        renderDetail(detail);
      }
      if (!tokenIsCurrent("detailOpen", openToken)) {
        return;
      }
      showDialog("detail-dialog");
      if (oauthResult) {
        var message =
          oauthResult === "success"
            ? "OAuth connection completed for " + slug + "."
            : "OAuth connection failed for " + slug + ".";
        showToast(message, oauthResult !== "success");
      }
    } catch (err) {
      if (!tokenIsCurrent("detailOpen", openToken) || routeSlug() !== slug) {
        return;
      }
      reportActionError(err);
      setHash("#/");
    }
  }

  async function refreshLogs() {
    if (!currentSlug) {
      return;
    }
    var slug = currentSlug;
    var token = nextToken("logs");
    try {
      var data = await apiFetch(
        "/api/plugins/" + encodeURIComponent(slug) + "/logs?limit=50"
      );
      if (!tokenIsCurrent("logs", token) || currentSlug !== slug) {
        return;
      }
      renderLogs(data && data.logs);
      showToast("Logs refreshed.");
    } catch (err) {
      if (!tokenIsCurrent("logs", token) || currentSlug !== slug) {
        return;
      }
      reportActionError(err);
    }
  }

  async function doDisconnect() {
    if (!currentSlug) {
      return;
    }
    var slug = currentSlug;
    try {
      await apiFetch("/api/plugins/" + encodeURIComponent(slug) + "/disconnect", {
        method: "POST",
      });
      await refreshDetail(slug);
      await loadSummaries();
      showToast("Disconnected " + slug + ".");
    } catch (err) {
      reportActionError(err);
    }
  }

  async function doReload() {
    if (!currentSlug) {
      return;
    }
    var slug = currentSlug;
    try {
      await apiFetch("/api/plugins/" + encodeURIComponent(slug) + "/reload", {
        method: "POST",
      });
      await refreshDetail(slug);
      await loadSummaries();
      showToast("Reloaded " + slug + ".");
    } catch (err) {
      reportActionError(err);
    }
  }

  async function doSignIn() {
    var slug = currentSlug;
    if (!slug || routeSlug() !== slug || !lastDetail || lastDetail.slug !== slug) {
      return;
    }
    var button = byId("detail-sign-in");
    if (button) {
      button.disabled = true;
    }
    var navigating = false;
    try {
      var result = await apiFetch(
        "/api/plugins/" + encodeURIComponent(slug) + "/connect",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ mode: "oauth", credentials: {} }),
        }
      );
      // Ignore a stale response if the user moved to another plugin/dialog.
      if (
        routeSlug() !== slug ||
        currentSlug !== slug ||
        !lastDetail ||
        lastDetail.slug !== slug
      ) {
        return;
      }
      var redirectUrl =
        result && typeof result.redirect_url === "string"
          ? result.redirect_url
          : "";
      // Only follow an absolute http(s) URL the server produced.
      if (!/^https?:\/\//i.test(redirectUrl)) {
        redirectUrl = "";
      }
      if (redirectUrl) {
        navigating = true;
        window.location.assign(redirectUrl);
        return;
      }
      await refreshDetail(slug);
      await loadSummaries();
      if (routeSlug() !== slug || currentSlug !== slug) {
        return;
      }
      var status =
        result && typeof result.status === "string" ? result.status : "";
      if (status === "connected") {
        showToast("Signed in for " + slug + ".");
      } else if (status === "oauth_required" || status === "auth_expired") {
        showToast(
          "Sign-in could not start for " +
            slug +
            ". Check the OAuth client credentials.",
          true
        );
      } else {
        showToast(
          "Sign-in failed for " + slug + (status ? " (" + status + ")." : "."),
          true
        );
      }
    } catch (err) {
      if (routeSlug() === slug && currentSlug === slug) {
        reportActionError(err);
      }
    } finally {
      if (!navigating && routeSlug() === slug && currentSlug === slug) {
        var node = byId("detail-sign-in");
        if (node) {
          node.disabled = false;
        }
      }
    }
  }

  async function doToggleMultiplex(event) {
    var checkbox = event && event.target;
    if (!checkbox) {
      return;
    }
    var slug = currentSlug;
    // Only act on the dialog that is still bound to the current route; a stale
    // dialog completing after navigation must not POST for another plugin.
    if (!slug || routeSlug() !== slug || !lastDetail || lastDetail.slug !== slug) {
      checkbox.checked = !checkbox.checked;
      return;
    }
    var desired = !!checkbox.checked;
    var previous = !desired;
    var errorNode = byId("detail-multiplex-error");
    if (errorNode) {
      errorNode.textContent = "";
      errorNode.hidden = true;
    }
    checkbox.disabled = true;
    var saved = false;
    try {
      await apiFetch("/api/plugins/" + encodeURIComponent(slug) + "/multiplex", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: desired }),
      });
      saved = true;
    } catch (err) {
      // Roll back only when the write itself failed; a later refresh failure
      // must not show the old value for a setting the server already saved.
      if (routeSlug() === slug && currentSlug === slug) {
        checkbox.checked = previous;
        var message =
          err && err.message
            ? err.message
            : "Could not update the multiplexer setting.";
        if (errorNode) {
          errorNode.textContent = message;
          errorNode.hidden = false;
        }
        showToast(message, true);
      }
    } finally {
      if (routeSlug() === slug && currentSlug === slug) {
        var node = byId("detail-multiplex");
        if (node) {
          node.disabled = false;
        }
        if (saved && lastDetail && lastDetail.slug === slug) {
          lastDetail.multiplex_enabled = desired;
        }
      }
    }
    if (!saved || routeSlug() !== slug || currentSlug !== slug) {
      return;
    }
    try {
      await refreshDetail(slug);
      await loadSummaries();
    } catch (err) {
      showToast(
        err && err.message
          ? err.message
          : "Saved, but the view could not refresh.",
        true
      );
    }
    if (routeSlug() !== slug || currentSlug !== slug) {
      return;
    }
    showToast(
      (desired ? "Included " : "Excluded ") +
        slug +
        (desired
          ? " in the multiplexed /mcp endpoint."
          : " from the multiplexed /mcp endpoint.")
    );
  }

  async function doRemove() {
    if (!currentSlug) {
      return;
    }
    var slug = currentSlug;
    var confirmed = window.confirm(
      "Remove " + slug + "? This deletes the plugin code, its data and any stored credentials."
    );
    if (!confirmed) {
      return;
    }
    try {
      await apiFetch("/api/plugins/" + encodeURIComponent(slug), {
        method: "DELETE",
      });
      // Only close the detail dialog if it is still showing the removed plugin;
      // a stale completion must not close a route the user has since opened.
      if (currentSlug === slug) {
        closeDialog("detail-dialog");
      }
      await loadSummaries();
      showToast("Removed " + slug + ".");
    } catch (err) {
      reportActionError(err);
    }
  }

  async function copyText(value) {
    var text = value || "";
    if (!text || text === "Unavailable") {
      showToast("Nothing to copy.", true);
      return;
    }
    if (!navigator.clipboard || !navigator.clipboard.writeText) {
      showToast("Clipboard is not available.", true);
      return;
    }
    try {
      await navigator.clipboard.writeText(text);
      showToast("Copied to clipboard.");
    } catch (err) {
      showToast("Could not copy to clipboard.", true);
    }
  }

  // --- connect dialog -----------------------------------------------------

  function updateOAuthSourceFields() {
    var source = byId("connect-oauth-source");
    var reuse = !!(source && source.value);
    var clientId = byId("connect-client-id");
    var clientSecret = byId("connect-client-secret");
    if (clientId) {
      clientId.disabled = reuse;
      if (reuse) {
        clientId.value = "";
      }
    }
    if (clientSecret) {
      clientSecret.disabled = reuse;
      if (reuse) {
        clientSecret.value = "";
      }
    }
  }

  function updateConnectFields() {
    var mode = byId("connect-mode").value;
    byId("connect-key-field").hidden = mode !== "api_key";
    byId("connect-oauth-fields").hidden = mode !== "oauth";
    updateOAuthSourceFields();
  }

  function populateOAuthSourceOptions() {
    var select = byId("connect-oauth-source");
    if (!select) {
      return;
    }
    clear(select);
    append(
      select,
      el("option", {
        value: "",
        text: "Enter or reuse this account's stored credentials",
      })
    );
    var accountsList = Array.isArray(lastDetail && lastDetail.accounts)
      ? lastDetail.accounts
      : [];
    for (var i = 0; i < accountsList.length; i += 1) {
      var account = accountsList[i] || {};
      var id = String(account.id || account.account_id || "");
      var names = Array.isArray(account.secret_names) ? account.secret_names : [];
      if (!id || names.indexOf("core.oauth_client_id") === -1) {
        continue;
      }
      var label = account.label ? String(account.label) : id;
      var text = id === connectAccountId
        ? "Use stored credentials (" + label + " / " + id + ")"
        : "Use credentials from " + label + " (" + id + ")";
      append(select, el("option", { value: id, text: text }));
    }
    select.value = "";
    updateOAuthSourceFields();
  }

  function populateConnectAccountOptions() {
    var select = byId("connect-account");
    if (!select) {
      return;
    }
    clear(select);
    var accountsList = Array.isArray(lastDetail && lastDetail.accounts)
      ? lastDetail.accounts
      : [];
    var seen = {};
    for (var i = 0; i < accountsList.length; i += 1) {
      var account = accountsList[i] || {};
      var id = String(account.id || account.account_id || "");
      if (!id || seen[id]) {
        continue;
      }
      seen[id] = true;
      var label = account.label ? String(account.label) : id;
      append(
        select,
        el("option", { value: id, text: label + " (" + id + ")" })
      );
    }
    if (!seen[connectAccountId]) {
      // Fall back to a synthetic default entry if the detail payload is old or
      // the requested account disappeared while the dialog was opening.
      append(
        select,
        el("option", {
          value: connectAccountId || "default",
          text: (connectAccountId || "default") + " (" + (connectAccountId || "default") + ")",
        })
      );
    }
    select.value = connectAccountId || "default";
  }

  function updateConnectInfo() {
    var connectInfo = byId("connect-info");
    if (!connectInfo) {
      return;
    }
    var selectedAccount = null;
    var accountsList = Array.isArray(lastDetail && lastDetail.accounts)
      ? lastDetail.accounts
      : [];
    for (var a = 0; a < accountsList.length; a += 1) {
      if (String(accountsList[a].id || accountsList[a].account_id) === connectAccountId) {
        selectedAccount = accountsList[a];
        break;
      }
    }
    var secretNames = selectedAccount && Array.isArray(selectedAccount.secret_names)
      ? selectedAccount.secret_names
      : (Array.isArray(lastDetail && lastDetail.secret_names) ? lastDetail.secret_names : []);
    if (secretNames.indexOf("core.oauth_client_id") !== -1) {
      connectInfo.textContent =
        "OAuth client credentials are already stored. Leave both fields blank to reuse them; connecting opens the provider sign-in page.";
    } else {
      connectInfo.textContent =
        "Leave the client id blank to reuse the one already stored. Connecting opens the provider sign-in page, which returns to this dashboard. If no client id is stored yet, enter the client id and secret first.";
    }
  }

  function showConnectError(message) {
    var node = byId("connect-error");
    node.textContent = message;
    node.hidden = false;
  }

  function openConnectDialog() {
    if (!currentSlug || !lastDetail || lastDetail.slug !== currentSlug) {
      return;
    }
    var accountId = connectRequestedAccount || "default";
    connectRequestedAccount = null;
    connectAccountId =
      typeof accountId === "string" && accountId ? accountId : "default";
    var modes = Array.isArray(lastDetail.auth_methods)
      ? lastDetail.auth_methods
      : [];
    var select = byId("connect-mode");
    clear(select);
    if (modes.length === 0) {
      append(select, el("option", { value: "", text: "No authentication methods" }));
    } else {
      for (var i = 0; i < modes.length; i += 1) {
        append(select, el("option", { value: modes[i], text: modes[i] }));
      }
      var preferred =
        lastDetail.auth_mode && modes.indexOf(lastDetail.auth_mode) !== -1
          ? lastDetail.auth_mode
          : modes[0];
      select.value = preferred;
    }
    populateConnectAccountOptions();
    populateOAuthSourceOptions();
    var connectInfo = byId("connect-info");
    if (connectInfo) {
      var selectedAccount = null;
      var accountsList = Array.isArray(lastDetail.accounts) ? lastDetail.accounts : [];
      for (var a = 0; a < accountsList.length; a += 1) {
        if (String(accountsList[a].id || accountsList[a].account_id) === connectAccountId) {
          selectedAccount = accountsList[a];
          break;
        }
      }
      var secretNames = selectedAccount && Array.isArray(selectedAccount.secret_names)
        ? selectedAccount.secret_names
        : (Array.isArray(lastDetail.secret_names) ? lastDetail.secret_names : []);
      if (secretNames.indexOf("core.oauth_client_id") !== -1) {
        connectInfo.textContent =
          "OAuth client credentials are already stored. Leave both fields blank to reuse them; connecting opens the provider sign-in page.";
      } else {
        connectInfo.textContent =
          "Leave the client id blank to reuse the one already stored. Connecting opens the provider sign-in page, which returns to this dashboard. If no client id is stored yet, enter the client id and secret first.";
      }
    }
    byId("connect-key").value = "";
    byId("connect-client-id").value = "";
    byId("connect-client-secret").value = "";
    byId("connect-error").textContent = "";
    byId("connect-error").hidden = true;
    updateConnectFields();
    // Bind the dialog to the plugin it was opened for *and* to this specific
    // dialog instance, so it can never submit credentials to another plugin the
    // user navigates to, and a stale completion cannot touch a newer dialog
    // (even one reopened for the same plugin).
    connectSlug = currentSlug;
    connectDialogToken = nextToken("connectDialog");
    showDialog("connect-dialog");
  }

  async function submitConnect(event) {
    event.preventDefault();
    var slug = connectSlug;
    var dialogToken = connectDialogToken;
    if (
      !slug ||
      dialogToken === null ||
      routeSlug() !== slug ||
      !tokenIsCurrent("connectDialog", dialogToken)
    ) {
      showConnectError("This connect dialog is no longer for the current plugin.");
      return;
    }
    var mode = byId("connect-mode").value;
    if (!mode) {
      showConnectError("No authentication method is available.");
      return;
    }
    var selectedAccountSelect = byId("connect-account");
    if (selectedAccountSelect && selectedAccountSelect.value) {
      connectAccountId = selectedAccountSelect.value;
    }
    var credentials = {};
    if (mode === "api_key") {
      var key = byId("connect-key").value;
      if (!key.trim()) {
        showConnectError("Enter an API key.");
        return;
      }
      credentials.api_key = key;
    } else if (mode === "oauth") {
      var reuseFrom = byId("connect-oauth-source").value;
      if (reuseFrom) {
        credentials.reuse_from = reuseFrom;
      } else {
        // The client id is optional: an empty value reuses the stored one.
        var clientId = byId("connect-client-id").value;
        var clientSecret = byId("connect-client-secret").value;
        if (clientId.trim()) {
          credentials.client_id = clientId;
        }
        if (clientSecret) {
          credentials.client_secret = clientSecret;
        }
      }
    }
    try {
      var connectPath = connectAccountId && connectAccountId !== "default"
        ? "/api/plugins/" + encodeURIComponent(slug) + "/accounts/" +
          encodeURIComponent(connectAccountId) + "/connect"
        : "/api/plugins/" + encodeURIComponent(slug) + "/connect";
      var result = await apiFetch(connectPath, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode: mode, credentials: credentials }),
      });
      var redirectUrl =
        result && typeof result.redirect_url === "string" ? result.redirect_url : "";
      // Only follow an absolute http(s) URL the server produced.
      if (!/^https?:\/\//i.test(redirectUrl)) {
        redirectUrl = "";
      }
      // Only touch the dialog if it is still the one we submitted for; a stale
      // completion must not clear or close a newer dialog.
      if (connectDialogToken === dialogToken && connectSlug === slug) {
        byId("connect-key").value = "";
        byId("connect-client-id").value = "";
        byId("connect-client-secret").value = "";
        closeDialog("connect-dialog");
      }
      if (redirectUrl) {
        // Continue the OAuth flow at the provider; the callback returns here.
        window.location.assign(redirectUrl);
        return;
      }
      await refreshDetail(slug);
      await loadSummaries();
      showToast("Connect requested for " + slug + ".");
    } catch (err) {
      if (connectDialogToken === dialogToken && connectSlug === slug) {
        showConnectError(err.message || "Connect failed.");
      } else {
        reportActionError(err);
      }
    }
  }

  // --- import -------------------------------------------------------------

  function importRequest(file, mode) {
    var form = new FormData();
    form.append("file", file, file.name);
    return apiFetch("/api/plugins/import?mode=" + encodeURIComponent(mode), {
      method: "POST",
      body: form,
    });
  }

  async function doImport() {
    clearError();
    var input = byId("import-file");
    var file = input.files && input.files[0];
    if (!file) {
      showError("Choose a plugin package (.zip) first.");
      return;
    }
    var previousLabel = setButtonBusy("import-button", true, "Importing…");
    try {
      var result;
      try {
        result = await importRequest(file, "reject");
      } catch (err) {
        if (err && err.code === "plugin_exists") {
          var replace = window.confirm(
            "A plugin with this slug already exists. Replace it?"
          );
          if (!replace) {
            return;
          }
          result = await importRequest(file, "replace");
        } else {
          throw err;
        }
      }
      if (input.files && input.files[0] === file) {
        input.value = "";
      }
      showToast("Imported " + (result && result.slug ? result.slug : "plugin") + ".");
      await loadSummaries();
    } catch (err) {
      reportActionError(err);
    } finally {
      clearButtonBusy("import-button", previousLabel);
    }
  }

  // --- settings: backup and restore ---------------------------------------

  function backupRow(slug) {
    var checkbox = el("input", {
      type: "checkbox",
      value: slug,
      on: {
        change: function (event) {
          var checked = !!(event && event.target && event.target.checked);
          backupSelection[slug] = checked;
        },
      },
    });
    if (backupSelection[slug]) {
      checkbox.checked = true;
    }
    return el("label", { class: "checkbox-row" }, [
      checkbox,
      el("span", { text: slug }),
    ]);
  }

  function renderBackupPlugins(plugins) {
    var container = byId("backup-plugins");
    clear(container);
    var list = Array.isArray(plugins) ? plugins : [];
    var slugs = [];
    var retained = {};
    var i;
    for (i = 0; i < list.length; i += 1) {
      var slug = list[i] && list[i].slug;
      if (!slug) {
        continue;
      }
      slug = String(slug);
      slugs.push(slug);
      // Keep only checks for plugins that still exist; a stale check must not
      // silently back up (or omit) a plugin that is no longer installed.
      if (backupSelection[slug]) {
        retained[slug] = true;
      }
    }
    backupSelection = retained;
    if (slugs.length === 0) {
      append(container, el("p", { class: "muted", text: "No plugins installed." }));
      return;
    }
    var backupFragment = fragment();
    for (i = 0; i < slugs.length; i += 1) {
      append(backupFragment, backupRow(slugs[i]));
    }
    container.appendChild(backupFragment);
  }

  function setBackupSelection(checked) {
    var next = {};
    if (checked) {
      for (var i = 0; i < lastPlugins.length; i += 1) {
        var slug = lastPlugins[i] && lastPlugins[i].slug;
        if (slug) {
          next[String(slug)] = true;
        }
      }
    }
    backupSelection = next;
    renderBackupPlugins(lastPlugins);
  }

  function selectedBackupSlugs() {
    var slugs = [];
    var keys = Object.keys(backupSelection);
    for (var i = 0; i < keys.length; i += 1) {
      if (backupSelection[keys[i]]) {
        slugs.push(keys[i]);
      }
    }
    return slugs;
  }

  function doBackup() {
    var slugs = selectedBackupSlugs();
    var url = "/api/backup";
    if (slugs.length > 0) {
      var encoded = [];
      for (var i = 0; i < slugs.length; i += 1) {
        encoded.push(encodeURIComponent(slugs[i]));
      }
      url += "?plugins=" + encoded.join(",");
    }
    // A full-page navigation lets the browser honour the attachment response
    // and stream the ZIP to disk without buffering it in JavaScript.
    window.location.assign(url);
  }

  function outcomeLabel(outcome) {
    if (outcome === "restored") {
      return "Restored";
    }
    if (outcome === "skipped") {
      return "Skipped";
    }
    if (outcome === "failed") {
      return "Failed";
    }
    return String(outcome || "Unknown");
  }

  function restoreResultRow(result) {
    var outcome = result.outcome || "unknown";
    return el("div", { class: "result-row" }, [
      el("span", {
        class: "badge outcome-" + safeToken(outcome),
        text: outcomeLabel(outcome),
      }),
      el("span", { class: "result-slug", text: String(result.slug || "unknown") }),
      el("span", {
        class: "result-status",
        text: result.status ? statusLabel(result.status) : "No status",
      }),
      el("span", {
        class: "result-detail muted",
        text: result.detail ? String(result.detail) : "",
      }),
    ]);
  }

  function renderRestoreResults(data) {
    var container = byId("restore-result-list");
    clear(container);
    var results = data && Array.isArray(data.results) ? data.results : [];
    var restored = data && Array.isArray(data.restored) ? data.restored.length : 0;
    var skipped = data && Array.isArray(data.skipped) ? data.skipped.length : 0;
    var failed = data && Array.isArray(data.failed) ? data.failed.length : 0;
    byId("restore-summary").textContent =
      "Restored " +
      restored +
      ", skipped " +
      skipped +
      ", failed " +
      failed +
      ".";
    if (results.length === 0) {
      append(
        container,
        el("p", { class: "muted", text: "No plugins in this backup." })
      );
    } else {
      var resultsFragment = fragment();
      for (var i = 0; i < results.length; i += 1) {
        append(resultsFragment, restoreResultRow(results[i] || {}));
      }
      container.appendChild(resultsFragment);
    }
    byId("restore-results").hidden = false;
  }

  async function doRestore() {
    clearError();
    var input = byId("restore-file");
    var file = input.files && input.files[0];
    if (!file) {
      showError("Choose a backup ZIP first.");
      return;
    }
    var mode = byId("restore-mode").value === "replace" ? "replace" : "skip";
    var slugs = byId("restore-slugs").value.trim();
    var query = "mode=" + encodeURIComponent(mode);
    if (slugs) {
      query += "&slugs=" + encodeURIComponent(slugs);
    }
    var form = new FormData();
    form.append("file", file, file.name);
    var token = nextToken("restore");
    var previousLabel = setButtonBusy("restore-button", true, "Restoring…");
    try {
      var data = await apiFetch("/api/restore?" + query, {
        method: "POST",
        body: form,
      });
      if (!tokenIsCurrent("restore", token)) {
        return;
      }
      renderRestoreResults(data);
      if (input.files && input.files[0] === file) {
        input.value = "";
      }
      showToast("Restore finished.");
      // The restore changed live plugin state; refresh the grid afterwards.
      await loadSummaries();
    } catch (err) {
      if (!tokenIsCurrent("restore", token)) {
        return;
      }
      reportActionError(err);
    } finally {
      clearButtonBusy("restore-button", previousLabel);
    }
  }

  // --- navigation, examples and repository settings ----------------------

  function sidebarIsOpen() {
    var sidebar = byId("sidebar");
    return !!(sidebar && sidebar.classList.contains("open"));
  }

  function setSidebarOpen(open) {
    var sidebar = byId("sidebar");
    if (!sidebar) {
      return;
    }
    var backdrop = byId("sidebar-backdrop");
    var toggle = byId("sidebar-toggle");
    if (open) {
      sidebar.classList.add("open");
      if (backdrop) {
        backdrop.hidden = false;
      }
      if (toggle) {
        toggle.setAttribute("aria-expanded", "true");
        toggle.setAttribute("aria-label", "Close navigation");
      }
    } else {
      sidebar.classList.remove("open");
      if (backdrop) {
        backdrop.hidden = true;
      }
      if (toggle) {
        toggle.setAttribute("aria-expanded", "false");
        toggle.setAttribute("aria-label", "Open navigation");
      }
    }
  }

  function toggleSidebar() {
    setSidebarOpen(!sidebarIsOpen());
  }

  function showView(name) {
    var views = ["plugins", "examples", "settings"];
    for (var i = 0; i < views.length; i += 1) {
      var view = byId("view-" + views[i]);
      if (view) {
        view.hidden = views[i] !== name;
      }
    }
    var navView = name === "examples" || name === "settings" ? name : "plugins";
    var navIds = ["plugins", "examples", "settings"];
    for (var j = 0; j < navIds.length; j += 1) {
      var link = byId("nav-" + navIds[j]);
      if (!link) {
        continue;
      }
      if (navIds[j] === navView) {
        link.classList.add("active");
        link.setAttribute("aria-current", "page");
      } else {
        link.classList.remove("active");
        link.setAttribute("aria-current", "false");
      }
    }
  }

  function selectedExampleSlugs() {
    var slugs = [];
    var keys = Object.keys(examplesSelection).sort();
    for (var i = 0; i < keys.length; i += 1) {
      if (examplesSelection[keys[i]]) {
        slugs.push(keys[i]);
      }
    }
    return slugs;
  }

  function updateExamplesAddButton() {
    var button = byId("examples-add-selected");
    if (!button) {
      return;
    }
    button.disabled = examplesInstallBusy || selectedExampleSlugs().length === 0;
  }

  function exampleSelectable(example, replace) {
    if (!example || example.valid === false) {
      return false;
    }
    if (example.installed && !replace) {
      return false;
    }
    return true;
  }

  function renderExampleWarnings(warnings) {
    var container = byId("examples-warnings");
    if (!container) {
      return;
    }
    clear(container);
    var list = Array.isArray(warnings) ? warnings : [];
    if (list.length === 0) {
      container.hidden = true;
      return;
    }
    var items = fragment();
    for (var i = 0; i < list.length; i += 1) {
      append(items, el("li", { text: String(list[i]) }));
    }
    container.appendChild(el("ul", null, [items]));
    container.hidden = false;
  }

  function renderExampleRow(example) {
    var item = example || {};
    var slug = String(item.slug || "");
    var display = item.display_name || item.name || slug || "Unnamed example";
    var valid = item.valid !== false;
    var installed = !!item.installed;
    var replace = !!(byId("examples-replace") && byId("examples-replace").checked);
    var selectable = exampleSelectable(item, replace);

    var checkbox = el("input", { type: "checkbox" });
    checkbox.checked = !!(selectable && examplesSelection[slug]);
    checkbox.disabled = !selectable;
    checkbox.setAttribute("aria-label", "Select " + String(display));
    checkbox.addEventListener("change", function () {
      if (selectable && checkbox.checked) {
        examplesSelection[slug] = true;
      } else {
        delete examplesSelection[slug];
      }
      updateExamplesAddButton();
    });

    var authModes = Array.isArray(item.auth_modes) ? item.auth_modes : [];
    var files = Array.isArray(item.files) ? item.files : [];
    var meta = [
      el("span", {
        text: "Auth: " + (authModes.length ? authModes.join(", ") : "none"),
      }),
      el("span", { text: "Files: " + String(files.length) }),
    ];
    if (installed) {
      meta.push(
        el("span", {
          text:
            "Installed" +
            (item.installed_version ? " (v" + item.installed_version + ")" : ""),
        })
      );
    }

    var slugLine = slug;
    if (item.version) {
      slugLine += " · Version " + String(item.version);
    }
    var badgeClass = !valid
      ? "status-error"
      : installed
        ? "status-connected"
        : "status-not_connected";
    var badgeText = !valid ? "Invalid" : installed ? "Installed" : "Available";
    var selectText = !valid
      ? "Unavailable"
      : installed && !replace
        ? "Installed"
        : "Select";

    var children = [
      el("div", { class: "example-head" }, [
        el("div", { class: "example-title-group" }, [
          el("h3", { text: String(display) }),
          el("p", { class: "muted", text: slugLine }),
        ]),
        el("div", { class: "example-actions" }, [
          el("label", { class: "example-select" }, [
            checkbox,
            el("span", { class: "muted", text: selectText }),
          ]),
          el("span", { class: "badge " + badgeClass, text: badgeText }),
        ]),
      ]),
      el("p", { text: item.description || "No description." }),
      el("div", { class: "card-meta" }, meta),
    ];
    if (!valid) {
      children.push(
        el("p", {
          class: "error",
          text: item.error
            ? String(item.error)
            : "This example is not valid.",
        })
      );
    }
    if (installed && !replace) {
      children.push(
        el("p", {
          class: "muted example-note",
          text:
            'Tick "Replace installed examples" to select this example again.',
        })
      );
    }
    return el(
      "article",
      { class: "example-card" + (valid ? "" : " example-invalid") },
      children
    );
  }

  function renderExamplesList() {
    var container = byId("examples-list");
    if (!container) {
      return;
    }
    var data = lastExamples || {};
    var examples = Array.isArray(data.examples) ? data.examples : [];
    var replace = !!(byId("examples-replace") && byId("examples-replace").checked);
    var selectableSlugs = {};
    var i;
    for (i = 0; i < examples.length; i += 1) {
      var item = examples[i] || {};
      var slug = String(item.slug || "");
      if (slug && exampleSelectable(item, replace)) {
        selectableSlugs[slug] = true;
      }
    }
    var selectedKeys = Object.keys(examplesSelection);
    for (i = 0; i < selectedKeys.length; i += 1) {
      if (!selectableSlugs[selectedKeys[i]]) {
        delete examplesSelection[selectedKeys[i]];
      }
    }

    clear(container);
    if (examples.length === 0) {
      append(
        container,
        el("p", {
          class: "empty-state",
          text: "No plugin examples were found in this repository.",
        })
      );
      updateExamplesAddButton();
      return;
    }
    var listFragment = fragment();
    for (i = 0; i < examples.length; i += 1) {
      listFragment.appendChild(renderExampleRow(examples[i] || {}));
    }
    container.appendChild(listFragment);
    updateExamplesAddButton();
  }

  function renderExamples(data) {
    var info = data || {};
    lastExamples = info;
    var configured = !!info.configured;
    var repoUrl = info.repo_url ? String(info.repo_url) : "";
    var repoNode = byId("examples-repo-url");
    if (repoNode) {
      repoNode.textContent = configured && repoUrl ? repoUrl : "Not configured";
    }
    var branchNode = byId("examples-branch");
    if (branchNode) {
      branchNode.textContent =
        configured && info.branch ? " · Branch: " + String(info.branch) : "";
    }
    renderExampleWarnings(info.warnings);

    var empty = byId("examples-empty");
    var toolbar = byId("examples-toolbar");
    var list = byId("examples-list");
    if (!configured) {
      examplesSelection = {};
      if (empty) {
        empty.hidden = false;
      }
      if (toolbar) {
        toolbar.hidden = true;
      }
      if (list) {
        list.hidden = true;
        clear(list);
      }
      var results = byId("examples-results");
      if (results) {
        results.hidden = true;
      }
      updateExamplesAddButton();
      return;
    }
    if (empty) {
      empty.hidden = true;
    }
    if (toolbar) {
      toolbar.hidden = false;
    }
    if (list) {
      list.hidden = false;
    }
    renderExamplesList();
  }

  function resetExamplesView() {
    lastExamples = null;
    examplesSelection = {};
    var repoNode = byId("examples-repo-url");
    if (repoNode) {
      repoNode.textContent = "Loading…";
    }
    var branchNode = byId("examples-branch");
    if (branchNode) {
      branchNode.textContent = "";
    }
    renderExampleWarnings([]);
    var empty = byId("examples-empty");
    if (empty) {
      empty.hidden = true;
    }
    var toolbar = byId("examples-toolbar");
    if (toolbar) {
      toolbar.hidden = true;
    }
    var replace = byId("examples-replace");
    if (replace) {
      replace.checked = false;
    }
    var results = byId("examples-results");
    if (results) {
      results.hidden = true;
    }
    var summary = byId("examples-results-summary");
    if (summary) {
      summary.textContent = "";
    }
    var resultList = byId("examples-result-list");
    if (resultList) {
      clear(resultList);
    }
    var list = byId("examples-list");
    if (list) {
      list.hidden = false;
      clear(list);
      append(list, el("p", { class: "muted", text: "Loading examples…" }));
    }
    updateExamplesAddButton();
  }

  async function loadExamples() {
    var token = nextToken("examples");
    try {
      var data = await apiFetch("/api/examples");
      if (!tokenIsCurrent("examples", token) || currentPath() !== "/examples") {
        return;
      }
      clearError();
      renderExamples(data);
    } catch (err) {
      if (!tokenIsCurrent("examples", token) || currentPath() !== "/examples") {
        return;
      }
      lastExamples = null;
      examplesSelection = {};
      var empty = byId("examples-empty");
      if (empty) {
        empty.hidden = true;
      }
      var toolbar = byId("examples-toolbar");
      if (toolbar) {
        toolbar.hidden = true;
      }
      var list = byId("examples-list");
      if (list) {
        list.hidden = false;
        clear(list);
        append(
          list,
          el("p", {
            class: "error",
            text:
              err && err.message
                ? err.message
                : "Could not load plugin examples.",
          })
        );
      }
      updateExamplesAddButton();
      var message =
        err && err.message
          ? err.message
          : "Could not load plugin examples.";
      showError(message);
      showToast(message, true);
    }
  }

  async function handleExamplesRefresh() {
    var previousLabel = setButtonBusy("examples-refresh", true, "Refreshing…");
    try {
      await loadExamples();
    } finally {
      clearButtonBusy("examples-refresh", previousLabel);
    }
  }

  function onExamplesReplaceChange() {
    renderExamplesList();
    updateExamplesAddButton();
  }

  function exampleOutcomeLabel(outcome) {
    if (outcome === "installed") {
      return "Installed";
    }
    if (outcome === "replaced") {
      return "Replaced";
    }
    if (outcome === "exists") {
      return "Already installed";
    }
    if (outcome === "failed") {
      return "Failed";
    }
    return String(outcome || "Unknown");
  }

  function exampleResultRow(result) {
    var item = result || {};
    var outcome = item.outcome || "unknown";
    var children = [
      el("span", {
        class: "badge outcome-" + safeToken(outcome),
        text: exampleOutcomeLabel(outcome),
      }),
      el("span", {
        class: "result-slug",
        text: String(item.slug || "unknown"),
      }),
    ];
    if (item.message) {
      children.push(
        el("span", {
          class: "result-detail",
          text: String(item.message),
        })
      );
    }
    if (item.error) {
      children.push(
        el("span", {
          class: "result-detail muted",
          text: String(item.error),
        })
      );
    } else if (item.detail) {
      var detail = item.detail;
      var detailText = "";
      if (typeof detail === "object") {
        var detailParts = [];
        if (detail.slug) {
          detailParts.push(String(detail.slug));
        }
        if (detail.version) {
          detailParts.push("v" + String(detail.version));
        }
        if (detail.load_state) {
          detailParts.push(String(detail.load_state));
        }
        detailText = detailParts.join(" · ");
      } else {
        detailText = String(detail);
      }
      if (detailText) {
        children.push(
          el("span", {
            class: "result-detail muted",
            text: detailText,
          })
        );
      }
    }
    return el("div", { class: "result-row" }, children);
  }

  function renderExampleResults(data) {
    var container = byId("examples-result-list");
    var summaryNode = byId("examples-results-summary");
    var results = data && Array.isArray(data.results) ? data.results : [];
    var summary =
      data && data.summary && typeof data.summary === "object"
        ? data.summary
        : null;
    var counts = { installed: 0, replaced: 0, exists: 0, failed: 0 };
    if (summary) {
      counts.installed = Number(summary.installed) || 0;
      counts.replaced = Number(summary.replaced) || 0;
      counts.exists = Number(summary.exists) || 0;
      counts.failed = Number(summary.failed) || 0;
    } else {
      for (var c = 0; c < results.length; c += 1) {
        var outcome = results[c] && results[c].outcome;
        if (outcome === "installed") {
          counts.installed += 1;
        } else if (outcome === "replaced") {
          counts.replaced += 1;
        } else if (outcome === "exists") {
          counts.exists += 1;
        } else if (outcome === "failed") {
          counts.failed += 1;
        }
      }
    }
    if (summaryNode) {
      summaryNode.textContent =
        "Installed " +
        counts.installed +
        ", replaced " +
        counts.replaced +
        ", already installed " +
        counts.exists +
        ", failed " +
        counts.failed +
        ".";
    }
    if (container) {
      clear(container);
      if (results.length === 0) {
        append(
          container,
          el("p", { class: "muted", text: "No results returned." })
        );
      } else {
        var resultsFragment = fragment();
        for (var i = 0; i < results.length; i += 1) {
          resultsFragment.appendChild(exampleResultRow(results[i] || {}));
        }
        container.appendChild(resultsFragment);
      }
    }
    var resultsSection = byId("examples-results");
    if (resultsSection) {
      resultsSection.hidden = false;
    }
  }

  async function addSelectedExamples() {
    if (examplesInstallBusy || currentPath() !== "/examples") {
      return;
    }
    var slugs = selectedExampleSlugs();
    if (slugs.length === 0) {
      showToast("Select at least one example to add.", true);
      return;
    }
    var replace = !!(
      byId("examples-replace") && byId("examples-replace").checked
    );
    var token = nextToken("examplesInstall");
    examplesInstallBusy = true;
    var button = byId("examples-add-selected");
    var previousLabel = button ? button.textContent : null;
    if (button) {
      button.disabled = true;
      button.setAttribute("aria-busy", "true");
      button.textContent = "Adding…";
    }
    try {
      var data = await apiFetch("/api/examples/install", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ slugs: slugs, replace: replace }),
      });
      if (!tokenIsCurrent("examplesInstall", token) || currentPath() !== "/examples") {
        return;
      }
      examplesSelection = {};
      renderExampleResults(data);
      renderExamplesList();
      showToast("Plugin examples processed.");
      await loadSummaries();
      if (!tokenIsCurrent("examplesInstall", token) || currentPath() !== "/examples") {
        return;
      }
      await loadExamples();
    } catch (err) {
      if (tokenIsCurrent("examplesInstall", token) && currentPath() === "/examples") {
        reportActionError(err);
      }
    } finally {
      examplesInstallBusy = false;
      if (button) {
        button.setAttribute("aria-busy", "false");
        if (typeof previousLabel === "string") {
          button.textContent = previousLabel;
        }
      }
      updateExamplesAddButton();
    }
  }

  function normalizeRepoUrlInput(raw) {
    var value = String(raw || "").trim();
    if (!value) {
      return "";
    }
    if (/^[a-z][a-z0-9+.-]*:\/\//i.test(value)) {
      return value;
    }
    return "https" + "://" + value;
  }

  async function openRepoSettingsDialog() {
    var dialog = byId("repo-settings-dialog");
    if (!dialog) {
      return;
    }
    var token = nextToken("repoSettings");
    repoSettingsToken = token;
    var input = byId("repo-url");
    var errorNode = byId("repo-settings-error");
    var save = byId("repo-settings-save");
    if (input) {
      input.value = "";
      input.disabled = true;
    }
    if (errorNode) {
      errorNode.textContent = "";
      errorNode.hidden = true;
    }
    if (save) {
      save.disabled = true;
      save.setAttribute("aria-busy", "true");
    }
    showDialog("repo-settings-dialog");
    try {
      var data = await apiFetch("/api/examples/settings");
      if (!tokenIsCurrent("repoSettings", token) || !dialog.open) {
        return;
      }
      if (input) {
        input.value = data && data.repo_url ? String(data.repo_url) : "";
      }
    } catch (err) {
      if (!tokenIsCurrent("repoSettings", token) || !dialog.open) {
        return;
      }
      if (errorNode) {
        errorNode.textContent =
          err && err.message
            ? err.message
            : "Could not load repository settings.";
        errorNode.hidden = false;
      }
    } finally {
      if (tokenIsCurrent("repoSettings", token)) {
        if (input) {
          input.disabled = false;
        }
        if (save) {
          save.disabled = false;
          save.setAttribute("aria-busy", "false");
        }
      }
    }
  }

  async function submitRepoSettings(event) {
    event.preventDefault();
    if (repoSettingsBusy) {
      return;
    }
    var token = repoSettingsToken;
    if (token === null || !tokenIsCurrent("repoSettings", token)) {
      return;
    }
    var errorNode = byId("repo-settings-error");
    if (errorNode) {
      errorNode.textContent = "";
      errorNode.hidden = true;
    }
    var input = byId("repo-url");
    var value = normalizeRepoUrlInput(input ? input.value : "");
    var save = byId("repo-settings-save");
    var previousLabel = save ? save.textContent : null;
    repoSettingsBusy = true;
    if (save) {
      save.disabled = true;
      save.setAttribute("aria-busy", "true");
      save.textContent = "Saving…";
    }
    try {
      var data = await apiFetch("/api/examples/settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ repo_url: value }),
      });
      if (!tokenIsCurrent("repoSettings", token)) {
        return;
      }
      var dialog = byId("repo-settings-dialog");
      if (dialog && dialog.open) {
        closeDialog("repo-settings-dialog");
      }
      var saved = data && data.repo_url ? String(data.repo_url) : "";
      showToast(
        saved ? "Repository saved: " + saved : "Repository setting cleared."
      );
      if (currentPath() === "/examples") {
        await loadExamples();
      }
    } catch (err) {
      if (tokenIsCurrent("repoSettings", token)) {
        if (errorNode) {
          errorNode.textContent =
            err && err.message
              ? err.message
              : "Could not save repository settings.";
          errorNode.hidden = false;
        }
      }
    } finally {
      repoSettingsBusy = false;
      if (tokenIsCurrent("repoSettings", token) && save) {
        save.disabled = false;
        save.setAttribute("aria-busy", "false");
        if (typeof previousLabel === "string") {
          save.textContent = previousLabel;
        }
      }
    }
  }

  // --- routing ------------------------------------------------------------

  function safeDecode(value) {
    try {
      return decodeURIComponent(value);
    } catch (err) {
      // A malformed percent escape in the hash must never break routing.
      return value;
    }
  }

  function parseQuery(text) {
    var result = {};
    if (!text) {
      return result;
    }
    var pairs = text.split("&");
    for (var i = 0; i < pairs.length; i += 1) {
      var pair = pairs[i];
      if (!pair) {
        continue;
      }
      var eq = pair.indexOf("=");
      var key = eq === -1 ? pair : pair.slice(0, eq);
      var value = eq === -1 ? "" : pair.slice(eq + 1);
      result[safeDecode(key)] = safeDecode(value);
    }
    return result;
  }

  function setHash(value) {
    if (window.location.hash !== value) {
      window.location.hash = value;
    }
  }

  function currentPath() {
    var raw = window.location.hash || "#/";
    var withoutHash = raw.replace(/^#/, "");
    var path = withoutHash.split("?")[0];
    return path || "/";
  }

  function route() {
    // Invalidate any in-flight detail/examples response and any open modals so
    // a late reply or an old dialog can never act on the route the user is now
    // on.
    nextToken("detail");
    nextToken("detailOpen");
    nextToken("examples");
    nextToken("examplesInstall");
    closeDialog("connect-dialog");
    setSidebarOpen(false);
    var raw = window.location.hash || "#/";
    var withoutHash = raw.replace(/^#/, "");
    var parts = withoutHash.split("?");
    var path = parts[0] || "/";
    var query = parseQuery(parts[1] || "");

    if (path === "/" || path === "") {
      showView("plugins");
      currentSlug = null;
      lastDetail = null;
      closeDialog("detail-dialog");
      loadSummaries();
      return;
    }

    if (path === "/examples") {
      showView("examples");
      currentSlug = null;
      lastDetail = null;
      closeDialog("detail-dialog");
      resetExamplesView();
      loadExamples();
      return;
    }

    if (path === "/settings") {
      showView("settings");
      currentSlug = null;
      lastDetail = null;
      closeDialog("detail-dialog");
      loadSummaries();
      return;
    }

    var match = path.match(/^\/plugins\/([^/]+)$/);
    if (match) {
      showView("plugins");
      var slug = safeDecode(match[1]);
      // Bind the visible detail and the action target to the route immediately,
      // before the fetch resolves.
      currentSlug = slug;
      renderDetailLoading(slug);
      if (query.oauth) {
        // The OAuth result is displayed and then cleared: it must never be
        // persisted or reused, so rewrite the URL without the query.
        history.replaceState(null, "", "#/plugins/" + encodeURIComponent(slug));
      }
      openDetail(slug, query.oauth || null);
      return;
    }

    setHash("#/");
  }

  // --- wiring -------------------------------------------------------------

  async function handleRefreshClick() {
    var previousLabel = setButtonBusy("refresh-plugins", true, "Refreshing…");
    try {
      await loadSummaries();
    } finally {
      clearButtonBusy("refresh-plugins", previousLabel);
    }
  }

  function closeOnBackdrop(dialogId) {
    var dialog = byId(dialogId);
    if (!dialog) {
      return;
    }
    dialog.addEventListener("click", function (event) {
      if (event && event.target === dialog) {
        closeDialog(dialogId);
      }
    });
  }

  function bindEvents() {
    byId("logout").addEventListener("click", doLogout);
    byId("refresh-plugins").addEventListener("click", handleRefreshClick);
    byId("import-button").addEventListener("click", doImport);

    byId("sidebar-toggle").addEventListener("click", toggleSidebar);
    byId("sidebar-backdrop").addEventListener("click", function () {
      setSidebarOpen(false);
    });
    var navIds = ["nav-plugins", "nav-examples", "nav-settings"];
    for (var n = 0; n < navIds.length; n += 1) {
      (function (id) {
        var link = byId(id);
        if (link) {
          link.addEventListener("click", function () {
            setSidebarOpen(false);
          });
        }
      })(navIds[n]);
    }

    byId("examples-refresh").addEventListener("click", handleExamplesRefresh);
    byId("examples-replace").addEventListener("change", onExamplesReplaceChange);
    byId("examples-add-selected").addEventListener("click", addSelectedExamples);
    byId("examples-open-settings").addEventListener(
      "click",
      openRepoSettingsDialog
    );

    byId("repo-settings-button").addEventListener(
      "click",
      openRepoSettingsDialog
    );
    byId("repo-settings-cancel").addEventListener("click", function () {
      closeDialog("repo-settings-dialog");
    });
    byId("repo-settings-form").addEventListener("submit", submitRepoSettings);
    closeOnBackdrop("repo-settings-dialog");

    byId("backup-download").addEventListener("click", doBackup);
    byId("backup-select-all").addEventListener("click", function () {
      setBackupSelection(true);
    });
    byId("backup-select-none").addEventListener("click", function () {
      setBackupSelection(false);
    });
    byId("restore-button").addEventListener("click", doRestore);

    byId("detail-close").addEventListener("click", function () {
      closeDialog("detail-dialog");
    });
    byId("detail-copy-endpoint").addEventListener("click", function () {
      copyText(byId("detail-endpoint").textContent);
    });
    byId("detail-copy-callback").addEventListener("click", function () {
      copyText(byId("detail-callback").textContent);
    });
    byId("detail-refresh-logs").addEventListener("click", refreshLogs);
    byId("detail-multiplex").addEventListener("change", doToggleMultiplex);
    byId("detail-connect").addEventListener("click", function () {
      connectRequestedAccount = "default";
      openConnectDialog();
    });
    byId("detail-add-account").addEventListener("click", function () {
      openAccountDialog(null);
    });
    byId("detail-sign-in").addEventListener("click", doSignIn);
    byId("detail-disconnect").addEventListener("click", doDisconnect);
    byId("detail-reload").addEventListener("click", doReload);
    byId("detail-remove").addEventListener("click", doRemove);

    byId("connect-cancel").addEventListener("click", function () {
      closeDialog("connect-dialog");
    });
    byId("account-cancel").addEventListener("click", function () {
      closeDialog("account-dialog");
    });
    byId("account-form").addEventListener("submit", submitAccountForm);
    closeOnBackdrop("account-dialog");
    byId("connect-mode").addEventListener("change", updateConnectFields);
    byId("connect-account").addEventListener("change", function () {
      connectAccountId = byId("connect-account").value || "default";
      populateOAuthSourceOptions();
      updateConnectInfo();
    });
    byId("connect-oauth-source").addEventListener("change", updateOAuthSourceFields);
    byId("connect-form").addEventListener("submit", submitConnect);

    closeOnBackdrop("connect-dialog");
    closeOnBackdrop("detail-dialog");

    byId("connect-dialog").addEventListener("close", function () {
      connectSlug = null;
      connectDialogToken = null;
    });

    byId("detail-dialog").addEventListener("close", function () {
      currentSlug = null;
      lastDetail = null;
      if (/^\/plugins\//.test(currentPath())) {
        setHash("#/");
      }
    });

    window.addEventListener("keydown", function (event) {
      if (event && event.key === "Escape" && sidebarIsOpen()) {
        setSidebarOpen(false);
      }
    });
    window.addEventListener("hashchange", route);
  }

  async function init() {
    bindEvents();
    setSidebarOpen(false);
    var authenticated = await guardSession();
    if (!authenticated) {
      return;
    }
    route();
  }

  init();
})();
