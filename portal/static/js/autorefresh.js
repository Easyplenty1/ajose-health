/* ─────────────────── AUTO-REFRESH ───────────────────────────────────
   Re-fetches the current URL every 2 seconds and swaps the page's
   <main> content with the freshly-rendered HTML — so the user sees
   live data without losing scroll position.

   Pauses when:
   - The user is typing in an input / textarea / select
   - A form is "dirty" (has unsaved changes)
   - The user is interacting (clicking, scrolling, mouse moving) in
     the last 5 seconds
   - A modal / confirm dialog is open
   - The page tab is in the background

   Pages that should NEVER refresh (e.g. POS cart, receipt) set the
   meta tag `<meta name="autorefresh" content="off">` in their head
   or any element with `data-no-autorefresh` will block it.
─────────────────────────────────────────────────────────────────── */
(function () {
  'use strict';

  // ── Configuration ───────────────────────────────────────────────
  const REFRESH_MS         = 2000;   // every 2 seconds (as requested)
  const INTERACTION_PAUSE  = 5000;   // pause 5s after any interaction
  const TYPING_PAUSE       = 10000;  // pause 10s after typing

  // ── Skip auto-refresh on these pages (URL fragments) ────────────
  const SKIP_URL_PATTERNS = [
    '/login',             // login form (fingerprint button + handlers)
    '/lock',              // unlock screen (PIN / fingerprint handlers)
    '/change-password',   // account page (PIN / Windows Hello setup)
    '/pos/cart',          // shopping cart in progress
    '/pos/checkout',
    '/pos/receipt',       // receipt — should be stable
    '/clinic/services-checkout',
    '/clinic/services-bill', // billing cart
    '/admin/backup',      // backup download in progress
    '/admin/restore',
    '/admin/preview-ajose',
    '/admin/migrate-ajose',
    '/admin/settings',    // settings form
    '/admin/patients',    // patient search (offline-aware)
    '/admin/reset-',      // reset confirmations
    '/messages',          // chat has its own refresh
    '/auth/',             // login / forgot password
    '/login', '/lock',    // sign-in and quick-unlock screens
    '/change-password',   // account page with the PIN form
    '/new', '/edit',      // any form with /new or /edit in URL
    '/admin/stock/import',
  ];

  // ── Skip if meta tag disables it ────────────────────────────────
  const metaOff = document.querySelector('meta[name="autorefresh"]');
  if (metaOff && metaOff.content === 'off') return;

  // ── Skip if URL matches any pattern ─────────────────────────────
  const path = location.pathname;
  for (const pat of SKIP_URL_PATTERNS) {
    if (path.includes(pat)) return;
  }

  // ── Skip if any element has data-no-autorefresh ─────────────────
  if (document.querySelector('[data-no-autorefresh]')) return;

  // ── State trackers ──────────────────────────────────────────────
  let lastInteraction = 0;
  let lastTyping = 0;
  let isFetching = false;
  let initialFormSnapshot = '';

  // Take a snapshot of all current form field values so we can detect
  // if the user has typed anything that's not yet saved.
  function snapshotForms() {
    const inputs = document.querySelectorAll('input, textarea, select');
    let parts = [];
    inputs.forEach(el => {
      if (el.type === 'password') return;
      if (el.type === 'checkbox' || el.type === 'radio')
        parts.push(el.name + '=' + el.checked);
      else
        parts.push(el.name + '=' + (el.value || ''));
    });
    return parts.join('|');
  }

  function formsAreDirty() {
    return snapshotForms() !== initialFormSnapshot;
  }

  // ── Event listeners to track interaction ────────────────────────
  function markInteraction() { lastInteraction = Date.now(); }
  function markTyping() { lastTyping = Date.now(); }

  document.addEventListener('mousemove', markInteraction, { passive: true });
  document.addEventListener('click',     markInteraction, { passive: true });
  document.addEventListener('scroll',    markInteraction, { passive: true });
  document.addEventListener('touchstart', markInteraction, { passive: true });
  document.addEventListener('keydown',   markTyping,      { passive: true });
  document.addEventListener('input',     markTyping,      { passive: true });

  // ── Decide whether to refresh now ───────────────────────────────
  function shouldRefresh() {
    // Tab in background? skip
    if (document.hidden) return false;
    // Native confirm/alert open? can't detect directly, but it
    // freezes JS so we wouldn't run anyway.
    // Open <dialog> element?
    if (document.querySelector('dialog[open]')) return false;
    // Active text input / select / textarea?
    const ae = document.activeElement;
    if (ae && (ae.tagName === 'INPUT' || ae.tagName === 'TEXTAREA'
               || ae.tagName === 'SELECT')) {
      return false;
    }
    // User typed recently?
    if (Date.now() - lastTyping < TYPING_PAUSE) return false;
    // User interacted recently?
    if (Date.now() - lastInteraction < INTERACTION_PAUSE) return false;
    // Form has unsaved changes?
    if (formsAreDirty()) return false;
    // Already fetching?
    if (isFetching) return false;
    return true;
  }

  // ── Do the refresh: fetch HTML, swap <main> ─────────────────────
  async function refresh() {
    if (!shouldRefresh()) return;
    isFetching = true;
    try {
      const r = await fetch(location.href, {
        credentials: 'same-origin',
        headers: { 'X-AutoRefresh': '1' },
      });
      if (!r.ok) return;
      const html = await r.text();
      const parser = new DOMParser();
      const doc = parser.parseFromString(html, 'text/html');
      const newMain = doc.querySelector('main');
      const oldMain = document.querySelector('main');
      if (newMain && oldMain) {
        // Save scroll position
        const sx = window.scrollX, sy = window.scrollY;
        oldMain.innerHTML = newMain.innerHTML;
        // Re-snapshot forms (in case they changed)
        initialFormSnapshot = snapshotForms();
        // Restore scroll position
        window.scrollTo(sx, sy);
        // Re-run any inline scripts inside the new <main>
        oldMain.querySelectorAll('script').forEach(oldScript => {
          const s = document.createElement('script');
          if (oldScript.src) s.src = oldScript.src;
          else s.textContent = oldScript.textContent;
          oldScript.parentNode.replaceChild(s, oldScript);
        });
      }
    } catch (e) {
      // Silent fail — server might be momentarily down
      console.debug('Autorefresh skipped:', e);
    } finally {
      isFetching = false;
    }
  }

  // ── Boot ────────────────────────────────────────────────────────
  // Wait until the page is fully ready, then start the loop
  function boot() {
    initialFormSnapshot = snapshotForms();
    setInterval(refresh, REFRESH_MS);
  }
  if (document.readyState === 'complete') boot();
  else window.addEventListener('load', boot);
})();
