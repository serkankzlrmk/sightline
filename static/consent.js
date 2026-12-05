/**
 * Consent flow for MCP connections (ES module).
 *
 * Why external: the site CSP is `script-src 'self'`, so inline JS never runs —
 * the previous inline version made the Allow button appear dead.
 *
 * Why in-page sign-in: the connector opens this page in the assistant's browser
 * (often a mobile custom tab) where the Sightline SPA may never have been used,
 * so `localStorage.id_token` can be absent. We now sign in with the same
 * Firebase project directly here and store the token exactly like the SPA does.
 */
const body = document.body;
const reqId = body.dataset.consentReq || '';
const apiPath = body.dataset.consentApi || '/api/oauth/consent';

const allowBtn = document.getElementById('allow');
const denyBtn = document.getElementById('deny');
const signinBtn = document.getElementById('consent-signin');
const emailForm = document.getElementById('consent-email-form');
const emailInput = document.getElementById('consent-email-input');
const passwordInput = document.getElementById('consent-password-input');
const signedBox = document.getElementById('consent-signed');
const signedEmail = document.getElementById('consent-email');
const statusEl = document.getElementById('consent-status');
const errorEl = document.getElementById('consent-error');

if (!reqId || !allowBtn || !denyBtn) {
  // Nothing to do (expired/invalid request renders a static message).
} else {
  let firebaseAuth = null;

  function token() {
    try {
      return localStorage.getItem('id_token') || '';
    } catch (err) {
      return '';
    }
  }

  function showError(message, link) {
    if (!errorEl) return;
    errorEl.hidden = false;
    errorEl.textContent = message + ' ';
    if (link) {
      const a = document.createElement('a');
      a.href = link.href;
      a.textContent = link.label;
      errorEl.appendChild(a);
      errorEl.appendChild(document.createTextNode('.'));
    }
    errorEl.scrollIntoView({ block: 'center' });
  }

  function clearError() {
    if (errorEl) {
      errorEl.hidden = true;
      errorEl.textContent = '';
    }
  }

  function setStatus(message) {
    if (statusEl) statusEl.textContent = message || '';
  }

  function setBusy(busy) {
    allowBtn.disabled = busy;
    denyBtn.disabled = busy;
    if (signinBtn) signinBtn.disabled = busy;
  }

  function refreshSignedState() {
    const hasToken = Boolean(token());
    if (allowBtn) allowBtn.disabled = !hasToken;
    if (denyBtn) denyBtn.disabled = false;
    if (signinBtn) signinBtn.hidden = hasToken;
    if (emailForm) emailForm.hidden = hasToken;
    if (signedBox) {
      const user = firebaseAuth && firebaseAuth.currentUser;
      signedBox.hidden = !hasToken;
      if (signedEmail && user && user.email) signedEmail.textContent = user.email;
    }
    return hasToken;
  }

  async function loadFirebase() {
    if (firebaseAuth) return firebaseAuth;
    if (!window.FIREBASE_CONFIG) return null;
    const appMod = await import('https://www.gstatic.com/firebasejs/10.12.0/firebase-app.js');
    const authMod = await import('https://www.gstatic.com/firebasejs/10.12.0/firebase-auth.js');
    const app = appMod.getApps().length ? appMod.getApp() : appMod.initializeApp(window.FIREBASE_CONFIG);
    firebaseAuth = authMod.getAuth(app);
    try {
      await authMod.setPersistence(firebaseAuth, authMod.browserLocalPersistence);
    } catch {
      /* persistence is best-effort */
    }
    return firebaseAuth;
  }

  async function signIn() {
    clearError();
    setStatus('Opening sign-in…');
    try {
      const auth = await loadFirebase();
      if (!auth) {
        showError('Sign-in is not available on this page.', { href: '/app', label: 'Open the app to sign in' });
        setStatus('');
        return;
      }
      const mod = await import('https://www.gstatic.com/firebasejs/10.12.0/firebase-auth.js');
      const provider = new mod.GoogleAuthProvider();
      const result = await mod.signInWithPopup(auth, provider);
      const fresh = await result.user.getIdToken();
      try {
        localStorage.setItem('id_token', fresh);
      } catch (err) {
        /* private mode: the token still works for this request */
      }
      clearError();
      setStatus('Signed in. Choose Allow access.');
      refreshSignedState();
      if (signedEmail && result.user.email) signedEmail.textContent = result.user.email;
    } catch (err) {
      setStatus('');
      const code = (err && err.code) || '';
      if (/popup-blocked|popup-closed|cancelled-popup-request/i.test(code)) {
        showError('The sign-in popup was blocked or closed. Try again, or sign in at the app first.', {
          href: '/app',
          label: 'Open the app',
        });
        return;
      }
      showError('Sign-in failed (' + (code || 'error') + '). You can also sign in at the app and retry.', {
        href: '/app',
        label: 'Open the app',
      });
    }
  }

  async function decide(decision) {
    clearError();
    const current = token();
    if (!current) {
      showError('Please sign in first, then choose Allow access.', { href: '/app', label: 'Open the app' });
      refreshSignedState();
      return;
    }
    setBusy(true);
    setStatus('Working…');
    try {
      const response = await fetch(apiPath, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + current },
        body: JSON.stringify({ req: reqId, decision: decision }),
      });
      const payload = await response.json().catch(function () {
        return {};
      });
      if (response.ok && payload.redirect_url) {
        setStatus('Redirecting to your assistant…');
        window.location.replace(payload.redirect_url);
        return;
      }
      setBusy(false);
      setStatus('');
      if (response.status === 401) {
        showError('Your session has expired. Sign in again, then retry the connection.', {
          href: '/app',
          label: 'Open the app',
        });
        return;
      }
      const detail = payload.error || payload.message || 'HTTP ' + response.status;
      if (response.status === 400 && /expired|request/i.test(String(detail))) {
        showError('This authorization request has expired. Close this window and start the connection again from your assistant.');
        return;
      }
      showError('Authorization failed (' + detail + '). Close this window and retry.');
    } catch (err) {
      setBusy(false);
      setStatus('');
      showError('Network error while authorizing. Check your connection and retry.');
    }
  }

  async function signInWithEmail(event) {
    event.preventDefault();
    clearError();
    setStatus('Signing in…');
    try {
      const auth = await loadFirebase();
      if (!auth) {
        showError('Sign-in is not available on this page.', { href: '/app', label: 'Open the app' });
        setStatus('');
        return;
      }
      const mod = await import('https://www.gstatic.com/firebasejs/10.12.0/firebase-auth.js');
      const result = await mod.signInWithEmailAndPassword(auth, emailInput.value.trim(), passwordInput.value);
      const fresh = await result.user.getIdToken();
      try {
        localStorage.setItem('id_token', fresh);
      } catch {
        /* private mode */
      }
      clearError();
      setStatus('Signed in. Choose Allow access.');
      refreshSignedState();
      if (signedEmail && result.user.email) signedEmail.textContent = result.user.email;
    } catch (err) {
      setStatus('');
      const code = (err && err.code) || '';
      if (/invalid-credential|wrong-password|user-not-found|invalid-login-credentials/i.test(code)) {
        showError('Wrong email or password. Use the credentials provided for review, or sign in with Google.');
        return;
      }
      showError('Email sign-in failed (' + (code || 'error') + ').');
    }
  }

  emailForm && emailForm.addEventListener('submit', signInWithEmail);

    signinBtn && signinBtn.addEventListener('click', signIn);
  allowBtn.addEventListener('click', function () {
    decide('allow');
  });
  denyBtn.addEventListener('click', function () {
    decide('deny');
  });
  refreshSignedState();
}
