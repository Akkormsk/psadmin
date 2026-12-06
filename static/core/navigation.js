/* Structural parent links remain valid without JS. Remember only URL filters
 * and scroll for the exact registered collection in this browser tab. */
(function () {
  "use strict";
  var script = document.currentScript;
  var prefix = "psadmin:navigation:v1:" + (script ? script.dataset.navigationUser : "") + ":";
  var current = document.querySelector("[data-navigation-current]");
  var back = document.querySelector("[data-navigation-back]");
  function read(key) {
    try { return JSON.parse(sessionStorage.getItem(prefix + key)); } catch (_) { return null; }
  }
  function write(key, value) {
    try { sessionStorage.setItem(prefix + key, JSON.stringify(value)); } catch (_) {}
  }
  function keys(node) { return (node.dataset.navigationRemember || "").split(" ").filter(Boolean); }
  function snapshot() {
    if (!current) return;
    var url = new URL(current.dataset.navigationUrl, location.origin);
    var actual = new URL(location.href);
    if (actual.pathname !== url.pathname) return;
    keys(current).forEach(function (key) {
      if (!url.searchParams.has(key)) actual.searchParams.getAll(key).forEach(function (value) { url.searchParams.append(key, value); });
    });
    write(current.dataset.navigationScope, {path: url.pathname, query: url.search, y: Math.max(0, window.scrollY || 0)});
  }
  function equalQuery(a, b) {
    var left = new URLSearchParams(a), right = new URLSearchParams(b);
    left.sort(); right.sort();
    return left.toString() === right.toString();
  }
  function restoreLink() {
    if (!back || !back.dataset.navigationScope) return;
    var state = read(back.dataset.navigationScope);
    var url = new URL(back.href, location.origin);
    if (!state || state.path !== url.pathname || typeof state.query !== "string") return;
    var previous = new URLSearchParams(state.query);
    // Do not restore a different selected board, date, calculator or period.
    for (var pair of url.searchParams) {
      if (previous.get(pair[0]) !== pair[1]) return;
    }
    keys(back).forEach(function (key) {
      if (!url.searchParams.has(key)) previous.getAll(key).forEach(function (value) { url.searchParams.append(key, value); });
    });
    back.href = url.pathname + url.search;
    back.addEventListener("click", function (event) {
      if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.defaultPrevented) return;
      write("pending", {scope: back.dataset.navigationScope, path: url.pathname, query: url.search, y: state.y});
    });
  }
  restoreLink();
  var appSwitcher = document.querySelector("[data-app-switcher]");
  if (appSwitcher) {
    document.addEventListener("click", function (event) {
      if (appSwitcher.open && !appSwitcher.contains(event.target)) appSwitcher.open = false;
    });
    appSwitcher.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && appSwitcher.open) {
        appSwitcher.open = false;
        appSwitcher.querySelector("summary").focus();
      }
    });
  }
  if (current) {
    var pending = read("pending");
    try { sessionStorage.removeItem(prefix + "pending"); } catch (_) {}
    var actual = new URL(location.href);
    if (pending && pending.scope === current.dataset.navigationScope && pending.path === actual.pathname && equalQuery(pending.query, actual.search)) {
      var restore = function () { window.scrollTo(0, Number(pending.y) || 0); };
      if (document.readyState === "complete") requestAnimationFrame(restore);
      else window.addEventListener("load", restore, {once:true});
    }
    window.addEventListener("pagehide", snapshot);
    // Keep latest scroll/filter context even when mobile browsers omit pagehide.
    var scheduled = false;
    window.addEventListener("scroll", function () {
      if (scheduled) return;
      scheduled = true;
      requestAnimationFrame(function () { scheduled = false; snapshot(); });
    }, {passive:true});
    snapshot();
    // Also update on a browser BFCache return, without changing history.
    window.addEventListener("pageshow", function (event) { if (event.persisted) snapshot(); });
  }
})();
