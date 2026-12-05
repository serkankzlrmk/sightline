/**
 * Consent flow for MCP connections (ES module).
 *
 * CSP note: the site uses `script-src 'self'`, so all logic lives here.
 *
 * UX goal: a user arriving from an assistant (often a fresh browser profile or a
 * mobile custom tab) may not be signed in. Clicking "Allow access" must not fail
 * with a dead error — it starts Google sign-in on this page, and once auth
 * completes the consent is submitted automatically (the pending decision is kept
 * in sessionStorage so a full-page redirect can resume after the round trip).
 */
const body = document.body;
const reqId = body.dataset.consentReq || '';
const apiPath = body.dataset.consentApi || '/api/oauth/consent';
const PENDING_KEY = 'consent_pending_' + reqId;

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
  // Expired/invalid request: the server rendered a static message.
} else {
  let firebaseAuth = null;
  let authMod = null;
  let busy = false;

  function token() {
    try {
      return localStorage.getItem('id_token') || '';
    } catch {
      return '';
    }
  }

  function remember(destination) {
    try {
      if (destination) sessionStorage.setItem(PENDING_KEY, destination);
      else sessionStorage.removeItem(PENDING_KEY);
    } catch {
      /* private mode */
    }
  }

  function pending() {
    try {
      return sessionStorage.getItem(PENDING_KEY) || '';
    } catch {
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

  function setBusy(value) {
    busy = value;
    allowBtn.disabled = value;
    denyBtn.disabled = value;
    if (signinBtn) signinBtn.disabled = value;
  }

  function refreshSignedState() {
    const hasToken = Boolean(token());
    const authBox = document.getElementById('consent-auth-box');
    const stepSignin = document.getElementById('consent-step-signin');
    const stepAllow = document.getElementById('consent-step-allow');
    const actionHint = document.getElementById('consent-action-hint');

    // Allow stays clickable: a click without a session starts sign-in and then
    // continues automatically. Deny follows the same rule.
    allowBtn.disabled = busy;
    denyBtn.disabled = busy;
    if (authBox) authBox.hidden = hasToken;
    if (signinBtn) signinBtn.hidden = hasToken;
    if (emailForm) emailForm.hidden = hasToken;
    if (stepSignin) {
      stepSignin.classList.toggle('is-here', !hasToken);
      stepSignin.classList.toggle('is-done', hasToken);
    }
    if (stepAllow) {
      stepAllow.classList.toggle('is-here', hasToken);
    }
    if (actionHint) {
      actionHint.textContent = hasToken
        ? 'Signed in. Approve to connect and return automatically to your assistant.'
        : 'Sign in with Google above, or click Allow access directly to sign in and connect.';
    }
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
    authMod = await import('https://www.gstatic.com/firebasejs/10.12.0/firebase-auth.js');
    const app = appMod.getApps().length ? appMod.getApp() : appMod.initializeApp(window.FIREBASE_CONFIG);
    firebaseAuth = authMod.getAuth(app);
    try {
      await authMod.setPersistence(firebaseAuth, authMod.browserLocalPersistence);
    } catch {
      /* persistence is best-effort */
    }
    return firebaseAuth;
  }

  function storeToken(fresh) {
    try {
      localStorage.setItem('id_token', fresh);
    } catch {
      /* private mode: the token still works for this request */
    }
  }

  async function googleSignIn() {
    clearError();
    setStatus('Opening Google sign-in…');
    const auth = await loadFirebase();
    if (!auth) {
      showError('Sign-in is not available on this page.', { href: '/app', label: 'Open the app to sign in' });
      setStatus('');
      return false;
    }
    const provider = new authMod.GoogleAuthProvider();
    try {
      const result = await authMod.signInWithPopup(auth, provider);
      storeToken(await result.user.getIdToken());
      clearError();
      setStatus('Signed in.');
      refreshSignedState();
      await resumePending();
      return true;
    } catch (err) {
      const code = (err && err.code) || '';
      // Popups are frequently blocked in assistant webviews/custom tabs; fall
      // back to a full-page redirect and resume from sessionStorage on return.
      if (/popup-blocked|popup-closed|cancelled-popup-request|operation-not-supported|auth\/web-storage-unsupported/i.test(code)) {
        setStatus('Popup unavailable: continuing with full-page sign-in…');
        remember(pending() || 'allow');
        await authMod.signInWithRedirect(auth, provider);
        return false;
      }
      setStatus('');
      showError('Google sign-in failed (' + (code || 'error') + '). You can also sign in at the app and retry.', {
        href: '/app',
        label: 'Open the app',
      });
      return false;
    }
  }

  async function emailSignIn(event) {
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
      const result = await authMod.signInWithEmailAndPassword(auth, emailInput.value.trim(), passwordInput.value);
      storeToken(await result.user.getIdToken());
      clearError();
      setStatus('Signed in.');
      refreshSignedState();
      await resumePending();
    } catch (err) {
      const code = (err && err.code) || '';
      setStatus('');
      if (/invalid-credential|wrong-password|user-not-found|invalid-login-credentials/i.test(code)) {
        showError('Wrong email or password. Use the credentials provided for review, or sign in with Google.');
        return;
      }
      showError('Email sign-in failed (' + (code || 'error') + ').');
    }
  }

  async function submit(decision) {
    setBusy(true);
    setStatus('Authorizing…');
    try {
      const response = await fetch(apiPath, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + token() },
        body: JSON.stringify({ req: reqId, decision: decision }),
      });
      const payload = await response.json().catch(function () {
        return {};
      });
      if (response.ok && payload.redirect_url) {
        remember('');
        setStatus('Redirecting to your assistant…');
        window.location.replace(payload.redirect_url);
        return true;
      }
      setBusy(false);
      setStatus('');
      if (response.status === 401) {
        // Session expired between sign-in and submit: re-authenticate in place.
        try {
          localStorage.removeItem('id_token');
        } catch {
          /* ignore */
        }
        refreshSignedState();
        remember(decision);
        showError('Your session expired: sign in again and the approval continues automatically.', {
          href: '/app',
          label: 'Open the app',
        });
        await googleSignIn();
        return false;
      }
      const detail = payload.error || payload.message || 'HTTP ' + response.status;
      if (response.status === 400 && /expired|request/i.test(String(detail))) {
        showError('This authorization request has expired. Close this window and start the connection again from your assistant.');
        return false;
      }
      showError('Authorization failed (' + detail + '). Close this window and retry.');
      return false;
    } catch {
      setBusy(false);
      setStatus('');
      showError('Network error while authorizing. Check your connection and retry.');
      return false;
    }
  }

  async function resumePending() {
    const decision = pending();
    if (!decision) return false;
    if (!token()) return false;
    return submit(decision);
  }

  async function decide(decision) {
    clearError();
    if (!token()) {
      // Not signed in: start sign-in and continue with this decision afterwards.
      remember(decision);
      await googleSignIn();
      return;
    }
    await submit(decision);
  }

  // ── init ────────────────────────────────────────────────────────────────
  (async function init() {
    allowBtn.addEventListener('click', function () {
      decide('allow');
    });
    denyBtn.addEventListener('click', function () {
      decide('deny');
    });
    signinBtn && signinBtn.addEventListener('click', googleSignIn);
    emailForm && emailForm.addEventListener('submit', emailSignIn);
    refreshSignedState();

    // Returning from a full-page Google redirect: capture the credential, then
    // resume the decision the user originally intended.
    try {
      const auth = await loadFirebase();
      if (auth && authMod) {
        const result = await authMod.getRedirectResult(auth);
        if (result && result.user) {
          storeToken(await result.user.getIdToken());
          refreshSignedState();
          setStatus('Signed in.');
          await resumePending();
        }
      }
    } catch {
      /* no redirect result */
    }
  })();
}
