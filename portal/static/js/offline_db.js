/* AJOSE offline mirror: each device keeps its own full copy of the clinic
   (patients, visits, vitals, prescriptions, stock, services, sales, staff) in
   IndexedDB, so any staff can look up anyone with no network. The PC stays the
   master: on Connect the device pulls /clinic/mirror.json and refreshes its
   copy. This file only builds and refreshes the copy; screens read from it in
   the stages that follow. No em dash, no hyphen bullets in user text. */
(function (w) {
  var ROOT = (w.PORTAL_ROOT || "").replace(/\/$/, "");
  var DB_NAME = "ajose-mirror";
  var DB_VER = 1;
  var STORES = ["patients", "visits", "vitals", "prescriptions",
                "stock", "services", "sales", "sale_items", "staff", "meta"];
  var _db = null;

  function open() {
    return new Promise(function (resolve, reject) {
      if (_db) { resolve(_db); return; }
      var rq = indexedDB.open(DB_NAME, DB_VER);
      rq.onupgradeneeded = function (e) {
        var db = e.target.result;
        STORES.forEach(function (s) {
          if (!db.objectStoreNames.contains(s)) {
            if (s === "meta") db.createObjectStore(s, { keyPath: "k" });
            else db.createObjectStore(s, { keyPath: "id" });
          }
        });
      };
      rq.onsuccess = function (e) { _db = e.target.result; resolve(_db); };
      rq.onerror = function () { reject(rq.error); };
    });
  }

  function tx(stores, mode) {
    return open().then(function (db) { return db.transaction(stores, mode); });
  }

  // Replace the whole store with a fresh set of rows (the PC is the master copy).
  function replaceAll(store, rows) {
    return tx([store], "readwrite").then(function (t) {
      return new Promise(function (resolve, reject) {
        var os = t.objectStore(store);
        var clr = os.clear();
        clr.onsuccess = function () {
          (rows || []).forEach(function (r) { try { os.put(r); } catch (e) {} });
        };
        t.oncomplete = function () { resolve((rows || []).length); };
        t.onerror = function () { reject(t.error); };
      });
    });
  }

  function getAll(store) {
    return tx([store], "readonly").then(function (t) {
      return new Promise(function (resolve, reject) {
        var rq = t.objectStore(store).getAll();
        rq.onsuccess = function () { resolve(rq.result || []); };
        rq.onerror = function () { reject(rq.error); };
      });
    });
  }

  function get(store, id) {
    return tx([store], "readonly").then(function (t) {
      return new Promise(function (resolve, reject) {
        var rq = t.objectStore(store).get(id);
        rq.onsuccess = function () { resolve(rq.result || null); };
        rq.onerror = function () { reject(rq.error); };
      });
    });
  }

  function put(store, row) {
    return tx([store], "readwrite").then(function (t) {
      return new Promise(function (resolve, reject) {
        t.objectStore(store).put(row);
        t.oncomplete = function () { resolve(true); };
        t.onerror = function () { reject(t.error); };
      });
    });
  }

  function setMeta(k, v) { return put("meta", { k: k, v: v }); }
  function getMeta(k) { return get("meta", k).then(function (r) { return r ? r.v : null; }); }

  // Pull the full clinic snapshot from the PC and refresh the local copy.
  function pull() {
    return fetch(ROOT + "/clinic/mirror.json", { credentials: "include" })
      .then(function (r) {
        if (!r.ok) throw new Error("mirror http " + r.status);
        return r.json();
      })
      .then(function (data) {
        if (!data || !data.ok || !data.tables) throw new Error("bad mirror");
        var t = data.tables;
        var jobs = [
          replaceAll("patients", t.patients),
          replaceAll("visits", t.visits),
          replaceAll("vitals", t.vitals),
          replaceAll("prescriptions", t.prescriptions),
          replaceAll("stock", t.stock),
          replaceAll("services", t.services),
          replaceAll("sales", t.sales),
          replaceAll("sale_items", t.sale_items),
          replaceAll("staff", t.staff),
        ];
        return Promise.all(jobs).then(function () {
          return Promise.all([
            setMeta("last_pull", data.server_time || new Date().toISOString()),
            setMeta("counts", data.counts || {}),
          ]).then(function () { return data.counts || {}; });
        });
      });
  }

  function lastPull() { return getMeta("last_pull"); }

  // Simple offline patient search over the local copy (name, code, phone).
  function searchPatients(q) {
    q = (q || "").trim().toLowerCase();
    return getAll("patients").then(function (rows) {
      if (!q) return rows.slice(0, 50);
      return rows.filter(function (p) {
        return (p.full_name || "").toLowerCase().indexOf(q) >= 0 ||
               (p.patient_code || "").toLowerCase().indexOf(q) >= 0 ||
               (p.phone || "").toLowerCase().indexOf(q) >= 0;
      }).slice(0, 50);
    });
  }

  w.AJOSEDB = {
    open: open, pull: pull, lastPull: lastPull,
    getAll: getAll, get: get, put: put, replaceAll: replaceAll,
    setMeta: setMeta, getMeta: getMeta, searchPatients: searchPatients,
    stores: STORES,
  };
})(window);
