/**
 * /connect wizard: tabs, copy buttons, toast.
 * External file because the CSP is `script-src 'self'` (no inline JS).
 */
(function () {
  'use strict';

  var toast = document.getElementById('connect-toast');
  var toastTimer = null;

  function showToast(message) {
    if (!toast) return;
    toast.textContent = message;
    toast.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      toast.classList.remove('show');
    }, 1600);
  }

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
      panel.classList.toggle('is-active', on);
    });
    try {
      if (history.replaceState) history.replaceState(null, '', '#' + name);
    } catch {
      /* best-effort */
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

  // ── Copy ────────────────────────────────────────────────────────────────
  function copyText(text) {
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

  function flash(button, label) {
    var original = button.getAttribute('data-label') || button.textContent.trim();
    button.setAttribute('data-label', original);
    button.textContent = label;
    button.classList.add('is-done');
    setTimeout(function () {
      button.textContent = original;
      button.classList.remove('is-done');
    }, 1800);
  }

  Array.prototype.slice.call(document.querySelectorAll('[data-copy-target]')).forEach(function (btn) {
    btn.addEventListener('click', function () {
      var target = document.querySelector(btn.getAttribute('data-copy-target'));
      if (!target) return;
      var value = target.value !== undefined && target.value !== '' ? target.value : target.textContent;
      copyText(String(value || '').trim())
        .then(function () {
          flash(btn, 'Copied');
          showToast('Copied to clipboard');
        })
        .catch(function () {
          if (target.select) target.select();
          flash(btn, 'Select & copy');
        });
    });
  });
})();
