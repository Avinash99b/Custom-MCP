"""Behavioural regressions for the dashboard's async route handling.

Runs the real, unmodified ``static/app.js`` inside a minimal DOM harness under
Node and reproduces three routing defects:

* a slow detail response for an old slug must not render over the current route;
* an already-open connect dialog must not submit credentials to a plugin the user
  navigated to;
* a completed action's detail refresh must not invalidate the current route's
  pending detail request.

Skipped when Node is unavailable; the source-level checks in
``test_dashboard_source.py`` still run everywhere.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

NODE = shutil.which("node")
STATIC_DIR = Path(__file__).resolve().parents[2] / "src" / "custom_mcp" / "static"

_HARNESS = r"""
const fs = require("fs");
const vm = require("vm");

const source = fs.readFileSync(process.argv[2], "utf8");
const html = fs.readFileSync(process.argv[3], "utf8");
const scenario = process.argv[4] || "race";

class ClassList {
  constructor() { this.set = new Set(); }
  add(c) { this.set.add(c); }
  remove(c) { this.set.delete(c); }
  contains(c) { return this.set.has(c); }
}

class El {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this._children = [];
    this._text = "";
    this.hidden = false;
    this.value = "";
    this.className = "";
    this.classList = new ClassList();
    this._listeners = {};
    this.open = false;
    this.attributes = {};
    this.files = null;
    this.id = "";
    this.checked = false;
  }
  get firstChild() { return this._children.length ? this._children[0] : null; }
  appendChild(c) {
    if (c && c.isFragment && c._children) {
      for (const child of c._children) { this._children.push(child); }
      c._children = [];
      return c;
    }
    this._children.push(c);
    return c;
  }
  removeChild(c) {
    const i = this._children.indexOf(c);
    if (i >= 0) { this._children.splice(i, 1); }
    return c;
  }
  setAttribute(k, v) {
    this.attributes[k] = String(v);
    if (k === "id") { this.id = String(v); }
    if (k === "value") { this.value = String(v); }
  }
  addEventListener(type, fn) {
    (this._listeners[type] = this._listeners[type] || []).push(fn);
  }
  dispatch(type) {
    (this._listeners[type] || []).slice().forEach((fn) =>
      fn({ preventDefault() {}, target: this })
    );
  }
  get textContent() { return this._text; }
  set textContent(v) { this._text = v; this._children = []; }
  showModal() { this.open = true; }
  close() { this.open = false; this.dispatch("close"); }
}

class FormDataStub { append() {} }

const tick = () => new Promise((r) => setImmediate(r));

const detail = (slug, status) => ({
  slug,
  load_state: "loaded",
  status: status || "not_connected",
  auth_methods: ["api_key"],
  auth_mode: null,
  tools: [],
  secret_names: [],
  warnings: [],
  logs: [],
  manifest: { name: slug },
});

function urlSlug(url) {
  const match = url.match(/\/api\/plugins\/([^/?]+)/);
  return match ? decodeURIComponent(match[1]) : "";
}

function makeEnv() {
  const registry = {};
  for (const m of html.matchAll(/id="([^"]+)"/g)) {
    const el = new El("div");
    el.id = m[1];
    registry[m[1]] = el;
  }
  const document = {
    getElementById(id) {
      if (!registry[id]) { registry[id] = new El("div"); }
      return registry[id];
    },
    createElement(tag) { return new El(tag); },
    createTextNode(text) { return { __text: String(text) }; },
    createDocumentFragment() {
      const f = new El("#fragment");
      f.isFragment = true;
      return f;
    },
  };

  const listeners = {};
  const deleteCalls = [];
  const connectPosts = [];
  const confirmMessages = [];
  const replaced = [];
  const assigned = [];
  const restorePosts = [];
  const pluginsCalls = [];
  const exampleGets = [];
  const exampleSettingsCalls = [];
  const exampleInstallPosts = [];
  let exampleSettingsValue = null;
  let examplesResponse = {
    configured: false,
    repo_url: null,
    branch: null,
    examples: [],
    warnings: [],
  };
  let examplesDeferred = false;
  const examplesPending = [];
  let installResponse = {
    results: [],
    summary: { installed: 0, replaced: 0, exists: 0, failed: 0 },
  };
  let settingsPutError = null;
  let currentHash = "";
  const location = {
    get hash() { return currentHash; },
    set hash(v) { currentHash = String(v); },
    href: "https://mcp.example.com/",
    replace(u) { replaced.push(u); },
    assign(u) { assigned.push(u); },
  };
  const history = {
    replaceState(_a, _b, url) {
      if (typeof url === "string" && url.startsWith("#")) { currentHash = url; }
    },
  };

  function makeResponse(status, body) {
    return {
      ok: status >= 200 && status < 300,
      status,
      async text() { return body === undefined ? "" : JSON.stringify(body); },
    };
  }

  const pluginRow = (slug, display, status, auth) => ({
    slug,
    display_name: display,
    status,
    load_state: "loaded",
    version: "1.0.0",
    tool_names: [],
    auth_methods: [auth],
  });

  const detailPending = {};
  const reloadPending = {};
  const deletePending = {};
  const connectPending = {};
  const disconnectPending = {};
  function fetchStub(url, init) {
    const method = ((init && init.method) || "GET").toUpperCase();
    if (url === "/api/session") return Promise.resolve(makeResponse(200, { authenticated: true }));
    if (url === "/api/plugins" && method === "GET") {
      pluginsCalls.push(url);
      return Promise.resolve(makeResponse(200, {
        plugins: [
          pluginRow("hello", "Hello", "connected", "none"),
          pluginRow("apikey-demo", "apikey_demo", "not_connected", "api_key"),
        ],
      }));
    }
    if (url === "/api/examples/settings") {
      if (method === "GET") {
        return Promise.resolve(makeResponse(200, { repo_url: exampleSettingsValue }));
      }
      if (method === "PUT") {
        const body = init && init.body ? JSON.parse(init.body) : null;
        exampleSettingsCalls.push({
          method,
          body,
          headers: init && init.headers ? init.headers : {},
        });
        if (settingsPutError) return Promise.resolve(settingsPutError);
        exampleSettingsValue = body && body.repo_url ? body.repo_url : null;
        return Promise.resolve(makeResponse(200, { repo_url: exampleSettingsValue }));
      }
    }
    if (url === "/api/examples" && method === "GET") {
      exampleGets.push(url);
      let responseBody = examplesResponse;
      if (!responseBody.configured && exampleSettingsValue) {
        responseBody = {
          configured: true,
          repo_url: exampleSettingsValue,
          branch: "main",
          examples: [],
          warnings: [],
        };
      } else if (responseBody.configured && exampleSettingsValue && !responseBody.repo_url) {
        responseBody = Object.assign({}, responseBody, { repo_url: exampleSettingsValue });
      }
      if (examplesDeferred) {
        return new Promise((resolve) => { examplesPending.push(resolve); });
      }
      return Promise.resolve(makeResponse(200, responseBody));
    }
    if (url === "/api/examples/install" && method === "POST") {
      const body = init && init.body ? JSON.parse(init.body) : null;
      exampleInstallPosts.push({
        url,
        body,
        headers: init && init.headers ? init.headers : {},
      });
      if (examplesResponse && Array.isArray(examplesResponse.examples)) {
        examplesResponse.examples = examplesResponse.examples.map((ex) => {
          if (body && Array.isArray(body.slugs) && body.slugs.indexOf(ex.slug) !== -1) {
            return Object.assign({}, ex, {
              installed: true,
              installed_version: ex.version || "1.0.0",
            });
          }
          return ex;
        });
      }
      return Promise.resolve(makeResponse(200, installResponse));
    }
    if (url.indexOf("/api/restore") === 0 && method === "POST") {
      restorePosts.push(url);
      return Promise.resolve(makeResponse(200, {
        format_version: 1,
        results: [
          { slug: "hello", outcome: "restored", status: "connected", detail: null },
          { slug: "apikey-demo", outcome: "skipped", status: "not_connected", detail: null },
        ],
        restored: ["hello"],
        skipped: ["apikey-demo"],
        failed: [],
      }));
    }
    if (method === "DELETE") {
      deleteCalls.push(url);
      return new Promise((resolve) => { deletePending[url] = resolve; });
    }
    if (/\/connect$/.test(url) && method === "POST") {
      connectPosts.push({ url, body: init && init.body ? JSON.parse(init.body) : null });
      return new Promise((resolve) => { connectPending[url] = resolve; });
    }
    if (/\/reload$/.test(url) && method === "POST") {
      return new Promise((resolve) => { reloadPending[url] = resolve; });
    }
    if (/\/disconnect$/.test(url) && method === "POST") {
      return new Promise((resolve) => { disconnectPending[url] = resolve; });
    }
    if (/^\/api\/plugins\/[^/?]+$/.test(url) && method === "GET") {
      return new Promise((resolve) => {
        (detailPending[url] = detailPending[url] || []).push(resolve);
      });
    }
    if (url.indexOf("/logs") !== -1) return Promise.resolve(makeResponse(200, { logs: [] }));
    return Promise.resolve(makeResponse(200, {}));
  }

  const windowObj = {
    location,
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    confirm(message) { confirmMessages.push(message); return true; },
    setTimeout() { return 0; },
    clearTimeout() {},
  };

  const sandbox = {
    window: windowObj,
    document,
    navigator: { clipboard: { writeText: async () => {} } },
    history,
    fetch: fetchStub,
    console,
    FormData: FormDataStub,
  };
  vm.createContext(sandbox);

  return {
    sandbox, registry, listeners, deleteCalls, connectPosts, confirmMessages,
    replaced, assigned, restorePosts, detailPending, reloadPending, deletePending,
    connectPending, disconnectPending, makeResponse,
    pluginsCalls, exampleGets, exampleSettingsCalls, exampleInstallPosts,
    examplesPending,
    setExampleSettingsValue(v) { exampleSettingsValue = v; },
    setExamplesResponse(v) { examplesResponse = v; },
    setExamplesDeferred(v) { examplesDeferred = !!v; },
    resolveExamples(resp) {
      const resolve = examplesPending.shift();
      if (resolve) { resolve(resp || makeResponse(200, examplesResponse)); }
    },
    setInstallResponse(v) { installResponse = v; },
    setSettingsPutError(v) { settingsPutError = v; },
    setHash(v) { currentHash = v; },
    getHash() { return currentHash; },
    fireHash() { (listeners["hashchange"] || []).slice().forEach((fn) => fn({})); },
    pendingDetail(slug) {
      return Object.keys(detailPending).find((u) => u.endsWith(slug));
    },
    detailQueue(slug) {
      const url = Object.keys(detailPending).find((u) => u.endsWith(slug));
      return detailPending[url] || [];
    },
    resolveDetail(slug, resp) {
      const queue = this.detailQueue(slug);
      const resolve = queue.shift();
      resolve(resp);
    },
    pendingReload(slug) {
      return Object.keys(reloadPending).find((u) => u.endsWith(slug + "/reload"));
    },
    pendingDelete(slug) {
      return Object.keys(deletePending).find((u) => u.endsWith(slug));
    },
    pendingConnect(slug) {
      return Object.keys(connectPending).find((u) => u.endsWith(slug + "/connect"));
    },
    pendingDisconnect(slug) {
      return Object.keys(disconnectPending).find((u) => u.endsWith(slug + "/disconnect"));
    },
  };
}

// The later route must win even when the older detail response resolves last,
// and the lifecycle action must target the visible route.
async function scenarioRace() {
  const env = makeEnv();
  vm.runInContext(source, env.sandbox, { filename: "app.js" });
  await tick();
  await tick();

  env.setHash("#/plugins/hello");
  env.fireHash();
  await tick();
  env.setHash("#/plugins/gate-key");
  env.fireHash();
  await tick();

  env.resolveDetail("gate-key", env.makeResponse(200, detail("gate-key")));
  await tick();
  await tick();
  env.resolveDetail("hello", env.makeResponse(200, detail("hello")));
  await tick();
  await tick();

  const result = {
    detail_slug: env.registry["detail-slug"].textContent,
    dialog_open: env.registry["detail-dialog"].open,
  };
  env.registry["detail-remove"].dispatch("click");
  await tick();
  await tick();
  result.delete_calls = env.deleteCalls.slice();
  result.confirm_messages = env.confirmMessages.slice();
  return result;
}

// A connect dialog opened for one plugin must not deliver its credential to a
// plugin the user navigates to before submitting.
async function scenarioConnectNavigate() {
  const env = makeEnv();
  vm.runInContext(source, env.sandbox, { filename: "app.js" });
  await tick();
  await tick();

  env.setHash("#/plugins/alpha-key");
  env.fireHash();
  await tick();
  env.resolveDetail("alpha-key", env.makeResponse(200, detail("alpha-key")));
  await tick();
  await tick();

  env.registry["detail-connect"].dispatch("click");
  env.registry["connect-mode"].value = "api_key";
  env.registry["connect-key"].value = "dummy-key-intended-for-alpha";

  env.setHash("#/plugins/beta-key");
  env.fireHash();
  await tick();

  env.registry["connect-form"].dispatch("submit");
  await tick();
  await tick();

  return {
    connect_posts: env.connectPosts.slice(),
    connect_dialog_open: env.registry["connect-dialog"].open,
    connect_error: env.registry["connect-error"].textContent,
  };
}

// A completed old action's refresh must not invalidate the new route's pending
// detail request.
async function scenarioOldRefresh() {
  const env = makeEnv();
  vm.runInContext(source, env.sandbox, { filename: "app.js" });
  await tick();
  await tick();

  env.setHash("#/plugins/alpha-key");
  env.fireHash();
  await tick();
  env.resolveDetail("alpha-key", env.makeResponse(200, detail("alpha-key")));
  await tick();
  await tick();

  env.registry["detail-reload"].dispatch("click");
  await tick();

  env.setHash("#/plugins/beta-key");
  env.fireHash();
  await tick();

  env.reloadPending[env.pendingReload("alpha-key")](env.makeResponse(200, detail("alpha-key")));
  await tick();
  await tick();
  env.resolveDetail("beta-key", env.makeResponse(200, detail("beta-key")));
  await tick();
  await tick();

  return {
    detail_slug: env.registry["detail-slug"].textContent,
    detail_status: env.registry["detail-status"].textContent,
  };
}

// Control: submitting without navigating still connects the intended plugin.
async function scenarioConnectNormal() {
  const env = makeEnv();
  vm.runInContext(source, env.sandbox, { filename: "app.js" });
  await tick();
  await tick();

  env.setHash("#/plugins/alpha-key");
  env.fireHash();
  await tick();
  env.resolveDetail("alpha-key", env.makeResponse(200, detail("alpha-key")));
  await tick();
  await tick();

  env.registry["detail-connect"].dispatch("click");
  env.registry["connect-mode"].value = "api_key";
  env.registry["connect-key"].value = "legit-key";
  env.registry["connect-form"].dispatch("submit");
  await tick();
  await tick();

  return { connect_posts: env.connectPosts.slice() };
}

// An old connect completion must not clear or close a newer connect dialog.
async function scenarioOldConnectCompletion() {
  const env = makeEnv();
  vm.runInContext(source, env.sandbox, { filename: "app.js" });
  await tick();
  await tick();

  env.setHash("#/plugins/alpha-key");
  env.fireHash();
  await tick();
  env.resolveDetail("alpha-key", env.makeResponse(200, detail("alpha-key")));
  await tick();
  await tick();

  env.registry["detail-connect"].dispatch("click");
  env.registry["connect-mode"].value = "api_key";
  env.registry["connect-key"].value = "dummy-alpha";
  env.registry["connect-form"].dispatch("submit");
  await tick();

  env.setHash("#/");
  env.fireHash();
  await tick();
  env.setHash("#/plugins/beta-key");
  env.fireHash();
  await tick();
  env.resolveDetail("beta-key", env.makeResponse(200, detail("beta-key")));
  await tick();
  await tick();
  env.registry["detail-connect"].dispatch("click");
  env.registry["connect-mode"].value = "api_key";
  env.registry["connect-key"].value = "dummy-beta";

  env.connectPending[env.pendingConnect("alpha-key")](env.makeResponse(200, detail("alpha-key")));
  await tick();
  await tick();

  return {
    connect_dialog_open: env.registry["connect-dialog"].open,
    connect_key: env.registry["connect-key"].value,
    connect_posts: env.connectPosts.slice(),
  };
}

// An old remove completion must not close the route the user has since opened.
async function scenarioOldRemoveCompletion() {
  const env = makeEnv();
  vm.runInContext(source, env.sandbox, { filename: "app.js" });
  await tick();
  await tick();

  env.setHash("#/plugins/alpha-key");
  env.fireHash();
  await tick();
  env.resolveDetail("alpha-key", env.makeResponse(200, detail("alpha-key")));
  await tick();
  await tick();

  env.registry["detail-remove"].dispatch("click");
  await tick();

  env.setHash("#/");
  env.fireHash();
  await tick();
  env.setHash("#/plugins/hello");
  env.fireHash();
  await tick();
  env.resolveDetail("hello", env.makeResponse(200, detail("hello")));
  await tick();
  await tick();

  env.deletePending[env.pendingDelete("alpha-key")](env.makeResponse(204));
  await tick();
  await tick();

  return {
    hash: env.getHash(),
    detail_slug: env.registry["detail-slug"].textContent,
    dialog_open: env.registry["detail-dialog"].open,
    delete_calls: env.deleteCalls.slice(),
  };
}

// Cancelling and reopening Connect for the *same* plugin must not let an older
// completion clear/close the newer dialog.
async function scenarioSamePluginReopen() {
  const env = makeEnv();
  vm.runInContext(source, env.sandbox, { filename: "app.js" });
  await tick();
  await tick();

  env.setHash("#/plugins/alpha-key");
  env.fireHash();
  await tick();
  env.resolveDetail("alpha-key", env.makeResponse(200, detail("alpha-key")));
  await tick();
  await tick();

  env.registry["detail-connect"].dispatch("click");
  env.registry["connect-mode"].value = "api_key";
  env.registry["connect-key"].value = "dummy-alpha";
  env.registry["connect-form"].dispatch("submit");
  await tick();

  env.registry["connect-cancel"].dispatch("click");
  await tick();

  env.registry["detail-connect"].dispatch("click");
  env.registry["connect-mode"].value = "api_key";
  env.registry["connect-key"].value = "dummy-alpha-retry";

  env.connectPending[env.pendingConnect("alpha-key")](env.makeResponse(200, detail("alpha-key")));
  await tick();
  await tick();

  const afterOld = {
    dialog_open: env.registry["connect-dialog"].open,
    key: env.registry["connect-key"].value,
  };

  env.registry["connect-form"].dispatch("submit");
  await tick();
  await tick();

  return {
    after_old: afterOld,
    connect_posts: env.connectPosts.slice(),
  };
}

// Returning to a route while an older action's refresh is in flight must still
// open that route's detail dialog.
async function scenarioReturnDuringAction() {
  const env = makeEnv();
  vm.runInContext(source, env.sandbox, { filename: "app.js" });
  await tick();
  await tick();

  env.setHash("#/plugins/alpha-key");
  env.fireHash();
  await tick();
  env.resolveDetail("alpha-key", env.makeResponse(200, detail("alpha-key")));
  await tick();
  await tick();

  env.registry["detail-connect"].dispatch("click");
  env.registry["connect-mode"].value = "api_key";
  env.registry["connect-key"].value = "dummy-alpha";
  env.registry["connect-form"].dispatch("submit");
  await tick();

  env.setHash("#/");
  env.fireHash();
  await tick();
  env.setHash("#/plugins/alpha-key");
  env.fireHash();
  await tick();

  // Complete the old connect and let its follow-up refresh start, then complete
  // the returned navigation's own detail response.
  env.connectPending[env.pendingConnect("alpha-key")](env.makeResponse(200, detail("alpha-key")));
  await tick();
  await tick();
  const queue = env.detailQueue("alpha-key");
  queue[1](env.makeResponse(200, detail("alpha-key")));
  await tick();
  await tick();
  queue[0](env.makeResponse(200, detail("alpha-key")));
  await tick();
  await tick();

  return {
    hash: env.getHash(),
    detail_open: env.registry["detail-dialog"].open,
    detail_slug: env.registry["detail-slug"].textContent,
  };
}

// A late navigation response must open its dialog without overwriting fresher
// data rendered by a newer post-action refresh.
async function scenarioOpenerAfterRefresh() {
  const env = makeEnv();
  vm.runInContext(source, env.sandbox, { filename: "app.js" });
  await tick();
  await tick();

  env.setHash("#/plugins/alpha-key");
  env.fireHash();
  await tick();
  env.resolveDetail("alpha-key", env.makeResponse(200, detail("alpha-key", "connected")));
  await tick();
  await tick();

  env.registry["detail-disconnect"].dispatch("click");
  await tick();

  env.setHash("#/");
  env.fireHash();
  await tick();
  env.setHash("#/plugins/alpha-key");
  env.fireHash();
  await tick();

  env.disconnectPending[env.pendingDisconnect("alpha-key")](
    env.makeResponse(200, detail("alpha-key", "not_connected"))
  );
  await tick();
  await tick();

  const queue = env.detailQueue("alpha-key");
  queue[1](env.makeResponse(200, detail("alpha-key", "not_connected")));
  await tick();
  await tick();
  queue[0](env.makeResponse(200, detail("alpha-key", "connected")));
  await tick();
  await tick();

  return {
    detail_status: env.registry["detail-status"].textContent,
    detail_open: env.registry["detail-dialog"].open,
  };
}

// The backup controls navigate to /api/backup (optionally with a subset) and
// the restore control posts multipart to /api/restore and renders the results.
function checkboxBySlug(env, slug) {
  const rows = env.registry["backup-plugins"]._children;
  for (const row of rows) {
    const cb = row._children && row._children[0];
    if (cb && cb.value === slug) { return cb; }
  }
  return null;
}

async function scenarioBackupRestore() {
  const env = makeEnv();
  vm.runInContext(source, env.sandbox, { filename: "app.js" });
  await tick();
  await tick();

  const assignedFullBefore = env.assigned.slice();

  // Subset: tick one plugin, then download.
  const cb = checkboxBySlug(env, "hello");
  cb.checked = true;
  cb.dispatch("change");
  await tick();
  env.registry["backup-download"].dispatch("click");
  await tick();
  const subsetUrl = env.assigned[env.assigned.length - 1];

  // Clear the selection: the next download backs up everything.
  env.registry["backup-select-none"].dispatch("click");
  await tick();
  env.registry["backup-download"].dispatch("click");
  await tick();
  const fullUrl = env.assigned[env.assigned.length - 1];

  // Restore with the replace mode and a slug filter.
  env.registry["restore-file"].files = [{ name: "backup.zip" }];
  env.registry["restore-mode"].value = "replace";
  env.registry["restore-slugs"].value = "hello";
  env.registry["restore-button"].dispatch("click");
  await tick();
  await tick();

  return {
    assigned_full_before: assignedFullBefore,
    subset_url: subsetUrl,
    full_url: fullUrl,
    restore_posts: env.restorePosts.slice(),
    restore_summary: env.registry["restore-summary"].textContent,
    result_count: env.registry["restore-result-list"]._children.length,
  };
}

// An OAuth connect that returns a sign-in URL must navigate the browser there
// and clear the entered client credentials.
async function scenarioOauthRedirect() {
  const env = makeEnv();
  vm.runInContext(source, env.sandbox, { filename: "app.js" });
  await tick();
  await tick();

  env.setHash("#/plugins/alpha-key");
  env.fireHash();
  await tick();
  const oauthDetail = detail("alpha-key");
  oauthDetail.auth_methods = ["oauth"];
  env.resolveDetail("alpha-key", env.makeResponse(200, oauthDetail));
  await tick();
  await tick();

  env.registry["detail-connect"].dispatch("click");
  env.registry["connect-mode"].value = "oauth";
  env.registry["connect-client-id"].value = "client-abc";
  env.registry["connect-client-secret"].value = "shh-secret";
  env.registry["connect-form"].dispatch("submit");
  await tick();

  const pending = Object.assign(detail("alpha-key"), {
    status: "oauth_required",
    redirect_url: "https://provider.example/authorize?state=xyz&code_challenge=abc",
  });
  env.connectPending[env.pendingConnect("alpha-key")](env.makeResponse(200, pending));
  await tick();
  await tick();

  return {
    connect_posts: env.connectPosts.slice(),
    assigned: env.assigned.slice(),
    dialog_open: env.registry["connect-dialog"].open,
    client_id: env.registry["connect-client-id"].value,
    client_secret: env.registry["connect-client-secret"].value,
  };
}

// The one-click Sign In action posts empty OAuth credentials and follows an
// absolute http(s) redirect_url without touching the connect dialog.
async function scenarioSignInRedirect() {
  const env = makeEnv();
  vm.runInContext(source, env.sandbox, { filename: "app.js" });
  await tick();
  await tick();

  env.setHash("#/plugins/alpha-key");
  env.fireHash();
  await tick();
  const oauthDetail = detail("alpha-key");
  oauthDetail.auth_methods = ["oauth"];
  env.resolveDetail("alpha-key", env.makeResponse(200, oauthDetail));
  await tick();
  await tick();

  const visible = !env.registry["detail-sign-in"].hidden;
  env.registry["detail-sign-in"].dispatch("click");
  await tick();
  env.connectPending[env.pendingConnect("alpha-key")](env.makeResponse(200, Object.assign(
    detail("alpha-key"),
    { status: "oauth_required", redirect_url: "https://provider.example/sign-in" }
  )));
  await tick();
  await tick();

  return {
    visible,
    connect_posts: env.connectPosts.slice(),
    assigned: env.assigned.slice(),
  };
}

// A non-http redirect_url is ignored; the handler refreshes the detail and
// reports success while reusing the stored credentials.
async function scenarioSignInRejectRedirect() {
  const env = makeEnv();
  vm.runInContext(source, env.sandbox, { filename: "app.js" });
  await tick();
  await tick();

  env.setHash("#/plugins/alpha-key");
  env.fireHash();
  await tick();
  const oauthDetail = detail("alpha-key");
  oauthDetail.auth_methods = ["oauth"];
  oauthDetail.secret_names = ["core.oauth_client_id"];
  env.resolveDetail("alpha-key", env.makeResponse(200, oauthDetail));
  await tick();
  await tick();

  env.registry["detail-sign-in"].dispatch("click");
  await tick();
  env.connectPending[env.pendingConnect("alpha-key")](env.makeResponse(200, Object.assign(
    detail("alpha-key"),
    { status: "connected", redirect_url: "javascript:alert(1)" }
  )));
  await tick();
  await tick();
  const queue = env.detailQueue("alpha-key");
  const refreshed = detail("alpha-key", "connected");
  refreshed.auth_methods = ["oauth"];
  refreshed.secret_names = ["core.oauth_client_id"];
  queue[0](env.makeResponse(200, refreshed));
  await tick();
  await tick();

  return {
    assigned: env.assigned.slice(),
    toast: env.registry["toast"].textContent,
    detail_status: env.registry["detail-status"].textContent,
  };
}

// A 422 from the Sign In endpoint re-enables the button and surfaces the error.
async function scenarioSignInError() {
  const env = makeEnv();
  vm.runInContext(source, env.sandbox, { filename: "app.js" });
  await tick();
  await tick();

  env.setHash("#/plugins/alpha-key");
  env.fireHash();
  await tick();
  const oauthDetail = detail("alpha-key");
  oauthDetail.auth_methods = ["oauth"];
  env.resolveDetail("alpha-key", env.makeResponse(200, oauthDetail));
  await tick();
  await tick();

  env.registry["detail-sign-in"].dispatch("click");
  await tick();
  env.connectPending[env.pendingConnect("alpha-key")](env.makeResponse(422, {
    error: { message: "A client id is required.", code: "validation_error" },
  }));
  await tick();
  await tick();

  return {
    button_disabled: env.registry["detail-sign-in"].disabled,
    toast: env.registry["toast"].textContent,
    banner: env.registry["error-banner"].textContent,
    assigned: env.assigned.slice(),
  };
}

// A stale sign-in completion (user already moved to another plugin) must not
// navigate the browser to the old plugin's provider.
async function scenarioSignInNavigateAwayRedirect() {
  const env = makeEnv();
  vm.runInContext(source, env.sandbox, { filename: "app.js" });
  await tick();
  await tick();

  env.setHash("#/plugins/alpha-key");
  env.fireHash();
  await tick();
  const oauthDetail = detail("alpha-key");
  oauthDetail.auth_methods = ["oauth"];
  oauthDetail.secret_names = ["core.oauth_client_id"];
  env.resolveDetail("alpha-key", env.makeResponse(200, oauthDetail));
  await tick();
  await tick();

  env.registry["detail-sign-in"].dispatch("click");
  await tick();
  env.setHash("#/plugins/beta-key");
  env.fireHash();
  await tick();

  env.connectPending[env.pendingConnect("alpha-key")](env.makeResponse(200, Object.assign(
    detail("alpha-key"),
    { status: "oauth_required", redirect_url: "https://provider.example/sign-in" }
  )));
  await tick();
  await tick();

  return {
    assigned: env.assigned.slice(),
    hash: env.getHash(),
  };
}

// A 200 response whose status is not "connected" and has no redirect must not
// report a successful sign-in.
async function scenarioSignInStatusError() {
  const env = makeEnv();
  vm.runInContext(source, env.sandbox, { filename: "app.js" });
  await tick();
  await tick();

  env.setHash("#/plugins/alpha-key");
  env.fireHash();
  await tick();
  const oauthDetail = detail("alpha-key");
  oauthDetail.auth_methods = ["oauth"];
  oauthDetail.secret_names = ["core.oauth_client_id"];
  env.resolveDetail("alpha-key", env.makeResponse(200, oauthDetail));
  await tick();
  await tick();

  env.registry["detail-sign-in"].dispatch("click");
  await tick();
  env.connectPending[env.pendingConnect("alpha-key")](env.makeResponse(200, Object.assign(
    detail("alpha-key"),
    { status: "error", redirect_url: "" }
  )));
  await tick();
  await tick();
  const queue = env.detailQueue("alpha-key");
  const refreshed = detail("alpha-key", "error");
  refreshed.auth_methods = ["oauth"];
  refreshed.secret_names = ["core.oauth_client_id"];
  queue[0](env.makeResponse(200, refreshed));
  await tick();
  await tick();

  return {
    assigned: env.assigned.slice(),
    toast: env.registry["toast"].textContent,
    button_disabled: env.registry["detail-sign-in"].disabled,
  };
}

function findTag(node, tag) {
  const out = [];
  const kids = node && node._children ? node._children : [];
  for (const child of kids) {
    if (!child) { continue; }
    if (child.tagName === tag) { out.push(child); }
    if (child._children) { out.push(...findTag(child, tag)); }
  }
  return out;
}

// Accounts render at the top for the active plugin, old accounts clear on route
// changes, tool schemas stay lazy until opened, and unchanged tool sections are
// not rebuilt on refresh.
async function scenarioAccountsAndTools() {
  const env = makeEnv();
  vm.runInContext(source, env.sandbox, { filename: "app.js" });
  await tick();
  await tick();

  env.setHash("#/plugins/alpha-key");
  env.fireHash();
  await tick();
  const rich = detail("alpha-key");
  rich.accounts = [{
    id: "default",
    label: "Default account",
    status: "connected",
    secret_names: ["api_key"],
    note: "main",
  }];
  rich.tools = [
    {
      name: "alpha_tool",
      description: "Does alpha",
      input_schema: { type: "object", properties: { x: { type: "string" } } },
    },
    { name: "beta_tool", description: "Does beta", input_schema: { type: "object" } },
  ];
  env.resolveDetail("alpha-key", env.makeResponse(200, rich));
  await tick();
  await tick();

  const accountRows = env.registry["detail-accounts"]._children.length;
  const toolNames = findTag(env.registry["detail-tools"], "H4").map((n) => n._text);
  const toolDescriptions = findTag(env.registry["detail-tools"], "P").map((n) => n._text);
  const preBeforeOpen = findTag(env.registry["detail-tools"], "PRE").length;
  const schemas = findTag(env.registry["detail-tools"], "DETAILS");
  schemas[0].open = true;
  schemas[0].dispatch("toggle");
  const preAfterOpen = findTag(env.registry["detail-tools"], "PRE");

  const firstToolNode = env.registry["detail-tools"]._children[0];
  env.registry["detail-multiplex"].checked = false;
  env.registry["detail-multiplex"].dispatch("change");
  await tick();
  await tick();
  if (env.detailQueue("alpha-key").length) {
    env.resolveDetail("alpha-key", env.makeResponse(200, rich));
  }
  await tick();
  await tick();
  await tick();
  const sameToolNode = env.registry["detail-tools"]._children[0] === firstToolNode;

  env.setHash("#/plugins/beta-key");
  env.fireHash();
  await tick();
  const loadingAccounts = env.registry["detail-accounts"]._children[0]._text;
  env.resolveDetail("beta-key", env.makeResponse(200, detail("beta-key")));
  await tick();
  await tick();
  const emptyAccounts = env.registry["detail-accounts"]._children.map((n) => n._text);

  return {
    account_rows: accountRows,
    tool_names: toolNames,
    tool_descriptions: toolDescriptions,
    pre_before_open: preBeforeOpen,
    pre_after_open_count: preAfterOpen.length,
    pre_after_open_text: preAfterOpen.length ? preAfterOpen[0]._text : "",
    same_tool_node: sameToolNode,
    loading_accounts: loadingAccounts,
    empty_accounts: emptyAccounts,
  };
}

// The connect helper text distinguishes a stored OAuth client id from none.
async function scenarioConnectInfo() {
  const env = makeEnv();
  vm.runInContext(source, env.sandbox, { filename: "app.js" });
  await tick();
  await tick();

  env.setHash("#/plugins/alpha-key");
  env.fireHash();
  await tick();
  const missingDetail = detail("alpha-key");
  missingDetail.auth_methods = ["oauth"];
  missingDetail.secret_names = [];
  env.resolveDetail("alpha-key", env.makeResponse(200, missingDetail));
  await tick();
  await tick();
  env.registry["detail-connect"].dispatch("click");
  const missing = env.registry["connect-info"].textContent;
  env.registry["connect-cancel"].dispatch("click");
  await tick();

  env.setHash("#/plugins/beta-key");
  env.fireHash();
  await tick();
  const apiKeyDetail = detail("beta-key");
  apiKeyDetail.auth_methods = ["api_key"];
  env.resolveDetail("beta-key", env.makeResponse(200, apiKeyDetail));
  await tick();
  await tick();
  const apiKeySignInHidden = env.registry["detail-sign-in"].hidden;

  env.setHash("#/plugins/alpha-key");
  env.fireHash();
  await tick();
  const storedDetail = detail("alpha-key");
  storedDetail.auth_methods = ["oauth"];
  storedDetail.secret_names = [
    "core.oauth_client_id",
    "core.oauth_client_secret",
  ];
  env.resolveDetail("alpha-key", env.makeResponse(200, storedDetail));
  await tick();
  await tick();
  const oauthSignInVisible = !env.registry["detail-sign-in"].hidden;
  env.registry["detail-connect"].dispatch("click");
  const stored = env.registry["connect-info"].textContent;

  return {
    missing,
    stored,
    api_key_sign_in_hidden: apiKeySignInHidden,
    oauth_sign_in_visible: oauthSignInVisible,
  };
}

// Navigation routes switch views, highlight the active sidebar link, and keep
// plugin detail routes over the plugins view.
async function scenarioRouteSwitch() {
  const env = makeEnv();
  vm.runInContext(source, env.sandbox, { filename: "app.js" });
  await tick();
  await tick();
  const snapshot = () => ({
    plugins_hidden: env.registry["view-plugins"].hidden,
    examples_hidden: env.registry["view-examples"].hidden,
    settings_hidden: env.registry["view-settings"].hidden,
    plugins_active: env.registry["nav-plugins"].classList.contains("active"),
    examples_active: env.registry["nav-examples"].classList.contains("active"),
    settings_active: env.registry["nav-settings"].classList.contains("active"),
    plugins_current: env.registry["nav-plugins"].attributes["aria-current"],
    examples_current: env.registry["nav-examples"].attributes["aria-current"],
    settings_current: env.registry["nav-settings"].attributes["aria-current"],
  });
  const result = { initial: snapshot() };
  env.setHash("#/examples");
  env.fireHash();
  await tick();
  await tick();
  result.examples = snapshot();
  env.setHash("#/settings");
  env.fireHash();
  await tick();
  await tick();
  result.settings = snapshot();
  env.setHash("#/plugins/hello");
  env.fireHash();
  await tick();
  env.resolveDetail("hello", env.makeResponse(200, detail("hello")));
  await tick();
  await tick();
  result.plugin_route = snapshot();
  result.plugin_dialog_open = env.registry["detail-dialog"].open;
  return result;
}

// Mobile navigation drawer opens from the header toggle and closes from the
// backdrop, Escape key, or a navigation link click.
async function scenarioMobileToggle() {
  const env = makeEnv();
  vm.runInContext(source, env.sandbox, { filename: "app.js" });
  await tick();
  await tick();
  const snapshot = () => ({
    open: env.registry["sidebar"].classList.contains("open"),
    backdrop_hidden: env.registry["sidebar-backdrop"].hidden,
    expanded: env.registry["sidebar-toggle"].attributes["aria-expanded"],
    label: env.registry["sidebar-toggle"].attributes["aria-label"],
  });
  const result = { initial: snapshot() };
  env.registry["sidebar-toggle"].dispatch("click");
  result.opened = snapshot();
  env.registry["sidebar-backdrop"].dispatch("click");
  result.closed_by_backdrop = snapshot();
  env.registry["sidebar-toggle"].dispatch("click");
  env.registry["nav-examples"].dispatch("click");
  result.closed_by_nav = snapshot();
  env.registry["sidebar-toggle"].dispatch("click");
  (env.listeners["keydown"] || []).forEach((fn) => fn({ key: "Escape" }));
  result.closed_by_escape = snapshot();
  return result;
}

// The examples view renders valid/installed/invalid rows, gates selection on
// the replace toggle, posts selected slugs, shows results, and reloads both the
// examples scan and plugin summaries.
async function scenarioExamplesInstall() {
  const env = makeEnv();
  env.setExamplesResponse({
    configured: true,
    repo_url: "https://github.com/acme/plugins",
    branch: "main",
    warnings: ["One example could not be parsed."],
    examples: [
      {
        slug: "sentry",
        display_name: "Sentry",
        description: "Sentry integration",
        version: "1.2.0",
        auth_modes: ["oauth", "api_key"],
        path: "examples/sentry",
        files: ["plugin.json", "plugin.py"],
        installed: false,
        installed_version: null,
        valid: true,
        error: null,
      },
      {
        slug: "linear",
        display_name: "Linear",
        description: "Linear integration",
        version: "2.0.0",
        auth_modes: ["api_key"],
        path: "examples/linear",
        files: ["plugin.json"],
        installed: true,
        installed_version: "1.0.0",
        valid: true,
        error: null,
      },
      {
        slug: "broken",
        display_name: "Broken",
        description: "Invalid example",
        version: "0.1.0",
        auth_modes: [],
        path: "examples/broken",
        files: [],
        installed: false,
        installed_version: null,
        valid: false,
        error: "Missing manifest",
      },
    ],
  });
  env.setInstallResponse({
    results: [
      { slug: "sentry", outcome: "installed", message: "Installed sentry." },
      { slug: "linear", outcome: "replaced", message: "Replaced linear." },
    ],
    summary: { installed: 1, replaced: 1, exists: 0, failed: 0 },
  });
  vm.runInContext(source, env.sandbox, { filename: "app.js" });
  await tick();
  await tick();
  const getsBefore = env.exampleGets.length;
  const pluginsBefore = env.pluginsCalls.length;
  env.setHash("#/examples");
  env.fireHash();
  await tick();
  await tick();
  await tick();
  const list = env.registry["examples-list"];
  const result = {
    gets_before: getsBefore,
    plugins_before: pluginsBefore,
    row_count: findTag(list, "ARTICLE").length,
    repo_url: env.registry["examples-repo-url"].textContent,
    branch: env.registry["examples-branch"].textContent,
    warnings_hidden: env.registry["examples-warnings"].hidden,
    warning_items: findTag(env.registry["examples-warnings"], "LI").map((n) => n._text),
    empty_hidden: env.registry["examples-empty"].hidden,
    toolbar_hidden: env.registry["examples-toolbar"].hidden,
    add_disabled_initial: env.registry["examples-add-selected"].disabled,
  };
  let inputs = findTag(list, "INPUT");
  result.enabled_initial = inputs.map((cb) => !cb.disabled);
  inputs[0].checked = true;
  inputs[0].dispatch("change");
  result.add_disabled_after_select = env.registry["examples-add-selected"].disabled;
  env.registry["examples-replace"].checked = true;
  env.registry["examples-replace"].dispatch("change");
  await tick();
  inputs = findTag(list, "INPUT");
  result.enabled_with_replace = inputs.map((cb) => !cb.disabled);
  result.selection_preserved = inputs[0].checked;
  inputs[1].checked = true;
  inputs[1].dispatch("change");
  env.registry["examples-add-selected"].dispatch("click");
  for (let i = 0; i < 8; i += 1) { await tick(); }
  result.install_posts = env.exampleInstallPosts.slice();
  result.add_disabled_after_install = env.registry["examples-add-selected"].disabled;
  result.results_hidden = env.registry["examples-results"].hidden;
  result.result_summary = env.registry["examples-results-summary"].textContent;
  result.result_row_count = findTag(env.registry["examples-result-list"], "DIV").length;
  result.outcome_texts = findTag(env.registry["examples-result-list"], "SPAN")
    .filter((n) => n.className && n.className.indexOf("badge") !== -1)
    .map((n) => n._text);
  result.example_gets_delta = env.exampleGets.length - getsBefore;
  result.plugins_delta = env.pluginsCalls.length - pluginsBefore;
  return result;
}

// Repository settings load on dialog open, normalize a schemeless repo input
// before PUT, close on success, refresh the examples scan, and allow clearing.
async function scenarioRepoSettings() {
  const env = makeEnv();
  vm.runInContext(source, env.sandbox, { filename: "app.js" });
  await tick();
  await tick();
  env.setHash("#/examples");
  env.fireHash();
  await tick();
  await tick();
  const result = {
    empty_hidden: env.registry["examples-empty"].hidden,
    toolbar_hidden: env.registry["examples-toolbar"].hidden,
    list_hidden: env.registry["examples-list"].hidden,
  };
  env.registry["examples-open-settings"].dispatch("click");
  await tick();
  await tick();
  result.dialog_open_after_setup = env.registry["repo-settings-dialog"].open;
  result.input_value_initial = env.registry["repo-url"].value;
  env.registry["repo-settings-cancel"].dispatch("click");
  await tick();
  result.dialog_open_after_cancel = env.registry["repo-settings-dialog"].open;
  env.registry["repo-settings-button"].dispatch("click");
  await tick();
  await tick();
  result.dialog_open_after_gear = env.registry["repo-settings-dialog"].open;
  const getsBefore = env.exampleGets.length;
  env.registry["repo-url"].value = "github.com/acme/plugins";
  env.registry["repo-settings-form"].dispatch("submit");
  for (let i = 0; i < 6; i += 1) { await tick(); }
  result.puts_after_save = env.exampleSettingsCalls.slice();
  result.dialog_open_after_save = env.registry["repo-settings-dialog"].open;
  result.toast = env.registry["toast"].textContent;
  result.example_gets_delta = env.exampleGets.length - getsBefore;
  result.repo_url_after_save = env.registry["examples-repo-url"].textContent;
  result.empty_hidden_after_save = env.registry["examples-empty"].hidden;
  result.toolbar_hidden_after_save = env.registry["examples-toolbar"].hidden;
  env.registry["repo-settings-button"].dispatch("click");
  await tick();
  await tick();
  result.input_value_reopened = env.registry["repo-url"].value;
  env.registry["repo-url"].value = "";
  env.registry["repo-settings-form"].dispatch("submit");
  for (let i = 0; i < 6; i += 1) { await tick(); }
  result.puts_after_clear = env.exampleSettingsCalls.slice();
  result.toast_after_clear = env.registry["toast"].textContent;
  result.empty_hidden_after_clear = env.registry["examples-empty"].hidden;
  return result;
}

// Repository settings validation errors stay in the dialog and re-enable save.
async function scenarioRepoSettingsError() {
  const env = makeEnv();
  env.setSettingsPutError(env.makeResponse(422, {
    error: { code: "validation_error", message: "Enter a GitHub repository URL." },
  }));
  vm.runInContext(source, env.sandbox, { filename: "app.js" });
  await tick();
  await tick();
  env.setHash("#/examples");
  env.fireHash();
  await tick();
  await tick();
  env.registry["repo-settings-button"].dispatch("click");
  await tick();
  await tick();
  env.registry["repo-url"].value = "github.com/acme/plugins";
  env.registry["repo-settings-form"].dispatch("submit");
  await tick();
  await tick();
  return {
    dialog_open: env.registry["repo-settings-dialog"].open,
    error_hidden: env.registry["repo-settings-error"].hidden,
    error_text: env.registry["repo-settings-error"].textContent,
    save_disabled: env.registry["repo-settings-save"].disabled,
    puts: env.exampleSettingsCalls.slice(),
  };
}

// A slow examples scan that resolves after navigating away must not render
// into the hidden examples view.
async function scenarioExamplesStaleRoute() {
  const env = makeEnv();
  vm.runInContext(source, env.sandbox, { filename: "app.js" });
  await tick();
  await tick();
  env.setExamplesDeferred(true);
  env.setHash("#/examples");
  env.fireHash();
  await tick();
  const pendingCount = env.examplesPending.length;
  env.setHash("#/settings");
  env.fireHash();
  await tick();
  await tick();
  env.resolveExamples(env.makeResponse(200, {
    configured: true,
    repo_url: "https://github.com/stale/repo",
    branch: "main",
    examples: [],
    warnings: [],
  }));
  await tick();
  await tick();
  return {
    pending_count: pendingCount,
    repo_url: env.registry["examples-repo-url"].textContent,
    examples_hidden: env.registry["view-examples"].hidden,
    settings_hidden: env.registry["view-settings"].hidden,
    nav_settings_active: env.registry["nav-settings"].classList.contains("active"),
  };
}

const scenarios = {
  race: scenarioRace,
  route_switch: scenarioRouteSwitch,
  mobile_toggle: scenarioMobileToggle,
  examples_install: scenarioExamplesInstall,
  repo_settings: scenarioRepoSettings,
  repo_settings_error: scenarioRepoSettingsError,
  examples_stale_route: scenarioExamplesStaleRoute,
  backup_restore: scenarioBackupRestore,
  connect_navigate: scenarioConnectNavigate,
  connect_normal: scenarioConnectNormal,
  old_refresh: scenarioOldRefresh,
  old_connect_completion: scenarioOldConnectCompletion,
  old_remove_completion: scenarioOldRemoveCompletion,
  same_plugin_reopen: scenarioSamePluginReopen,
  return_during_action: scenarioReturnDuringAction,
  opener_after_refresh: scenarioOpenerAfterRefresh,
  oauth_redirect: scenarioOauthRedirect,
  sign_in_redirect: scenarioSignInRedirect,
  sign_in_reject_redirect: scenarioSignInRejectRedirect,
  sign_in_error: scenarioSignInError,
  sign_in_navigate_away: scenarioSignInNavigateAwayRedirect,
  sign_in_status_error: scenarioSignInStatusError,
  connect_info: scenarioConnectInfo,
  accounts_tools: scenarioAccountsAndTools,
};

(scenarios[scenario] || scenarioRace)()
  .then((result) => { process.stdout.write(JSON.stringify(result)); })
  .catch((err) => {
    process.stderr.write(String((err && err.stack) || err));
    process.exit(1);
  });
"""


def _run(scenario: str, tmp_path: Path) -> dict[str, Any]:
    node = NODE
    assert node is not None
    harness = tmp_path / f"harness-{scenario}.cjs"
    harness.write_text(_HARNESS, encoding="utf-8")
    proc = subprocess.run(
        [
            node,
            str(harness),
            str(STATIC_DIR / "app.js"),
            str(STATIC_DIR / "index.html"),
            scenario,
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


pytestmark = pytest.mark.skipif(NODE is None, reason="node is required for the DOM harness")


def test_stale_detail_response_cannot_override_route(tmp_path: Path) -> None:
    result = _run("race", tmp_path)
    assert result["detail_slug"] == "gate-key", result
    assert result["dialog_open"] is True, result
    assert result["delete_calls"] == ["/api/plugins/gate-key"], result
    assert "gate-key" in result["confirm_messages"][-1], result


def test_connect_dialog_cannot_submit_to_another_plugin(tmp_path: Path) -> None:
    result = _run("connect_navigate", tmp_path)
    # The dialog was closed on navigation, so nothing was sent to beta-key.
    assert result["connect_dialog_open"] is False, result
    assert result["connect_posts"] == [], result
    assert result["connect_error"], result


def test_connect_dialog_submits_to_its_own_plugin(tmp_path: Path) -> None:
    result = _run("connect_normal", tmp_path)
    assert len(result["connect_posts"]) == 1, result
    assert result["connect_posts"][0]["url"].endswith("/api/plugins/alpha-key/connect")
    assert result["connect_posts"][0]["body"]["credentials"]["api_key"] == "legit-key"


def test_old_action_refresh_does_not_invalidate_new_route(tmp_path: Path) -> None:
    result = _run("old_refresh", tmp_path)
    # Beta's detail must render even though alpha's reload refresh completed
    # first; a still-"Loading" status means its response was wrongly discarded.
    assert result["detail_slug"] == "beta-key", result
    assert result["detail_status"] == "Not connected", result


def test_old_connect_completion_does_not_cancel_new_dialog(tmp_path: Path) -> None:
    result = _run("old_connect_completion", tmp_path)
    # Alpha's late completion must not close beta's dialog or clear its key.
    assert result["connect_dialog_open"] is True, result
    assert result["connect_key"] == "dummy-beta", result
    assert len(result["connect_posts"]) == 1, result
    assert result["connect_posts"][0]["url"].endswith("/api/plugins/alpha-key/connect")


def test_old_remove_completion_does_not_close_new_route(tmp_path: Path) -> None:
    result = _run("old_remove_completion", tmp_path)
    assert result["delete_calls"] == ["/api/plugins/alpha-key"], result
    assert result["hash"] == "#/plugins/hello", result
    assert result["detail_slug"] == "hello", result
    assert result["dialog_open"] is True, result


def test_reopened_connect_dialog_survives_old_completion(tmp_path: Path) -> None:
    result = _run("same_plugin_reopen", tmp_path)
    # Alpha's first completion must not close or clear the reopened dialog.
    assert result["after_old"]["dialog_open"] is True, result
    assert result["after_old"]["key"] == "dummy-alpha-retry", result
    # The reopened dialog then submits its own key.
    assert len(result["connect_posts"]) == 2, result
    assert (
        result["connect_posts"][1]["body"]["credentials"]["api_key"]
        == "dummy-alpha-retry"
    )

def test_return_during_old_action_opens_detail_dialog(tmp_path: Path) -> None:
    result = _run("return_during_action", tmp_path)
    assert result["hash"] == "#/plugins/alpha-key", result
    assert result["detail_slug"] == "alpha-key", result
    assert result["detail_open"] is True, result

def test_late_opener_does_not_overwrite_fresher_detail(tmp_path: Path) -> None:
    result = _run("opener_after_refresh", tmp_path)
    # The disconnect refresh rendered the fresher state; the late opener must
    # still open the dialog but not overwrite that state with stale data.
    assert result["detail_open"] is True, result
    assert result["detail_status"] == "Not connected", result


def test_oauth_connect_navigates_to_sign_in_url(tmp_path: Path) -> None:
    result = _run("oauth_redirect", tmp_path)
    assert len(result["connect_posts"]) == 1, result
    post = result["connect_posts"][0]
    assert post["url"].endswith("/api/plugins/alpha-key/connect")
    assert post["body"]["mode"] == "oauth"
    assert post["body"]["credentials"]["client_id"] == "client-abc"
    assert post["body"]["credentials"]["client_secret"] == "shh-secret"
    assert result["assigned"] == [
        "https://provider.example/authorize?state=xyz&code_challenge=abc"
    ], result
    assert result["dialog_open"] is False
    assert result["client_id"] == ""
    assert result["client_secret"] == ""


def test_backup_and_restore_controls(tmp_path: Path) -> None:
    result = _run("backup_restore", tmp_path)
    # Nothing navigates until the user acts, and with no plugins ticked the whole
    # install is exported; a ticked plugin adds a subset query.
    assert result["assigned_full_before"] == [], result
    assert result["subset_url"] == "/api/backup?plugins=hello", result
    assert result["full_url"] == "/api/backup", result
    # Restore posts multipart with the chosen mode and slug filter, then renders
    # one row per result plus a summary count.
    assert result["restore_posts"] == ["/api/restore?mode=replace&slugs=hello"], result
    assert result["restore_summary"] == "Restored 1, skipped 1, failed 0.", result
    assert result["result_count"] == 2, result


def test_sign_in_button_posts_empty_oauth_credentials(tmp_path: Path) -> None:
    result = _run("sign_in_redirect", tmp_path)
    assert result["visible"] is True, result
    assert len(result["connect_posts"]) == 1, result
    post = result["connect_posts"][0]
    assert post["url"].endswith("/api/plugins/alpha-key/connect")
    assert post["body"] == {"mode": "oauth", "credentials": {}}, result
    assert result["assigned"] == ["https://provider.example/sign-in"], result


def test_sign_in_ignores_non_http_redirect_and_refreshes(tmp_path: Path) -> None:
    result = _run("sign_in_reject_redirect", tmp_path)
    assert result["assigned"] == [], result
    assert result["toast"] == "Signed in for alpha-key.", result
    assert result["detail_status"] == "Connected", result


def test_sign_in_error_is_visible_and_reenables_button(tmp_path: Path) -> None:
    result = _run("sign_in_error", tmp_path)
    assert result["button_disabled"] is False, result
    assert result["toast"] == "A client id is required.", result
    assert result["banner"] == "A client id is required.", result
    assert result["assigned"] == [], result


def test_stale_sign_in_redirect_does_not_navigate(tmp_path: Path) -> None:
    result = _run("sign_in_navigate_away", tmp_path)
    assert result["assigned"] == [], result
    assert result["hash"] == "#/plugins/beta-key", result


def test_sign_in_non_connected_status_does_not_claim_success(
    tmp_path: Path,
) -> None:
    result = _run("sign_in_status_error", tmp_path)
    assert result["assigned"] == [], result
    assert "Signed in" not in result["toast"], result
    assert "Sign-in failed" in result["toast"], result
    assert result["button_disabled"] is False, result


def test_connect_info_reflects_stored_credentials(tmp_path: Path) -> None:
    result = _run("connect_info", tmp_path)
    assert result["missing"] != result["stored"], result
    assert "already stored" in result["stored"].lower(), result
    assert "client id" in result["missing"].lower(), result
    assert result["api_key_sign_in_hidden"] is True, result
    assert result["oauth_sign_in_visible"] is True, result


def test_accounts_render_clear_schemas_are_lazy_and_tools_are_cached(tmp_path: Path) -> None:
    result = _run("accounts_tools", tmp_path)
    assert result["account_rows"] == 1, result
    assert result["tool_names"] == ["alpha_tool", "beta_tool"], result
    assert result["tool_descriptions"] == ["Does alpha", "Does beta"], result
    assert result["pre_before_open"] == 0, result
    assert result["pre_after_open_count"] == 1, result
    assert '"type": "object"' in result["pre_after_open_text"], result
    assert result["same_tool_node"] is True, result
    assert result["loading_accounts"] == "Loading accounts…", result
    assert result["empty_accounts"] == ["No accounts."], result


def test_routes_switch_views_and_sidebar_active_state(tmp_path: Path) -> None:
    result = _run("route_switch", tmp_path)
    assert result["initial"]["plugins_hidden"] is False, result
    assert result["initial"]["examples_hidden"] is True, result
    assert result["initial"]["settings_hidden"] is True, result
    assert result["initial"]["plugins_active"] is True, result
    assert result["initial"]["plugins_current"] == "page", result
    assert result["examples"]["plugins_hidden"] is True, result
    assert result["examples"]["examples_hidden"] is False, result
    assert result["examples"]["examples_active"] is True, result
    assert result["examples"]["examples_current"] == "page", result
    assert result["examples"]["plugins_current"] == "false", result
    assert result["settings"]["examples_hidden"] is True, result
    assert result["settings"]["settings_hidden"] is False, result
    assert result["settings"]["settings_active"] is True, result
    assert result["settings"]["settings_current"] == "page", result
    assert result["plugin_route"]["plugins_hidden"] is False, result
    assert result["plugin_route"]["examples_hidden"] is True, result
    assert result["plugin_route"]["plugins_active"] is True, result
    assert result["plugin_dialog_open"] is True, result


def test_mobile_sidebar_toggle_closes_on_backdrop_nav_and_escape(
    tmp_path: Path,
) -> None:
    result = _run("mobile_toggle", tmp_path)
    assert result["initial"]["open"] is False, result
    assert result["initial"]["backdrop_hidden"] is True, result
    assert result["opened"]["open"] is True, result
    assert result["opened"]["backdrop_hidden"] is False, result
    assert result["opened"]["expanded"] == "true", result
    assert result["opened"]["label"] == "Close navigation", result
    assert result["closed_by_backdrop"]["open"] is False, result
    assert result["closed_by_backdrop"]["backdrop_hidden"] is True, result
    assert result["closed_by_nav"]["open"] is False, result
    assert result["closed_by_escape"]["open"] is False, result


def test_examples_render_selection_and_install_flow(tmp_path: Path) -> None:
    result = _run("examples_install", tmp_path)
    assert result["row_count"] == 3, result
    assert result["repo_url"] == "https://github.com/acme/plugins", result
    assert "main" in result["branch"], result
    assert result["warnings_hidden"] is False, result
    assert result["warning_items"] == ["One example could not be parsed."], result
    assert result["empty_hidden"] is True, result
    assert result["toolbar_hidden"] is False, result
    assert result["add_disabled_initial"] is True, result
    assert result["enabled_initial"] == [True, False, False], result
    assert result["add_disabled_after_select"] is False, result
    assert result["enabled_with_replace"] == [True, True, False], result
    assert result["selection_preserved"] is True, result
    assert len(result["install_posts"]) == 1, result
    post = result["install_posts"][0]
    assert post["url"] == "/api/examples/install", result
    assert post["body"] == {"slugs": ["linear", "sentry"], "replace": True}, result
    assert post["headers"]["Content-Type"] == "application/json", result
    assert result["add_disabled_after_install"] is True, result
    assert result["results_hidden"] is False, result
    assert (
        result["result_summary"]
        == "Installed 1, replaced 1, already installed 0, failed 0."
    ), result
    assert result["result_row_count"] == 2, result
    assert result["outcome_texts"] == ["Installed", "Replaced"], result
    assert result["example_gets_delta"] >= 1, result
    assert result["plugins_delta"] >= 1, result


def test_repo_settings_dialog_saves_normalizes_and_clears(tmp_path: Path) -> None:
    result = _run("repo_settings", tmp_path)
    assert result["empty_hidden"] is False, result
    assert result["toolbar_hidden"] is True, result
    assert result["list_hidden"] is True, result
    assert result["dialog_open_after_setup"] is True, result
    assert result["input_value_initial"] == "", result
    assert result["dialog_open_after_cancel"] is False, result
    assert result["dialog_open_after_gear"] is True, result
    assert len(result["puts_after_save"]) == 1, result
    save = result["puts_after_save"][0]
    assert save["method"] == "PUT", result
    assert save["body"] == {"repo_url": "https://github.com/acme/plugins"}, result
    assert save["headers"]["Content-Type"] == "application/json", result
    assert result["dialog_open_after_save"] is False, result
    assert "Repository saved" in result["toast"], result
    assert result["example_gets_delta"] == 1, result
    assert result["repo_url_after_save"] == "https://github.com/acme/plugins", result
    assert result["empty_hidden_after_save"] is True, result
    assert result["toolbar_hidden_after_save"] is False, result
    assert result["input_value_reopened"] == "https://github.com/acme/plugins", result
    assert len(result["puts_after_clear"]) == 2, result
    assert result["puts_after_clear"][1]["body"] == {"repo_url": ""}, result
    assert "cleared" in result["toast_after_clear"], result
    assert result["empty_hidden_after_clear"] is False, result


def test_repo_settings_errors_stay_in_dialog(tmp_path: Path) -> None:
    result = _run("repo_settings_error", tmp_path)
    assert result["dialog_open"] is True, result
    assert result["error_hidden"] is False, result
    assert result["error_text"] == "Enter a GitHub repository URL.", result
    assert result["save_disabled"] is False, result
    assert len(result["puts"]) == 1, result


def test_stale_examples_response_cannot_render_after_route_change(
    tmp_path: Path,
) -> None:
    result = _run("examples_stale_route", tmp_path)
    assert result["pending_count"] == 1, result
    assert result["repo_url"] != "https://github.com/stale/repo", result
    assert result["examples_hidden"] is True, result
    assert result["settings_hidden"] is False, result
    assert result["nav_settings_active"] is True, result
