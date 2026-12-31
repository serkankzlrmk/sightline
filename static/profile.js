/* Profile API keys: secrets remain in this dialog until the user dismisses them. */
(function () {
  'use strict';
  const dialog = document.getElementById('profile-dialog');
  if (!dialog) return;
  const form = document.getElementById('profile-key-form');
  const label = document.getElementById('profile-key-label');
  const create = document.getElementById('profile-key-create');
  const list = document.getElementById('profile-key-list');
  const status = document.getElementById('profile-status');
  const newKey = document.getElementById('profile-new-key');
  const secret = document.getElementById('profile-key-secret');
  let lastFocus = null;
  let busy = false;
  let loadVersion = 0;
  let owner = '';
  let session = 0;

  // The panel belongs to one account: a key must never outlive its session.
  function currentOwner() {
    const token = typeof window.getIdToken === 'function' ? window.getIdToken() : '';
    try {
      const payload = token.split('.')[1].replace(/-/g, '+').replace(/_/g, '/');
      return JSON.parse(window.atob(payload)).sub || token;
    } catch {
      return token;
    }
  }

  function message(text, error) {
    status.textContent = text;
    status.classList.toggle('is-error', !!error);
  }
  function clearSecret() {
    secret.value = '';
    newKey.hidden = true;
    create.disabled = busy;
  }
  async function request(url, options = {}, refreshed = false) {
    const token = typeof window.getIdToken === 'function' ? window.getIdToken() : '';
    const headers = Object.assign({}, options.headers || {});
    if (token) headers.Authorization = 'Bearer ' + token;
    let response;
    try {
      response = await fetch(url, Object.assign({ cache: 'no-store', signal: AbortSignal.timeout(20000) }, options, { headers }));
    } catch {
      throw new Error('Could not reach Sightline. Check your connection and try again.');
    }
    if (response.status === 401 && !refreshed && typeof window.refreshIdToken === 'function') {
      const next = await window.refreshIdToken();
      if (next) return request(url, options, true);
    }
    let data = {};
    try { data = await response.json(); } catch { /* Empty or non-JSON error response. */ }
    if (!response.ok) throw new Error(data.error || 'Request failed. Please try again.');
    return data;
  }
  function date(value) {
    return value ? new Date(value * 1000).toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' }) : 'Never';
  }
  function renderKeys(keys) {
    list.replaceChildren();
    const active = keys.filter((key) => !key.revoked);
    if (!active.length) {
      const empty = document.createElement('p');
      empty.className = 'profile-empty';
      empty.textContent = 'No active API keys yet.';
      list.append(empty);
      return;
    }
    active.forEach((key) => {
      const row = document.createElement('div');
      row.className = 'profile-key-row';
      const details = document.createElement('div');
      details.className = 'profile-key-details';
      const name = document.createElement('strong');
      name.textContent = key.label || 'Unnamed key';
      const meta = document.createElement('span');
      meta.textContent = `${key.prefix}… · Created ${date(key.created_at)} · Last used ${date(key.last_used_at)}`;
      details.append(name, meta);
      const revoke = document.createElement('button');
      revoke.type = 'button';
      revoke.className = 'profile-revoke';
      revoke.textContent = 'Revoke';
      revoke.setAttribute('aria-label', `Revoke ${key.label || key.prefix}`);
      revoke.addEventListener('click', async () => {
        if (!window.confirm(`Revoke ${key.label || key.prefix}? Any app using it will lose access.`)) return;
        revoke.disabled = true;
        message('Revoking key…');
        try {
          await request(`/api/keys/${encodeURIComponent(key.id)}`, { method: 'DELETE' });
          message('Key revoked.');
          await loadKeys();
          if (dialog.open) label.focus();
        } catch (error) {
          message(error.message || 'Could not revoke the key.', true);
          revoke.disabled = false;
        }
      });
      row.append(details, revoke);
      list.append(row);
    });
  }
  async function loadKeys() {
    const version = ++loadVersion;
    try {
      const data = await request('/api/keys');
      if (version === loadVersion && dialog.open) renderKeys(data.keys || []);
    } catch (error) {
      if (version !== loadVersion || !dialog.open) return;
      list.replaceChildren();
      message(error.message || 'Could not load keys.', true);
    }
  }
  function open() {
    if (dialog.open) return;
    if (!window.__authReady) {
      // Keep the target in the URL so the panel opens once sign-in completes.
      window.history.replaceState(null, '', '#profile');
      if (typeof window.showLoginPanel === 'function') window.showLoginPanel();
      return;
    }
    lastFocus = document.activeElement;
    owner = currentOwner();
    if (location.hash === '#profile') window.history.replaceState(null, '', location.pathname + location.search);
    clearSecret();
    message('');
    list.textContent = 'Loading keys…';
    dialog.showModal();
    document.getElementById('profile-close').focus();
    loadKeys();
  }
  function reset() {
    ++loadVersion;
    clearSecret();
    message('');
    list.replaceChildren();
  }
  function close(force = false) {
    if (busy && !force) return;
    if (!force && !newKey.hidden && !window.confirm('Close without saving this key? You will not be able to view it again.')) return;
    reset();
    dialog.close();
  }
  function endSession() {
    ++session;
    reset();
    if (dialog.open) dialog.close();
  }
  document.querySelectorAll('#profile-open, #mobile-user-btn, [data-profile-open]').forEach((button) => button.addEventListener('click', open));
  document.getElementById('profile-close').addEventListener('click', () => close());
  // Browsers let repeated Escape presses bypass a prevented cancel event, so
  // handle the key itself and clean up on every close.
  dialog.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape') return;
    event.preventDefault();
    if (!event.repeat) close();
  });
  dialog.addEventListener('cancel', (event) => { event.preventDefault(); close(); });
  dialog.addEventListener('close', () => {
    if (dialog.open) return;
    reset();
    if (lastFocus && lastFocus.isConnected) lastFocus.focus();
  });
  dialog.addEventListener('click', (event) => { if (event.target === dialog) close(); });
  document.getElementById('profile-key-done').addEventListener('click', () => { clearSecret(); message(''); });
  document.getElementById('profile-key-copy').addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(secret.value);
      message('Key copied. Save it somewhere secure.');
    } catch {
      secret.focus();
      secret.select();
      message('Copy failed. Select and copy the key manually.', true);
    }
  });
  document.getElementById('profile-signout').addEventListener('click', () => {
    if (busy) return;
    if (!newKey.hidden && !window.confirm('Sign out without saving this key? You will not be able to view it again.')) return;
    close(true);
    if (typeof window.signOut === 'function') window.signOut();
  });
  const onDismissed = window.onAuthOverlayDismissed;
  window.onAuthOverlayDismissed = () => {
    // Dismissing sign-in also drops the request to open this panel.
    if (location.hash === '#profile') window.history.replaceState(null, '', location.pathname + location.search);
    if (typeof onDismissed === 'function') onDismissed();
  };
  window.addEventListener('preview-ready', () => {
    endSession();
    // Deferred: the app also handles this event by switching tabs, which hides the sign-in panel.
    window.setTimeout(() => {
      if (location.hash === '#profile' && !window.__authReady && typeof window.showLoginPanel === 'function') window.showLoginPanel();
    }, 0);
  });
  window.addEventListener('auth-ready', () => {
    if (owner && owner !== currentOwner()) endSession();
    if (location.hash === '#profile' && !dialog.open) open();
  });
  // Before auth resolves, wait for auth-ready or preview-ready instead of
  // showing the sign-in panel to someone who is already signed in.
  if (location.hash === '#profile' && window.__authReady) open();
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (busy || !newKey.hidden) return;
    const startedIn = session;
    const startedBy = currentOwner();
    // The account can also change in another tab, which shares the token.
    const sameAccount = () => startedIn === session && startedBy === currentOwner();
    if (startedBy !== owner) { endSession(); return; }
    busy = true;
    create.disabled = true;
    message('Creating key…');
    try {
      const data = await request('/api/keys', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ label: label.value.trim(), scopes: ['sightline:read'] }),
      });
      if (!sameAccount()) return;
      if (!data.key) throw new Error('The server did not return a key. Refresh the list before trying again.');
      if (!dialog.open) open();
      secret.value = data.key;
      newKey.hidden = false;
      label.value = '';
      message('');
      secret.focus();
    } catch (error) {
      if (sameAccount()) message(error.message || 'Could not create the key.', true);
    } finally {
      busy = false;
      create.disabled = !newKey.hidden;
    }
    if (dialog.open && sameAccount()) loadKeys();
  });
})();
