/* EASYPLENTY POS — Staff chat (text + browser voice).
 * Rewritten for reliability:
 *  - explicit error states on every fetch
 *  - chat panel always renders (no hidden composer that's never shown)
 *  - composer is enabled/disabled by toggling a class, never visibility:hidden
 *  - voice recorder: explicit getUserMedia + clear error messages
 *  - mobile: tapping a contact scrolls thread into view
 *  - ALARM: sound + flashing badge + popup when a new message arrives
 */
(function () {
  // ════════════════════════════════════════════════════════════════
  //   ALARM SYSTEM — runs on EVERY page so users hear it anywhere
  // ════════════════════════════════════════════════════════════════
  const navBadge   = document.getElementById("navMsgBadge");
  const popupHost  = document.getElementById("alarmPopupHost");
  let lastSeenMaxId = -1;     // -1 means "first poll, just record"
  let originalTitle = document.title;
  let titleFlashTimer = null;
  let audioCtx = null;
  let ringerTimer = null;     // setInterval handle for looping beeps
  let ringerStopAt = 0;       // when to stop ringing (timestamp)

  // Single 3-tone chime (one beep cluster)
  function chime() {
    try {
      audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)();
      const tones = [880, 660, 880];
      tones.forEach((freq, i) => {
        const osc = audioCtx.createOscillator();
        const gain = audioCtx.createGain();
        osc.type = "sine";
        osc.frequency.value = freq;
        const t0 = audioCtx.currentTime + i * 0.18;
        gain.gain.setValueAtTime(0, t0);
        gain.gain.linearRampToValueAtTime(0.25, t0 + 0.02);
        gain.gain.linearRampToValueAtTime(0, t0 + 0.16);
        osc.connect(gain).connect(audioCtx.destination);
        osc.start(t0);
        osc.stop(t0 + 0.18);
      });
    } catch (_) {}
  }

  // Start looping the chime — repeats every 2s for up to 30s,
  // or until user dismisses (stopRinger() called).
  function startRinger() {
    stopRinger();
    chime();                                  // play once immediately
    ringerStopAt = Date.now() + 30000;        // hard cap: 30 seconds
    ringerTimer = setInterval(() => {
      if (Date.now() > ringerStopAt) { stopRinger(); return; }
      chime();
    }, 2000);
  }

  function stopRinger() {
    if (ringerTimer) { clearInterval(ringerTimer); ringerTimer = null; }
  }

  // Vibrate phone if supported
  function vibrate() {
    if (navigator.vibrate) navigator.vibrate([200, 100, 200]);
  }

  // Flash the page title for 5 seconds
  function flashTitle(senderName) {
    clearInterval(titleFlashTimer);
    let on = true;
    let endsAt = Date.now() + 5000;
    titleFlashTimer = setInterval(() => {
      if (Date.now() > endsAt) {
        clearInterval(titleFlashTimer);
        document.title = originalTitle;
        return;
      }
      document.title = on
        ? `🔔 New message from ${senderName}`
        : originalTitle;
      on = !on;
    }, 700);
  }

  // Stop everything noisy when user gives any sign of life
  function silenceAlarm() {
    stopRinger();
    clearInterval(titleFlashTimer);
    document.title = originalTitle;
  }
  // The alarm naturally stops after 30 seconds, OR when the user clicks the
  // popup (or its X button), OR when the popup auto-dismisses.
  // We do NOT silence it on every click/keypress — that would kill the alarm
  // the moment the user types in the chat box, defeating the whole point.

  // Show a slide-in popup at the top-right
  function showPopup(d) {
    if (!popupHost) return;
    const card = document.createElement("div");
    card.className = "alarm-popup";
    card.innerHTML = `
      <div class="alarm-popup-icon">🔔</div>
      <div class="alarm-popup-body">
        <div class="alarm-popup-title">New message from ${escapeHtml(d.latest_from || "someone")}</div>
        <div class="alarm-popup-role">${escapeHtml((d.latest_role || "").toUpperCase())}</div>
        <div class="alarm-popup-text">${escapeHtml(d.latest_preview || "")}</div>
        <div class="alarm-popup-hint">Click to open · ringing for 30 s or until you tap</div>
      </div>
      <button class="alarm-popup-close" title="Dismiss">×</button>
    `;
    const closeBtn = card.querySelector(".alarm-popup-close");
    const dismiss = () => {
      silenceAlarm();
      card.classList.add("alarm-popup-leaving");
      setTimeout(() => card.remove(), 300);
    };
    closeBtn.addEventListener("click", e => { e.stopPropagation(); dismiss(); });
    card.addEventListener("click", e => {
      if (e.target === closeBtn) return;
      silenceAlarm();
      window.location.href = PORTAL_ROOT + "/messages/";
    });
    popupHost.appendChild(card);
    setTimeout(dismiss, 30000);    // matches ringer cap
  }

  function makeBadgeFlash() {
    if (!navBadge) return;
    navBadge.classList.add("badge-pulse");
    setTimeout(() => navBadge.classList.remove("badge-pulse"), 4000);
  }

  function escapeHtml(s) {
    return (s || "").replace(/[&<>"']/g, c =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  async function tickUnread() {
    try {
      const r = await fetch(PORTAL_ROOT + "/api/unread-count", { credentials: "same-origin" });
      if (!r.ok) return;
      const d = await r.json();
      // Update badge
      if (navBadge) {
        if (d.unread > 0) { navBadge.textContent = d.unread; navBadge.style.display = ""; }
        else              { navBadge.style.display = "none"; }
      }
      // Detect a NEW unread (max_id increased since last poll)
      const isFirstPoll = lastSeenMaxId === -1;
      const isNew = !isFirstPoll && d.max_id > lastSeenMaxId && d.unread > 0;
      lastSeenMaxId = d.max_id;
      if (isNew) {
        startRinger();
        flashTitle(d.latest_from);
        showPopup(d);
        vibrate();
        makeBadgeFlash();
      }
    } catch (_) { /* network blip, ignore */ }
  }
  setInterval(tickUnread, 5000);   // poll every 5 s
  tickUnread();

  // Reset the title when user comes back to the tab
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      clearInterval(titleFlashTimer);
      document.title = originalTitle;
    }
  });

  // ── Enable-sound button (shown until user clicks anywhere or it) ──
  const enableBtn = document.getElementById("alarmSoundEnable");
  let soundUnlocked = localStorage.getItem("epp_sound_ok") === "1";
  function showEnableBtn() {
    if (enableBtn && !soundUnlocked) enableBtn.style.display = "";
  }
  function unlockSound() {
    soundUnlocked = true;
    localStorage.setItem("epp_sound_ok", "1");
    if (enableBtn) enableBtn.style.display = "none";
    // Wake AudioContext now that we have a user gesture
    try {
      audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)();
      if (audioCtx.state === "suspended") audioCtx.resume();
    } catch (_) {}
  }
  if (enableBtn) {
    enableBtn.addEventListener("click", e => { e.stopPropagation(); unlockSound(); });
    // Any click anywhere on the page also counts as user gesture
    document.addEventListener("click", () => { if (!soundUnlocked) unlockSound(); }, { once: true });
  }
  // Show the button after 1 second so it doesn't flash on quick navigations
  if (!soundUnlocked) setTimeout(showEnableBtn, 1000);

  // ── If we're not on the chat page, stop here ──
  const contactsEl = document.getElementById("contactsList");
  if (!contactsEl) return;

  const threadEl   = document.getElementById("threadBody");
  const headerEl   = document.getElementById("threadHeader");
  const ta         = document.getElementById("msgText");
  const recBtn     = document.getElementById("recBtn");
  const alarmBtn   = document.getElementById("alarmBtn");
  const sendBtn    = document.getElementById("sendBtn");
  const recTimer   = document.getElementById("recTimer");
  const composer   = document.getElementById("composer");
  const threadPane = document.getElementById("threadPane");

  let currentId = null, currentName = "";
  let lastMsgId = 0;
  let recorder = null, recChunks = [], recStarted = 0, recTimerH = null;

  const fmtDur = s => {
    if (!s) return "";
    const m = Math.floor(s / 60), ss = Math.floor(s % 60);
    return `${m}:${String(ss).padStart(2, "0")}`;
  };

  // ════════════ CONTACTS ════════════
  async function loadContacts() {
    try {
      const r = await fetch(PORTAL_ROOT + "/messages/contacts.json", { credentials: "same-origin" });
      if (!r.ok) {
        contactsEl.innerHTML = `<div class="muted" style="padding:14px">Cannot load contacts (HTTP ${r.status}).</div>`;
        return;
      }
      const data = await r.json();
      if (!data.contacts || data.contacts.length === 0) {
        contactsEl.innerHTML = `<div class="muted" style="padding:14px;text-align:center">
          No other staff yet.<br><br>
          <a href="${PORTAL_ROOT}/admin/users" style="color:var(--gold)">Add users →</a>
        </div>`;
        return;
      }
      const html = data.contacts.map(c => `
        <div class="contact${c.unread ? ' has-unread' : ''}${c.id === currentId ? ' active' : ''}"
             data-id="${c.id}" data-name="${escapeHtml(c.name)}">
          <div>
            <div class="name">${escapeHtml(c.name)}</div>
            <div class="role">${escapeHtml(c.role)}</div>
          </div>
          ${c.unread ? `<span class="unread-pill">${c.unread}</span>` : ""}
        </div>`).join("");
      contactsEl.innerHTML = html;
      if (navBadge) {
        if (data.total_unread > 0) {
          navBadge.textContent = data.total_unread;
          navBadge.style.display = "";
        } else navBadge.style.display = "none";
      }
    } catch (e) {
      contactsEl.innerHTML = `<div class="muted" style="padding:14px">
        Network error: ${escapeHtml(e.message)}.</div>`;
    }
  }

  // Single delegated click handler — robust against re-renders
  contactsEl.addEventListener("click", e => {
    const node = e.target.closest(".contact");
    if (!node) return;
    const id = Number(node.dataset.id);
    const name = node.dataset.name || "";
    pickContact(id, name);
  });

  function pickContact(id, name) {
    currentId = id;
    currentName = name;
    // Highlight
    contactsEl.querySelectorAll(".contact").forEach(n => {
      n.classList.toggle("active", Number(n.dataset.id) === id);
    });
    // Enable composer
    composer.classList.add("ready");
    composer.classList.remove("hidden");
    headerEl.textContent = `Loading chat with ${name}…`;
    threadEl.innerHTML = `<div class="thread-empty">Loading…</div>`;
    // On phones, scroll the thread into view
    if (window.innerWidth <= 700 && threadPane) {
      threadPane.scrollIntoView({ behavior: "smooth", block: "start" });
    }
    refreshThread(true);
    setTimeout(() => ta && ta.focus(), 200);
  }

  // ════════════ THREAD ════════════
  async function refreshThread(scrollEnd) {
    if (!currentId) return;
    try {
      const r = await fetch(`${PORTAL_ROOT}/messages/thread/${currentId}.json`,
                            { credentials: "same-origin" });
      if (!r.ok) {
        threadEl.innerHTML = `<div class="thread-empty">Could not load (HTTP ${r.status}).</div>`;
        return;
      }
      const data = await r.json();
      headerEl.textContent = `💬 ${data.contact.name} · ${data.contact.role.toUpperCase()}`;
      if (!data.messages || data.messages.length === 0) {
        threadEl.innerHTML = `<div class="thread-empty">No messages yet — say hi 👋</div>`;
        return;
      }
      let html = "", lastDate = "";
      data.messages.forEach(m => {
        if (m.date !== lastDate) {
          html += `<div class="day-sep">${m.date}</div>`;
          lastDate = m.date;
        }
        const isAlarm = m.body && m.body.startsWith("🚨 ALARM");
        html += `<div class="bubble-row${m.outgoing ? ' outgoing' : ''}">
                   <div class="bubble${m.outgoing ? ' outgoing' : ''}${isAlarm ? ' alarm-bubble' : ''}">`;
        if (m.body) html += `<div class="body">${escapeHtml(m.body)}</div>`;
        if (m.audio_url) {
          html += `<div class="voice">🎤
                     <audio controls preload="metadata" src="${m.audio_url}"></audio>
                     <small class="muted">${fmtDur(m.duration)}</small></div>`;
        }
        let tick = "";
        if (m.outgoing) {
          if      (m.status === "seen")      tick = `<span class="tick tick-seen" title="Seen">✓✓</span>`;
          else if (m.status === "delivered") tick = `<span class="tick tick-delivered" title="Delivered">✓✓</span>`;
          else                                tick = `<span class="tick tick-sent" title="Sent">✓</span>`;
        }
        html += `<div class="time">${m.time}${tick}</div></div></div>`;
        if (m.id > lastMsgId) lastMsgId = m.id;
      });
      threadEl.innerHTML = html;
      if (scrollEnd) threadEl.scrollTop = threadEl.scrollHeight;
    } catch (e) {
      threadEl.innerHTML = `<div class="thread-empty">Network error: ${escapeHtml(e.message)}</div>`;
    }
  }

  // ════════════ SEND TEXT ════════════
  async function sendText() {
    if (!currentId) { alert("Pick a contact first."); return; }
    const body = (ta.value || "").trim();
    if (!body) return;
    sendBtn.disabled = true;
    try {
      const r = await fetch(PORTAL_ROOT + "/messages/send", {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ recipient_id: currentId, body })
      });
      const data = await r.json();
      if (!data.ok) { alert(data.error || "Send failed."); return; }
      ta.value = "";
      ta.style.height = "auto";
      await refreshThread(true);
      loadContacts();
    } catch (e) {
      alert("Network error: " + e.message);
    } finally {
      sendBtn.disabled = false;
    }
  }

  // ════════════ VOICE ════════════
  async function toggleRecord() {
    if (!currentId) { alert("Pick a contact first."); return; }
    if (recorder && recorder.state === "recording") { recorder.stop(); return; }

    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      alert("This browser cannot record audio.\n\n" +
            "Phones: open the site over HTTPS, or use Chrome/Edge on a LAN IP.\n" +
            "Desktops: try Chrome, Edge, or Firefox (current version).");
      return;
    }

    let stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch (e) {
      alert("Microphone access denied.\n\nReason: " + (e.message || e.name) +
            "\n\nFix: in your browser's site settings, allow microphone for this URL.");
      return;
    }

    recChunks = [];
    let mime = "";
    if (window.MediaRecorder && MediaRecorder.isTypeSupported) {
      for (const c of ["audio/webm;codecs=opus", "audio/webm",
                        "audio/ogg;codecs=opus", "audio/mp4"]) {
        if (MediaRecorder.isTypeSupported(c)) { mime = c; break; }
      }
    }
    try {
      recorder = mime ? new MediaRecorder(stream, { mimeType: mime })
                      : new MediaRecorder(stream);
    } catch (e) {
      alert("Cannot start recorder: " + e.message);
      stream.getTracks().forEach(t => t.stop());
      return;
    }
    recorder.ondataavailable = e => { if (e.data && e.data.size) recChunks.push(e.data); };
    recorder.onstop = async () => {
      stream.getTracks().forEach(t => t.stop());
      const dur = (Date.now() - recStarted) / 1000;
      clearInterval(recTimerH);
      recTimer.textContent = "";
      recBtn.classList.remove("recording");
      recBtn.textContent = "🎤";
      if (dur < 0.5 || recChunks.length === 0) return;
      const blob = new Blob(recChunks, { type: recorder.mimeType || "audio/webm" });
      await uploadVoice(blob, dur);
    };
    recorder.start();
    recStarted = Date.now();
    recBtn.classList.add("recording");
    recBtn.textContent = "⏹";
    recTimerH = setInterval(() => {
      const s = Math.floor((Date.now() - recStarted) / 1000);
      recTimer.textContent = `● REC ${Math.floor(s/60)}:${String(s%60).padStart(2,"0")}`;
    }, 200);
  }

  async function uploadVoice(blob, duration) {
    const fd = new FormData();
    fd.append("recipient_id", currentId);
    fd.append("duration", duration.toFixed(2));
    fd.append("audio", blob, "voice.webm");
    sendBtn.disabled = true;
    try {
      const r = await fetch(PORTAL_ROOT + "/messages/send-voice", {
        method: "POST", credentials: "same-origin", body: fd,
      });
      const data = await r.json();
      if (!data.ok) { alert(data.error || "Voice send failed."); return; }
      await refreshThread(true);
      loadContacts();
    } catch (e) {
      alert("Network error: " + e.message);
    } finally {
      sendBtn.disabled = false;
    }
  }

  // ════════════ EVENT WIRING ════════════
  if (sendBtn) sendBtn.addEventListener("click", sendText);
  if (ta) {
    ta.addEventListener("keydown", e => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault(); sendText();
      }
    });
    // Auto-grow textarea
    ta.addEventListener("input", () => {
      ta.style.height = "auto";
      ta.style.height = Math.min(ta.scrollHeight, 120) + "px";
    });
  }
  if (recBtn) recBtn.addEventListener("click", toggleRecord);

  // ── Alarm button — sends a special message that loudly rings the recipient ──
  async function sendAlarm() {
    if (!currentId) {
      alert("Pick a contact first.");
      return;
    }
    if (!confirm(`Sound an alarm to ${currentName}?\n\nTheir device will ring loudly to call their attention.`)) {
      return;
    }
    alarmBtn.disabled = true;
    alarmBtn.classList.add("alarm-firing");
    try {
      const r = await fetch(PORTAL_ROOT + "/messages/send", {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          recipient_id: currentId,
          body: "🚨 ALARM — please respond immediately!"
        })
      });
      const data = await r.json();
      if (!data.ok) {
        alert(data.error || "Could not send alarm.");
      } else {
        await refreshThread(true);
      }
    } catch (e) {
      alert("Network error: " + e.message);
    } finally {
      setTimeout(() => {
        alarmBtn.disabled = false;
        alarmBtn.classList.remove("alarm-firing");
      }, 1500);
    }
  }
  if (alarmBtn) alarmBtn.addEventListener("click", sendAlarm);

  // Init + polling
  loadContacts();
  setInterval(() => {
    if (currentId) refreshThread(false);
    loadContacts();
  }, 4000);
})();
