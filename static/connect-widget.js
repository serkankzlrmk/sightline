/**
 * In-app "Connect AI" entry: opens a modal wizard inside the Sightline app.
 * Injected behaviour only — external file because CSP is `script-src 'self'`.
 */
(function () {
  'use strict';

  var overlay = document.getElementById('conn-overlay');
  if (!overlay) return;

  var MCP_URL = overlay.getAttribute('data-mcp-url') || 'https://sightlinehumanitarian.com/mcp';
  var lastFocus = null;

  function track(name, detail) {
    if (typeof window.sightlineTrack === 'function') {
      window.sightlineTrack(name, detail || {});
    }
  }

  function open() {
    lastFocus = document.activeElement;
    overlay.classList.add('is-open');
    overlay.setAttribute('aria-hidden', 'false');
    document.body.style.overflow = 'hidden';
    track('connect_open', { location: 'app_sidebar' });
    var first = overlay.querySelector('button, input, a');
    if (first) first.focus();
  }

  function close() {
    overlay.classList.remove('is-open');
    overlay.setAttribute('aria-hidden', 'true');
    document.body.style.overflow = '';
    if (lastFocus && lastFocus.focus) lastFocus.focus();
  }

  // ── Tabs ──────────────────────────────────────────────────────────────
  function activate(name) {
    overlay.querySelectorAll('[data-conn-tab]').forEach(function (tab) {
      var on = tab.getAttribute('data-conn-tab') === name;
      tab.classList.toggle('is-active', on);
      tab.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    overlay.querySelectorAll('[data-conn-panel]').forEach(function (panel) {
      panel.classList.toggle('is-active', panel.getAttribute('data-conn-panel') === name);
    });
  }
  overlay.querySelectorAll('[data-conn-tab]').forEach(function (tab) {
    tab.addEventListener('click', function () {
      activate(tab.getAttribute('data-conn-tab'));
    });
  });

  // ── Copy ──────────────────────────────────────────────────────────────
  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text);
    }
    return new Promise(function (resolve, reject) {
      var area = document.createElement('textarea');
      area.value = text;
      area.style.position = 'fixed';
      area.style.opacity = '0';
      document.body.appendChild(area);
      area.select();
      try {
        document.execCommand('copy') ? resolve() : reject(new Error('copy failed'));
      } catch {
        reject(new Error('copy failed'));
      } finally {
        document.body.removeChild(area);
      }
    });
  }

  overlay.querySelectorAll('[data-conn-copy]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var text = btn.getAttribute('data-conn-copy') === 'url'
        ? MCP_URL
        : (document.getElementById('conn-sample') || {}).textContent || '';
      copyText(String(text).trim()).then(function () {
        var original = btn.textContent;
        btn.textContent = 'Copied';
        btn.classList.add('is-done');
        setTimeout(function () {
          btn.textContent = original;
          btn.classList.remove('is-done');
        }, 1600);
        track('connect_copy', { location: 'app_modal', target: btn.getAttribute('data-conn-copy') });
      });
    });
  });

  // ── Open/close wiring ─────────────────────────────────────────────────
  var openers = document.querySelectorAll('[data-open-connect]');
  openers.forEach(function (btn) {
    btn.addEventListener('click', function (event) {
      event.preventDefault();
      open();
    });
  });
  overlay.addEventListener('click', function (event) {
    if (event.target === overlay) close();
  });
  overlay.querySelectorAll('[data-conn-close]').forEach(function (btn) {
    btn.addEventListener('click', close);
  });
  document.addEventListener('keydown', function (event) {
    if (event.key === 'Escape' && overlay.classList.contains('is-open')) close();
  });

  // Deep link: /app#connect opens the wizard after the SPA boots.
  if ((window.location.hash || '').toLowerCase() === '#connect') {
    setTimeout(open, 400);
  }
})();
