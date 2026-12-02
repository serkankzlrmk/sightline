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

  // ── Connection test ────────────────────────────────────────────────────
  var testBtn = document.getElementById('conn-test-btn');
  var testOut = document.getElementById('conn-test-result');

  function authToken() {
    try {
      return localStorage.getItem('id_token') || '';
    } catch {
      return '';
    }
  }

  function setTestResult(text, kind) {
    if (!testOut) return;
    testOut.textContent = text;
    testOut.classList.remove('is-ok', 'is-off');
    if (kind) testOut.classList.add(kind);
  }

  function runTest() {
    var token = authToken();
    if (!token) {
      setTestResult('Sign in first, then test.', 'is-off');
      return;
    }
    setTestResult('Checking…', '');
    fetch('/api/mcp/connection-status', {
      headers: { Authorization: 'Bearer ' + token },
    })
      .then(function (resp) {
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        return resp.json();
      })
      .then(function (data) {
        var calls = (data && data.tool_calls) || {};
        if (calls.total > 0) {
          setTestResult(
            '✓ Working — ' + calls.total + ' tool call' + (calls.total === 1 ? '' : 's') +
            (calls.last_tool ? ' (last: ' + calls.last_tool + ')' : ''),
            'is-ok'
          );
        } else if (data && data.connected) {
          setTestResult('✓ Connected — ask one question to confirm.', 'is-ok');
        } else {
          setTestResult('No connection seen yet for this account.', 'is-off');
        }
        track('connect_test', { result: calls.total > 0 ? 'calls' : (data && data.connected ? 'connected' : 'none') });
      })
      .catch(function () {
        setTestResult('Could not check right now — try again.', 'is-off');
      });
  }

  if (testBtn) testBtn.addEventListener('click', runTest);

  // ── In-chat suggestion card ────────────────────────────────────────────
  var DISMISS_KEY = 'sl_connect_card_dismissed';
  var chatLog = document.getElementById('chat-messages');
  var cardTimer = null;

  function addChatCard() {
    if (!chatLog || document.querySelector('.conn-inline')) return;
    try {
      if (localStorage.getItem(DISMISS_KEY) === '1') return;
    } catch {
      return;
    }
    if (!chatLog.querySelector('.msg.assistant')) return;

    var card = document.createElement('div');
    card.className = 'conn-inline';
    card.setAttribute('role', 'note');
    card.innerHTML =
      '<div class="conn-inline-icon" aria-hidden="true">' +
      '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8">' +
      '<path d="M9 7V4h6v3"/><path d="M8 7h8a2 2 0 0 1 2 2v1a5 5 0 0 1-5 5 5 5 0 0 1-5-5V9a2 2 0 0 1 2-2z"/>' +
      '<path d="M12 15v4M9 21h6"/></svg></div>' +
      '<div class="conn-inline-text"><b>Keep this work in your own assistant</b>' +
      'Connect Claude, ChatGPT or Gemini to Sightline and cite the same evidence there.</div>' +
      '<button type="button" class="conn-inline-go" data-open-connect>Connect</button>' +
      '<button type="button" class="conn-inline-x" aria-label="Dismiss">×</button>';

    chatLog.appendChild(card);
    card.querySelector('[data-open-connect]').addEventListener('click', function (event) {
      event.preventDefault();
      open();
      track('connect_open', { location: 'chat_card' });
    });
    card.querySelector('.conn-inline-x').addEventListener('click', function () {
      try {
        localStorage.setItem(DISMISS_KEY, '1');
      } catch {
        /* private mode */
      }
      card.remove();
    });
  }

  function scheduleCard() {
    clearTimeout(cardTimer);
    cardTimer = setTimeout(addChatCard, 600);
  }

  if (chatLog && window.MutationObserver) {
    new MutationObserver(scheduleCard).observe(chatLog, { childList: true, subtree: true });
    scheduleCard();
  }

})();
