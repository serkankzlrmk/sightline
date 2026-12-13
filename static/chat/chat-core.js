// ═══════════════════════════════════════════════════════════════
// chat.js — TAB 2: Agent Chat (multi-chat) — extracted from app.js
// Loaded via <script> tag after shared.js, before app.js
// ═══════════════════════════════════════════════════════════════

// ═══════════════════════════════════════════════════════════════════════════
// TAB 2 — AGENT CHAT (multi-chat)
// ═══════════════════════════════════════════════════════════════════════════

const QUICK_PROMPTS = [
  { label: "Latest Headlines", text: "What are the latest humanitarian headlines?", cat: "search" },
  { label: "Theme Filter", text: "Find health reports from WHO in the last month", cat: "search" },
  { label: "Disaster Tracker", text: "What ongoing disasters are there in Southeast Asia?", cat: "search" },
  { label: "Displacement Trends", text: "Summarize displacement trends in the Middle East", cat: "kb" },
];

const GUEST_PROMPTS = [
  {
    label: "Sudan snapshot",
    desc: "A cited one-paragraph situation overview",
    text: "Give me a short, cited humanitarian snapshot of Sudan.",
    icon: '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a15 15 0 0 1 0 18M12 3a15 15 0 0 0 0 18"/></svg>'
  },
  {
    label: "Latest reports",
    desc: "Three recent humanitarian headlines",
    text: "What are the latest humanitarian reports? Give me three headlines.",
    icon: '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 3h9l4 4v14H6z"/><path d="M15 3v5h4M9 12h7M9 16h7"/></svg>'
  },
  {
    label: "Displacement",
    desc: "A short trend summary in three bullets",
    text: "Summarize displacement trends in the Middle East in three bullets.",
    icon: '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 19V9M10 19V5M16 19v-7M22 19H2"/></svg>'
  },
];

const GOOGLE_ICON_SVG = '<svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true"><path fill="#4285F4" d="M22.56 12.25c0-.78-.07-1.53-.2-2.25H12v4.26h5.92a5.06 5.06 0 0 1-2.2 3.32v2.77h3.57c2.08-1.92 3.28-4.74 3.28-8.1z"/><path fill="#34A853" d="M12 23c2.97 0 5.46-.98 7.28-2.66l-3.57-2.77c-.98.66-2.23 1.06-3.71 1.06-2.86 0-5.29-1.93-6.16-4.53H2.18v2.84C3.99 20.53 7.7 23 12 23z"/><path fill="#FBBC05" d="M5.84 14.09c-.22-.66-.35-1.36-.35-2.09s.13-1.43.35-2.09V7.07H2.18C1.43 8.55 1 10.22 1 12s.43 3.45 1.18 4.93l2.85-2.22.81-.62z"/><path fill="#EA4335" d="M12 5.38c1.62 0 3.06.56 4.21 1.64l3.15-3.15C17.45 2.09 14.97 1 12 1 7.7 1 3.99 3.47 2.18 4.07v2.84l3.66 2.84c.87-2.6 3.3-4.53 6.16-4.53z"/></svg>';

function isGuestView() {
  if (window.__guestPreview && window.__guestPreview.guest) return true;
  return !(typeof getIdToken === 'function' && getIdToken());
}

function getGuestWelcomeHTML() {
  const gp = window.__guestPreview || {};
  const limit = Number(gp.limit ?? 3);
  const remaining = Math.max(0, Number(gp.remaining ?? limit));
  if (remaining <= 0) {
    return `<div class="chat-center">
  <div class="guest-welcome is-exhausted">
    <p class="guest-welcome-kicker">Free preview complete · ${limit}/${limit} used</p>
    <h2>Sign in with Google to keep asking</h2>
    <p class="guest-welcome-desc">Your free preview messages are used. Sign in free with Google in one click to unlock full-length cited answers, saved chat history, and report previews.</p>
    <div class="guest-welcome-perks">
      <span>20 free messages / day</span>
      <span>Full-length answers</span>
      <span>Saved chat history</span>
    </div>
    <div class="guest-welcome-cta-row">
      <button type="button" class="guest-google-btn" data-action="google-signin">${GOOGLE_ICON_SVG}<span>Continue with Google</span></button>
      <button type="button" class="guest-details-btn" data-action="guest-signin">What's included</button>
    </div>
  </div>
</div>`;
  }
  return `<div class="chat-center">
  <div class="guest-welcome">
    <p class="guest-welcome-kicker">Free preview · ${remaining} of ${limit} messages left</p>
    <h2>Try Sightline before signing in</h2>
    <p class="guest-welcome-desc">Ask up to ${limit} humanitarian questions for free — every answer cites real ReliefWeb, HDX, and UN sources.</p>
    <div class="guest-trial-grid">
      ${GUEST_PROMPTS.map(p => `<button type="button" class="guest-trial-card" data-action="quick-prompt" data-text="${esc(p.text.replace(/"/g, '&quot;'))}">
        <span class="guest-trial-icon">${p.icon}</span>
        <span class="guest-trial-copy"><strong>${esc(p.label)}</strong><small>${esc(p.desc)}</small></span>
        <span class="guest-trial-arrow" aria-hidden="true">→</span>
      </button>`).join('')}
    </div>
    <div class="guest-welcome-signin">
      <span>Want full-length cited answers, saved chats &amp; 20 daily messages?</span>
      <div class="guest-welcome-signin-actions">
        <button type="button" class="guest-google-btn guest-google-btn--sm" data-action="google-signin">${GOOGLE_ICON_SVG}<span>Sign in with Google</span></button>
        <button type="button" class="guest-details-btn" data-action="guest-signin">Details</button>
      </div>
    </div>
  </div>
</div>`;
}

function renderGuestContinueCard(kind, guestData) {
  if (!chatDiv) return;
  let center = chatDiv.querySelector('.chat-center');
  if (!center) {
    center = document.createElement('div');
    center.className = 'chat-center';
    chatDiv.appendChild(center);
  }
  chatDiv.querySelectorAll('.guest-continue').forEach(el => el.remove());
  const remaining = Math.max(0, Number((guestData && guestData.remaining) ?? 0));
  const limit = Number((guestData && guestData.limit) ?? 3);
  const isLimit = kind === 'limit' || remaining <= 0;
  const card = document.createElement('div');
  card.className = 'guest-continue' + (isLimit ? ' is-limit' : '');
  card.setAttribute('role', 'region');
  card.setAttribute('aria-label', isLimit ? 'Free preview complete' : 'Continue with Google');

  const kicker = isLimit
    ? `${limit} of ${limit} preview messages used`
    : 'Preview answer shortened';
  const title = isLimit
    ? 'Sign in with Google to continue this chat'
    : 'Read the full cited response with Google';
  const copy = isLimit
    ? 'Your conversation here stays with your account when you sign in. Free Google accounts unlock full answers, 20 daily messages, and saved chats.'
    : `Guest preview caps answer length (${remaining} preview ${remaining === 1 ? 'message' : 'messages'} left). Sign in free with Google to read complete answers and keep this thread.`;
  const secondary = isLimit
    ? '<button type="button" class="guest-details-btn" data-action="guest-signin">What\'s included</button>'
    : `<button type="button" class="guest-details-btn" data-action="dismiss-guest-continue">Continue preview (${remaining} left)</button>`;

  card.innerHTML = `
    <div class="guest-continue-kicker">${esc(kicker)}</div>
    <h4>${esc(title)}</h4>
    <p>${esc(copy)}</p>
    <div class="guest-continue-actions">
      <button type="button" class="guest-google-btn guest-google-btn--sm" data-action="google-signin">${GOOGLE_ICON_SVG}<span>Continue with Google</span></button>
      ${secondary}
    </div>`;
  center.appendChild(card);
  chatDiv.scrollTop = chatDiv.scrollHeight;
}

function getWelcomeHTML() {
  if (isGuestView()) return getGuestWelcomeHTML();
  return `<div class="chat-center">
  <div class="quick-prompts">
    <div class="quick-prompts-title">Try asking:</div>
    ${QUICK_PROMPTS.map(p => `<button class="quick-prompt-btn cat-${p.cat}" data-action="quick-prompt" data-text="${esc(p.text.replace(/"/g, '&quot;'))}">${p.label}</button>`).join('')}
  </div>
  <button class="welcome-history-btn" data-action="open-chat-history" title="Chat history">
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 8v4l3 3"/><circle cx="12" cy="12" r="10"/></svg>
    Chat history
  </button>
</div>`;
}


function addMsg(role, html, opts) {
  // Ensure chat-center container exists inside chat-messages
  let center = chatDiv.querySelector('.chat-center');
  if (!center) {
    center = document.createElement('div');
    center.className = 'chat-center';
    chatDiv.appendChild(center);
  }
  const wrap = document.createElement('div');
  wrap.className = 'msg ' + role;
  if (role === 'user') {
    wrap.innerHTML = `<div class="msg-body">${html}</div>`;
  } else {
    wrap.innerHTML = `
      <div class="msg-label">Sightline</div>
      <div class="msg-body">${html}</div>`;
    if (opts && opts.turnId) {
      attachChatFeedback(wrap, opts.turnId, opts.rating || 0);
    }
  }
  center.appendChild(wrap);
  chatDiv.scrollTop = chatDiv.scrollHeight;
  return wrap.querySelector('.msg-body');
}

// ── 👍/👎 user satisfaction (one vote per turn, toggles update) ──────────────
function attachChatFeedback(wrap, turnId, rating) {
  if (!wrap || !turnId) return;
  const old = wrap.querySelector('.msg-feedback');
  if (old) old.remove();
  const bar = document.createElement('div');
  bar.className = 'msg-feedback';
  bar.innerHTML = `
    <button class="fb-btn" data-action="chat-feedback" data-turn-id="${esc(turnId)}" data-rating="1" title="Helpful" aria-label="Helpful">👍</button>
    <button class="fb-btn" data-action="chat-feedback" data-turn-id="${esc(turnId)}" data-rating="-1" title="Not helpful" aria-label="Not helpful">👎</button>`;
  wrap.appendChild(bar);
  setChatFeedbackState(wrap, rating);
}

function setChatFeedbackState(wrap, rating) {
  if (!wrap) return;
  wrap.querySelectorAll('.fb-btn').forEach(btn => {
    btn.classList.toggle('active', Number(btn.dataset.rating) === Number(rating));
  });
}

async function submitChatFeedback(btn) {
  if (!btn) return;
  const turnId = btn.dataset.turnId;
  const rating = Number(btn.dataset.rating);
  const wrap = btn.closest('.msg');
  if (!turnId || (rating !== 1 && rating !== -1)) return;
  try {
    const resp = await api('/api/agent/feedback', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ turn_id: turnId, rating }),
    });
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      toast(err.error || 'Feedback could not be saved', 'error');
      return;
    }
    setChatFeedbackState(wrap, rating);
    toast(rating > 0 ? 'Thanks. Marked as helpful' : 'Thanks. Feedback saved', 'success', 2000);
  } catch {
    toast('Feedback could not be saved', 'error');
  }
}
window.submitChatFeedback = submitChatFeedback;

const _TOOL_ACRONYMS = {
  hdx: 'HDX',
  who: 'WHO',
  unhcr: 'UNHCR',
  acled: 'ACLED',
  gdacs: 'GDACS',
  giews: 'GIEWS',
  ipc: 'IPC',
  sql: 'SQL',
  kb: 'KB',
  mcp: 'MCP',
  api: 'API',
  id: 'ID',
  un: 'UN',
  reliefweb: 'ReliefWeb',
  worldbank: 'World Bank',
};

const _TOOL_SOURCE_PREFIXES = new Set([
  'hdx', 'reliefweb', 'acled', 'gdacs', 'worldbank', 'giews', 'unhcr', 'ipc', 'weather', 'news',
]);

function formatToolLabel(name) {
  const raw = String(name || '').trim();
  if (!raw) return 'Tool';
  const parts = raw.split(/[_-]+/).filter(Boolean);
  if (!parts.length) return raw;
  const firstLower = parts[0].toLowerCase();
  if (_TOOL_SOURCE_PREFIXES.has(firstLower) && parts.length > 1) {
    const prefix = _TOOL_ACRONYMS[firstLower] || (parts[0][0].toUpperCase() + parts[0].slice(1));
    let rest = parts.slice(1);
    if (rest.length > 1 && rest[0].toLowerCase() === 'get') {
      rest = rest.slice(1);
    }
    const formattedRest = rest.map((word, idx) => {
      const lower = word.toLowerCase();
      if (_TOOL_ACRONYMS[lower]) return _TOOL_ACRONYMS[lower];
      return idx === 0 ? (lower[0].toUpperCase() + lower.slice(1)) : lower;
    }).join(' ');
    return `${prefix} · ${formattedRest}`;
  }
  return parts.map((word, idx) => {
    const lower = word.toLowerCase();
    if (_TOOL_ACRONYMS[lower]) return _TOOL_ACRONYMS[lower];
    return idx === 0 ? (lower[0].toUpperCase() + lower.slice(1)) : lower;
  }).join(' ');
}

function formatToolDuration(ms) {
  const n = Number(ms);
  if (!Number.isFinite(n) || n <= 0) return '';
  if (n < 1000) return `${Math.round(n)}ms`;
  return `${(n / 1000).toFixed(1)}s`;
}

function ensureToolTrace() {
  let trace = chatState.currentToolTrace;
  if (trace && trace.parentNode) return trace;

  // Fallback for standalone calls outside sendMessage()
  if (!chatState.currentAiEl) {
    const existing = chatDiv.querySelector('.tool-trace.is-running');
    if (existing) {
      chatState.currentToolTrace = existing;
      return existing;
    }
  }

  trace = document.createElement('details');
  trace.className = 'tool-trace is-running';
  trace.open = true;
  trace.dataset.startedAt = String(Date.now());

  const summary = document.createElement('summary');
  summary.className = 'tool-trace-summary';

  const indicator = document.createElement('span');
  indicator.className = 'tool-trace-indicator';
  indicator.setAttribute('aria-hidden', 'true');

  const label = document.createElement('span');
  label.className = 'tool-trace-label';
  label.textContent = 'Gathering evidence…';

  const chevron = document.createElement('span');
  chevron.className = 'tool-trace-chevron';
  chevron.setAttribute('aria-hidden', 'true');
  chevron.textContent = '▸';

  summary.appendChild(indicator);
  summary.appendChild(label);
  summary.appendChild(chevron);

  const body = document.createElement('div');
  body.className = 'tool-trace-body';

  trace.appendChild(summary);
  trace.appendChild(body);

  if (chatState.currentAiEl && chatState.currentAiEl.parentNode) {
    const msgWrap = chatState.currentAiEl.parentNode;
    if (typeof msgWrap.insertBefore === 'function') {
      msgWrap.insertBefore(trace, chatState.currentAiEl);
    } else {
      msgWrap.appendChild(trace);
    }
  } else {
    let center = chatDiv.querySelector('.chat-center');
    if (!center) {
      center = document.createElement('div');
      center.className = 'chat-center';
      chatDiv.appendChild(center);
    }
    center.appendChild(trace);
  }

  chatState.currentToolTrace = trace;
  return trace;
}

function updateToolTraceSummary(trace, isFinal) {
  if (!trace) return;
  const label = trace.querySelector('.tool-trace-label');
  if (!label) return;
  const pendingRows = trace.querySelectorAll('.tool-ind.pending');
  const doneRows = trace.querySelectorAll('.tool-ind.done');
  const errorRows = trace.querySelectorAll('.tool-ind.error');
  const pendingCount = pendingRows.length;
  const doneCount = doneRows.length;
  const totalCount = pendingCount + doneCount;

  if (!isFinal) {
    if (pendingCount > 1) {
      label.textContent = `Running ${pendingCount} tools…`;
    } else if (pendingCount === 1 && doneCount === 0) {
      label.textContent = 'Gathering evidence…';
    } else if (pendingCount === 1) {
      label.textContent = `Gathering evidence (${totalCount} tools)…`;
    } else if (doneCount > 0) {
      label.textContent = 'Synthesizing answer…';
    } else {
      label.textContent = 'Gathering evidence…';
    }
    return;
  }

  let totalMs = 0;
  for (const row of doneRows) {
    const d = Number(row.dataset.durationMs);
    if (Number.isFinite(d) && d > 0) totalMs += d;
  }
  if (totalMs <= 0 && trace.dataset.startedAt) {
    const elapsed = Date.now() - Number(trace.dataset.startedAt);
    if (Number.isFinite(elapsed) && elapsed > 0) totalMs = elapsed;
  }

  const dur = formatToolDuration(totalMs);
  const countText = doneCount === 1 ? 'Checked 1 source' : `Used ${doneCount} tools`;
  const errText = errorRows.length > 0 ? ` · ${errorRows.length} failed` : '';
  const durText = dur ? ` · ${dur}` : '';
  label.textContent = `${countText}${errText}${durText}`;
  trace.classList.toggle('has-errors', errorRows.length > 0);
}

function finalizeToolTrace(trace) {
  const target = trace || chatState.currentToolTrace;
  if (!target) return;
  const hadPending = target.querySelectorAll('.tool-ind.pending').length > 0;
  target.querySelectorAll('.tool-ind.pending').forEach(e => e.remove());
  const remaining = target.querySelectorAll('.tool-ind.done');
  if (!remaining.length) {
    target.remove();
    if (chatState.currentToolTrace === target) chatState.currentToolTrace = null;
    return;
  }
  const alreadyDone = target.classList.contains('is-done') && !target.classList.contains('is-running');
  target.classList.remove('is-running');
  target.classList.add('is-done');
  if (!alreadyDone || hadPending) {
    target.open = false;
  }
  updateToolTraceSummary(target, true);
}

function addToolInd(name) {
  const trace = ensureToolTrace();
  if (trace.classList.contains('is-done')) {
    trace.classList.remove('is-done');
    trace.classList.add('is-running');
    trace.open = true;
  }
  const body = trace.querySelector('.tool-trace-body') || trace;
  const el = document.createElement('div');
  el.className = 'tool-ind pending';
  el.dataset.toolName = name;
  el.innerHTML = `<div class="spin"></div><span class="tool-ind-label"><strong class="tool-ind-name">${esc(formatToolLabel(name))}</strong><span class="tool-ind-state">running…</span></span>`;
  body.appendChild(el);
  updateToolTraceSummary(trace, false);
  chatDiv.scrollTop = chatDiv.scrollHeight;
  return el;
}

function finalizeToolInd(name, data) {
  const scope = chatState.currentToolTrace || chatDiv;
  const inds = scope.querySelectorAll('.tool-ind.pending');
  for (const ind of inds) {
    if (ind.dataset.toolName !== name) continue;
    ind.classList.remove('pending');
    ind.classList.add('done');
    const isErr = !!(data && data.status === 'error');
    if (isErr) ind.classList.add('error');
    if (data && data.duration_ms != null) {
      ind.dataset.durationMs = String(data.duration_ms);
    }
    const label = ind.querySelector('.tool-ind-label');
    const spin = ind.querySelector('.spin');
    if (spin) spin.remove();
    const summary = (data && data.summary) || '';
    const dur = formatToolDuration(data && data.duration_ms);
    const mark = isErr ? '✗' : '✓';
    if (label) {
      label.innerHTML = `<span class="tool-status" aria-hidden="true">${mark}</span><strong class="tool-ind-name">${esc(formatToolLabel(name))}</strong>${summary ? `<span class="tool-summary">${esc(summary)}</span>` : ''}${dur ? `<span class="tool-dur">${esc(dur)}</span>` : ''}`;
    }
    const trace = ind.closest('.tool-trace') || chatState.currentToolTrace;
    if (trace) updateToolTraceSummary(trace, false);
    return;
  }
}

function clearToolInds() {
  chatDiv.querySelectorAll('.tool-ind.pending').forEach(e => e.remove());
  if (chatState.currentToolTrace) {
    finalizeToolTrace(chatState.currentToolTrace);
  } else {
    chatDiv.querySelectorAll('.tool-trace.is-running').forEach(t => finalizeToolTrace(t));
  }
}

function fmtTokens(n) {
  n = n || 0;
  if (n >= 1000) return (n / 1000).toFixed(1) + 'K';
  return String(n);
}

function renderTeleFooter(meta) {
  if (!meta) return '';
  const parts = [];
  if (meta.latency_ms) parts.push((meta.latency_ms / 1000).toFixed(1) + 's');
  if (meta.iterations) parts.push(meta.iterations + ' iter');
  if (meta.tools && meta.tools.length) parts.push(meta.tools.length + ' tools');
  if (meta.model) parts.push(esc(meta.model));
  if (meta.usage && (meta.usage.in || meta.usage.out)) {
    parts.push(fmtTokens(meta.usage.in) + ' in / ' + fmtTokens(meta.usage.out) + ' out');
  }
  if (meta.cost != null) parts.push('$' + meta.cost.toFixed(4));
  if (!parts.length) return '';
  return `<div class="tele-footer">${parts.join(' · ')}</div>`;
}

// ── Sidebar toggle ───────────────────
function toggleChatSidebar() {
  const sb = document.getElementById('chat-sidebar');
  const ov = document.getElementById('chat-sidebar-overlay');
  const open = sb.classList.toggle('open');
  ov.classList.toggle('open', open);
}

function updateChatPlaceholder(text) {
  const inp = document.getElementById('chat-input');
  if (inp) inp.placeholder = text;
}

function promptGuestLimitAction() {
  const inline = chatDiv && chatDiv.querySelector('.guest-continue, .guest-welcome.is-exhausted');
  if (inline) {
    inline.scrollIntoView({ behavior: 'smooth', block: 'center' });
    inline.classList.remove('is-pulse');
    void inline.offsetWidth;
    inline.classList.add('is-pulse');
    return;
  }
  if (typeof window.showGuestLimitBanner === 'function') window.showGuestLimitBanner('limit');
}

function sendQuickPrompt(text) {
  if (isGuestView() && window.__guestPreview && Number(window.__guestPreview.remaining ?? 0) <= 0) {
    promptGuestLimitAction();
    return;
  }
  const rl = window.__rateLimit;
  const role = window.__userRole || 'free';
  if (rl && rl.remaining <= 0 && role !== 'admin') {
    toast(`You've reached today's free limit — email us at ${ADMIN_EMAIL} to request free premium access and share your feedback.`, 'warning');
    return;
  }
  chatInput.value = text;
  sendMessage();
}

async function sendMessage() {
  if (chatState.isStreaming) return;
  if (isGuestView() && window.__guestPreview && Number(window.__guestPreview.remaining ?? 0) <= 0) {
    promptGuestLimitAction();
    return;
  }
  // Exit welcome mode — animate input bar sliding down
  const chatMain = chatDiv ? chatDiv.closest('.chat-main') : null;
  if (chatMain && chatMain.classList.contains('welcome-mode')) {
    const footer = chatMain.querySelector('.chat-footer');
    if (footer) {
      footer.style.animation = 'slideDownReturn .3s ease forwards';
      await new Promise(r => setTimeout(r, 280));
    }
    chatMain.classList.remove('welcome-mode');
    if (footer) footer.style.animation = '';
    chatDiv.innerHTML = '';
  }
  // Block sending when rate limit is exhausted
  const rl = window.__rateLimit;
  const role = window.__userRole || "free";
  if (rl && rl.remaining <= 0 && role !== "admin") {
    // Show inline message instead of toast, input is already locked
    return;
  }
  const text = chatInput.value.trim();
  if (!text) return;

  chatInput.value = '';
  chatInput.style.height = 'auto';
  addMsg('user', esc(text));

  chatState.isStreaming = true;
  resetObsTrace();
  sendBtn.disabled = true;
  sendBtn.innerHTML = '<div class="spin spin-lg"></div>';
  busyDot.classList.add('visible');

  chatState.currentAiEl = addMsg('assistant',
    '<div class="typing-dots"><span></span><span></span><span></span></div>');
  chatState.currentAiText = '';
  chatState.currentToolTrace = null;

  try {
    const body = { message: text, model: chatState.selectedModel, mode: chatState.mode };
    if (chatState.attachment) {
      body.attachment = chatState.attachment;
      chatState.attachment = null;
    }

    const resp = await api('/api/agent/chat', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });

    let parsedErr = null;
    if (resp.status === 401) {
      try { parsedErr = await resp.json(); } catch { /* ignore */ }
      if (parsedErr && parsedErr.login_required) {
        const gData = parsedErr.guest || { guest: true, remaining: 0, limit: 3 };
        if (window.updateGuestPreviewUI) window.updateGuestPreviewUI(gData);
        if (chatState.currentAiEl) {
          const msgWrap = chatState.currentAiEl.closest('.msg');
          if (msgWrap) msgWrap.remove();
        }
        renderGuestContinueCard('limit', gData);
        if (window.showGuestLimitBanner) window.showGuestLimitBanner('limit');
        return;
      }
    }

    if (resp.status === 429) {
      let isDailyLimit = false;
      try {
        const errData = await resp.json();
        if (errData.remaining === 0) {
          isDailyLimit = true;
          const rawEmail = String(errData.contact_email || ADMIN_EMAIL || 'support@sightlinehumanitarian.com').trim();
          const contactEmail = /^[^\s@<>"]+@[^\s@<>"]+\.[^\s@<>"]+$/.test(rawEmail)
            ? rawEmail
            : 'support@sightlinehumanitarian.com';
          const mailtoHref = `mailto:${contactEmail}?subject=Sightline%20Premium%20Access%20%26%20Feedback`;
          const usedNum = Number.isFinite(Number(errData.used)) ? Number(errData.used) : 0;
          const limitNum = Number.isFinite(Number(errData.limit)) ? Number(errData.limit) : 0;
          const countSuffix = limitNum > 0 ? ` (${usedNum}/${limitNum})` : '';
          chatState.currentAiEl.innerHTML =
            `<div class="rate-limit-msg">` +
              `<div class="rate-limit-msg-title">You\u2019ve reached today\u2019s free limit${esc(countSuffix)}</div>` +
              `<div class="rate-limit-msg-body">We\u2019d love to see you use Sightline even more! Email us at ` +
                `<a href="${esc(mailtoHref)}">${esc(contactEmail)}</a> ` +
                `to request free premium access and share your feedback.` +
              `</div>` +
            `</div>`;
          updateChatRateUI(errData);
        } else {
          chatState.currentAiEl.innerHTML = '<span class="msg-warn">Agent is busy, please wait.</span>';
          toast('Agent is busy, please try again in a moment', 'warning');
        }
      } catch {
        chatState.currentAiEl.innerHTML = '<span class="msg-warn">Agent is busy, please wait.</span>';
      }
      // Show a retry button only for transient busy 429s, not exhausted daily quota
      if (text && !isDailyLimit) {
        const retryEl = document.createElement('button');
        retryEl.className = 'btn btn-sm btn-retry';
        retryEl.textContent = 'Retry';
        retryEl.onclick = () => {
          retryEl.remove();
          chatInput.value = text;
          sendMessage();
        };
        chatState.currentAiEl.appendChild(retryEl);
      }
      return;
    }

    if (!resp.ok) {
      let errMsg = (parsedErr && parsedErr.error) || `Request failed (HTTP ${resp.status}). Please try again.`;
      if (!parsedErr) {
        try {
          const errData = await resp.json();
          if (errData && errData.error) errMsg = errData.error;
        } catch { /* ignore */ }
      }
      if (chatState.currentAiEl) {
        chatState.currentAiEl.innerHTML = `<span class="msg-error">${esc(errMsg)}</span>`;
        if (text) {
          const retryEl = document.createElement('button');
          retryEl.className = 'btn btn-sm btn-retry';
          retryEl.textContent = 'Retry';
          retryEl.onclick = () => {
            retryEl.remove();
            chatInput.value = text;
            sendMessage();
          };
          chatState.currentAiEl.appendChild(retryEl);
        }
      }
      clearToolInds();
      if (typeof obsTraceError === 'function') obsTraceError(errMsg);
      return;
    }

    const reader = resp.body.getReader();
    const dec = new TextDecoder();
    let buf = '';
    let receivedTerminal = false;

    const processSseLine = (line) => {
      if (!line.startsWith('data: ')) return;
      let evt;
      try { evt = JSON.parse(line.slice(6)); } catch { return; }

      if (evt.type === 'token') {
        if (!chatState.currentAiText) {
          chatState.currentAiEl.innerHTML = '';
          if (chatState.currentToolTrace && chatState.currentToolTrace.classList.contains('is-running') &&
              chatState.currentToolTrace.querySelectorAll('.tool-ind.pending').length === 0) {
            finalizeToolTrace(chatState.currentToolTrace);
          }
        }
        chatState.currentAiText += evt.text;
        chatState.currentAiEl.innerHTML = sanitizeHtml(md(chatState.currentAiText));
        chatDiv.scrollTop = chatDiv.scrollHeight;
      } else if (evt.type === 'llm') {
        addObsLlm(evt.iteration);
      } else if (evt.type === 'llm_done') {
        finalizeObsLlm(evt.iteration, evt);
      } else if (evt.type === 'tool_start') {
        if (!chatState.currentAiText) chatState.currentAiEl.innerHTML = '';
        addToolInd(evt.name);
        addObsStep(evt.name);
      } else if (evt.type === 'tool_done') {
        finalizeToolInd(evt.name, evt);
        finalizeObsStep(evt.name, evt);
      } else if (evt.type === 'error') {
        receivedTerminal = true;
        const errCode = evt.code ? ` (${esc(evt.code)})` : '';
        chatState.currentAiEl.innerHTML = `<span class="msg-error">Error: ${esc(evt.text)}${errCode}</span>`;
        // BYOK errors carry a fix-it action: open the AI Key modal
        if (evt.open_byok && typeof byokModal === 'function') {
          const action = document.createElement('button');
          action.type = 'button';
          action.className = 'msg-error-action';
          action.textContent = 'Open AI Key settings';
          action.addEventListener('click', () => byokModal(true));
          chatState.currentAiEl.appendChild(action);
        }
        clearToolInds();
        if (typeof obsTraceError === 'function') obsTraceError(evt.text);
      } else if (evt.type === 'done') {
        receivedTerminal = true;
        // Drop any tool indicator that never got a matching tool_done and collapse the trace
        chatDiv.querySelectorAll('.tool-ind.pending').forEach(e => e.remove());
        if (chatState.currentToolTrace) {
          finalizeToolTrace(chatState.currentToolTrace);
        }
        if (!chatState.currentAiText) chatState.currentAiEl.innerHTML = '<span class="msg-placeholder">…</span>';
        const footer = renderTeleFooter(evt);
        if (footer) chatState.currentAiEl.insertAdjacentHTML('beforeend', footer);
        // 👍/👎 on the just-finished answer (turn_id comes from the SSE done event)
        if (evt.turn_id && chatState.currentAiEl) {
          attachChatFeedback(chatState.currentAiEl.closest('.msg'), evt.turn_id, 0);
        }
        if (evt.guest) {
          if (window.updateGuestPreviewUI) window.updateGuestPreviewUI(evt.guest);
          if (Number(evt.guest.remaining) <= 0) {
            renderGuestContinueCard('limit', evt.guest);
          } else if (evt.guest.truncated) {
            renderGuestContinueCard('truncated', evt.guest);
          }
        }
        renderObsFooter(evt);
        refreshObsTotals();
        if (typeof getIdToken === 'function' && getIdToken() && typeof checkAdminStatus === 'function') {
          checkAdminStatus();
        }
      }
    };

    while (true) {
      const { done, value } = await reader.read();
      if (done) {
        buf += dec.decode();
        break;
      }
      buf += dec.decode(value, { stream: true });
      const lines = buf.split('\n');
      buf = lines.pop();

      for (const line of lines) {
        processSseLine(line);
      }
    }

    if (buf.trim()) {
      for (const line of buf.split('\n')) {
        processSseLine(line);
      }
    }

    if (!receivedTerminal) {
      clearToolInds();
      const interruptedMsg = 'Stream interrupted before the answer finished. Please try again.';
      if (typeof obsTraceError === 'function') obsTraceError(interruptedMsg);
      if (!chatState.currentAiText && chatState.currentAiEl) {
        chatState.currentAiEl.innerHTML = `<span class="msg-error">${interruptedMsg}</span>`;
        if (text) {
          const retryEl = document.createElement('button');
          retryEl.className = 'btn btn-sm btn-retry';
          retryEl.textContent = 'Retry';
          retryEl.onclick = () => {
            retryEl.remove();
            chatInput.value = text;
            sendMessage();
          };
          chatState.currentAiEl.appendChild(retryEl);
        }
      }
    }
  } catch (err) {
    if (chatState.currentAiEl) {
      chatState.currentAiEl.innerHTML = `<span class="msg-error">Connection error: ${esc(err.message)}</span>`;
    }
    clearToolInds();
    if (typeof obsTraceError === 'function') obsTraceError(err.message);
  } finally {
    clearToolInds();
    chatState.isStreaming = false;
    sendBtn.disabled = false;
    sendBtn.innerHTML = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><path d="M22 2L11 13"/><path d="M22 2L15 22 11 13 2 9l20-7z"/></svg>';
    busyDot.classList.remove('visible');
    chatState.currentAiEl = null;
    chatState.currentToolTrace = null;
    chatDiv.scrollTop = chatDiv.scrollHeight;
    if (typeof getIdToken === 'function' && getIdToken()) {
      // Only update sidebar for signed-in users — guests have no server chat list.
      loadChatSidebar();
      setTimeout(() => loadChatList(), 3000);
    }
  }
}

function updateChatRateUI(rateData) {
  if (!rateData) return;
  window.__rateLimit = rateData;
  if (typeof updateRateLimitUI === 'function') updateRateLimitUI();
  lockChatInput();
}

function lockChatInput() {
  const rl = window.__rateLimit;
  const role = window.__userRole || "free";
  if (role === "admin" || !rl || rl.remaining > 0) {
    chatInput.disabled = false;
    chatInput.placeholder = 'Message Sightline...';
    document.querySelectorAll('.quick-prompt-btn').forEach(b => b.disabled = false);
    return;
  }
  // Rate limit exhausted — lock input
  chatInput.disabled = true;
  chatInput.placeholder = `Daily limit reached — email ${ADMIN_EMAIL} for free premium access`;
  document.querySelectorAll('.quick-prompt-btn').forEach(b => b.disabled = true);
}

// Allow the guest-status bootstrap to refresh the fallback welcome screen.
window.getWelcomeHTML = getWelcomeHTML;
window.renderGuestContinueCard = renderGuestContinueCard;
