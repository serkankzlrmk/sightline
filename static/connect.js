/**
 * /connect wizard: tab switching + copy buttons.
 * External file because the site CSP is `script-src 'self'` (no inline JS).
 */
(function () {
  'use strict';

  // ── Tabs ────────────────────────────────────────────────────────────────
  var tabs = Array.prototype.slice.call(document.querySelectorAll('[data-path-tab]'));
  var panels = Array.prototype.slice.call(document.querySelectorAll('[data-path-panel]'));

  function activate(name) {
    tabs.forEach(function (tab) {
      var on = tab.getAttribute('data-path-tab') === name;
      tab.setAttribute('aria-selected', on ? 'true' : 'false');
      tab.classList.toggle('is-active', on);
    });
    panels.forEach(function (panel) {
      var on = panel.getAttribute('data-path-panel') === name;
      panel.hidden = !on;
    });
    try {
      history.replaceState(null, '', '#' + name);
    } catch (err) {
      /* history is best-effort */
    }
  }

  tabs.forEach(function (tab) {
    tab.addEventListener('click', function () {
      activate(tab.getAttribute('data-path-tab'));
    });
  });

  var initial = (window.location.hash || '').replace('#', '');
  if (!initial || !document.querySelector('[data-path-panel="' + initial + '"]')) {
    initial = tabs.length ? tabs[0].getAttribute('data-path-tab') : '';
  }
  if (initial) activate(initial);

  // ── Copy buttons ────────────────────────────────────────────────────────
  function flash(button, text) {
    var original = button.getAttribute('data-label') || button.textContent;
    button.setAttribute('data-label', original);
    button.textContent = text;
    button.classList.add('is-done');
    setTimeout(function () {
      button.textContent = original;
      button.classList.remove('is-done');
    }, 1800);
  }

  function copy(text) {
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text);
    }
    return new Promise(function (resolve, reject) {
      var area = document.createElement('textarea');
      area.value = text;
      area.setAttribute('readonly', '');
      area.style.position = 'fixed';
      area.style.opacity = '0';
      document.body.appendChild(area);
      area.select();
      try {
        document.execCommand('copy') ? resolve() : reject(new Error('copy failed'));
      } catch (err) {
        reject(err);
      } finally {
        document.body.removeChild(area);
      }
    });
  }

  Array.prototype.slice.call(document.querySelectorAll('[data-copy-target]')).forEach(function (btn) {
    btn.addEventListener('click', function () {
      var target = document.querySelector(btn.getAttribute('data-copy-target'));
      if (!target) return;
      var value = target.value !== undefined && target.value !== '' ? target.value : target.textContent;
      copy(String(value || '').trim())
        .then(function () {
          flash(btn, 'Copied');
        })
        .catch(function () {
          if (target.select) target.select();
          flash(btn, 'Select & copy');
        });
    });
  });

  // ── Connection checklist: reveal the next step when copied ─────────────
  Array.prototype.slice.call(document.querySelectorAll('[data-step]')).forEach(function (step) {
    var input = step.querySelector('input, code');
    if (!input) return;
    step.classList.add('is-ready');
  });
})();
