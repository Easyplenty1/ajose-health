/* Auto-switch between the Online clinic, a Wi-Fi hub PC, and this computer's own
 * offline copy. Order of preference: Online, then Hub, then Local.
 *
 * It only ever redirects on a CALM page (the login or dashboard, with nothing
 * being typed), so it never interrupts someone entering data. Reachability is
 * checked by quietly loading a tiny image, which avoids cross-site limits.
 *
 * Injected before this file loads:
 *   window.AJ_ONLINE_URL  e.g. "https://ajose-health.onrender.com/portal/"
 *   window.AJ_HUB_URL     e.g. "http://192.168.1.20:5000/portal/"  (may be empty)
 */
(function () {
  var ONLINE = (window.AJ_ONLINE_URL || "").trim();
  var HUB = (window.AJ_HUB_URL || "").trim();

  function hostOf(u) { try { return new URL(u, location.href).host; } catch (e) { return ""; } }
  var onlineHost = hostOf(ONLINE);
  var hubHost = hostOf(HUB);
  var here = location.host;

  var isLocalHere = (here.indexOf("localhost") === 0 || here.indexOf("127.0.0.1") === 0);
  var mode = (onlineHost && here === onlineHost) ? "online"
           : isLocalHere ? "local"
           : (hubHost && here === hubHost) ? "hub"
           : "local";   // unknown LAN address: treat like local (don't fight it)

  function localLoginUrl() { return "http://localhost:" + (location.port || "5000") + "/portal/login"; }

  // Load a known small image from a clinic to test if it is reachable.
  function ping(base, cb) {
    if (!base) { cb(false); return; }
    var root = base.replace(/\/portal\/?$/, "");
    var done = false, img = new Image();
    var t = setTimeout(function () { if (!done) { done = true; cb(false); } }, 4500);
    img.onload = function () { if (!done) { done = true; clearTimeout(t); cb(true); } };
    img.onerror = function () { if (!done) { done = true; clearTimeout(t); cb(false); } };
    img.src = root + "/portal/static/img/favicon-16.png?ping=" + Date.now();
  }

  // Only redirect when the page is calm: a login or dashboard, and no text is
  // half-typed in any field.
  function calm() {
    var p = location.pathname;
    if (!/(\/login|\/dashboard|\/$)/.test(p)) return false;
    var els = document.querySelectorAll("input, textarea, select");
    for (var i = 0; i < els.length; i++) {
      var el = els[i];
      if (el.type === "password" || el.type === "hidden" || el.type === "submit" || el.type === "button") continue;
      if ((el.value || "").trim() !== "" && document.activeElement === el) return false;
    }
    return true;
  }

  function go(url) { if (url && url.replace(/\/$/, "") !== location.href.replace(/\/$/, "")) location.href = url; }

  var downCount = 0;   // consecutive failures of the current server before falling back

  function tick() {
    if (mode === "local") {
      ping(ONLINE, function (up) {
        if (up) { if (calm()) go(ONLINE); return; }
        ping(HUB, function (h) { if (h && hubHost && hubHost !== here && calm()) go(HUB); });
      });
    } else if (mode === "hub") {
      ping(ONLINE, function (up) {
        if (up) { if (calm()) go(ONLINE); return; }
        ping(location.origin + "/portal/", function (self) {
          if (self) { downCount = 0; }
          else { downCount++; if (downCount >= 2 && calm()) go(localLoginUrl()); }
        });
      });
    } else { // online
      ping(location.origin + "/portal/", function (self) {
        if (self) { downCount = 0; return; }
        downCount++;
        if (downCount >= 2 && calm()) {
          ping(HUB, function (h) { go(h && HUB ? HUB : localLoginUrl()); });
        }
      });
    }
  }

  // First check shortly after load, then every 15s.
  setTimeout(tick, 1500);
  setInterval(tick, 15000);
})();
