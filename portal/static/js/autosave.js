/* Last-work memory: auto-save data-entry forms to this device as the user types,
   and restore them if the tab/app is closed by accident before saving. Drafts
   are cleared after a successful save (the server redirects with ?saved=KEY).
   Add data-autosave="KEY" to any <form> to enable it. */
(function () {
  var MAXAGE = 12 * 3600 * 1000; // ignore drafts older than 12 hours

  function uid() {
    return (document.body && document.body.getAttribute("data-uid")) || "0";
  }
  function keyFor(form) {
    var k = form.getAttribute("data-autosave") || location.pathname;
    return "draft:" + k + ":" + uid();
  }
  function fields(form) {
    return Array.prototype.slice.call(
      form.querySelectorAll("input, select, textarea")
    ).filter(function (el) {
      if (!el.name) return false;
      if (el.type === "password" || el.type === "file" || el.type === "hidden") return false;
      if (el.getAttribute("data-no-save") !== null) return false;
      return true;
    });
  }
  function save(form) {
    var data = {};
    fields(form).forEach(function (el) {
      if (el.type === "checkbox" || el.type === "radio") {
        data[el.name + "::" + el.value] = el.checked;
      } else {
        data[el.name] = el.value;
      }
    });
    try { localStorage.setItem(keyFor(form), JSON.stringify({ t: Date.now(), d: data })); } catch (e) {}
  }
  function clearKey(key) { try { localStorage.removeItem(key); } catch (e) {} }

  function restore(form) {
    var raw;
    try { raw = localStorage.getItem(keyFor(form)); } catch (e) { return; }
    if (!raw) return;
    var obj;
    try { obj = JSON.parse(raw); } catch (e) { return; }
    if (!obj || !obj.d || (Date.now() - (obj.t || 0) > MAXAGE)) { clearKey(keyFor(form)); return; }
    var any = false;
    fields(form).forEach(function (el) {
      if (el.type === "checkbox" || el.type === "radio") {
        var k = el.name + "::" + el.value;
        if (k in obj.d) { el.checked = !!obj.d[k]; any = true; }
      } else if (el.name in obj.d && obj.d[el.name] !== "" && !el.value) {
        el.value = obj.d[el.name]; any = true;
      }
    });
    if (any) {
      // let page scripts (service pickers, totals) react to the restored values
      fields(form).forEach(function (el) {
        el.dispatchEvent(new Event("input", { bubbles: true }));
        el.dispatchEvent(new Event("change", { bubbles: true }));
      });
      var note = document.createElement("div");
      note.textContent = "↩ Restored your unsaved entries from before. Check them, then save.";
      note.style.cssText = "background:#EAF6EF;color:#15804a;padding:8px 12px;border-radius:8px;margin:8px 0;font-size:.9rem;font-weight:600";
      form.insertBefore(note, form.firstChild);
    }
  }

  document.addEventListener("DOMContentLoaded", function () {
    // clear a draft after a successful save (server adds ?saved=KEY on redirect)
    var m = location.search.match(/[?&]saved=([^&]+)/);
    if (m) { clearKey("draft:" + decodeURIComponent(m[1]) + ":" + uid()); }

    var forms = document.querySelectorAll("form[data-autosave]");
    Array.prototype.forEach.call(forms, function (form) {
      restore(form);
      var t;
      form.addEventListener("input", function () {
        clearTimeout(t); t = setTimeout(function () { save(form); }, 400);
      });
      form.addEventListener("change", function () { save(form); });
    });
  });
})();
