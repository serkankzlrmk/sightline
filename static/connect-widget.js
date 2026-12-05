/**
 * In-app "Connect AI" entry: opens a step-by-step modal wizard inside the Sightline app.
 * Injected behaviour only — external file because CSP is `script-src 'self'`.
 */
(function () {
  'use strict';

  var overlay = document.getElementById('conn-overlay');
  if (!overlay) return;

  var modal = overlay.querySelector('.conn-modal');
  var MCP_URL = overlay.getAttribute('data-mcp-url') || 'https://sightlinehumanitarian.com/mcp';
  var lastFocus = null;
  var assistant = null;
  var index = 0;

  var pickScreen = overlay.querySelector('[data-conn-screen="pick"]');
  var testScreen = overlay.querySelector('[data-conn-screen="test"]');
  var panels = Array.prototype.slice.call(overlay.querySelectorAll('[data-conn-panel]'));
  var pickBtns = Array.prototype.slice.call(overlay.querySelectorAll('[data-conn-tab]'));
  var dotsBox = overlay.querySelector('.conn-progress');
  var backBtn = overlay.querySelector('[data-conn-back]');
  var nextBtn = overlay.querySelector('[data-conn-next]');
  var stepLabel = overlay.querySelector('.conn-step-label');

  function track(name, detail) {
    if (typeof window.sightlineTrack === 'function') {
      window.sightlineTrack(name, detail || {});
    }
  }

  function stepsOf(name) {
    if (!name) return [];
    var panel = overlay.querySelector('[data-conn-panel="' + name + '"]');
    if (!panel) return [];
    return Array.prototype.slice.call(panel.querySelectorAll('.slc-step'));
  }

  function sequence() {
    var list = ['pick'];
    var steps = stepsOf(assistant);
    for (var i = 0; i < steps.length; i += 1) {
      list.push('step-' + (i + 1));
    }
    list.push('test');
    return list;
  }

  function renderDots(seq) {
    if (!dotsBox) return;
    dotsBox.innerHTML = '';
    for (var i = 0; i < seq.length; i += 1) {
      var dot = document.createElement('span');
      dot.className = 'conn-dot';
      if (i < index) dot.classList.add('is-done');
      if (i === index) dot.classList.add('is-current');
      dotsBox.appendChild(dot);
    }
  }

  function render() {
    var seq = sequence();
    if (index < 0) index = 0;
    if (index >= seq.length) index = seq.length - 1;

    var current = seq[index];
    var steps = stepsOf(assistant);
    var inSteps = index >= 1 && index <= steps.length;

    if (pickScreen) pickScreen.classList.toggle('is-active', current === 'pick');
    if (testScreen) testScreen.classList.toggle('is-active', current === 'test');

    panels.forEach(function (panel) {
      var isThis = inSteps && panel.getAttribute('data-conn-panel') === assistant;
      panel.classList.toggle('is-active', isThis);
      var panelSteps = Array.prototype.slice.call(panel.querySelectorAll('.slc-step'));
      panelSteps.forEach(function (st, idx) {
        st.classList.toggle('is-current', isThis && idx === index - 1);
      });
    });

    pickBtns.forEach(function (btn) {
      var on = btn.getAttribute('data-conn-tab') === assistant;
      btn.classList.toggle('is-active', on);
      btn.setAttribute('aria-selected', on ? 'true' : 'false');
    });

    renderDots(seq);

    if (backBtn) backBtn.hidden = index === 0;
    if (nextBtn) {
      nextBtn.hidden = index === 0 && !assistant;
      if (current === 'test') {
        nextBtn.textContent = 'Done';
      } else if (inSteps && index === steps.length) {
        nextBtn.textContent = 'Test it →';
      } else {
        nextBtn.textContent = 'Next';
      }
    }

    if (stepLabel) {
      if (current === 'pick') {
        stepLabel.textContent = '';
      } else if (current === 'test') {
        stepLabel.textContent = 'Last step: test it';
      } else {
        stepLabel.textContent = 'Step ' + index + ' of ' + steps.length;
      }
    }

    var heading = null;
    if (current === 'test' && testScreen) {
      heading = testScreen.querySelector('h3');
    } else if (inSteps) {
      var curStep = steps[index - 1];
      if (curStep) heading = curStep.querySelector('h3');
    }
    if (heading && heading.focus && overlay.classList.contains('is-open')) {
      try {
        heading.focus({ preventScroll: true });
      } catch {
        heading.focus();
      }
    }
    var body = overlay.querySelector('.conn-body');
    if (body) body.scrollTop = 0;
  }

  function selectAssistant(name, goToStep) {
    if (!overlay.querySelector('[data-conn-panel="' + name + '"]')) return;
    assistant = name;
    index = typeof goToStep === 'number' ? goToStep : 1;
    render();
    track('connect_step', { assistant: assistant, step: index });
  }

  pickBtns.forEach(function (btn) {
    btn.addEventListener('click', function () {
      selectAssistant(btn.getAttribute('data-conn-tab'), 1);
    });
  });

  if (backBtn) {
    backBtn.addEventListener('click', function () {
      if (index > 0) {
        index -= 1;
        render();
        track('connect_step', { assistant: assistant || 'pick', step: index });
      }
    });
  }

  if (nextBtn) {
    nextBtn.addEventListener('click', function () {
      var seq = sequence();
      if (index >= seq.length - 1) {
        close();
        return;
      }
      index += 1;
      render();
      track('connect_step', { assistant: assistant || 'pick', step: index });
    });
  }

  function open(initialAssistant) {
    lastFocus = document.activeElement;
    if (initialAssistant && overlay.querySelector('[data-conn-panel="' + initialAssistant + '"]')) {
      assistant = initialAssistant;
      index = 1;
    } else {
      assistant = null;
      index = 0;
    }
    overlay.classList.add('is-open');
    overlay.setAttribute('aria-hidden', 'false');
    document.body.style.overflow = 'hidden';
    render();
    track('connect_open', { location: 'app_sidebar' });
    if (!initialAssistant) {
      var first = overlay.querySelector('.conn-pick, button, input, a');
      if (first && first.focus) first.focus();
    }
  }

  function close() {
    overlay.classList.remove('is-open');
    overlay.setAttribute('aria-hidden', 'true');
    document.body.style.overflow = '';
    if (lastFocus && lastFocus.focus) lastFocus.focus();
  }

  function trapFocus(event) {
    if (event.key !== 'Tab' || !overlay.classList.contains('is-open') || !modal) return;
    var nodes = Array.prototype.slice.call(
      modal.querySelectorAll('a[href], button:not([disabled]), input:not([disabled]), [tabindex]:not([tabindex="-1"])')
    ).filter(function (el) {
      return !el.hidden && el.offsetParent !== null;
    });
    if (!nodes.length) return;
    var first = nodes[0];
    var last = nodes[nodes.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  }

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
    trapFocus(event);
  });

  // Deep link: /app#connect or /app#connect-<assistant>
  var hash = (window.location.hash || '').toLowerCase();
  if (hash === '#connect') {
    setTimeout(function () { open(); }, 400);
  } else if (hash.indexOf('#connect-') === 0) {
    var target = hash.slice('#connect-'.length);
    setTimeout(function () { open(target); }, 400);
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
    if (document.body.classList.contains('guest-mode')) return;
    try {
      if (!localStorage.getItem('id_token')) return;
      if (localStorage.getItem(DISMISS_KEY) === '1') return;
    } catch {
      return;
    }
    var chatMain = chatLog.closest('.chat-main');
    if (chatMain && chatMain.classList.contains('welcome-mode')) return;
    if (!chatLog.querySelector('.msg.assistant')) return;

    var card = document.createElement('div');
    card.className = 'conn-inline slc';
    card.setAttribute('role', 'note');
    card.innerHTML =
      '<div class="conn-inline-icon" aria-hidden="true">' +
      '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8">' +
      '<path d="M9 7V4h6v3"/><path d="M8 7h8a2 2 0 0 1 2 2v1a5 5 0 0 1-5 5 5 5 0 0 1-5-5V9a2 2 0 0 1 2-2z"/>' +
      '<path d="M12 15v4M9 21h6"/></svg></div>' +
      '<div class="conn-inline-text"><b>Keep this work in your own assistant</b>' +
      'Connect Claude, ChatGPT or Gemini to Sightline and cite the same evidence there.</div>' +
      '<button type="button" class="conn-inline-go" data-open-connect>Connect</button>' +
      '<button type="button" class="conn-inline-x" aria-label="Dismiss"><svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M4 4l8 8M12 4l-8 8"/></svg></button>';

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
