/* EASYPLENTY POS — cart page JS (grid redesign)
 * Loads catalog (stock bottle + piece) as product tiles with search + filter
 * chips and low-stock colours, shows a stepper cart, and submits checkout.
 */

(function () {
  const search   = document.getElementById("catSearch");
  const catList  = document.getElementById("catList");
  const cartList = document.getElementById("cartList");
  const totalEl  = document.getElementById("cartTotal");
  const payEl    = document.getElementById("payMethod");
  const checkBtn = document.getElementById("checkoutBtn");
  const chipsBox = document.getElementById("catChips");
  const catCount = document.getElementById("catCount");
  const cartCount= document.getElementById("cartCount");
  const summary  = document.getElementById("cartSummary");
  const itemsEl  = document.getElementById("cartItemsCount");
  const subEl    = document.getElementById("cartSubtotal");
  const visitId  = window.POS_VISIT_ID || null;
  const currency = window.CURRENCY || "₦";

  if (!search) return;

  let cart = [];
  let allItems = [];      // last catalog load
  let filter = "all";     // active chip

  function money(n) {
    return currency + Number(n || 0).toLocaleString(undefined,
      { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }
  function escapeHtml(s) {
    return (s || "").replace(/[&<>"']/g, c =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }
  // Low-stock status from qty + reorder level
  function stockClass(it) {
    if (it.qty == null) return null;
    const r = it.reorder || 0;
    if (r > 0) {
      if (it.qty <= r) return "crit";
      if (it.qty <= r * 2) return "low";
    } else {
      if (it.qty <= 5) return "crit";
      if (it.qty <= 12) return "low";
    }
    return "ok";
  }
  function isLow(it) {
    const c = stockClass(it);
    return c === "low" || c === "crit";
  }

  // ────────── CATALOG ──────────
  async function loadCatalog() {
    let data;
    try {
      const r = await fetch(PORTAL_ROOT + "/api/catalog?q=" + encodeURIComponent(search.value),
                            { credentials: "same-origin" });
      if (!r.ok) {
        catList.innerHTML = `<div class="cat-empty">⚠ Could not load catalog (HTTP ${r.status}). Refresh the page.</div>`;
        return;
      }
      data = await r.json();
    } catch (e) {
      catList.innerHTML = `<div class="cat-empty">⚠ Network error: ${escapeHtml(e.message)}. Refresh the page.</div>`;
      return;
    }
    allItems = data.items || [];
    renderTiles();
  }

  function renderTiles() {
    catList.innerHTML = "";
    let items = allItems.slice();
    if (filter === "bottle")  items = items.filter(i => i.kind === "BOTTLE");
    else if (filter === "piece") items = items.filter(i => i.kind === "PIECE");
    else if (filter === "low")   items = items.filter(isLow);

    if (catCount) catCount.textContent = allItems.length ? `${allItems.length} items` : "";

    if (!items.length) {
      const q = search.value.trim();
      let msg;
      if (q)            msg = `<b>No items match "${escapeHtml(q)}".</b><br><span>Try a different search or clear the box.</span>`;
      else if (filter !== "all") msg = `<b>Nothing in this filter.</b><br><span>Tap "All" to see everything.</span>`;
      else              msg = `<b>Nothing to sell.</b><br><span>Ask the admin to add products in Menu / Products, then refresh.</span>`;
      catList.innerHTML = `<div class="cat-empty">${msg}</div>`;
      return;
    }

    items.forEach(it => {
      const tagCls = it.kind === "PIECE" ? "tag tag-piece" : "tag";
      const tagTxt = it.kind === "PIECE" ? "PIECE" : "BOTTLE";
      const sc = stockClass(it);
      const stockHtml = (it.qty == null)
        ? `<span class="stock">—</span>`
        : `<span class="stock ${sc === 'ok' ? '' : sc}">${it.qty} left</span>`;

      const tile = document.createElement("div");
      tile.className = "cat-tile";
      tile.innerHTML = `
        <span class="${tagCls}">${tagTxt}</span>
        <div class="nm">${escapeHtml(it.name)}</div>
        <div class="rowb"><span class="price">${money(it.price)}</span>${stockHtml}</div>
        <div class="addwrap">
          <input type="number" min="1" value="1" class="qbox">
          <button class="btn-add">+ Add</button>
        </div>`;
      const qtyInput = tile.querySelector("input");
      tile.querySelector("button").addEventListener("click", () => {
        const q = parseInt(qtyInput.value || "1", 10);
        if (q <= 0 || isNaN(q)) return;
        if (it.type === "STOCK" && it.qty != null && q > it.qty) {
          alert(`Only ${it.qty} available.`); return;
        }
        addToCart({
          type: it.type, kind: it.kind || null, id: it.id, name: it.name,
          qty: q, unit_price: it.price, subtotal: q * it.price, avail: it.qty
        });
        qtyInput.value = "1";
      });
      catList.appendChild(tile);
    });
  }

  // chip filter
  if (chipsBox) {
    chipsBox.querySelectorAll(".sale-chip").forEach(ch => {
      ch.addEventListener("click", () => {
        chipsBox.querySelectorAll(".sale-chip").forEach(c => c.classList.remove("on"));
        ch.classList.add("on");
        filter = ch.getAttribute("data-f");
        renderTiles();
      });
    });
  }

  // ────────── CART ──────────
  function addToCart(it) {
    // merge same line if already present
    const ex = cart.find(x => x.type === it.type && x.kind === it.kind && x.id === it.id);
    if (ex) {
      const newQ = ex.qty + it.qty;
      if (ex.type === "STOCK" && ex.avail != null && newQ > ex.avail) {
        alert(`Only ${ex.avail} available.`); return;
      }
      ex.qty = newQ; ex.subtotal = ex.qty * ex.unit_price;
    } else {
      cart.push(it);
    }
    renderCart();
  }
  function removeAt(i) { cart.splice(i, 1); renderCart(); }
  function changeQty(i, delta) {
    const it = cart[i]; if (!it) return;
    const newQ = it.qty + delta;
    if (newQ <= 0) { removeAt(i); return; }
    if (it.type === "STOCK" && it.avail != null && newQ > it.avail) {
      alert(`Only ${it.avail} available.`); return;
    }
    it.qty = newQ; it.subtotal = it.qty * it.unit_price;
    renderCart();
  }

  function renderCart() {
    cartList.innerHTML = "";
    if (!cart.length) {
      cartList.innerHTML = `<div class="cart-empty">🧺<br>Cart is empty.<br><span>Tap + Add on a product to put it here.</span></div>`;
      totalEl.textContent = "TOTAL  " + money(0);
      if (summary) summary.style.display = "none";
      if (cartCount) cartCount.textContent = "";
      return;
    }
    let total = 0, count = 0;
    cart.forEach((it, i) => {
      total += it.subtotal; count += it.qty;
      let badge = "";
      if (it.kind === "PIECE")       badge = `<span class="cbadge pc">🧴 piece</span>`;
      else if (it.kind === "BOTTLE") badge = `<span class="cbadge">📦 bottle</span>`;
      const row = document.createElement("div");
      row.className = "citem";
      row.innerHTML = `
        <div class="citem-l">
          <div class="nm">${escapeHtml(it.name)}</div>
          <div class="meta">${money(it.unit_price)} each ${badge}</div>
        </div>
        <div class="citem-r">
          <div class="stepper">
            <button data-a="minus" title="Less">−</button>
            <span>${it.qty}</span>
            <button data-a="plus" title="More">+</button>
            <button data-a="del" class="del" title="Remove">✕</button>
          </div>
          <div class="price">${money(it.subtotal)}</div>
        </div>`;
      row.querySelector('[data-a="minus"]').addEventListener("click", () => changeQty(i, -1));
      row.querySelector('[data-a="plus"]').addEventListener("click", () => changeQty(i, +1));
      row.querySelector('[data-a="del"]').addEventListener("click", () => removeAt(i));
      cartList.appendChild(row);
    });
    totalEl.textContent = "TOTAL  " + money(total);
    if (summary) summary.style.display = "block";
    if (itemsEl) itemsEl.textContent = count;
    if (subEl)   subEl.textContent = money(total);
    if (cartCount) cartCount.textContent = cart.length + (cart.length === 1 ? " line" : " lines");
  }

  // ────────── CHECKOUT ──────────
  checkBtn.addEventListener("click", async () => {
    if (!cart.length) { alert("Cart is empty."); return; }
    const total = cart.reduce((s, x) => s + x.subtotal, 0);
    if (!confirm(`Confirm sale of ${money(total)}?`)) return;

    const payload = {
      items: cart.map(x => ({ type: x.type, kind: x.kind, id: x.id, qty: x.qty })),
      payment_method: payEl.value,
      visit_id: visitId
    };
    if (payEl.value === "SPLIT") {
      const c  = parseFloat(document.getElementById('splitCash').value) || 0;
      const t  = parseFloat(document.getElementById('splitTransfer').value) || 0;
      const cd = parseFloat(document.getElementById('splitCard').value) || 0;
      const p  = parseFloat(document.getElementById('splitPos').value) || 0;
      const sum = c + t + cd + p;
      if (sum + 0.01 < total) {
        alert(`Split total is ${money(sum)} but sale total is ${money(total)}. Short by ${money(total-sum)}.`);
        return;
      }
      payload.cash_paid = c; payload.transfer_paid = t;
      payload.card_paid = cd; payload.pos_paid = p;
      if (sum > total) payload.change_given = sum - total;
    }

    // one-time token so a queued sale is never rung twice on the PC
    payload._idem = (window.AJOSEOffline && AJOSEOffline.uuid) ? AJOSEOffline.uuid()
                    : (Date.now().toString(36) + Math.random().toString(36).slice(2));

    // OFFLINE: keep the sale on the phone, print a provisional receipt, and send
    // it to the PC on Connect. The PC stays the master for stock and money.
    if (!navigator.onLine && window.AJOSEOffline) {
      checkBtn.disabled = true;
      try {
        await AJOSEOffline.enqueueJSON(PORTAL_ROOT + "/pos/checkout", payload, "Sale " + money(total));
        printProvisional(cart.slice(), total, payEl.value, payload._idem);
        cart.length = 0; renderCart();
        alert("Saved on this phone. The receipt is provisional and will be confirmed when you Connect.");
        setTimeout(function () { window.location.href = PORTAL_ROOT + "/pos/"; }, 300);
      } catch (e) {
        alert("Could not save the sale on the phone: " + e.message);
        checkBtn.disabled = false;
      }
      return;
    }

    checkBtn.disabled = true;
    try {
      const r = await fetch(PORTAL_ROOT + "/pos/checkout", {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload)
      });
      const data = await r.json();
      if (data.ok) window.location.href = data.receipt_url;
      else alert(data.error || "Checkout failed.");
    } catch (e) {
      alert("Network error: " + e.message);
    } finally {
      checkBtn.disabled = false;
    }
  });

  function escapeHtml(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function printProvisional(items, total, payment, ref) {
    var now = new Date();
    var rows = items.map(function (x) {
      return "<tr><td>" + x.qty + " x " + escapeHtml(x.name) + "</td><td style='text-align:right'>" +
        money(x.subtotal) + "</td></tr>";
    }).join("");
    var html = "<html><head><meta charset='utf-8'><style>" +
      "*{font-family:monospace}body{width:80mm;margin:0;padding:6px;color:#000}" +
      "h3{text-align:center;margin:4px 0}.m{text-align:center;font-size:11px}" +
      "table{width:100%;border-collapse:collapse;font-size:12px}" +
      ".tot td{border-top:1px dashed #000;font-weight:bold}</style></head><body>" +
      "<h3>AJOSE Herbal Care</h3>" +
      "<div class='m'><b>PROVISIONAL RECEIPT (offline)</b><br>to be confirmed when sent to the PC</div>" +
      "<div class='m'>" + now.toLocaleString() + "</div>" +
      "<div style='font-size:11px'>Ref: " + String(ref).slice(0, 8) + "</div><hr>" +
      "<table>" + rows + "<tr class='tot'><td>TOTAL</td><td style='text-align:right'>" +
      money(total) + "</td></tr></table>" +
      "<div class='m'>Payment: " + escapeHtml(payment) + "</div>" +
      "<div class='m'>Thank you</div></body></html>";
    var f = document.createElement("iframe");
    f.style.cssText = "position:fixed;right:0;bottom:0;width:0;height:0;border:0";
    document.body.appendChild(f);
    var d = f.contentWindow.document; d.open(); d.write(html); d.close();
    setTimeout(function () { try { f.contentWindow.focus(); f.contentWindow.print(); } catch (e) {} }, 300);
  }

  // Expose the cart contents so the Park button can save them
  window.getCartItems = function() {
    return cart.map(x => ({
      type: x.type, kind: x.kind, id: x.id, qty: x.qty,
      name: x.name, unit_price: x.unit_price, subtotal: x.subtotal
    }));
  };
  if (window.RESUME_CART && Array.isArray(window.RESUME_CART.items)) {
    for (const it of window.RESUME_CART.items) {
      cart.push({
        type: it.type, kind: it.kind, id: it.id, name: it.name,
        qty: it.qty, unit_price: it.unit_price, subtotal: it.subtotal, avail: null
      });
    }
    renderCart();
  }

  // ────────── INIT ──────────
  let searchTimer = null;
  search.addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(loadCatalog, 200);
  });
  loadCatalog();
  setInterval(loadCatalog, 30000);
  renderCart();
})();
