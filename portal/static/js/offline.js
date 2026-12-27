/* AJOSE offline outbox.
 *
 * Lets staff keep working with no connection: any form marked data-offline is
 * saved on the phone (fields and files) when there is no network, and sent to
 * the PC automatically the moment the connection returns. A badge shows how
 * many items are waiting, and each item is sent only once (a one-time token
 * on every form stops the PC ever saving the same entry twice).
 *
 * Reading old work offline is handled by the service worker; this file only
 * handles sending new work.
 */
(function () {
  "use strict";
  var ROOT = (window.PORTAL_ROOT || "").replace(/\/$/, "");
  var DB_NAME = "ajose-offline";
  var STORE = "outbox";
  var sentCount = 0;
  var flushing = false;
  var lastSyncOk = 0;        // when the device last reached the PC and synced

  // Is this the clinic PC itself (the master), opened on localhost? The PC runs
  // the server, so it never queues work, never shows a Connect button, an
  // Offline dot or the share banner: it just talks to its own server directly.
  var H = (location.hostname || "").toLowerCase();
  var IS_PC = (H === "localhost" || H === "127.0.0.1" || H === "::1" || H === "");

  function hhmm(ts) {
    var d = new Date(ts || Date.now());
    return ("0" + d.getHours()).slice(-2) + ":" + ("0" + d.getMinutes()).slice(-2);
  }

  /* ---------- small IndexedDB wrapper ---------- */
  function openDB() {
    return new Promise(function (res, rej) {
      var rq = indexedDB.open(DB_NAME, 1);
      rq.onupgradeneeded = function () {
        var db = rq.result;
        if (!db.objectStoreNames.contains(STORE)) db.createObjectStore(STORE, { keyPath: "id" });
      };
      rq.onsuccess = function () { res(rq.result); };
      rq.onerror = function () { rej(rq.error); };
    });
  }
  function store(mode) {
    return openDB().then(function (db) { return db.transaction(STORE, mode).objectStore(STORE); });
  }
  function putItem(item) {
    return store("readwrite").then(function (s) {
      return new Promise(function (res, rej) {
        var rq = s.put(item); rq.onsuccess = function () { res(); }; rq.onerror = function () { rej(rq.error); };
      });
    });
  }
  function delItem(id) {
    return store("readwrite").then(function (s) {
      return new Promise(function (res) {
        var rq = s.delete(id); rq.onsuccess = function () { res(); }; rq.onerror = function () { res(); };
      });
    });
  }
  function allItems() {
    return store("readonly").then(function (s) {
      return new Promise(function (res) {
        var rq = s.getAll(); rq.onsuccess = function () { res(rq.result || []); }; rq.onerror = function () { res([]); };
      });
    }).catch(function () { return []; });
  }

  // Auto backup to the phone storage: write the work saved on this phone into a
  // file in Downloads/AJOSE, so there is always a copy the staff can see, send
  // to Google Drive, or move to a PC, even if the app data is ever cleared. The
  // AJOSE bridge exists only inside the phone app; on the PC this does nothing.
  var _lastBackup = 0;
  function backupToPhone(force) {
    try {
      if (!(window.AJOSE && typeof window.AJOSE.saveBackup === "function")) return;
      var now = Date.now();
      if (!force && now - _lastBackup < 15000) return; // avoid writing too often
      _lastBackup = now;
      allItems().then(function (items) {
        var who = "";
        try { who = localStorage.getItem("ajLastUser") || ""; } catch (e) {}
        var payload = { app: "AJOSE Portal", saved_at: new Date().toISOString(),
                        user: who, waiting: items.filter(function (x) { return x.status !== "sent"; }).length,
                        items: items };
        try { window.AJOSE.saveBackup("ajose-backup.json", JSON.stringify(payload)); } catch (e) {}
      });
    } catch (e) {}
  }

  // Full clinic backup: the whole copy on this device (patients, stock, visits,
  // sales, etc.) plus the work still waiting to send, written as one file to
  // Downloads/AJOSE. Used for the daily auto backup and the "send to Drive".
  function buildFullBackup() {
    var who = ""; try { who = localStorage.getItem("ajLastUser") || ""; } catch (e) {}
    var out = { app: "AJOSE Portal", kind: "full-clinic-backup",
                saved_at: new Date().toISOString(), user: who, tables: {}, waiting: [] };
    var jobs = [];
    if (window.AJOSEDB) {
      ["patients", "visits", "vitals", "prescriptions", "stock", "services",
       "sales", "sale_items", "staff"].forEach(function (t) {
        jobs.push(AJOSEDB.getAll(t).then(function (rows) { out.tables[t] = rows || []; }).catch(function () { out.tables[t] = []; }));
      });
    }
    jobs.push(allItems().then(function (items) { out.waiting = items.filter(function (x) { return x.status !== "sent"; }); }).catch(function () {}));
    return Promise.all(jobs).then(function () {
      out.counts = {}; Object.keys(out.tables).forEach(function (k) { out.counts[k] = out.tables[k].length; });
      return JSON.stringify(out);
    });
  }
  function _todayStamp() { var d = new Date(); return d.getFullYear() + ("0" + (d.getMonth() + 1)).slice(-2) + ("0" + d.getDate()).slice(-2); }
  // Auto full backup, once a day (and on demand), written to Downloads/AJOSE.
  function fullBackupToPhone(force) {
    try {
      if (!(window.AJOSE && typeof window.AJOSE.saveBackup === "function")) return;
      var day = _todayStamp(), last = "";
      try { last = localStorage.getItem("ajFullBackupDay") || ""; } catch (e) {}
      if (!force && last === day) return;
      buildFullBackup().then(function (json) {
        try {
          window.AJOSE.saveBackup("ajose-full-backup.json", json);          // current copy
          window.AJOSE.saveBackup("ajose-full-backup-" + day + ".json", json); // dated history
          localStorage.setItem("ajFullBackupDay", day);
        } catch (e) {}
      });
    } catch (e) {}
  }
  // Send the full backup to Google Drive (or anywhere) via the share sheet.
  function shareFullBackup() {
    if (!(window.AJOSE && typeof window.AJOSE.shareBackup === "function")) {
      toast("Open the app on the phone to send a backup.");
      return;
    }
    buildFullBackup().then(function (json) {
      try { window.AJOSE.shareBackup("ajose-full-backup-" + _todayStamp() + ".json", json); } catch (e) {}
    });
  }

  function uuid() {
    if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
    return "xxxxxxxxxxxx4xxxyxxxxxxxxxxxxxxx".replace(/[xy]/g, function (c) {
      var r = (Math.random() * 16) | 0, v = c === "x" ? r : (r & 0x3) | 0x8;
      return v.toString(16);
    }) + Date.now().toString(16);
  }

  /* ---------- capture a form into the outbox ---------- */
  function serialize(form, submitter) {
    var fd = new FormData(form);
    var fields = [], files = [];
    fd.forEach(function (v, k) {
      if (v instanceof File) {
        if (v && v.name && v.size > 0) files.push({ field: k, filename: v.name, type: v.type, blob: v });
      } else {
        fields.push([k, v]);
      }
    });
    if (submitter && submitter.name) fields.push([submitter.name, submitter.value || ""]);
    return { fields: fields, files: files };
  }

  document.addEventListener("submit", function (ev) {
    var form = ev.target;
    if (!form || !form.matches || !form.matches("form[data-offline]")) return;

    var idem = form.querySelector('input[name="_idem"]');
    if (!idem) {
      idem = document.createElement("input");
      idem.type = "hidden"; idem.name = "_idem";
      form.appendChild(idem);
    }
    if (!idem.value) idem.value = uuid();

    // The PC is the server: always submit straight to it, never queue.
    if (IS_PC || navigator.onLine) return; // submit normally, token travels with it

    // offline: keep it on the phone
    ev.preventDefault();
    var data = serialize(form, ev.submitter);
    var action = form.getAttribute("action") || location.pathname;
    var item = {
      id: idem.value,
      action: action,
      method: (form.getAttribute("method") || "POST").toUpperCase(),
      fields: data.fields,
      files: data.files,
      label: form.getAttribute("data-offline-label") || "Entry",
      ts: Date.now(),
      status: "waiting"
    };
    putItem(item).then(function () {
      updateBadge();
      mirrorInsert(form, data.fields);
      backupToPhone(true);
      savedScreen(item);
    }).catch(function () {
      alert("Could not save on the phone. Please try again when connected.");
    });
  });

  // Optimistic local copy: show an offline entry in this device's copy right
  // away (e.g. a newly registered patient appears in offline search), before it
  // reaches the PC. The next Connect replaces the copy with the PC's records, so
  // the provisional row is cleared then and never duplicated.
  function fval(fields, name) {
    for (var i = 0; i < fields.length; i++) if (fields[i].name === name) return fields[i].value;
    return "";
  }
  function mirrorInsert(form, fields) {
    if (!window.AJOSEDB) return;
    var kind = form.getAttribute("data-offline-mirror");
    if (kind === "patient") {
      var row = {
        id: -Date.now(),                 // temporary negative id until sync
        patient_code: "PENDING",
        full_name: fval(fields, "full_name"),
        phone: fval(fields, "phone"),
        sex: fval(fields, "sex"),
        age: fval(fields, "age") || null,
        date_of_birth: fval(fields, "date_of_birth") || null,
        address: fval(fields, "address"),
        blood_group: fval(fields, "blood_group"),
        genotype: fval(fields, "genotype"),
        allergies: fval(fields, "allergies"),
        _pending: true
      };
      try { AJOSEDB.put("patients", row); } catch (e) {}
    }
  }

  /* ---------- send waiting items ---------- */
  function flush() {
    if (flushing || !navigator.onLine) return Promise.resolve();
    flushing = true;
    return allItems().then(function (items) {
      items.sort(function (a, b) { return a.ts - b.ts; });
      var chain = Promise.resolve();
      items.forEach(function (item) {
        chain = chain.then(function () {
          var opts;
          if (item.json) {
            opts = {
              method: item.method, body: JSON.stringify(item.json), credentials: "include",
              headers: { "Content-Type": "application/json", "X-Offline-Replay": "1" }, redirect: "follow"
            };
          } else {
            var fd = new FormData();
            (item.fields || []).forEach(function (f) { fd.append(f[0], f[1]); });
            (item.files || []).forEach(function (f) { fd.append(f.field, f.blob, f.filename); });
            opts = {
              method: item.method, body: fd, credentials: "include",
              headers: { "X-Offline-Replay": "1" }, redirect: "follow"
            };
          }
          return fetch(item.action, opts).then(function (r) {
            if (r.status === 401 || r.status === 403) { throw { auth: true }; }
            if (r.ok || (r.status >= 200 && r.status < 400)) {
              return delItem(item.id).then(function () { sentCount++; });
            }
            item.status = "error"; item.error = r.status;
            return putItem(item);
          });
        });
      });
      return chain;
    }).then(function () {
      flushing = false; updateBadge(); backupToPhone(true);
      if (sentCount > 0) { toast(sentCount + " item(s) saved to the PC"); sentCount = 0; }
    }).catch(function () { flushing = false; updateBadge(); });
  }

  /* ---------- badge + indicators ---------- */
  function updateBadge() {
    var el = document.getElementById("offlineBadge");
    var btn = document.getElementById("offlineConnect");
    var ban = document.getElementById("homeOfflineBanner");

    // On the clinic PC: no Connect button, no Offline dot, no banner. The PC is
    // the master and always talks to its own server, so none of it applies.
    if (IS_PC) {
      if (el) el.style.display = "none";
      if (btn) btn.style.display = "none";
      if (ban) ban.style.display = "none";
      document.body.classList.remove("is-offline");
      return Promise.resolve();
    }

    // On a phone: never a button, never the banner. Just one small quiet note.
    if (btn) btn.style.display = "none";
    if (ban) ban.style.display = "none";
    return allItems().then(function (items) {
      var waiting = items.length;
      var connected = navigator.onLine;
      document.body.classList.toggle("is-offline", !connected);
      if (!el) return;
      el.style.display = "inline-flex";
      if (waiting > 0) {
        // Work is saved here and goes up on its own; show it quietly.
        el.className = "offline-badge waiting";
        el.innerHTML = "\u2713 Saved on this phone";
        el.title = "Saved here. It sends to the PC on its own when the clinic is in reach.";
      } else if (connected && lastSyncOk) {
        el.className = "offline-badge synced";
        el.innerHTML = "\u2713 Synced " + hhmm(lastSyncOk);
        el.title = "Up to date with the clinic PC.";
      } else if (!connected) {
        el.className = "offline-badge offline";
        el.innerHTML = "\u2713 Saved on this phone";
        el.title = "Working offline. It will catch up with the PC on its own.";
      } else {
        el.style.display = "none";
      }
    });
  }

  /* ---------- enqueue a JSON action (e.g. a POS sale) ---------- */
  function enqueueJSON(action, bodyObj, label) {
    var id = (bodyObj && bodyObj._idem) || uuid();
    if (bodyObj && !bodyObj._idem) bodyObj._idem = id;
    var item = {
      id: id, action: action, method: "POST",
      json: bodyObj, label: label || "Entry",
      ts: Date.now(), status: "waiting"
    };
    return putItem(item).then(function () { backupToPhone(true); if (!IS_PC) autoSync(false); else updateBadge(); return id; });
  }

  /* ---------- pull the PC's latest records down for offline ---------- */
  function pullLatest() {
    if (!navigator.onLine) return Promise.resolve(0);
    // Refresh this device's full copy of the clinic (patients, stock, etc.)
    // so any staff can look up anyone offline. Runs alongside the page cache.
    if (window.AJOSEDB && AJOSEDB.pull) {
      try { AJOSEDB.pull().then(function () { fullBackupToPhone(true); }).catch(function () {}); } catch (e) {}
    }
    if (!window.caches) return Promise.resolve(0);
    // Pull the WHOLE app into the phone: every page of the app for this role
    // (precache.json) plus the recent patient folders (prefetch.json). After
    // one Connect the entire PC app is mirrored on the device and opens offline.
    return Promise.all([
      fetch(ROOT + "/precache.json", { credentials: "include" }).then(function (r) { return r.ok ? r.json() : { urls: [] }; }).catch(function () { return { urls: [] }; }),
      fetch(ROOT + "/clinic/prefetch.json", { credentials: "include" }).then(function (r) { return r.ok ? r.json() : { urls: [] }; }).catch(function () { return { urls: [] }; })
    ]).then(function (res) {
      var urls = [].concat((res[0] && res[0].urls) || [], (res[1] && res[1].urls) || []);
      var seen = {}; urls = urls.filter(function (u) { if (seen[u]) return false; seen[u] = 1; return true; });
      return caches.open("ajose-pages").then(function (cache) {
        var i = 0, done = 0;
        function next() {
          if (i >= urls.length) return Promise.resolve(done);
          var u = urls[i++];
          return fetch(u, { credentials: "include" }).then(function (resp) {
            if (resp && resp.ok) return cache.put(u, resp.clone()).then(function () { done++; });
          }).catch(function () {}).then(next);
        }
        return next();
      });
    }).catch(function () { return 0; });
  }

  /* ---------- in-app Connect and Send ---------- */
  function connectAndSend() {
    var btn = document.getElementById("offlineConnect");
    if (btn) { btn.classList.add("busy"); btn.innerHTML = "\u27F3 Connecting..."; }
    // Try to send everything waiting, then refresh so the phone pulls the
    // latest records down from the PC (two-way: send up, receive down).
    return flush().then(function () {
      return allItems();
    }).then(function (items) {
      if (!navigator.onLine) {
        toast("Still offline. Connect to the clinic Wi-Fi, then tap again.");
        if (btn) btn.classList.remove("busy");
        return updateBadge();
      }
      if (items.length === 0) {
        toast("All sent. Updating records for offline...");
        pullLatest().then(function () { setTimeout(function () { location.reload(); }, 700); });
      } else {
        toast("Could not reach the PC yet. Check the clinic Wi-Fi and try again.");
        if (btn) btn.classList.remove("busy");
        return updateBadge();
      }
    }).catch(function () {
      if (btn) btn.classList.remove("busy");
      return updateBadge();
    });
  }

  function toast(msg) {
    var t = document.createElement("div");
    t.className = "offline-toast";
    t.textContent = msg;
    document.body.appendChild(t);
    setTimeout(function () { t.classList.add("show"); }, 20);
    setTimeout(function () { t.classList.remove("show"); setTimeout(function () { t.remove(); }, 400); }, 3200);
  }

  function savedScreen(item) {
    var ov = document.createElement("div");
    ov.className = "offline-saved";
    ov.innerHTML =
      '<div class="offline-saved-card">' +
      '<div class="offline-saved-tick">\u2713</div>' +
      '<h2>Saved on this phone</h2>' +
      '<p>' + (item.label || "Your entry") + ' is kept safely here. It will send to the PC on its own as soon as you are connected.</p>' +
      '<button type="button" class="btn btn-primary" id="offlineContinue">Continue</button>' +
      '</div>';
    document.body.appendChild(ov);
    var go = function () { location.href = ROOT + "/"; };
    document.getElementById("offlineContinue").addEventListener("click", go);
    setTimeout(go, 3500);
  }

  /* ---------- automatic background sync (phones) ---------- */
  // Quietly check the PC is in reach, send up any waiting work, and (now and
  // then) pull the latest clinic copy down. No buttons, no toasts, no banner.
  function reachPC() {
    return fetch(ROOT + "/whoami.json", { cache: "no-store", credentials: "include" })
      .then(function (r) { return !!(r && r.ok); }).catch(function () { return false; });
  }
  function autoSync(pullToo) {
    if (IS_PC) { return updateBadge(); }
    if (!navigator.onLine) { return updateBadge(); }
    return reachPC().then(function (ok) {
      if (!ok) { return updateBadge(); }
      return flush().then(function () {
        if (pullToo) { try { return pullLatest(); } catch (e) {} }
      }).then(function () {
        lastSyncOk = Date.now();
        return updateBadge();
      });
    }).catch(function () { return updateBadge(); });
  }

  /* ---------- triggers ---------- */
  if (IS_PC) {
    // The clinic PC: keep the top clean and do nothing else here.
    window.addEventListener("load", updateBadge);
  } else {
    window.addEventListener("online", function () { autoSync(true); });
    window.addEventListener("offline", updateBadge);
    document.addEventListener("visibilitychange", function () { if (!document.hidden) autoSync(true); });
    window.addEventListener("load", function () {
      updateBadge();
      backupToPhone(false);
      fullBackupToPhone(false);
      autoSync(true);
      var hobBk = document.getElementById("hobBackup");
      if (hobBk && window.AJOSE && typeof window.AJOSE.shareBackup === "function") {
        hobBk.addEventListener("click", function () { shareFullBackup(); });
      }
    });
    // Light pass often (send waiting work up); full pull now and then.
    setInterval(function () { autoSync(false); backupToPhone(false); }, 15000);
    setInterval(function () { autoSync(true); }, 180000);
  }

  // let other scripts know it is ready
  window.AJOSEOffline = { flush: flush, updateBadge: updateBadge, connect: connectAndSend, pull: pullLatest, sync: autoSync, enqueueJSON: enqueueJSON, uuid: uuid, shareBackup: shareFullBackup, fullBackup: fullBackupToPhone };
})();
