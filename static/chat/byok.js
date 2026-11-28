// ═══════════════════════════════════════════════════════════════════════════
// byok.js — Bring Your Own Key UI (BYOK roadmap Faz 1)
//
// Lets a signed-in user connect a personal LLM API key (OpenRouter / OpenAI /
// Gemini). While connected:
//   - every chat turn runs on the user's key (server-side, see agent_bp.py)
//   - premium models unlock (their key, their cost)
//   - the model menu filters to what their provider can serve
//
// All key material lives in <input type="password"> and goes straight to
// POST /api/credentials; the API only ever returns provider + last4.
// ═══════════════════════════════════════════════════════════════════════════

window.__byok = null;            // { provider, key_last4 } | null once loaded
let __byokLoaded = false;        // status fetched at least once
let __byokProviders = {};        // { openrouter: {label}, ... } from the API

const BYOK_ERR_TEXT = {
  invalid_key: 'The provider rejected this key — check it and try again.',
  rate_limited: 'The provider is rate-limiting validation right now. Try again in a minute.',
  network_error: 'Could not reach the provider. Try again shortly.',
  unsupported_provider: 'Unsupported provider.',
  not_signed_in: 'Please sign in first — guest chat runs on the Sightline account.',
};

// ── Status load ─────────────────────────────────────────────────────────────

async function loadByokStatus() {
  try {
    const res = await api('/api/credentials');
    if (!res.ok) { setByok(null); return; }
    const data = await res.json();
    __byokProviders = data.providers || {};
    __byokLoaded = true;
    setByok(data.credential || null);
  } catch (e) {
    setByok(null);
  }
}

function setByok(cred) {
  window.__byok = cred;
  updateByokMenuUi();
  applyByokCatalog();
}

// ── Model menu UI ───────────────────────────────────────────────────────────

function updateByokMenuUi() {
  const desc = document.getElementById('byok-status-desc');
  const btn = document.getElementById('byok-manage-btn');
  const cred = window.__byok;
  if (desc) {
    desc.textContent = cred
      ? 'Your key: ' + byokProviderLabel(cred.provider) + ' ···' + (cred.key_last4 || '')
      : 'Use your own AI key — unlimited chat, all models unlocked';
  }
  if (btn) btn.textContent = cred ? 'Manage' : 'Connect';
}

function byokProviderLabel(provider) {
  const spec = __byokProviders[provider];
  return (spec && spec.label) || provider;
}

function byokPremiumAllowed() {
  const role = window.__userRole || 'free';
  return role === 'premium' || role === 'admin' || !!window.__byok;
}

// Re-apply catalog availability: hide menu options the active credential (or
// the server catalog) cannot serve, unlock premium when BYOK is connected.
async function applyByokCatalog() {
  const menu = document.getElementById('model-menu');
  if (!menu) return;
  let data = null;
  try {
    const res = await api('/api/agent/api/chat/models');
    if (res.ok) data = await res.json();
  } catch (e) { /* keep current menu */ }
  if (!data) return;

  const allowed = new Set([].concat(Object.keys(data.models || {}), Object.keys(data.custom || {})));
  const premiumOk = byokPremiumAllowed();

  // Chat model options (flash / deep_think / vision / ...)
  menu.querySelectorAll('.model-option').forEach((opt) => {
    const key = opt.dataset.model;
    if (!key) return;
    opt.style.display = allowed.has(key) ? '' : 'none';
    const cfg = (typeof CHAT_MODELS !== 'undefined' && CHAT_MODELS[key]) || {};
    const isPremium = !!cfg.premium;
    if (isPremium) {
      if (premiumOk) { opt.classList.remove('locked'); opt.classList.add('byok-unlocked'); }
      else if (!window.__byok) { opt.classList.add('locked'); opt.classList.remove('byok-unlocked'); }
    }
  });

  // Custom (OpenRouter extras) select — server already filtered it by provider
  const customSelect = document.getElementById('custom-model-select');
  const customWrap = document.getElementById('model-custom');
  if (customSelect) {
    const opts = Object.keys(data.custom || {})
      .map((k) => '<option value="' + esc(k) + '">' + esc(data.custom[k].name) + '</option>')
      .join('');
    const current = customSelect.value;
    customSelect.innerHTML = '<option value="">Select model...</option>' + opts;
    if (current && data.custom && data.custom[current]) customSelect.value = current;
    const lockCustom = !premiumOk;
    customSelect.disabled = lockCustom;
    if (customWrap) customWrap.classList.toggle('locked', lockCustom);
  }

  // If the selected model is no longer usable (the provider can't serve it,
  // or a premium pick left over after disconnecting the key), fall back to
  // the first still-usable option so the label never lies about the model.
  if (typeof chatState !== 'undefined' && chatState.selectedModel) {
    const sel = chatState.selectedModel;
    const cfg = (data.models && data.models[sel]) || (data.custom && data.custom[sel]);
    const stillUsable = allowed.has(sel) && cfg && cfg.allowed !== false;
    if (!stillUsable) {
      const flashEl = document.querySelector('.model-option[data-model="flash"]');
      const flashUsable =
        allowed.has('flash') && (!data.models || !data.models.flash || data.models.flash.allowed !== false);
      const target = flashUsable
        ? flashEl
        : Array.from(menu.querySelectorAll('.model-option')).find((o) => o.style.display !== 'none');
      if (target) target.click();
    }
  }
}

// ── Modal ───────────────────────────────────────────────────────────────────

function byokModal(open) {
  const overlay = document.getElementById('byok-modal');
  if (!overlay) return;
  if (open) {
    // Populate providers + reflect current connection
    const sel = document.getElementById('byok-provider');
    if (sel) {
      const keys = Object.keys(__byokProviders);
      sel.innerHTML = keys.length
        ? keys.map((k) => '<option value="' + esc(k) + '">' + esc(byokProviderLabel(k)) + '</option>').join('')
        : '<option value="openrouter">OpenRouter</option>';
      if (window.__byok) sel.value = window.__byok.provider;
    }
    const cred = window.__byok;
    const current = document.getElementById('byok-current');
    if (current) {
      current.hidden = !cred;
      if (cred) {
        document.getElementById('byok-current-provider').textContent = byokProviderLabel(cred.provider);
        document.getElementById('byok-current-last4').textContent = cred.key_last4 || '';
      }
    }
    const keyInput = document.getElementById('byok-key');
    if (keyInput) keyInput.value = '';
    byokShowError('');
    overlay.classList.add('open');
  } else {
    overlay.classList.remove('open');
  }
}

function byokShowError(msg) {
  const el = document.getElementById('byok-error');
  if (!el) return;
  el.textContent = msg || '';
  el.hidden = !msg;
}

async function byokSave() {
  const providerSel = document.getElementById('byok-provider');
  const keyInput = document.getElementById('byok-key');
  const saveBtn = document.getElementById('byok-save-btn');
  if (!providerSel || !keyInput) return;
  const provider = providerSel.value;
  const key = keyInput.value.trim();
  if (!provider || !key) { byokShowError('Pick a provider and paste your API key.'); return; }

  if (saveBtn) { saveBtn.disabled = true; saveBtn.textContent = 'Validating…'; }
  try {
    const res = await api('/api/credentials', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ provider, api_key: key }),
    });
    if (res.status === 201) {
      keyInput.value = '';
      await loadByokStatus();
      byokModal(false);
      toast('AI key connected — chat now runs on your account', 'success');
    } else if (res.status === 401) {
      byokShowError(BYOK_ERR_TEXT.not_signed_in);
    } else {
      let code = '';
      try { code = (await res.json()).code || ''; } catch (e) { /* ignore */ }
      byokShowError(BYOK_ERR_TEXT[code] || ('Could not save the key (HTTP ' + res.status + ').'));
    }
  } catch (e) {
    byokShowError('Network error — please try again.');
  } finally {
    if (saveBtn) { saveBtn.disabled = false; saveBtn.textContent = 'Validate & save'; }
  }
}

async function byokDisconnect() {
  try {
    await api('/api/credentials', { method: 'DELETE' });
    await loadByokStatus();
    byokModal(false);
    toast('AI key disconnected — chat back on the Sightline account', 'info');
  } catch (e) {
    byokShowError('Could not disconnect — please try again.');
  }
}

// ── Event wiring (deferred scripts run after DOM parse) ─────────────────────

(function initByokUi() {
  const manageBtn = document.getElementById('byok-manage-btn');
  if (manageBtn) manageBtn.addEventListener('click', (e) => { e.stopPropagation(); byokModal(true); });

  const closeBtn = document.getElementById('byok-modal-close-btn');
  if (closeBtn) closeBtn.addEventListener('click', () => byokModal(false));
  const cancelBtn = document.getElementById('byok-cancel-btn');
  if (cancelBtn) cancelBtn.addEventListener('click', () => byokModal(false));
  const saveBtn = document.getElementById('byok-save-btn');
  if (saveBtn) saveBtn.addEventListener('click', byokSave);
  const disconnectBtn = document.getElementById('byok-disconnect-btn');
  if (disconnectBtn) disconnectBtn.addEventListener('click', byokDisconnect);

  const overlay = document.getElementById('byok-modal');
  if (overlay) overlay.addEventListener('click', (e) => { if (e.target === overlay) byokModal(false); });

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') byokModal(false);
  });

  // Load status whenever auth resolves (sign-in AND sign-out both re-fire)
  window.addEventListener('auth-ready', () => { loadByokStatus(); });
  window.addEventListener('preview-ready', () => { loadByokStatus(); });
  updateByokMenuUi();
})();
