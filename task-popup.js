/*
 * brAIght: the "tasks for today" popup, shown once a day right after login.
 *
 * Login.html sets sessionStorage "braight_task_popup" when a (non-admin) user logs in. The landing
 * page loads this script; once the page has finished loading it asks the server (POST /api/tasks/popup)
 * whether the daily job prepared a popup for this user today. The server answers once only, so the popup never repeats the same day.
 * Loaded by StudentWorkspace.html and JobseekerWorkspace.html (after admin-session.js).
 */
(function () {
  'use strict';
  var KEY = 'braight_task_popup';
  try {
    if (sessionStorage.getItem(KEY) !== '1') return;
    sessionStorage.removeItem(KEY);                 // one attempt per login
  } catch (e) { return; }

  // This script deliberately does NOT use AppSession: it sends one plain request with the login token
  // and ignores any failure, so it can never log anybody out or disturb the page's own session handling.
  var API_BASE = 'https://braight-backend.onrender.com';
  var token = '';
  try { token = (JSON.parse(sessionStorage.getItem('braight_user') || 'null') || {}).sessionToken || ''; } catch (e) { /* no token */ }
  if (!token) return;

  function start() {
    fetch(API_BASE + '/api/tasks/popup', { method: 'POST', headers: { 'Authorization': 'Bearer ' + token } })
      .then(function (res) { return res.ok ? res.json() : null; })
      .then(function (d) {
        if (d && d.popup && d.popup.tasks && d.popup.tasks.length) show(d.popup);
      })
      .catch(function () { /* a missing popup is not worth an error message */ });
  }
  // Wait until the page has finished loading and set up its own session first.
  if (document.readyState === 'complete') setTimeout(start, 300);
  else window.addEventListener('load', function () { setTimeout(start, 300); });

  function el(tag, props, text) {
    var n = document.createElement(tag);
    if (props) Object.keys(props).forEach(function (k) { n.setAttribute(k, props[k]); });
    if (text != null) n.textContent = text;
    return n;
  }

  function show(popup) {
    var MAX = 8, tasks = popup.tasks, n = tasks.length;
    var style = el('style');
    style.textContent =
      '.tp-back{position:fixed;inset:0;background:rgba(0,0,0,.65);z-index:2000;display:flex;align-items:center;justify-content:center;padding:16px}' +
      '.tp-box{background:var(--panel,#FBFCFD);color:var(--text,#2B3A4A);border:1px solid var(--border,#DCE3EC);border-radius:12px;padding:26px 26px 22px;max-width:440px;width:100%;max-height:90vh;overflow:auto;box-shadow:0 10px 25px rgba(0,0,0,.2);font-family:"Source Sans 3",Arial,sans-serif}' +
      '.tp-box h2{font-family:"Source Serif 4",Georgia,serif;font-size:22px;line-height:1.2;margin:0 0 4px;color:var(--navy,#17324F)}' +
      '.tp-sub{margin:0 0 14px;color:var(--sub,#5B6B7D);font-size:15px}' +
      '.tp-list{list-style:none;margin:0 0 18px;padding:0;display:grid;gap:8px}' +
      '.tp-list li{display:flex;gap:10px;align-items:flex-start;padding:9px 12px;border:1px solid var(--border,#DCE3EC);border-radius:8px;background:var(--bg,#fff);overflow-wrap:anywhere}' +
      '.tp-t{flex:1;min-width:0}' +
      '.tp-play{flex:none;margin-left:auto;font-family:inherit;font-size:13px;font-weight:600;padding:4px 10px;border-radius:6px;border:1px solid var(--border,#DCE3EC);background:transparent;color:var(--navy,#17324F);cursor:pointer;white-space:nowrap}' +
      '.tp-play[disabled]{opacity:.45;cursor:not-allowed}' +
      '.tp-play:focus-visible{outline:2px solid var(--amber,#C89B5C);outline-offset:2px}' +
      '.tp-list li:before{content:"";flex:none;width:8px;height:8px;border-radius:50%;background:var(--amber,#C89B5C);margin-top:8px}' +
      '.tp-more{color:var(--sub,#5B6B7D);font-size:14px;margin:-8px 0 16px}' +
      '.tp-actions{display:flex;gap:10px;flex-wrap:wrap}' +
      '.tp-btn{font-family:inherit;font-size:15px;font-weight:700;padding:10px 18px;border-radius:8px;border:1px solid var(--border,#DCE3EC);background:transparent;color:var(--navy,#17324F);cursor:pointer;text-decoration:none;display:inline-block}' +
      '.tp-btn.main{background:var(--amber,#C89B5C);border-color:var(--amber,#C89B5C);color:#17324F}' +
      '.tp-btn:focus-visible{outline:2px solid var(--amber,#C89B5C);outline-offset:2px}';
    document.head.appendChild(style);

    var opener = document.activeElement;
    var back = el('div', { 'class': 'tp-back' });
    var box = el('div', { 'class': 'tp-box', role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': 'tp-h', 'aria-describedby': 'tp-s' });
    box.appendChild(el('h2', { id: 'tp-h' }, 'Your tasks for today'));
    box.appendChild(el('p', { id: 'tp-s', 'class': 'tp-sub' }, n === 1 ? 'You have 1 task to do today.' : 'You have ' + n + ' tasks to do today.'));
    var ul = el('ul', { 'class': 'tp-list' });
    var playing = { id: 0, audio: null, url: '', btn: null };
    function label(btn, on) { if (btn && btn.isConnected) btn.textContent = on ? '\u25A0 Stop' : '\u25B6 Voice note'; }
    function stopPlay() {
      if (playing.audio) { try { playing.audio.pause(); } catch (e) {} }
      if (playing.url) URL.revokeObjectURL(playing.url);
      label(playing.btn, false);
      playing = { id: 0, audio: null, url: '', btn: null };
    }
    function playNote(id, btn) {
      if (playing.id === id) { stopPlay(); return; }
      stopPlay();
      btn.disabled = true; btn.textContent = 'Loading\u2026';
      fetch(API_BASE + '/api/tasks/' + id + '/voice', { headers: { 'Authorization': 'Bearer ' + token } })
        .then(function (res) { if (!res.ok) throw new Error('no note'); return res.blob(); })
        .then(function (blob) {
          var url = URL.createObjectURL(blob), a = new Audio(url);
          playing = { id: id, audio: a, url: url, btn: btn };
          a.addEventListener('ended', stopPlay);
          label(btn, true); btn.disabled = false;
          return a.play();
        })
        .catch(function () { stopPlay(); label(btn, false); btn.disabled = false; btn.textContent = 'Could not play'; });
    }
    tasks.slice(0, MAX).forEach(function (t) {
      var li = el('li');
      li.appendChild(el('span', { 'class': 'tp-t' }, t.title));
      var pb = el('button', { 'class': 'tp-play', type: 'button' }, '\u25B6 Voice note');
      if (t.hasVoice) {
        pb.setAttribute('aria-label', 'Play voice note: ' + t.title);
        pb.addEventListener('click', function () { playNote(t.id, pb); });
      } else {
        pb.disabled = true;
        pb.setAttribute('title', 'No voice note for this task');
        pb.setAttribute('aria-label', 'No voice note for this task: ' + t.title);
      }
      li.appendChild(pb);
      ul.appendChild(li);
    });
    box.appendChild(ul);
    if (n > MAX) box.appendChild(el('p', { 'class': 'tp-more' }, '+ ' + (n - MAX) + ' more on your tasks page.'));
    var actions = el('div', { 'class': 'tp-actions' });
    var open = el('a', { 'class': 'tp-btn main', href: 'MyTasks.html' }, 'Open My Tasks');
    var close = el('button', { 'class': 'tp-btn', type: 'button' }, 'Close');
    actions.appendChild(open); actions.appendChild(close);
    box.appendChild(actions);
    back.appendChild(box);
    document.body.appendChild(back);
    open.focus();

    function done() {
      stopPlay();
      document.removeEventListener('keydown', onKey, true);
      back.remove(); style.remove();
      if (opener && opener.focus) { try { opener.focus(); } catch (e) {} }
    }
    function onKey(e) {
      if (e.key === 'Escape') { e.preventDefault(); done(); return; }
      if (e.key === 'Tab') {                         // keep focus inside the popup
        var f = Array.prototype.filter.call(box.querySelectorAll('button, a[href]'), function (x) { return !x.disabled; });
        var first = f[0], last = f[f.length - 1];
        if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
        else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
      }
    }
    document.addEventListener('keydown', onKey, true);
    close.addEventListener('click', done);
    back.addEventListener('click', function (e) { if (e.target === back) done(); });
  }
})();
