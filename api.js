// The page's side of the HTTP API (C2): bootstrap, auth, requests, the offline banner, the event stream.
"use strict";
(function () {
  const store = window.sessionStorage;
  const params = new URLSearchParams(location.hash.replace(/^#/, ""));
  // The token leaves the address bar at once: sessionStorage keeps it for this tab only.
  for (const key of ["api", "auth"]) if (params.has(key)) store.setItem("sp." + key, params.get(key));
  if (location.hash) history.replaceState(null, "", location.pathname + location.search);

  const telegram = window.Telegram && window.Telegram.WebApp && window.Telegram.WebApp.initData ? window.Telegram.WebApp : null;
  const base = (store.getItem("sp.api") || "").replace(/\/+$/, "");   // absent = same origin
  const state = { base, auth: store.getItem("sp.auth"), expires: 0, kind: telegram ? "Session" : "Bearer", source: null, retry: 0 };
  const hooks = { reconnect: () => {}, event: () => {}, offline: () => {}, forbidden: () => {} };
  const t = (key, vars) => (window.SPStrings ? window.SPStrings.t(key, vars) : key);   // strings.js sets it; before that, keys
  const HEALTH_KEY = "singlepane.lastHealth:" + (base || location.origin);

  function offlineText() {
    const at = localStorage.getItem(HEALTH_KEY);
    return t("api.offline", { last: at ? t("api.last_answer", { time: at.slice(11, 16) }) : t("api.no_answer") });
  }

  async function health() {
    try {
      const answer = await fetch(base + "/health", { cache: "no-store" });
      if (!answer.ok) throw new Error(String(answer.status));
      const found = await answer.json();
      localStorage.setItem(HEALTH_KEY, found.at);
      return found;
    } catch (error) {
      return null;
    }
  }

  async function openSession() {
    const answer = await fetch(base + "/api/session", { method: "POST", headers: { "X-Telegram-Init-Data": telegram.initData } });
    if (answer.status === 403) { hooks.forbidden(); throw new Error(t("api.reopen")); }
    if (!answer.ok) throw new Error(t("api.session_error", { status: answer.status }));
    const found = await answer.json();
    state.auth = found.session;
    state.expires = found.expires;
    scheduleRenewal();
    return found;
  }

  let renewal = null;
  function scheduleRenewal() {
    clearTimeout(renewal);
    const wait = Math.max(5000, state.expires * 1000 - Date.now() - 60000);   // before `expires`, with the current initData
    renewal = setTimeout(() => renew().catch(() => {}), wait);
  }

  async function renew() {
    await openSession();
    connect();            // the stream carries the old session in its url
  }

  function headers(extra) {
    return Object.assign({ Authorization: state.kind + " " + state.auth }, extra || {});
  }

  async function call(method, path, body) {
    for (let again = 0; ; again++) {
      const answer = await fetch(base + path, {
        method, headers: headers(body === undefined ? {} : { "Content-Type": "application/json" }),
        body: body === undefined ? undefined : JSON.stringify(body),
      });
      if (answer.status === 401 && telegram && again === 0) { await renew(); continue; }
      const text = await answer.text();
      let found = null;
      try { found = text ? JSON.parse(text) : null; } catch (error) { found = { error: text }; }
      if (!answer.ok && answer.status !== 202) {
        const failure = new Error((found && found.error) || t("api.http_error", { status: answer.status }));
        failure.status = answer.status;
        failure.body = found;
        throw failure;
      }
      return found;
    }
  }

  function connect() {
    if (state.source) state.source.close();
    if (!state.auth) return;
    const source = new EventSource(base + "/api/events?auth=" + encodeURIComponent(state.auth));
    state.source = source;
    source.onopen = () => { state.retry = 0; hooks.reconnect(); };     // lists are read again after every (re)connect
    for (const kind of ["journal", "queue", "chat", "settings"]) {                // the server names every event by its kind
      source.addEventListener(kind, (message) => { try { hooks.event(kind, JSON.parse(message.data)); } catch (error) { /* a line of ours only */ } });
    }
    source.addEventListener("reset", () => hooks.reconnect());
    source.onerror = () => {
      source.close();
      if (state.source !== source) return;
      const wait = Math.min(30000, 1000 * 2 ** state.retry++);       // backoff
      setTimeout(async () => {
        if (state.source !== source) return;
        if (telegram) { try { await openSession(); } catch (error) { /* shown by the next call */ } }   // 401: a new session
        connect();
      }, wait);
    };
  }

  async function start() {
    if (telegram) { telegram.ready && telegram.ready(); await openSession(); }
    connect();
  }

  window.SP = {
    state, hooks, params, offlineText, health, call, start, connect,
    get: (path) => call("GET", path), post: (path, body) => call("POST", path, body),
    put: (path, body) => call("PUT", path, body), del: (path) => call("DELETE", path),
    ref: (ref) => "?ref=" + encodeURIComponent(ref),
  };
})();
