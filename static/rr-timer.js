// rr-timer.js - room stopwatches in a bar under the page title (stays visible while scrolling)
// Load in templates/index.html right before </body>, AFTER the socket.io script:
//   <script src="{{ url_for('static', filename='rr-timer.js') }}"></script>
//
// Overall = whole visit. Starts when the group enters the first room, Finish freezes it.
// Timer button = guests entered: starts that room's stopwatch and powers off the room's sounds.
// A room's first GM button also counts as "guests entered" and stops the previous room.
// Reset Room freezes that room's time (orange).
// Times live on the server, so a refresh or a second GM laptop shows the same thing.

(function () {
  if (typeof io === 'undefined') {
    console.error('rr-timer.js: load this after the socket.io script');
    return;
  }

  // Keys must match ROOMS in app.py
  const ROOMS = [
    ['Room 1', 'Maintenance'],
    ['Room 2', 'Tron'],
    ['Room 3', 'Temple'],
    ['Room 4', 'Haunted House'],
  ];

  const css = document.createElement('style');
  css.textContent = `
    #rr-timers{position:sticky;top:0;z-index:50;display:flex;flex-wrap:wrap;justify-content:center;
      gap:10px;padding:10px 12px;margin:0 0 16px;background:#000;border-bottom:1px solid #222}
    #rr-timers .rr-chip{display:flex;align-items:center;gap:10px;background:#1c1c1c;border:1px solid #333;
      border-radius:8px;padding:6px 8px 6px 14px;font:15px/1.2 Arial,sans-serif;color:#eee}
    #rr-timers .rr-time{font:700 18px/1 ui-monospace,Menlo,Consolas,monospace;min-width:62px;
      text-align:right;color:#666}
    #rr-timers .rr-chip.running{border-color:#2e7d32}
    #rr-timers .rr-chip.running .rr-time{color:#4caf50}
    #rr-timers .rr-chip.done .rr-time{color:#ffb74d}
    #rr-timers button{background:#2a2a2a;color:#eee;border:1px solid #555;border-radius:6px;
      padding:6px 12px;font:14px Arial,sans-serif;cursor:pointer}
    #rr-timers button:hover{background:#3a3a3a}
    #rr-timers .rr-overall{background:#16233a;border-color:#2b5bd7}
    #rr-timers .rr-overall .rr-name{font-weight:700}
    #rr-timers .rr-overall .rr-time{font-size:20px}
    #rr-timers .rr-overall button{background:#5a1f1f;border-color:#a33}
    #rr-timers .rr-overall button:hover{background:#7a2a2a}
  `;
  document.head.appendChild(css);

  const bar = document.createElement('div');
  bar.id = 'rr-timers';
  const chips = {};

  // Overall visit timer + Finish
  const overallChip = document.createElement('div');
  overallChip.className = 'rr-chip rr-overall';
  overallChip.innerHTML = `<span class="rr-name">Overall</span><span class="rr-time">--:--</span><button type="button">Finish</button>`;
  overallChip.querySelector('button').addEventListener('click', finishVisit);
  bar.appendChild(overallChip);

  ROOMS.forEach(([room, label]) => {
    const chip = document.createElement('div');
    chip.className = 'rr-chip';
    chip.innerHTML = `<span class="rr-name"></span><span class="rr-time">--:--</span><button type="button">Timer</button>`;
    chip.querySelector('.rr-name').textContent = label;
    chip.querySelector('button').addEventListener('click', () => startTimer(room, label));
    bar.appendChild(chip);
    chips[room] = chip;
  });

  // Put the bar right under the page title, as a direct child of <body> so sticky works page-wide
  const title = document.querySelector('h1');
  let anchor = title;
  while (anchor && anchor.parentElement && anchor.parentElement !== document.body) {
    anchor = anchor.parentElement;
  }
  if (anchor && anchor.parentElement === document.body) anchor.after(bar);
  else document.body.prepend(bar);

  const socket = io();
  let offset = 0;   // server clock minus this laptop's clock, in seconds
  let state = {};
  let overall = {};

  socket.on('timer_update', (d) => {
    offset = d.now - Date.now() / 1000;
    state = d.rooms || {};
    overall = d.overall || {};
    render();
  });

  function finishVisit() {
    if (!overall.start || overall.end) return alert('No visit running');
    if (!confirm('Guests are out? This stops the overall timer.')) return;
    socket.emit('finish_visit', {}, (res) => {
      if (res && !res.ok) alert(res.msg);
    });
  }

  function startTimer(room, label) {
    const t = state[room];
    if (t && t.start && !t.end && !confirm(`${label} timer is running. Restart it?`)) return;
    socket.emit('timer_start', { room }, (res) => {
      if (res && !res.ok) alert(res.msg);
    });
  }

  function fmt(sec) {
    sec = Math.max(0, Math.floor(sec));
    const h = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    const s = String(sec % 60).padStart(2, '0');
    return h ? `${h}:${String(m).padStart(2, '0')}:${s}` : `${String(m).padStart(2, '0')}:${s}`;
  }

  function paint(chip, t, now) {
    const timeEl = chip.querySelector('.rr-time');
    chip.classList.remove('running', 'done');
    if (!t || !t.start) {
      timeEl.textContent = '--:--';
      return;
    }
    timeEl.textContent = fmt((t.end || now) - t.start);
    chip.classList.add(t.end ? 'done' : 'running');
  }

  function render() {
    const now = Date.now() / 1000 + offset;
    paint(overallChip, overall, now);
    ROOMS.forEach(([room]) => paint(chips[room], state[room], now));
  }

  setInterval(render, 250);
})();
