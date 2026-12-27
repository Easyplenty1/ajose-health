/* EASYPLENTY POS — Nurse Services Bill page.
 * Like the cashier cart but services-only (Registration, Consultation, etc).
 */
(function () {
  const search   = document.getElementById("catSearch");
  const catList  = document.getElementById("catList");
  const cartList = document.getElementById("cartList");
  const totalEl  = document.getElementById("cartTotal");
  const payEl    = document.getElementById("payMethod");
  const checkBtn = document.getElementById("checkoutBtn");
  const visitId  = window.NURSE_VISIT_ID || null;
  const currency = window.CURRENCY || "₦";

  if (!search) return;

  let cart = [];

  function money(n) {
    return currency + Number(n || 0).toLocaleString(undefined,
      { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }
  function escapeHtml(s) {
    return (s || "").replace(/[&<>"']/g, c =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  async function loadCatalog() {
    let data;
    try {
      const r = await fetch(PORTAL_ROOT + "/api/services-catalog?q=" + encodeURIComponent(search.value),
                            { credentials: "same-origin" });
      if (!r.ok) {
        catList.innerHTML = `<tr><td colspan="4" style="text-align:center;
          color:#FCA5A5;padding:24px">⚠ Could not load services (HTTP ${r.status}).</td></tr>`;
        return;
      }
      data = await r.json();
    } catch (e) {
      catList.innerHTML = `<tr><td colspan="4" style="text-align:center;
        color:#FCA5A5;padding:24px">⚠ Network error: ${escapeHtml(e.message)}.</td></tr>`;
      return;
    }
    catList.innerHTML = "";
    if (!data.items || data.items.length === 0) {
      const q = search.value.trim();
      const msg = q
        ? `No services match "${escapeHtml(q)}".`
        : `<b>No services available.</b><br>Ask the admin to create services
           under <i>Services</i>, then refresh this page.`;
      catList.innerHTML = `<tr><td colspan="4" style="text-align:center;
        color:#FDE68A;padding:32px;line-height:1.6">${msg}</td></tr>`;
      return;
    }
    data.items.forEach(it => {
      const tr = document.createElement("tr");
      tr.style.borderLeft = "3px solid #10B981";
      tr.innerHTML = `
        <td><span style="background:#10B981;color:white;padding:2px 8px;
          border-radius:10px;font-size:10px;font-weight:700">💉 SERVICE</span></td>
        <td>${escapeHtml(it.name)}</td>
        <td class="text-right"><b>${money(it.price)}</b></td>
        <td class="text-center">
          <input type="number" min="1" value="1" style="width:54px;padding:4px;border-radius:4px;border:1px solid #999">
          <button class="btn btn-success" style="padding:5px 10px">+ Add</button>
        </td>`;
      const qtyInput = tr.querySelector("input");
      const addBtn   = tr.querySelector("button");
      addBtn.addEventListener("click", () => {
        const q = parseInt(qtyInput.value || "1", 10);
        if (q <= 0 || isNaN(q)) return;
        cart.push({
          type: "SERVICE", id: it.id, name: it.name,
          qty: q, unit_price: it.price, subtotal: q * it.price
        });
        renderCart();
      });
      catList.appendChild(tr);
    });
  }

  function renderCart() {
    cartList.innerHTML = "";
    if (!cart.length) {
      cartList.innerHTML = `<tr><td colspan="6" style="text-align:center;
        color:#9CA3AF;padding:24px;font-style:italic">No charges yet.
        Click + on a service above.</td></tr>`;
      totalEl.textContent = "TOTAL  " + money(0);
      return;
    }
    let total = 0;
    cart.forEach((it, i) => {
      total += it.subtotal;
      const tr = document.createElement("tr");
      tr.innerHTML = `
        <td><span style="background:#10B981;color:white;padding:1px 6px;
            border-radius:8px;font-size:10px;font-weight:700">💉</span></td>
        <td>${escapeHtml(it.name)}</td>
        <td class="text-center">${it.qty}</td>
        <td class="text-right">${money(it.unit_price)}</td>
        <td class="text-right"><b>${money(it.subtotal)}</b></td>
        <td class="text-center">
          <button class="btn btn-danger" style="padding:4px 8px">✕</button>
        </td>`;
      tr.querySelector("button").addEventListener("click", () => {
        cart.splice(i, 1); renderCart();
      });
      cartList.appendChild(tr);
    });
    totalEl.textContent = "TOTAL  " + money(total);
  }

  checkBtn.addEventListener("click", async () => {
    if (!cart.length) { alert("No charges yet."); return; }
    const total = cart.reduce((s, x) => s + x.subtotal, 0);
    if (!confirm(`Confirm charge of ${money(total)}?`)) return;
    checkBtn.disabled = true;
    try {
      const r = await fetch(PORTAL_ROOT + "/clinic/nurse/services-checkout", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          items: cart.map(x => ({ type: x.type, id: x.id, qty: x.qty })),
          payment_method: payEl.value,
          visit_id: visitId
        })
      });
      const data = await r.json();
      if (data.ok) {
        window.location.href = data.receipt_url;
      } else {
        alert(data.error || "Charge failed.");
      }
    } catch (e) {
      alert("Network error: " + e.message);
    } finally {
      checkBtn.disabled = false;
    }
  });

  let searchTimer = null;
  search.addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(loadCatalog, 200);
  });
  loadCatalog();
  setInterval(loadCatalog, 30000);
  renderCart();
})();
