/* EASYPLENTY POS — Stock / Menu page
 * - Click any .inline-edit to edit the value in place
 * - Tick checkboxes to bulk delete
 * - Master checkbox / Select All button
 * - Live grand total recalc
 */
(function () {
  const CUR = window.CURRENCY || "₦";
  const fmtMoney = n => CUR + Number(n || 0).toLocaleString(undefined,
    { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const fmtMoney0 = n => Number(n || 0).toLocaleString(undefined,
    { minimumFractionDigits: 0, maximumFractionDigits: 0 });

  // ─────────── INLINE EDIT ───────────
  document.addEventListener("click", e => {
    const span = e.target.closest(".inline-edit");
    if (!span || span.dataset.editing === "1") return;
    startEdit(span);
  });

  function startEdit(span) {
    span.dataset.editing = "1";
    const old = span.textContent.trim().replace(/[^\d.\-]/g, "") || span.textContent.trim();
    const display = span.textContent.trim();
    const type = span.dataset.type;
    const input = document.createElement("input");
    input.type = (type === "int" || type === "float") ? "number" : "text";
    if (type === "float") input.step = "0.01";
    if (type === "int") input.step = "1";
    input.value = (type === "int" || type === "float") ? old : display;
    input.className = "inline-input";
    span.replaceWith(input);
    input.focus();
    input.select();

    function finish(save) {
      if (input.dataset.done === "1") return;
      input.dataset.done = "1";
      const newVal = input.value.trim();
      if (!save) { restore(span, display); return; }
      submitEdit(input.parentNode, span, input, display, newVal);
    }
    input.addEventListener("blur", () => finish(true));
    input.addEventListener("keydown", e => {
      if (e.key === "Enter") { e.preventDefault(); finish(true); }
      else if (e.key === "Escape") { e.preventDefault(); finish(false); }
    });
  }

  function restore(span, val) {
    const inputs = document.querySelectorAll(".inline-input");
    inputs.forEach(i => {
      if (!i.dataset.done) {
        i.replaceWith(span);
        span.textContent = val;
        delete span.dataset.editing;
      }
    });
    if (!document.contains(span)) {
      span.textContent = val;
      delete span.dataset.editing;
    }
  }

  async function submitEdit(parent, span, input, oldDisplay, newVal) {
    const tr = parent.closest("tr");
    const sid = tr.dataset.id;
    const field = span.dataset.field;
    const type = span.dataset.type;
    const url = window.STOCK_INLINE_URL.replace("/0/", `/${sid}/`);
    input.disabled = true;
    try {
      const r = await fetch(url, {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ field, value: newVal })
      });
      const data = await r.json();
      if (!data.ok) {
        alert(data.error || "Save failed.");
        input.replaceWith(span);
        span.textContent = oldDisplay;
        delete span.dataset.editing;
        return;
      }
      // Format display
      let shown = data.value;
      if (type === "float") shown = fmtMoney0(data.value);
      else if (type === "int") shown = String(data.value);
      else shown = String(data.value || "—");
      input.replaceWith(span);
      span.textContent = shown;
      delete span.dataset.editing;
      // Recompute grand totals from all visible rows
      recomputeTotals();
      // Brief flash to confirm
      span.classList.add("flash-ok");
      setTimeout(() => span.classList.remove("flash-ok"), 700);
    } catch (e) {
      alert("Network error: " + e.message);
      input.replaceWith(span);
      span.textContent = oldDisplay;
      delete span.dataset.editing;
    }
  }

  function recomputeTotals() {
    let bottles = 0, pieces = 0, costVal = 0, sellVal = 0;
    document.querySelectorAll("#stockTable tbody tr[data-id]").forEach(tr => {
      const get = f => Number((tr.querySelector(`[data-field="${f}"]`)
                                ?.textContent || "0").replace(/[^\d.\-]/g, "")) || 0;
      const bq = get("bottle_qty"), pq = get("piece_qty");
      const up = get("unit_price"), cp = get("cost_price"), pp = get("piece_price");
      bottles += bq;
      pieces  += pq;
      costVal += bq * cp;
      sellVal += bq * up + pq * pp;
    });
    const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
    set("gtBottles", bottles);
    set("gtPieces",  pieces);
    set("gtCost",    fmtMoney(costVal));
    set("gtSell",    fmtMoney(sellVal));
    set("gtProfit",  fmtMoney(sellVal - costVal));
  }

  // ─────────── CHECKBOXES + BULK DELETE ───────────
  const master = document.getElementById("masterCheck");
  const selectAllBtn = document.getElementById("selectAllBtn");
  const bulkBtn = document.getElementById("bulkDeleteBtn");
  const rowChecks = () => document.querySelectorAll(".row-check");

  function refreshBulk() {
    const sel = [...rowChecks()].filter(c => c.checked).length;
    bulkBtn.disabled = sel === 0;
    bulkBtn.textContent = sel ? `🗑 Delete Selected (${sel})` : "🗑 Delete Selected";
    if (master) {
      const total = rowChecks().length;
      master.checked = (sel === total && total > 0);
      master.indeterminate = (sel > 0 && sel < total);
    }
  }

  document.addEventListener("change", e => {
    if (e.target.classList.contains("row-check")) refreshBulk();
  });
  if (master) {
    master.addEventListener("change", () => {
      rowChecks().forEach(c => c.checked = master.checked);
      refreshBulk();
    });
  }
  if (selectAllBtn) {
    selectAllBtn.addEventListener("click", () => {
      const allOn = [...rowChecks()].every(c => c.checked);
      rowChecks().forEach(c => c.checked = !allOn);
      refreshBulk();
    });
  }

  bulkBtn.addEventListener("click", async () => {
    const ids = [...rowChecks()].filter(c => c.checked).map(c => Number(c.value));
    if (!ids.length) return;
    if (!confirm(`Permanently delete ${ids.length} selected product(s)?`)) return;
    bulkBtn.disabled = true;
    try {
      const r = await fetch(window.STOCK_BULK_DELETE, {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ids })
      });
      const data = await r.json();
      if (data.ok) {
        ids.forEach(id => {
          const tr = document.querySelector(`tr[data-id="${id}"]`);
          if (tr) tr.remove();
        });
        recomputeTotals();
        refreshBulk();
      } else {
        alert(data.error || "Delete failed.");
      }
    } catch (e) {
      alert("Network error: " + e.message);
    } finally {
      bulkBtn.disabled = false;
    }
  });
})();
