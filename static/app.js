// ═══════════════════════════════════════════════════════════════════════════
// app.js — Merged frontend for Sightline
//
// Tab 1: Database  → /api/db/*
// Tab 2: Agent     → /api/agent/chat
// Tab 3: SITREP    → /api/sitrep/*
// ═══════════════════════════════════════════════════════════════════════════

// ── Constants ──────────────────────────────────────────────────────────────
const ADMIN_EMAIL = document.querySelector('meta[name="contact-email"]')?.content || 'support@sightlinehumanitarian.com';
const TAB_NAMES = ['crisis-map', 'agent', 'sitrep', 'bulletin', 'db', 'admin'];
const DEFAULT_MODEL = 'flash';
const CHAT_MODELS = {
  flash: { name: 'Flash', desc: 'Fast responses', premium: false },
  deep_think: { name: 'Deep Think', desc: 'Deep analysis — Premium', premium: true },
  vision: { name: 'Vision', desc: 'Image + document analysis — Premium', premium: true, vision: true },
};
// Extra OpenRouter models (premium/admin only) — mirrors config.CUSTOM_MODELS
const CUSTOM_MODELS = {
  'deepseek-v3': { name: 'DeepSeek V3', desc: 'Strong generalist · cheap', premium: true },
  'gpt-5.1': { name: 'GPT-5.1', desc: 'Reasoning', premium: true },
  'glm-4.6': { name: 'GLM-4.6', desc: 'Strong generalist', premium: true },
  'gemini-3.8': { name: 'Gemini 3.8 Flash', desc: 'Fast + multimodal', premium: true },
  'gpt-4o-mini': { name: 'GPT-4o mini', desc: 'Cheap generalist', premium: true },
  'claude-sonnet-4.5': { name: 'Claude Sonnet 4.5', desc: 'High quality · pricier', premium: true },
  'gpt-4o': { name: 'GPT-4o', desc: 'High quality', premium: true },
};

// ── Shared state ────────────────────────────────────────────────────────────
let currentTab = 'crisis-map';

// DB tab state
const dbState = {
  allReports: [],
  sortKey: 'date',
  sortAsc: false,
  filterTimer: null,
  currentReportTitle: '',
  currentReportId: null,
};

// Agent tab state
const chatState = {
  isStreaming: false,
  currentAiEl: null,
  currentAiText: '',
  selectedModel: DEFAULT_MODEL,
  mode: 'analyst',         // analyst | me_reviewer
  attachment: null,       // { name, dataUrl, mime } for Vision model
};

// SITREP tab state
const sitrepState = {
  currentStep: -1,
  stepStates: [],
  activeJobId: null,
  activeFile: null,
};

// Upload modal state
const _tags = { country: [], theme: [] };

// ── DOM references (populated on DOMContentLoaded) ─────────────────────────
let chatInput, sendBtn, chatDiv, busyDot;

// NOTE: api(), toast(), esc(), escHtml(), sanitizeHtml() live in shared.js
// (loaded before this file).

// ═══════════════════════════════════════════════════════════════════════════
// SHARED HELPERS (toast/esc/sanitizeHtml moved to shared.js — see above)
// ═══════════════════════════════════════════════════════════════════════════

// LaTeX notation → Unicode cleanup (runs before markdown parse)
const _latexMap = {
  '\\rightarrow': '→', '\\leftarrow': '←', '\\leftrightarrow': '↔',
  '\\Rightarrow': '⇒', '\\Leftarrow': '⇐', '\\Leftrightarrow': '⇔',
  '\\uparrow': '↑', '\\downarrow': '↓', '\\updownarrow': '↕',
  '\\Uparrow': '⇑', '\\Downarrow': '⇓',
  '\\geq': '≥', '\\leq': '≤', '\\neq': '≠',
  '\\approx': '≈', '\\pm': '±', '\\times': '×',
  '\\div': '÷', '\\infty': '∞', '\\sum': '∑',
  '\\prod': '∏', '\\sqrt': '√', '\\alpha': 'α',
  '\\beta': 'β', '\\gamma': 'γ', '\\delta': 'δ',
  '\\lambda': 'λ', '\\mu': 'μ', '\\pi': 'π',
  '\\sigma': 'σ', '\\omega': 'ω', '\\theta': 'θ',
  '\\cdot': '·', '\\dots': '…', '\\ldots': '…',
  '\\degree': '°', '\\checkmark': '✓', '\\star': '★',
  '\\triangle': '△', '\\bullet': '•', '\\circ': '○',
  '\\sim': '∼', '\\cong': '≅', '\\propto': '∝',
  '\\in': '∈', '\\notin': '∉', '\\subset': '⊂',
  '\\supset': '⊃', '\\cup': '∪', '\\cap': '∩',
  '\\forall': '∀', '\\exists': '∃', '\\nabla': '∇',
  '\\partial': '∂', '\\emptyset': '∅',
};
function cleanLatex(text) {
  // First: expand $...$ blocks (may contain multiple commands + text)
  text = text.replace(/\$([^$]+)\$/g, (_, inner) =>
    inner.replace(/\\([a-zA-Z]+)/g, (m, cmd) =>
      _latexMap['\\' + cmd] || cmd
    )
  );
  // Then: standalone \cmd not inside $...$
  text = text.replace(/\\([a-zA-Z]+)/g, (m, cmd) =>
    _latexMap['\\' + cmd] || m
  );
  return text;
}

// Configure marked to open links in new tab
const _markedRenderer = new marked.Renderer();
_markedRenderer.link = function (href, title, text) {
  // marked v5+ passes an object; v4 passes positional args
  if (typeof href === 'object') { title = href.title; text = href.text; href = href.href; }
  const t = title ? ` title="${esc(title)}"` : '';
  return `<a href="${esc(href)}"${t} target="_blank" rel="noopener noreferrer">${text}</a>`;
};

function md(text) {
  try { return marked.parse(cleanLatex(text), { breaks: true, gfm: true, renderer: _markedRenderer }); }
  catch { return esc(text).replace(/\n/g, '<br>'); }
}

// ── Tab switching ────────────────────────────────────────────────────────────
function initialTabFromLocation() {
  if (window.location.hash === '#sitrep') return 'sitrep';
  return 'crisis-map';
}
window.initialTabFromLocation = initialTabFromLocation;

function toggleSidebarNav() {
  const nav = document.getElementById('sidebar-nav');
  const main = document.querySelector('.main');
  if (nav) {
    nav.classList.toggle('collapsed');
    if (nav.classList.contains('collapsed')) {
      document.body.classList.add('sidebar-collapsed');
      if (main) main.style.marginLeft = '72px';
    } else {
      document.body.classList.remove('sidebar-collapsed');
      if (main) main.style.marginLeft = '';
    }
    if (currentTab === 'crisis-map') scheduleWorldMapResize();
  }
}

function resetMapScrollPosition() {
  const main = document.querySelector('.main');
  const mapPanel = document.getElementById('panel-crisis-map');
  const mapWrap = document.getElementById('dash-map-wrap');
  // Reset both the SPA panel and the document: mobile browsers can retain a
  // page scroll when the map tab is re-entered from another panel.
  window.scrollTo({ top: 0, left: 0, behavior: 'auto' });
  document.documentElement.scrollTop = 0;
  document.body.scrollTop = 0;
  [main, mapPanel, mapWrap].forEach((element) => {
    if (element) element.scrollTo({ top: 0, left: 0, behavior: 'auto' });
  });
  // Recalculate Leaflet after the tab becomes visible without changing the
  // user's intentional map center or zoom.
  if (leafletMap) {
    requestAnimationFrame(() => {
      leafletMap.invalidateSize({ animate: false, pan: false });
    });
  }
}

let lastPublicTab = 'crisis-map';

function switchTab(name) {
  // Freemium preview: gated tabs require auth — Database and Admin stay
  // locked behind the login panel; Map, Chat (3-msg preview), SITREP
  // and Bulletin are open to anonymous visitors.
  const tok = window.getIdToken ? window.getIdToken() : '';
  const isAuthed = !!tok;
  const GATED_TABS = ['db', 'admin'];
  if (!GATED_TABS.includes(name)) {
    lastPublicTab = name;
  }
  if (!isAuthed && GATED_TABS.includes(name)) {
    if (window.showLoginPanel) {
      window.showLoginPanel(name);
    }
    // NOTE: deliberately NO return — the tab switch continues below so the
    // gated panel becomes visible behind the locked login overlay.
  } else if (window.hideOverlay) {
    window.hideOverlay(false);
  }

  // Track virtual SPA navigation after analytics consent.
  try {
    if (window.sightlineTrack) {
      window.sightlineTrack('tab_view', { tab_name: name, page_path: window.location.pathname });
    }
  } catch (e) { /* Measurement must never break navigation. */ }

  const previousTab = currentTab;
  currentTab = name;
  // Leaving the map must not leave a half-open country card (with its own
  // scroll offset) waiting when the user comes back.
  if (previousTab === 'crisis-map' && name !== 'crisis-map') {
    if (typeof window.saveWorldMapView === 'function') window.saveWorldMapView();
    if (typeof closeCrisisPanel === 'function') closeCrisisPanel();
  }
  const allTabs = TAB_NAMES;
  const sidebar = document.getElementById('sidebar-nav');
  const main = document.querySelector('.main');
  const hamburger = document.getElementById('hamburger-btn');

  // SITREP generation is premium/admin only; free users and guests browse
  // published SITREPs and see a warm email-to-enable notice instead of the form.
  const role = window.__userRole || 'free';
  const isPremium = role === 'premium' || role === 'admin';
  const sitrepFormBar = document.getElementById('sitrep-form-bar');
  const sitrepPremiumNotice = document.getElementById('sitrep-premium-notice');
  if (sitrepFormBar) {
    sitrepFormBar.style.display = isPremium ? '' : 'none';
  }
  if (sitrepPremiumNotice) {
    sitrepPremiumNotice.style.display = isPremium ? 'none' : '';
  }
  const sitrepRangeHint = document.getElementById('date-range-hint');
  if (sitrepRangeHint && !isPremium && name === 'sitrep') sitrepRangeHint.style.display = 'none';

  allTabs.forEach(t => {
    const panel = document.getElementById('panel-' + t);
    const tab = document.getElementById('tab-' + t);
    if (panel) panel.classList.toggle('active', t === name);
    if (tab) tab.classList.toggle('active', t === name);
  });

  // Sync mobile bottom tab bar
  document.querySelectorAll('.mobile-tab').forEach(btn => {
    const tabName = btn.dataset.tab === 'home' ? 'crisis-map' : btn.dataset.tab;
    btn.classList.toggle('active', tabName === name);
  });

  if (name === 'crisis-map') {
    if (sidebar) sidebar.classList.remove('hidden');
    document.body.classList.remove('sidebar-hidden');
    if (sidebar && sidebar.classList.contains('collapsed')) {
      if (main) main.style.marginLeft = '72px';
    } else {
      if (main) main.style.marginLeft = '';
    }
    if (hamburger) hamburger.style.display = '';
  } else {
    if (sidebar) sidebar.classList.remove('hidden');
    document.body.classList.remove('sidebar-hidden');
    if (sidebar && sidebar.classList.contains('collapsed')) {
      if (main) main.style.marginLeft = '72px';
    } else {
      if (main) main.style.marginLeft = '';
    }
    if (hamburger) hamburger.style.display = '';
    if (name === 'db') reloadReports();
    if (name === 'sitrep') { loadSitrepReportsList(); loadCountryDropdown(); }
    if (name === 'admin') {
      loadAdminUsers();
      // Load analytics too (charts render lazily once section is shown)
      loadAnalytics();
    }
  }

  if (name === 'crisis-map') {
    resetMapScrollPosition();
    // Build and measure Leaflet only after its panel is visible.
    initWorldMap();
    // The panel may have been 0×0 while another tab was active; restore the
    // user's last view after Leaflet recalculates its size.
    setTimeout(() => {
      if (typeof window.restoreWorldMapView === 'function') window.restoreWorldMapView();
    }, 120);
    loadDashboard();
  }

  // Banner belongs to Chat only; close it when moving to any other panel.
  if (name !== 'agent' && typeof hideGuestLimitBanner === 'function') {
    hideGuestLimitBanner();
  }

  // If guest re-enters Chat with 0 messages left and already has a conversation
  // loaded (or non-welcome view without an inline card), surface a clear nudge.
  if (name === 'agent' && window.__guestPreview && window.__guestPreview.guest) {
    const remaining = Number(window.__guestPreview.remaining);
    const hasInline = !!document.querySelector('#chat-messages .guest-continue');
    const inWelcome = !!document.querySelector('#panel-agent .chat-main.welcome-mode');
    if (remaining <= 0 && !hasInline && !inWelcome && typeof showGuestLimitBanner === 'function') {
      showGuestLimitBanner('limit');
    }
  }
}

window.onAuthOverlayDismissed = () => {
  const tok = window.getIdToken ? window.getIdToken() : '';
  if (!tok && (currentTab === 'db' || currentTab === 'admin')) {
    switchTab(lastPublicTab || 'crisis-map');
  }
};

// ═══════════════════════════════════════════════════════════════════════════
// INIT
// ═══════════════════════════════════════════════════════════════════════════

// ═════════════════════════════════════════════════════════════════════════
// PDF UPLOAD MODAL (admin-only, on Database tab)
// ═════════════════════════════════════════════════════════════════════════

function showUploadModal() {
  document.getElementById('upload-modal').classList.add('open');
}
function hideUploadModal() {
  document.getElementById('upload-modal').classList.remove('open');
}

function tagAdd(field) {
  const inp = document.getElementById(`up-${field}-input`);
  const val = inp.value.trim();
  if (!val) return;
  if (!_tags[field].includes(val)) {
    _tags[field].push(val);
    tagRender(field);
  }
  inp.value = '';
  inp.focus();
}

function tagRemove(field, idx) {
  _tags[field].splice(idx, 1);
  tagRender(field);
}

function tagRender(field) {
  const box = document.getElementById(`up-${field}-tags`);
  box.innerHTML = _tags[field].map((v, i) =>
    `<span class="tag-chip">${escHtml(v)}<button type="button" data-action="tag-remove" data-field="${field}" data-idx="${i}">×</button></span>`
  ).join('');
}

function tagReset() {
  _tags.country = [];
  _tags.theme = [];
  tagRender('country');
  tagRender('theme');
}

function clearUploadForm() {
  document.getElementById('upload-form').reset();
  tagReset();
}

function submitUpload(e) {
  e.preventDefault();
  if (!_tags.country.length) {
    toast('Please add at least one country tag.', 'warning');
    return false;
  }
  const fd = new FormData();
  fd.append('title', document.getElementById('up-title').value.trim());
  fd.append('source', document.getElementById('up-source').value.trim());
  fd.append('format', document.getElementById('up-format').value.trim());
  fd.append('language', document.getElementById('up-language').value);
  fd.append('date', document.getElementById('up-date').value);
  fd.append('country', JSON.stringify(_tags.country));
  fd.append('theme', JSON.stringify(_tags.theme));
  const pdfFile = document.getElementById('up-pdf').files[0];
  if (!pdfFile) { toast('Please select a PDF file.', 'warning'); return false; }
  fd.append('pdf', pdfFile);

  const btn = document.getElementById('up-submit-btn');
  btn.disabled = true;
  toast('Uploading and ingesting…', 'info');

  api('/api/ingest/upload', { method: 'POST', body: fd })
    .then(r => r.json())
    .then(data => {
      btn.disabled = false;
      if (data.error) { toast(data.error, 'error'); return; }
      toast(`✓ Ingested as ${data.tr_id} — ${data.pdf_pages} page(s), ${data.chunks_added} chunks added.`, 'success', 5000);
      clearUploadForm();
      hideUploadModal();
      if (currentTab === 'db') reloadReports();
    })
    .catch(err => {
      btn.disabled = false;
      toast('Error: ' + err.message, 'error');
    });
  return false;
}

// Show/hide upload button based on admin status
function updateUploadBtnVisibility() {
  const btn = document.getElementById('btn-upload-pdf');
  if (btn) btn.style.display = (window.__userRole === 'admin') ? '' : 'none';
}

// ═════════════════════════════════════════════════════════════════════════
// GUEST CHAT PREVIEW
// ═════════════════════════════════════════════════════════════════════════

function updateGuestPreviewUI(data) {
  window.__guestPreview = data || null;
  const bar = document.getElementById('guest-preview-bar');
  const statusEl = document.getElementById('guest-preview-status');
  const topPill = document.getElementById('guest-topbar-pill');
  const topSignin = document.getElementById('guest-topbar-signin');
  const input = document.getElementById('chat-input');
  const isGuest = !!(data && (data.guest === true || (data.guest !== false && 'remaining' in data)));
  document.body.classList.toggle('guest-mode', isGuest);
  if (topPill) topPill.hidden = !isGuest;
  if (topSignin) topSignin.hidden = !isGuest;
  if (bar) bar.hidden = !isGuest;

  const chatDiv = document.getElementById('chat-messages');
  const chatMain = chatDiv ? chatDiv.closest('.chat-main') : null;

  if (!isGuest) {
    if (typeof hideGuestLimitBanner === 'function') hideGuestLimitBanner();
    if (bar) bar.classList.remove('is-exhausted');
    if (chatDiv) {
      chatDiv.querySelectorAll('.guest-continue').forEach((n) => n.remove());
      if (chatMain && chatMain.classList.contains('welcome-mode') &&
          !chatDiv.querySelector('.msg.user') && typeof window.getWelcomeHTML === 'function') {
        chatDiv.innerHTML = window.getWelcomeHTML();
      }
    }
    if (input) {
      input.disabled = false;
      input.placeholder = 'Message Sightline...';
    }
    return;
  }

  const limit = Number(data.limit ?? 3);
  const remaining = Math.max(0, Number(data.remaining ?? 0));
  const exhausted = remaining <= 0;

  if (bar) bar.classList.toggle('is-exhausted', exhausted);
  if (statusEl) {
    if (exhausted) {
      statusEl.innerHTML = `Free preview complete (<strong>${limit}/${limit}</strong> used) · Sign in free to continue`;
    } else if (remaining === 1) {
      statusEl.innerHTML = `Last free preview message (<strong>1</strong> of ${limit} left)`;
    } else {
      statusEl.innerHTML = `Free preview · <strong id="guest-preview-remaining">${remaining}</strong> of ${limit} messages left`;
    }
  }

  // Keep the welcome screen synced with guest quota (trial cards vs completed state).
  if (chatDiv && chatMain && chatMain.classList.contains('welcome-mode') &&
      !chatDiv.querySelector('.msg.user') && typeof window.getWelcomeHTML === 'function') {
    chatDiv.innerHTML = window.getWelcomeHTML();
  }

  if (input) {
    input.disabled = exhausted;
    input.placeholder = exhausted
      ? 'Sign in with Google to continue…'
      : 'Ask a humanitarian question (free preview)…';
  }
}

async function initGuestPreview() {
  if (typeof getIdToken === 'function' && getIdToken()) {
    updateGuestPreviewUI({ guest: false });
    return;
  }
  try {
    const resp = await fetch('/api/agent/guest', { credentials: 'same-origin' });
    if (!resp.ok) return;
    updateGuestPreviewUI(await resp.json());
  } catch { /* guest preview is optional */ }
}

function showGuestLimitBanner(kind) {
  const el = document.getElementById('guest-limit-banner');
  if (!el) return;
  if (kind === 'truncated') {
    try {
      if (sessionStorage.getItem('sightline_guest_banner_dismissed') === '1') return;
    } catch { /* ignore */ }
  }
  const paused = kind === 'truncated';
  const kicker = document.getElementById('guest-limit-kicker');
  const title = document.getElementById('guest-limit-title');
  const copy = document.getElementById('guest-limit-copy');
  if (kicker) kicker.textContent = paused ? 'Preview answer shortened' : 'Free preview complete';
  if (title) title.textContent = paused ? 'Read the full answer with Google' : 'Sign in with Google to continue';
  if (copy) copy.textContent = paused
    ? 'Sign in free with Google to unlock full cited responses and save your conversation.'
    : 'Keep this conversation and unlock 20 daily full-length cited answers, chat history, and reports.';
  el.hidden = false;
  document.body.classList.add('guest-limit-open');
  requestAnimationFrame(() => el.classList.add('visible'));
}

function hideGuestLimitBanner() {
  const el = document.getElementById('guest-limit-banner');
  if (!el) return;
  el.classList.remove('visible');
  document.body.classList.remove('guest-limit-open');
  setTimeout(() => { el.hidden = true; }, 220);
}

window.showGuestLimitBanner = showGuestLimitBanner;
window.hideGuestLimitBanner = hideGuestLimitBanner;
window.updateGuestPreviewUI = updateGuestPreviewUI;

document.addEventListener('click', (event) => {
  const close = event.target.closest('#guest-limit-close');
  if (close) {
    hideGuestLimitBanner();
    try { sessionStorage.setItem('sightline_guest_banner_dismissed', '1'); } catch { /* ignore */ }
    return;
  }
  const googleBtn = event.target.closest('[data-action="google-signin"]');
  if (googleBtn) {
    event.preventDefault();
    hideGuestLimitBanner();
    if (typeof window.signInWithGoogle === 'function') {
      window.signInWithGoogle();
    } else if (typeof window.showLoginPanel === 'function') {
      window.showLoginPanel('chat');
    } else if (typeof window.toast === 'function') {
      window.toast('Sign-in is still loading or unavailable. Please refresh and try again.', 'warning');
    } else {
      console.warn('[auth] Sign-in is still loading or unavailable.');
    }
    return;
  }
  const signin = event.target.closest('[data-action="guest-signin"]');
  if (!signin) return;
  event.preventDefault();
  hideGuestLimitBanner();
  if (typeof window.showLoginPanel === 'function') {
    window.showLoginPanel('chat');
  } else if (typeof window.toast === 'function') {
    window.toast('Sign-in is still loading or unavailable. Please refresh and try again.', 'warning');
  } else {
    console.warn('[auth] Sign-in is still loading or unavailable.');
  }
});

// ═════════════════════════════════════════════════════════════════════════
// DOM INIT
// ═════════════════════════════════════════════════════════════════════════

// ═══════════════════════════════════════════════════════════════════════════
// FREEMIUM PREVIEW — login panel controls
// ═══════════════════════════════════════════════════════════════════════════

// Freemium preview: anonymous visitors read public content and can send a
// short guest chat preview; the login panel appears on Database/Admin or when
// the guest quota is exhausted.
document.addEventListener('DOMContentLoaded', () => {
  // Country-aware deep links keep public crisis-page visitors in context:
  // /app?country=Sudan#crisis-map focuses the map and opens the country card;
  // /app?country=Sudan#sitrep opens the matching report or prefills creation.
  const openFromHash = () => {
    if (typeof switchTab !== 'function') return;
    const hash = window.location.hash;
    const params = new URLSearchParams(window.location.search);
    const country = params.get('country')?.trim() || '';
    const report = params.get('report')?.trim() || '';
    if (hash === '#crisis-map') {
      window.__pendingMapCountry = country;
      switchTab('crisis-map');
      if (country && typeof window.focusMapCountry === 'function' && window.focusMapCountry(country)) {
        window.__pendingMapCountry = '';
      }
    } else if (hash === '#sitrep') {
      window.__pendingSitrepCountry = country;
      window.__pendingSitrepFile = report;
      switchTab('sitrep');
      if (report && typeof window.openSitrepFile === 'function' && window.openSitrepFile(report)) {
        window.__pendingSitrepFile = '';
        window.__pendingSitrepCountry = '';
      } else if (country && typeof window.openSitrepCountry === 'function' && window.openSitrepCountry(country)) {
        window.__pendingSitrepCountry = '';
      }
    }
  };
  openFromHash();
  window.addEventListener('hashchange', openFromHash);
  initGuestPreview();
});
// Register buttons inside crisis panel (delegated — works for dynamically added elements)
document.addEventListener('click', (e) => {
  const btn = e.target.closest('.preview-lock-btn');
  if (!btn) return;
  e.preventDefault();
  e.stopPropagation();
  if (window.showLoginPanel) {
    window.showLoginPanel('crisis');
  }
});

// ── Exports ─────────────────────────────────────────────────────────────────
// api/escHtml/toast/sanitizeHtml are in shared.js (loaded first).
// switchTab stays exported from here — it depends on app.js currentTab state.
window.switchTab = switchTab;
