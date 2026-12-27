/* AJOSE offline login.
 *
 * After a staff member logs in online once on this phone, the phone remembers
 * that account (username, role, and a salted hash of the password, never the
 * password itself). After that, if the app is opened with no connection, a
 * lock screen asks for the username and password and checks them against what
 * was remembered, so staff can get into the saved portal offline.
 *
 * The clinic server runs on plain http, where the browser crypto API is off,
 * so a small bundled SHA-256 is used instead.
 */
(function () {
  "use strict";
  var ROOT = (window.PORTAL_ROOT || "").replace(/\/$/, "");
  var DB = "ajose-auth", STORE = "accounts", ITER = 2000;

  /* ---- compact SHA-256 (pure JS, no secure context needed) ---- */
  var K256 = [
    0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
    0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
    0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
    0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
    0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
    0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
    0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
    0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2];
  function sha256(ascii) {
    function rr(x, n) { return (x >>> n) | (x << (32 - n)); }
    var H = [0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19];
    ascii = unescape(encodeURIComponent(ascii));
    var bytes = [], i;
    for (i = 0; i < ascii.length; i++) bytes.push(ascii.charCodeAt(i) & 255);
    var bl = bytes.length * 8;
    bytes.push(0x80);
    while (bytes.length % 64 !== 56) bytes.push(0);
    var words = [];
    for (i = 0; i < bytes.length; i++) words[i >> 2] = (words[i >> 2] | 0) | (bytes[i] << ((3 - (i % 4)) * 8));
    words.push(Math.floor(bl / 4294967296));
    words.push(bl & 0xffffffff);
    var w = [], a, b, c, d, e, f, g, h, t1, t2, j;
    for (j = 0; j < words.length; j += 16) {
      for (i = 0; i < 64; i++) {
        if (i < 16) w[i] = words[j + i] | 0;
        else {
          var s0 = rr(w[i-15],7) ^ rr(w[i-15],18) ^ (w[i-15] >>> 3);
          var s1 = rr(w[i-2],17) ^ rr(w[i-2],19) ^ (w[i-2] >>> 10);
          w[i] = (((w[i-16] + s0) | 0) + ((w[i-7] + s1) | 0)) | 0;
        }
      }
      a=H[0];b=H[1];c=H[2];d=H[3];e=H[4];f=H[5];g=H[6];h=H[7];
      for (i = 0; i < 64; i++) {
        var S1 = rr(e,6) ^ rr(e,11) ^ rr(e,25);
        var ch = (e & f) ^ (~e & g);
        t1 = (((h + S1) | 0) + ((ch + ((K256[i] + w[i]) | 0)) | 0)) | 0;
        var S0 = rr(a,2) ^ rr(a,13) ^ rr(a,22);
        var maj = (a & b) ^ (a & c) ^ (b & c);
        t2 = (S0 + maj) | 0;
        h=g;g=f;f=e;e=(d+t1)|0;d=c;c=b;b=a;a=(t1+t2)|0;
      }
      H[0]=(H[0]+a)|0;H[1]=(H[1]+b)|0;H[2]=(H[2]+c)|0;H[3]=(H[3]+d)|0;
      H[4]=(H[4]+e)|0;H[5]=(H[5]+f)|0;H[6]=(H[6]+g)|0;H[7]=(H[7]+h)|0;
    }
    var out = "";
    for (i = 0; i < 8; i++) out += ("00000000" + (H[i] >>> 0).toString(16)).slice(-8);
    return out;
  }

  function hashCred(salt, user, pass) {
    var x = salt + "|" + (user || "").toLowerCase() + "|" + pass;
    for (var i = 0; i < ITER; i++) x = sha256(x);
    return x;
  }
  function randSalt() {
    return (Date.now().toString(36) + Math.random().toString(36).slice(2) +
            Math.random().toString(36).slice(2));
  }

  /* ---- tiny IndexedDB for remembered accounts ---- */
  function open() {
    return new Promise(function (res, rej) {
      var rq = indexedDB.open(DB, 1);
      rq.onupgradeneeded = function () {
        var db = rq.result;
        if (!db.objectStoreNames.contains(STORE)) db.createObjectStore(STORE, { keyPath: "username" });
      };
      rq.onsuccess = function () { res(rq.result); };
      rq.onerror = function () { rej(rq.error); };
    });
  }
  function putAcc(a) {
    return open().then(function (db) { return new Promise(function (res) {
      var rq = db.transaction(STORE, "readwrite").objectStore(STORE).put(a);
      rq.onsuccess = function () { res(); }; rq.onerror = function () { res(); };
    }); });
  }
  function getAcc(u) {
    return open().then(function (db) { return new Promise(function (res) {
      var rq = db.transaction(STORE).objectStore(STORE).get((u || "").toLowerCase());
      rq.onsuccess = function () { res(rq.result || null); }; rq.onerror = function () { res(null); };
    }); });
  }
  function countAcc() {
    return open().then(function (db) { return new Promise(function (res) {
      var rq = db.transaction(STORE).objectStore(STORE).count();
      rq.onsuccess = function () { res(rq.result || 0); }; rq.onerror = function () { res(0); };
    }); }).catch(function () { return 0; });
  }

  /* ---- 1) capture a successful online login ---- */
  function wireLoginCapture() {
    var pass = document.querySelector('input[type="password"]');
    var user = document.querySelector('input[name="username"], input[name="user"], input[type="text"]');
    var form = pass && pass.form;
    if (!form || !user) return;
    form.addEventListener("submit", function () {
      try {
        sessionStorage.setItem("ajPendingCred", JSON.stringify({ u: user.value, p: pass.value }));
      } catch (e) {}
    });
  }

  function tryRememberAfterLogin() {
    var raw;
    try { raw = sessionStorage.getItem("ajPendingCred"); } catch (e) { raw = null; }
    if (!raw || !navigator.onLine) return;
    var cred;
    try { cred = JSON.parse(raw); } catch (e) { cred = null; }
    try { sessionStorage.removeItem("ajPendingCred"); } catch (e) {}
    if (!cred || !cred.u || !cred.p) return;
    fetch(ROOT + "/whoami.json", { credentials: "include" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (me) {
        if (me && me.ok && me.username) {
          // remember who logged in and whether they have a quick-unlock PIN
          try {
            localStorage.setItem("ajLastUser", me.username);
            localStorage.setItem("ajHasPin", me.has_pin ? "1" : "0");
          } catch (e) {}
        }
        if (me && me.ok && me.username &&
            me.username.toLowerCase() === cred.u.toLowerCase()) {
          var salt = randSalt();
          putAcc({
            username: me.username.toLowerCase(),
            display: me.username,
            role: me.role || "",
            name: me.name || me.username,
            salt: salt,
            hash: hashCred(salt, me.username, cred.p),
            home: location.pathname,   // the role dashboard we landed on
            savedAt: Date.now()
          });
        }
      }).catch(function () {});
  }

  /* ---- 2) offline lock on cached portal pages ---- */
  function isPortalPage() { return !!document.querySelector(".app-header"); }
  function isLoginPage() {
    return !!(document.querySelector('input[type="password"]') &&
              document.querySelector('input[name="username"]'));
  }
  function unlocked() { try { return sessionStorage.getItem("ajUnlocked") === "1"; } catch (e) { return false; } }

  function showLock(hasAccounts) {
    if (document.getElementById("ajLock")) return;
    var ov = document.createElement("div");
    ov.id = "ajLock";
    ov.style.cssText = "position:fixed;inset:0;z-index:100000;background:#fff;display:flex;" +
      "align-items:center;justify-content:center;padding:22px";
    var inner = hasAccounts ?
      ('<div class="ajl-dot">&#10084;</div>' +
       '<div class="ajl-t">Ajose health App</div>' +
       '<div class="ajl-s">Offline login. Enter your staff username and password.</div>' +
       '<input id="ajU" placeholder="Username" autocapitalize="none" autocorrect="off">' +
       '<input id="ajP" type="password" placeholder="Password">' +
       '<div class="ajl-e" id="ajErr"></div>' +
       '<button class="ajl-b" id="ajGo">Log in</button>') :
      ('<div class="ajl-dot">&#10084;</div>' +
       '<div class="ajl-t">Ajose health App</div>' +
       '<div class="ajl-s">To use the app offline, connect to the clinic Wi-Fi and log in once. ' +
       'This phone will then remember your account for offline use.</div>' +
       '<button class="ajl-b" id="ajRetry">Retry connection</button>');
    ov.innerHTML = '<div style="width:300px;max-width:92vw;text-align:center">' + inner + '</div>';
    document.body.appendChild(ov);
    var go = document.getElementById("ajGo");
    if (go) go.addEventListener("click", doUnlock);
    var p = document.getElementById("ajP");
    if (p) p.addEventListener("keydown", function (e) { if (e.key === "Enter") doUnlock(); });
    var rt = document.getElementById("ajRetry");
    if (rt) rt.addEventListener("click", function () { location.reload(); });
  }

  function doUnlock() {
    var u = (document.getElementById("ajU").value || "").trim();
    var p = document.getElementById("ajP").value || "";
    var err = document.getElementById("ajErr");
    err.textContent = "";
    getAcc(u).then(function (acc) {
      if (!acc) { err.textContent = "This account is not remembered on this phone yet. Connect once to set it up."; return; }
      if (hashCred(acc.salt, u, p) === acc.hash) {
        try { sessionStorage.setItem("ajUnlocked", "1"); sessionStorage.setItem("ajUser", acc.name || acc.display); } catch (e) {}
        var ov = document.getElementById("ajLock");
        if (ov) ov.parentNode.removeChild(ov);
        // take the staff member to their dashboard (cached), not just this page
        if (acc.home && location.pathname !== acc.home) {
          location.href = acc.home;
        }
      } else {
        err.textContent = "Wrong username or password.";
      }
    });
  }

  // Is the clinic server actually reachable right now? On the PC the server is
  // on localhost, which answers even with no internet, so we must TEST it, not
  // trust navigator.onLine (that only says whether the device has a network).
  function serverReachable() {
    return new Promise(function (resolve) {
      var done = false;
      var t = setTimeout(function () { if (!done) { done = true; resolve(false); } }, 2500);
      fetch(ROOT + "/whoami.json", { method: "GET", cache: "no-store", credentials: "include" })
        .then(function () { if (!done) { done = true; clearTimeout(t); resolve(true); } })
        .catch(function () { if (!done) { done = true; clearTimeout(t); resolve(false); } });
    });
  }

  function maybeLock() {
    if (unlocked() || !isPortalPage() || isLoginPage()) return;
    // Only show the offline login when the server truly cannot be reached.
    serverReachable().then(function (ok) {
      if (ok) return;                       // server is up (e.g. the PC's own localhost)
      countAcc().then(function (n) { showLock(n > 0); });
    });
  }

  /* ---- styles ---- */
  var css = document.createElement("style");
  css.textContent =
    "#ajLock .ajl-dot{width:64px;height:64px;border-radius:50%;background:#EAF6EF;color:#15804A;" +
    "font-size:32px;line-height:64px;margin:0 auto 12px}" +
    "#ajLock .ajl-t{font-size:19px;font-weight:600;color:#15804A;margin-bottom:6px}" +
    "#ajLock .ajl-s{font-size:14px;color:#555;margin-bottom:16px;line-height:1.5}" +
    "#ajLock input{display:block;width:100%;box-sizing:border-box;margin:0 0 10px;padding:12px;" +
    "border:1px solid #cfcfcf;border-radius:10px;font-size:15px}" +
    "#ajLock .ajl-e{color:#c0392b;font-size:13px;min-height:18px;margin-bottom:8px}" +
    "#ajLock .ajl-b{background:#15804A;color:#fff;border:0;border-radius:10px;padding:12px 22px;" +
    "font-size:15px;font-weight:600;width:100%}";
  document.head.appendChild(css);

  // On the login page, if this device remembers a staff member who has set a
  // quick-unlock PIN, go to the PIN/fingerprint unlock screen instead (unless
  // ?full=1 asks for the full password login).
  function maybeGoToLock() {
    // Only on the real login page (by URL), never on a dashboard that happens
    // to contain similar fields, to avoid any redirect loop.
    if (location.pathname.replace(/\/$/, "").indexOf("/login") === -1) return false;
    if (!isLoginPage()) return false;
    try {
      var qp = new URLSearchParams(location.search);
      if (qp.get("full") === "1") return false;
      var u = localStorage.getItem("ajLastUser");
      var hp = localStorage.getItem("ajHasPin");
      if (u && hp === "1" && navigator.onLine) {
        location.href = ROOT + "/lock";
        return true;
      }
    } catch (e) {}
    return false;
  }

  function init() {
    if (maybeGoToLock()) return;
    wireLoginCapture();
    tryRememberAfterLogin();
    maybeLock();
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
  window.addEventListener("offline", maybeLock);

  window.AJOSEAuth = { rememberedCount: countAcc };
})();
