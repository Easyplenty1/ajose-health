(function () {
  const el = document.getElementById("liveClock");
  if (!el) return;
  function tick() {
    const d = new Date();
    const pad = n => String(n).padStart(2, "0");
    el.textContent = `${pad(d.getDate())}/${pad(d.getMonth()+1)}/${d.getFullYear()}  ` +
                     `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  }
  setInterval(tick, 1000); tick();
})();
