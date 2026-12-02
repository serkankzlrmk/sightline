/**
 * Consent flow for MCP connections.
 *
 * Loaded as an external script because the site's CSP is `script-src 'self'`
 * (no 'unsafe-inline'), which silently blocked the previous inline version —
 * the Allow button did nothing.
 *
 * Reads the request id and API path from data attributes on <body>, uses the
 * SPA's id_token from localStorage (same origin), and navigates to the
 * assistant's redirect URL on success.
 */
(function () {
  'use strict';

  var body = document.body;
  var reqId = body.getAttribute('data-consent-req') || '';
  var apiPath = body.getAttribute('data-consent-api') || '/api/oauth/consent';
  var allowBtn = document.getElementById('allow');
  var denyBtn = document.getElementById('deny');
  var statusEl = document.getElementById('consent-status');
  var errorEl = document.getElementById('consent-error');

  if (!reqId || !allowBtn || !denyBtn) {
    return;
  }

  function showError(message, withLink) {
    if (!errorEl) return;
    errorEl.hidden = false;
    errorEl.innerHTML = '';
    var text = document.createElement('span');
    text.textContent = message + ' ';
    errorEl.appendChild(text);
    if (withLink) {
      var link = document.createElement('a');
      link.href = '/app';
      link.textContent = 'Open the app to sign in';
      errorEl.appendChild(link);
      errorEl.appendChild(document.createTextNode('.'));
    }
    errorEl.scrollIntoView({ block: 'center' });
  }

  function setStatus(message) {
    if (statusEl) statusEl.textContent = message || '';
  }

  function setBusy(busy) {
    allowBtn.disabled = busy;
    denyBtn.disabled = busy;
  }

  function decide(decision) {
    if (errorEl) errorEl.hidden = true;
    var token = '';
    try {
      token = localStorage.getItem('id_token') || '';
    } catch (e) {
      token = '';
    }
    if (!token) {
      showError(
        'You are not signed in to Sightline in this browser, so authorization cannot be recorded.',
        true
      );
      return;
    }
    setBusy(true);
    setStatus('Working…');
    fetch(apiPath, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + token },
      body: JSON.stringify({ req: reqId, decision: decision })
    })
      .then(function (response) {
        return response.json().catch(function () {
          return {};
        }).then(function (payload) {
          return { ok: response.ok, status: response.status, payload: payload };
        });
      })
      .then(function (result) {
        if (result.ok && result.payload && result.payload.redirect_url) {
          setStatus('Redirecting…');
          window.location.replace(result.payload.redirect_url);
          return;
        }
        setBusy(false);
        setStatus('');
        if (result.status === 401) {
          showError(
            'Your Sightline session has expired (tokens last about an hour). Sign in again, then retry the connection.',
            true
          );
          return;
        }
        var detail = (result.payload && (result.payload.error || result.payload.message)) || ('HTTP ' + result.status);
        if (result.status === 400 && /expired|request/i.test(String(detail))) {
          showError(
            'This authorization request has expired. Close this window and start the connection again from your assistant.'
          );
          return;
        }
        showError('Authorization failed (' + detail + '). Close this window and retry.');
      })
      .catch(function () {
        setBusy(false);
        setStatus('');
        showError('Network error while authorizing. Check your connection and retry.');
      });
  }

  allowBtn.addEventListener('click', function () {
    decide('allow');
  });
  denyBtn.addEventListener('click', function () {
    decide('deny');
  });
})();
