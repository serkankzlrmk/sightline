/**
 * auth.js — Firebase Authentication (Google Sign-In) for Sightline online.
 *
 * - Handles login / logout via Firebase popup.
 * - Stores the ID token in localStorage as `id_token`.
 * - Provides getIdToken() for every API request (used by app.js).
 * - Toggles the auth overlay and user-info bar.
 */

import { initializeApp } from "https://www.gstatic.com/firebasejs/10.12.0/firebase-app.js";
import {
  getAuth,
  GoogleAuthProvider,
  getAdditionalUserInfo,
  signInWithPopup,
  signOut as firebaseSignOut,
  onAuthStateChanged,
} from "https://www.gstatic.com/firebasejs/10.12.0/firebase-auth.js";

// Firebase config is loaded from window.FIREBASE_CONFIG (set by firebase-config.js).
// If firebase-config.js is absent, Sightline runs in DESKTOP_MODE (no Firebase auth).
if (typeof window.FIREBASE_CONFIG === 'undefined') {
  console.warn('[auth] No firebase-config.js found — running in DESKTOP_MODE (no Firebase auth)');
  // Provide a no-op stub so the module doesn't crash on import
  window.FIREBASE_CONFIG = null;
}

if (window.FIREBASE_CONFIG) {
  initializeApp(window.FIREBASE_CONFIG);
}
const auth   = window.FIREBASE_CONFIG ? getAuth() : null;
const google = window.FIREBASE_CONFIG ? new GoogleAuthProvider() : null;

// ═══════════════════════════════════════════════════════════
// Token storage
// ═══════════════════════════════════════════════════════════

function setToken(tok) {
  localStorage.setItem("id_token", tok);
  window.__idToken = tok;
}

function clearToken() {
  localStorage.removeItem("id_token");
  window.__idToken = "";
}

async function refreshIdToken() {
  if (auth && auth.currentUser) {
    try {
      const freshToken = await auth.currentUser.getIdToken(true);
      setToken(freshToken);
      return freshToken;
    } catch (e) {
      console.warn("Token refresh failed:", e);
    }
  }
  return localStorage.getItem("id_token") || "";
}

export function getIdToken() {
  return localStorage.getItem("id_token") || "";
}
window.getIdToken = getIdToken;
window.refreshIdToken = refreshIdToken;
window.showLoginPanel = showLoginPanel;
window.hideOverlay = hideOverlay;
window.signInWithGoogle = doSignIn;

// ═══════════════════════════════════════════════════════════
// UI helpers
// ═══════════════════════════════════════════════════════════

const AUTH_CONTEXT_COPY = {
  db: {
    title: "Sign in to browse the database",
    subtitle: "Unlock all 5,000+ indexed humanitarian reports, country filters, and source links with a free Google account.",
  },
  admin: {
    title: "Administrator sign-in",
    subtitle: "Sign in with your authorized Google account to access admin tools.",
  },
  sitrep: {
    title: "Sign in to generate SITREPs",
    subtitle: "Create and save custom situation reports with a Sightline account.",
  },
  crisis: {
    title: "Sign in for full country intelligence",
    subtitle: "Unlock complete report sources, indicators, and SITREP analysis with one click.",
  },
  chat: {
    title: "Keep your Sightline conversation",
    subtitle: "Sign in free with Google to keep this chat, unlock 20 daily full-length cited answers, and save your history.",
  },
  default: {
    title: "Sign in to Sightline",
    subtitle: "Keep your preview conversation, unlock full-length cited answers, and browse humanitarian reports.",
  },
};

function showLoginPanel(context) {
  const el = document.getElementById("auth-overlay");
  const titleEl = document.getElementById("auth-title");
  const subEl = document.getElementById("auth-subtitle");
  const copy = AUTH_CONTEXT_COPY[context] || AUTH_CONTEXT_COPY.default;
  if (titleEl) titleEl.textContent = copy.title;
  if (subEl) subEl.textContent = copy.subtitle;
  setAuthError("");
  if (el) {
    el.classList.remove("hidden");
    el.classList.add("slide-in");
    el.style.display = "";
  }
  document.body.classList.add("auth-locked");
  if (window.sightlineTrack) {
    window.sightlineTrack("login_prompt_view", { page_path: window.location.pathname, context: context || "default" });
  }
}

function hideOverlay(isDismiss) {
  const el = document.getElementById("auth-overlay");
  if (el) {
    el.classList.add("hidden");
    el.classList.remove("slide-in");
    el.style.display = "none";
  }
  document.body.classList.remove("preview-mode");
  document.body.classList.remove("auth-locked");
  document.body.offsetHeight;
  try { sessionStorage.setItem("sightline_login_dismissed", "1"); } catch (e) { console.debug(e); }
  if (isDismiss && typeof window.onAuthOverlayDismissed === "function") {
    window.onAuthOverlayDismissed();
  }
}

// Close button, backdrop click, or Escape on the slide-in login panel
document.addEventListener("click", (e) => {
  if (!e.target) return;
  if (e.target.id === "auth-close-btn" || e.target.closest("#auth-close-btn")) {
    hideOverlay(true);
    return;
  }
  const overlay = document.getElementById("auth-overlay");
  const legal = document.getElementById("legal-modal");
  if (overlay && !overlay.classList.contains("hidden") && e.target === overlay && (!legal || !legal.classList.contains("open"))) {
    hideOverlay(true);
  }
});
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  const overlay = document.getElementById("auth-overlay");
  const legal = document.getElementById("legal-modal");
  if (legal && legal.classList.contains("open")) return;
  if (overlay && !overlay.classList.contains("hidden")) {
    hideOverlay(true);
  }
});

function showUserBar(user) {
  const bar = document.getElementById("user-bar");
  const photo = document.getElementById("user-photo");
  const name = document.getElementById("user-name");
  const guestSidebarBtn = document.getElementById("guest-sidebar-signin");
  const mSigninBtn = document.getElementById("mobile-signin-btn");
  const mBtn = document.getElementById("mobile-user-btn");
  const mPhoto = document.getElementById("mobile-user-photo");
  const mName = document.getElementById("mobile-user-name");

  if (user) {
    if (guestSidebarBtn) guestSidebarBtn.hidden = true;
    if (mSigninBtn) mSigninBtn.style.display = "none";
    if (bar) {
      if (photo) {
        if (user.photoURL) {
          photo.src = user.photoURL;
          photo.style.display = "";
        } else {
          photo.removeAttribute("src");
          photo.style.display = "none";
        }
      }
      if (name) name.textContent = user.displayName || user.email || "User";
      bar.classList.remove("hidden");
    }
    if (mBtn) {
      if (mPhoto) {
        if (user.photoURL) {
          mPhoto.src = user.photoURL;
          mPhoto.style.display = "";
        } else {
          mPhoto.removeAttribute("src");
          mPhoto.style.display = "none";
        }
      }
      if (mName) mName.textContent = (user.displayName || user.email || "User").split(" ")[0];
      mBtn.style.display = "";
    }
  } else {
    if (bar) bar.classList.add("hidden");
    if (mBtn) mBtn.style.display = "none";
    if (guestSidebarBtn) guestSidebarBtn.hidden = false;
    if (mSigninBtn) mSigninBtn.style.display = "";
  }
}

function setAuthError(msg) {
  const el = document.getElementById("auth-error");
  if (el) el.textContent = msg;
}

// ═══════════════════════════════════════════════════════════
// Admin check — only called when we have a real token
// ═══════════════════════════════════════════════════════════

let _adminCheckPromise = null;

async function checkAdminStatus() {
  const tok = getIdToken();
  if (_adminCheckPromise) return _adminCheckPromise;
  _adminCheckPromise = (async () => {
    try {
      // In DESKTOP_MODE there is no Firebase token — still call /api/auth/me
      // (backend resolves the dev-local admin user without a token).
      const headers = tok ? { "Authorization": "Bearer " + tok } : {};
      const resp = await fetch("/api/auth/me", { headers });
      if (!resp.ok) {
        const err = await resp.text();
        console.error("[auth] /api/auth/me failed:", resp.status, err);
        window.__isAdmin = false;
        window.__userRole = "free";
        window.__rateLimit = null;
        return;
      }
      const data = await resp.json();
      console.log("[auth] /api/auth/me result:", data);
      window.__isAdmin = !!data.is_admin;
      window.__userRole = data.role || "free";
      window.__rateLimit = data.rate_limit || null;
      if (tok && window.updateGuestPreviewUI) window.updateGuestPreviewUI({ guest: false });
      updateRateLimitUI();
      updateVisibility();
    } catch (e) {
      console.error("[auth] checkAdminStatus error:", e);
      window.__isAdmin = false;
      window.__userRole = "free";
      window.__rateLimit = null;
    } finally {
      _adminCheckPromise = null;
    }
  })();
  return _adminCheckPromise;
}

function updateRateLimitUI() {
  const bar = document.getElementById("user-bar");
  if (!bar) return;

  // Find or create badges container
  let badgesDiv = bar.querySelector(".user-bar-badges");
  if (!badgesDiv) {
    badgesDiv = document.createElement("div");
    badgesDiv.className = "user-bar-badges";
    const infoDiv = bar.querySelector(".user-bar-info");
    if (infoDiv) infoDiv.appendChild(badgesDiv);
  }

  // Role badge
  let roleBadge = document.getElementById("role-badge");
  if (!roleBadge) {
    roleBadge = document.createElement("span");
    roleBadge.id = "role-badge";
    badgesDiv.appendChild(roleBadge);
  }
  const role = window.__userRole || "free";
  if (role === "admin") {
    roleBadge.textContent = "ADMIN";
    roleBadge.className = "role-badge role-admin";
    roleBadge.style.display = "";
  } else if (role === "premium") {
    roleBadge.textContent = "PRO";
    roleBadge.className = "role-badge role-premium";
    roleBadge.style.display = "";
  } else {
    roleBadge.style.display = "none";
  }

  // Rate limit badge
  let badge = document.getElementById("rate-badge");
  if (!badge) {
    badge = document.createElement("span");
    badge.id = "rate-badge";
    badgesDiv.appendChild(badge);
  }
  const rl = window.__rateLimit;
  if (!rl || window.__isAdmin) {
    badge.textContent = "";
    badge.style.display = "none";
    return;
  }
  badge.style.display = "";
  const remaining = rl.remaining;
  if (remaining <= 0) {
    badge.textContent = "0/" + rl.limit;
    badge.className = "rate-badge rate-limit-exhausted";
  } else if (remaining <= 3) {
    badge.textContent = remaining + "/" + rl.limit;
    badge.className = "rate-badge rate-limit-low";
  } else {
    badge.textContent = remaining + "/" + rl.limit;
    badge.className = "rate-badge";
  }

  // Lock/unlock chat input based on rate limit
  if (typeof lockChatInput === 'function') lockChatInput();
}

function updateVisibility() {
  const role = window.__userRole || "free";
  const isAdmin = role === "admin";
  const isPremium = role === "premium" || isAdmin;

  // SITREP run form: visible for premium + admin; warm email notice for non-premium
  const sitrepFormBar = document.getElementById("sitrep-form-bar");
  const sitrepPremiumNotice = document.getElementById("sitrep-premium-notice");
  if (sitrepFormBar) sitrepFormBar.style.display = isPremium ? "" : "none";
  if (sitrepPremiumNotice) sitrepPremiumNotice.style.display = isPremium ? "none" : "";

  // PDF upload button: admin only
  const uploadBtn = document.getElementById("btn-upload-pdf");
  if (uploadBtn) uploadBtn.style.display = isAdmin ? "" : "none";

  // Admin tab: admin only
  const adminTab = document.getElementById("tab-admin");
  if (adminTab) adminTab.style.display = isAdmin ? "" : "none";

  // Bulletin generate button: admin only
  document.querySelectorAll(".admin-only").forEach(el => {
    el.style.display = isAdmin ? "" : "none";
  });

  // Model selector: lock premium models for non-premium
  document.querySelectorAll('.model-option-premium').forEach(opt => {
    opt.classList.toggle("locked", !isPremium);
  });

  // Custom model dropdown (premium/admin only)
  const customWrap = document.getElementById("model-custom");
  const customSelect = document.getElementById("custom-model-select");
  if (customSelect) customSelect.disabled = !isPremium;
  if (customWrap) customWrap.classList.toggle("locked", !isPremium);

  // Database: show premium banner for free users
  const premiumBanner = document.getElementById("db-premium-banner");
  const recentList = document.getElementById("db-recent-list");
  const fullAccess = document.getElementById("db-full-access");
  if (premiumBanner) premiumBanner.style.display = isPremium ? "none" : "flex";
  if (recentList) recentList.style.display = isPremium ? "none" : "block";
  if (fullAccess) fullAccess.classList.toggle("hidden", !isPremium);

  // Bottom CTA Section + Promo block visibility
  const ctaAuth    = document.getElementById("walkthrough-cta-auth");
  const ctaExplore = document.getElementById("walkthrough-cta-explore");
  const promoBlock = document.getElementById("wt-promo-block");
  const isAuthed   = !!getIdToken();

  // Individual CTA cards (used only when block is visible)
  if (ctaAuth)    ctaAuth.style.display    = isAuthed ? "none"  : "block";
  if (ctaExplore) ctaExplore.style.display = isAuthed ? "block" : "none";

  // Collapse/expand the whole walkthrough section smoothly
  if (promoBlock) {
    if (isAuthed) {
      promoBlock.style.maxHeight = "0px";
      promoBlock.style.opacity   = "0";
      promoBlock.style.pointerEvents = "none";
      promoBlock.style.marginTop = "0";
      promoBlock.style.paddingTop = "0";
    } else {
      promoBlock.style.maxHeight = "9999px";
      promoBlock.style.opacity   = "1";
      promoBlock.style.pointerEvents = "auto";
    }
  }
}

// ═══════════════════════════════════════════════════════════
// Login / Logout
// ═══════════════════════════════════════════════════════════

let _guestClaimPromise = null;

async function claimGuestChats(tok) {
  if (!tok) return 0;
  if (_guestClaimPromise) return _guestClaimPromise;
  _guestClaimPromise = (async () => {
    try {
      const resp = await fetch("/api/agent/guest/claim", {
        method: "POST",
        headers: { "Authorization": "Bearer " + tok },
        credentials: "same-origin",
      });
      if (!resp.ok) return 0;
      const data = await resp.json();
      const count = Number(data && data.claimed) || 0;
      if (count > 0) window.__guestChatsClaimed = count;
      return count;
    } catch {
      return 0;
    } finally {
      _guestClaimPromise = null;
    }
  })();
  return _guestClaimPromise;
}

let _signingIn = false;

async function doSignIn() {
  if (_signingIn) return;
  setAuthError("");
  if (!auth || !google) {
    showLoginPanel("default");
    setAuthError("Google Sign-In is unavailable in this environment.");
    return;
  }
  _signingIn = true;
  if (window.sightlineTrack) {
    window.sightlineTrack("login_start", { method: "Google" });
  }
  try {
    const result = await signInWithPopup(auth, google);
    const token  = await result.user.getIdToken(true);
    setToken(token);
    await claimGuestChats(token);
    await checkAdminStatus();
    updateVisibility();
    hideOverlay(false);
    showUserBar(result.user);
    window.__authReady = true;
    window.dispatchEvent(new Event('auth-ready'));
    if (window.sightlineTrack) {
      window.sightlineTrack("login", { method: "Google" });
      if (getAdditionalUserInfo(result)?.isNewUser) {
        window.sightlineTrack("sign_up", { method: "Google" });
      }
    }
  } catch (err) {
    console.error("Login failed:", err);
    let errText = "Sign-in failed: " + (err && err.message ? err.message : "unknown error");
    if (err.code === "auth/popup-blocked" || err.code === "auth/operation-not-supported-in-this-environment") {
      errText = "Popup was blocked by your browser. Please allow popups for this site and try again.";
    } else if (err.code === "auth/popup-closed-by-user") {
      errText = "Sign-in popup was closed before completing.";
    } else if (err.code === "auth/configuration-not-found") {
      errText = "Google Sign-In is disabled in Firebase Console. Go to Firebase Console → Authentication → Sign-in method → Google → Enable.";
    } else if (err.code === "auth/auth-domain-config-required" || err.code === "auth/unauthorized-domain") {
      errText = "This domain is not authorized in Firebase Console. Add it in Firebase Console → Authentication → Settings → Authorized domains.";
    } else if (err.code === "auth/cancelled-by-user") {
      errText = "Sign-in was cancelled.";
    }
    const overlay = document.getElementById("auth-overlay");
    if (overlay && overlay.classList.contains("hidden")) {
      if (typeof window.toast === "function") {
        window.toast(errText, "warning", 4500);
      } else {
        showLoginPanel("default");
      }
    }
    setAuthError(errText);
    if (window.sightlineTrack) {
      window.sightlineTrack("login_error", { method: "Google", error_code: err.code || "unknown" });
    }
  } finally {
    _signingIn = false;
  }
}

export async function signOut() {
  try {
    if (auth) await firebaseSignOut(auth);
  } catch (e) {
    console.warn("Sign-out error:", e);
  }
  clearToken();
  window.__isAdmin = false;
  window.__userRole = "free";
  // Sign-out drops back to freemium preview (public content visible,
  // no forced login) — onAuthStateChanged fires the null branch which
  // emits `preview-ready` and loads public data.
  hideOverlay();
  showUserBar(null);
}
window.signOut = signOut;

setInterval(async () => {
  if (auth && auth.currentUser) {
    try {
      const freshToken = await auth.currentUser.getIdToken(true);
      setToken(freshToken);
    } catch { /* ignore */ }
  }
}, 50 * 60 * 1000);

window.checkAdminStatus = checkAdminStatus;
window.updateVisibility = updateVisibility;

// ═══════════════════════════════════════════════════════════
// Wire UI — onAuthStateChanged is the SINGLE source of truth
// ═══════════════════════════════════════════════════════════

let _initialized = false;

async function _checkDevMode() {
  /* When server runs in dev mode (SERVER_DEBUG=true, no Firebase SA, no API key),
     auto-bypass the auth overlay so we can test locally without Google Sign-In.
     We probe /api/auth/me with a dummy bearer token — in dev mode the server
     bypasses auth and returns a mock user; in production it returns 401. */
  try {
    const resp = await fetch("/api/auth/me", {
      headers: { "Authorization": "Bearer dev-probe" },
    });
    if (!resp.ok) return false;
    const data = await resp.json();
    return data.uid === "dev-local" || data.dev_mode === true;
  } catch {
    return false;
  }
}

function _enableDevMode() {
  /* Set mock auth state for dev mode — all features unlocked, admin access. */
  console.log("[auth] Dev mode detected — bypassing Firebase Sign-In");
  setToken("dev-mode-bypass");
  window.__isAdmin = true;
  window.__userRole = "admin";
  window.__rateLimit = { remaining: 999, limit: 999, used: 0 };
  window.__authReady = true;
  hideOverlay();
  showUserBar({ photoURL: "", displayName: "Dev User", email: "dev@localhost" });
  updateVisibility();
  updateRateLimitUI();
  window.dispatchEvent(new Event('auth-ready'));
}

function _maybeOpenLoginFromQuery() {
  try {
    const params = new URLSearchParams(window.location.search);
    if (params.get("login") === "1") {
      showLoginPanel("default");
      params.delete("login");
      const qs = params.toString();
      const nextUrl = window.location.pathname + (qs ? "?" + qs : "") + window.location.hash;
      window.history.replaceState(null, "", nextUrl);
    }
  } catch (e) {
    console.debug("[auth] query login check skipped:", e);
  }
}

function _enterPreviewMode() {
  clearToken();
  window.__isAdmin = false;
  window.__userRole = "free";
  window.__authReady = false;
  window.dispatchEvent(new Event('preview-ready'));
  showUserBar(null);
  _maybeOpenLoginFromQuery();
}

function init() {
  if (_initialized) return;
  _initialized = true;

  // Bind immediately so clicks before _checkDevMode() resolves are never dropped.
  const btn = document.getElementById("auth-google-btn");
  if (btn) btn.addEventListener("click", doSignIn);

  // Dev mode check — if server has no Firebase, skip sign-in entirely
  _checkDevMode().then((isDev) => {
    if (isDev) {
      _enableDevMode();
      return; // skip Firebase listeners entirely
    }
    _initFirebase();
  });
}

function _initFirebase() {
  // NOTE: signInWithRedirect removed — was causing blank page on firebaseapp.com/__/auth/handler.
  // signInWithPopup is the only auth method now. If popup is blocked, user is prompted to allow popups.
  if (!auth) {
    console.warn("[auth] Firebase auth unavailable — entering preview mode");
    _enterPreviewMode();
    return;
  }

  onAuthStateChanged(auth, async (user) => {
    if (user) {
      console.log("[auth] onAuthStateChanged: user detected, uid=", user.uid);
      const token = await user.getIdToken(true);
      setToken(token);
      console.log("[auth] token obtained, length=", token.length);
      await claimGuestChats(token);
      await checkAdminStatus();
      updateVisibility();
      hideOverlay(false);
      showUserBar(user);
      window.__authReady = true;
      window.dispatchEvent(new Event('auth-ready'));
    } else {
      console.log("[auth] onAuthStateChanged: no user (signed out or first load) — entering preview mode");
      // Freemium preview: anonymous visitors read public content freely —
      // dashboard, crisis map, bulletins and SITREP reports load without
      // login. NO overlay is shown on arrival from search engines or shared
      // links unless ?login=1 is explicitly requested; the slide-in login
      // panel otherwise opens when a gated tab (Chat, Database, Admin) is
      // clicked (see switchTab in app.js).
      // `preview-ready` still fires so public data initializes (map-init.js).
      _enterPreviewMode();
    }
  });
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", init);
} else {
  init();
}
