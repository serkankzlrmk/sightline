// ═══════════════════════════════════════════════════════════════
// admin.js — Admin Panel (role management, analytics) — extracted from app.js
// Loaded via <script> tag after shared.js, before app.js
// ═══════════════════════════════════════════════════════════════

// ═════════════════════════════════════════════════════════════════════════
// ADMIN PANEL — User role management
// ═════════════════════════════════════════════════════════════════════════

async function loadAdminUsers() {
  const tbody = document.getElementById('admin-user-tbody');
  if (!tbody) return;
  const tok = window.getIdToken ? window.getIdToken() : '';
  if (!tok) { tbody.innerHTML = '<tr><td colspan="4">Not authenticated</td></tr>'; return; }
  try {
    const resp = await fetch('/api/admin/users', { headers: { 'Authorization': 'Bearer ' + tok } });
    if (!resp.ok) { tbody.innerHTML = '<tr><td colspan="4">Failed to load users</td></tr>'; return; }
    const data = await resp.json();
    const users = data.users || [];
    if (!users.length) { tbody.innerHTML = '<tr><td colspan="4">No users found</td></tr>'; return; }
    tbody.innerHTML = users.map(u => {
      const roleClass = u.role === 'admin' ? 'role-admin' : u.role === 'premium' ? 'role-premium' : 'role-free';
      return `<tr>
        <td>${esc(u.email || u.uid)}</td>
        <td>${esc(u.displayName || '…')}</td>
        <td><span class="admin-role-badge ${roleClass}">${u.role}</span></td>
        <td class="admin-actions">
          ${u.role !== 'free' ? `<button class="btn btn-xs" data-action="set-role" data-uid="${esc(u.uid)}" data-role="free">Free</button>` : ''}
          ${u.role !== 'premium' ? `<button class="btn btn-xs btn-premium" data-action="set-role" data-uid="${esc(u.uid)}" data-role="premium">Premium</button>` : ''}
          ${u.role !== 'admin' ? `<button class="btn btn-xs btn-admin" data-action="set-role" data-uid="${esc(u.uid)}" data-role="admin">Admin</button>` : ''}
        </td>
      </tr>`;
    }).join('');
  } catch {
    tbody.innerHTML = '<tr><td colspan="4">Error loading users</td></tr>';
  }
}

async function setUserRole(uid, role) {
  const tok = window.getIdToken ? window.getIdToken() : '';
  if (!tok) return;
  if (!confirm(`Set role to "${role}" for user ${uid.substring(0, 8)}...?`)) return;
  try {
    const resp = await fetch(`/api/admin/users/${uid}/role`, {
      method: 'PUT',
      headers: { 'Authorization': 'Bearer ' + tok, 'Content-Type': 'application/json' },
      body: JSON.stringify({ role }),
    });
    if (!resp.ok) { const err = await resp.json(); toast(err.error || 'Failed', 'error'); return; }
    toast(`Role set to ${role}`, 'success');
    loadAdminUsers();
  } catch {
    toast('Failed to set role', 'error');
  }
}
window.loadAdminUsers = loadAdminUsers;
window.setUserRole = setUserRole;

// ─────────────────────────────────────────────────────────────────────────────
// ADMIN PANEL — MCP servers (dynamic registry: status + hot reload)
// ─────────────────────────────────────────────────────────────────────────────

async function loadAdminMcp() {
  const statusEl = document.getElementById('admin-mcp-status');
  const tbody = document.getElementById('admin-mcp-tbody');
  const reloadBtn = document.getElementById('admin-mcp-reload-btn');
  if (!statusEl || !tbody) return;
  try {
    const resp = await api('/api/admin/mcp/status');
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    statusEl.textContent =
      `${data.servers.length} server(s): ${data.servers.join(', ')} · ` +
      `${data.tool_count} tool(s) loaded · ` +
      (data.ready ? 'ready' : 'loading…');
    const tools = data.tools || [];
    tbody.innerHTML = tools.length
      ? tools.map(t => `<tr>
          <td>${esc(t.name)}</td>
          <td><span class="admin-role-badge role-free">${esc(t.server)}</span></td>
        </tr>`).join('')
      : '<tr><td colspan="2" class="admin-loading">No MCP tools loaded</td></tr>';
  } catch {
    statusEl.textContent = 'Failed to load MCP status';
    tbody.innerHTML = '<tr><td colspan="2" class="admin-loading">Unavailable</td></tr>';
  }
  if (reloadBtn && !reloadBtn.dataset.bound) {
    reloadBtn.dataset.bound = '1';
    reloadBtn.addEventListener('click', reloadAdminMcp);
  }
}

async function reloadAdminMcp() {
  const statusEl = document.getElementById('admin-mcp-status');
  const reloadBtn = document.getElementById('admin-mcp-reload-btn');
  if (!reloadBtn) return;
  if (!confirm('Reload MCP servers from the current configuration?')) return;
  reloadBtn.disabled = true;
  try {
    // wait up to 60s so the response carries the agent tool-registry diff
    const resp = await api('/api/admin/mcp/reload?wait=60', { method: 'POST' });
    const data = await resp.json().catch(() => ({}));
    if (resp.status === 202 && data.status === 'reload_timeout') {
      toast('Reload still running — status will update shortly', 'info');
    } else if (!resp.ok) {
      throw new Error(`HTTP ${resp.status}`);
    } else if (data.status === 'reload_complete') {
      const d = data.diff || {};
      toast(`MCP reloaded (+${d.added || 0} / -${d.removed || 0} tools)`, 'success');
    } else {
      toast('MCP reload started', 'info');
    }
    await loadAdminMcp();
  } catch {
    toast('MCP reload failed', 'error');
  } finally {
    reloadBtn.disabled = false;
  }
}
window.loadAdminMcp = loadAdminMcp;
window.reloadAdminMcp = reloadAdminMcp;

// ─────────────────────────────────────────────────────────────────────────────
// ANALYTICS DASHBOARD
// ─────────────────────────────────────────────────────────────────────────────

async function loadAnalytics() {
  const tok = window.getIdToken ? window.getIdToken() : '';
  if (!tok) return;
  loadIngestStatus();
  loadSearchConsole();
  loadAcquisitionLeads();
  loadGrowthFunnel();
  try {
    const resp = await fetch('/api/admin/analytics', {
      headers: { 'Authorization': 'Bearer ' + tok }
    });
    if (!resp.ok) throw new Error('Failed to load analytics');
    const data = await resp.json();

    // KPI Cards
    const kpiContainer = document.getElementById('analytics-kpi-cards');
    if (kpiContainer) {
      kpiContainer.innerHTML = [
        { label: 'Total Users', value: data.users.total, icon: '👥' },
        { label: 'DAU (24h)', value: data.users.dau, icon: '🔥' },
        { label: 'WAU (7d)', value: data.users.wau, icon: '📅' },
        { label: 'New This Week', value: data.users.new_this_week, icon: '✨' },
      ].map(k => `
        <div class="kpi-card">
          <div class="kpi-value">${k.value}</div>
          <div class="kpi-label">${k.icon} ${k.label}</div>
        </div>
      `).join('');
    }

    // DAU Trend Chart
    renderLineChart('chart-dau', data.dau_trend.map(d => d.day).reverse(),
      data.dau_trend.map(d => d.users).reverse(), 'DAU');

    // Event Timeline Chart
    renderBarChart('chart-events', data.events.timeline.map(d => d.day).reverse(),
      data.events.timeline.map(d => d.count).reverse(), 'Events');

    // Top Events Chart
    renderDoughnutChart('chart-top-events',
      data.events.top_events.map(e => e.event),
      data.events.top_events.map(e => e.count));

    // SITREP Runs Chart
    renderBarChart('chart-sitrep',
      data.sitrep_runs.map(s => s.country),
      data.sitrep_runs.map(s => s.count), 'Runs');

    // Recent Users Table
    const tbody = document.querySelector('#analytics-recent-users tbody');
    if (tbody) {
      tbody.innerHTML = data.recent_users.map(u => {
        const roleClass = u.role === 'admin' ? 'role-admin' : u.role === 'premium' ? 'role-premium' : 'role-free';
        return `<tr>
          <td>${esc(u.email || '…')}</td>
          <td><span class="admin-role-badge ${roleClass}">${u.role}</span></td>
          <td>${u.created_at ? new Date(u.created_at * 1000).toLocaleDateString() : '…'}</td>
          <td>${u.last_seen ? new Date(u.last_seen * 1000).toLocaleDateString() : '…'}</td>
        </tr>`;
      }).join('');
    }
  } catch (e) {
    console.error('Analytics load error:', e);
  }
}
window.loadAnalytics = loadAnalytics;

async function loadIngestStatus() {
  const container = document.getElementById('ingest-status-cards');
  const tok = window.getIdToken ? window.getIdToken() : '';
  if (!container || !tok) return;
  try {
    const resp = await fetch('/api/ingest/status', {
      headers: { 'Authorization': 'Bearer ' + tok }
    });
    if (!resp.ok) throw new Error('Failed to load ingest status');
    const data = await resp.json();
    const database = data.database || {};
    const lastRun = data.last_run || {};
    const age = database.age_days == null ? 'Unknown' : `${database.age_days}d`;
    container.innerHTML = [
      { label: 'Source freshness', value: database.status || 'unknown' },
      { label: 'Coverage through', value: database.latest_report_date || '…' },
      { label: 'Source lag', value: age },
      { label: 'Reports available', value: database.report_count || 0 },
      { label: 'Last ingest run', value: lastRun.status || 'unknown' },
      { label: 'Ingest target', value: lastRun.target_date || '…' },
    ].map(item => `
      <div class="kpi-card">
        <div class="kpi-value">${esc(item.value)}</div>
        <div class="kpi-label">${esc(item.label)}</div>
      </div>
    `).join('');
  } catch (error) {
    console.error('Ingest status load error:', error);
    container.innerHTML = '<div class="kpi-card"><div class="kpi-value">Unavailable</div><div class="kpi-label">Data pipeline</div></div>';
  }
}
window.loadIngestStatus = loadIngestStatus;





document.addEventListener('click', (event) => {
});

async function loadGrowthFunnel() {
  const cards = document.getElementById('growth-funnel-cards');
  const tok = window.getIdToken ? window.getIdToken() : '';
  if (!cards || !tok) return;
  try {
    const resp = await fetch('/api/admin/growth/funnel?days=30', {
      headers: { 'Authorization': 'Bearer ' + tok }
    });
    if (!resp.ok) throw new Error('Failed to load growth funnel');
    const data = await resp.json();
    cards.innerHTML = [
      { label: 'Demo views', value: data.demo_views || 0 },
      { label: 'Leads', value: data.leads || 0 },
      { label: 'Guest messages', value: data.guest_messages || 0 },
      { label: 'Lead conversion', value: `${data.conversion_pct || 0}%` },
    ].map(item => `
      <div class="kpi-card">
        <div class="kpi-value">${esc(item.value)}</div>
        <div class="kpi-label">${esc(item.label)}</div>
      </div>
    `).join('');
  } catch (error) {
    console.error('Growth funnel load error:', error);
    cards.innerHTML = '<div class="kpi-card"><div class="kpi-value">Unavailable</div><div class="kpi-label">Growth funnel</div></div>';
  }
}

async function exportLeads() {
  const tok = window.getIdToken ? window.getIdToken() : '';
  if (!tok) return;
  try {
    const resp = await fetch('/api/admin/growth/leads.csv', {
      headers: { 'Authorization': 'Bearer ' + tok }
    });
    if (!resp.ok) throw new Error('Export failed');
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = 'sightline-leads.csv';
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  } catch (error) {
    console.error('Lead export error:', error);
    if (typeof toast === 'function') toast('Lead export failed', 'error');
  }
}

document.addEventListener('click', (event) => {
  if (event.target.closest('#export-leads-btn')) exportLeads();
});

async function loadAcquisitionLeads() {
  const cards = document.getElementById('lead-kpi-cards');
  const body = document.querySelector('#lead-table tbody');
  const tok = window.getIdToken ? window.getIdToken() : '';
  if (!cards || !body || !tok) return;
  try {
    const resp = await fetch('/api/admin/growth/leads', {
      headers: { 'Authorization': 'Bearer ' + tok }
    });
    if (!resp.ok) throw new Error('Failed to load leads');
    const data = await resp.json();
    const list = data.leads || [];
    cards.innerHTML = [
      { label: 'Total leads', value: data.count || 0 },
      { label: 'Shown', value: list.length },
      { label: 'Latest source', value: list[0] ? (list[0].source || 'site') : '…' },
    ].map(item => `
      <div class="kpi-card">
        <div class="kpi-value">${esc(item.value)}</div>
        <div class="kpi-label">${esc(item.label)}</div>
      </div>
    `).join('');
    if (!list.length) {
      body.innerHTML = '<tr><td colspan="4">No leads yet</td></tr>';
      return;
    }
    body.innerHTML = list.map(lead => `
      <tr>
        <td>${esc(lead.email || '')}</td>
        <td>${esc(lead.organization || '…')}</td>
        <td>${esc(lead.source || '…')}</td>
        <td>${esc(new Date((lead.created_at || 0) * 1000).toLocaleDateString())}</td>
      </tr>
    `).join('');
  } catch (error) {
    console.error('Lead load error:', error);
    cards.innerHTML = '<div class="kpi-card"><div class="kpi-value">Unavailable</div><div class="kpi-label">Acquisition leads</div></div>';
  }
}

async function loadSearchConsole() {
  const cards = document.getElementById('gsc-kpi-cards');
  const queryBody = document.querySelector('#gsc-query-table tbody');
  const pageBody = document.querySelector('#gsc-page-table tbody');
  const tok = window.getIdToken ? window.getIdToken() : '';
  if (!cards || !queryBody || !pageBody || !tok) return;
  try {
    const resp = await fetch('/api/admin/growth/search-console', {
      headers: { 'Authorization': 'Bearer ' + tok }
    });
    if (!resp.ok) throw new Error('Failed to load Search Console data');
    const data = await resp.json();
    const snapshot = data.snapshot;
    if (!snapshot) {
      const label = data.configured ? 'Awaiting first sync' : 'Integration disabled';
      cards.innerHTML = `<div class="kpi-card"><div class="kpi-value">${esc(data.status || 'unavailable')}</div><div class="kpi-label">${label}</div></div>`;
      return;
    }

    const integer = new Intl.NumberFormat(undefined, { maximumFractionDigits: 0 });
    const decimal = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 });
    cards.innerHTML = [
      { label: 'Organic clicks', value: integer.format(snapshot.clicks || 0) },
      { label: 'Search impressions', value: integer.format(snapshot.impressions || 0) },
      { label: 'Search CTR', value: `${decimal.format((snapshot.ctr || 0) * 100)}%` },
      { label: 'Average position', value: decimal.format(snapshot.position || 0) },
      { label: 'Coverage start', value: snapshot.start_date || '…' },
      { label: 'Coverage end', value: snapshot.end_date || '…' },
    ].map(item => `
      <div class="kpi-card">
        <div class="kpi-value">${esc(item.value)}</div>
        <div class="kpi-label">${esc(item.label)}</div>
      </div>
    `).join('');

    queryBody.innerHTML = (data.top_queries || []).map(item => `<tr>
      <td>${esc(item.value)}</td>
      <td>${integer.format(item.clicks || 0)}</td>
      <td>${integer.format(item.impressions || 0)}</td>
      <td>${decimal.format(item.position || 0)}</td>
    </tr>`).join('') || '<tr><td colspan="4">No query data in this period</td></tr>';

    pageBody.innerHTML = (data.top_pages || []).map(item => `<tr>
      <td>${esc(item.value)}</td>
      <td>${integer.format(item.clicks || 0)}</td>
      <td>${integer.format(item.impressions || 0)}</td>
      <td>${decimal.format((item.ctr || 0) * 100)}%</td>
    </tr>`).join('') || '<tr><td colspan="4">No page data in this period</td></tr>';
  } catch (error) {
    console.error('Search Console load error:', error);
    cards.innerHTML = '<div class="kpi-card"><div class="kpi-value">Unavailable</div><div class="kpi-label">Search Console</div></div>';
  }
}
window.loadSearchConsole = loadSearchConsole;

// ─────────────────────────────────────────────────────────────────────────────
// OBSERVABILITY DASHBOARD (LLM/RAG telemetry — obs.db)
// ─────────────────────────────────────────────────────────────────────────────

function _obsPct(value) {
  return `${(Number(value || 0) * 100).toFixed(1)}%`;
}

function _obsFmtTime(epochSeconds) {
  if (!epochSeconds) return '…';
  try {
    return new Date(epochSeconds * 1000).toLocaleString();
  } catch {
    return '…';
  }
}

function renderObsKpis(summary) {
  const el = document.getElementById('obs-kpi-cards');
  if (!el) return;
  const items = [
    { label: 'Turns (7d)', value: summary.turns ?? 0 },
    { label: 'Error rate', value: _obsPct(summary.error_rate) },
    { label: 'P95 latency', value: `${summary.latency_p95_ms ?? 0} ms` },
    { label: 'Cost (7d)', value: `$${Number(summary.cost || 0).toFixed(4)}` },
    { label: 'Tool calls', value: summary.tool_calls ?? 0 },
    { label: 'Tool errors', value: summary.tool_errors ?? 0 },
    { label: 'Citation rate', value: _obsPct(summary.citation_rate) },
    { label: 'No-answer rate', value: _obsPct(summary.no_answer_rate) },
  ];
  el.innerHTML = items.map(item => `
    <div class="kpi-card">
      <div class="kpi-value">${esc(String(item.value))}</div>
      <div class="kpi-label">${esc(item.label)}</div>
    </div>
  `).join('');
}

function renderObsHealth(health, summary) {
  const el = document.getElementById('obs-health-line');
  if (!el) return;
  const mcp = health.mcp || {};
  const mcpText = mcp.ready ? `MCP ready · ${mcp.tool_count || 0} tools` : 'MCP not ready yet';
  el.textContent = `Telemetry DB: ${health.db_path || '…'} · ${summary.turns || 0} turns stored · ${mcpText}`;
}

function renderObsTools(tools) {
  const tbody = document.querySelector('#obs-tool-table tbody');
  if (!tbody) return;
  if (!tools.length) {
    tbody.innerHTML = '<tr><td colspan="6">No tool calls recorded yet</td></tr>';
    return;
  }
  tbody.innerHTML = tools.slice(0, 40).map(t => `<tr>
    <td>${esc(t.tool)}</td>
    <td>${esc(t.group || '…')}${t.server && t.server !== 'native' ? ` / ${esc(t.server)}` : ''}</td>
    <td>${t.calls}</td>
    <td>${_obsPct(t.error_rate)}</td>
    <td>${t.p95_ms}</td>
    <td>${t.avg_result_chars}</td>
  </tr>`).join('');
}

function renderObsModels(models) {
  const tbody = document.querySelector('#obs-model-table tbody');
  if (!tbody) return;
  if (!models.length) {
    tbody.innerHTML = '<tr><td colspan="7">No turns recorded yet</td></tr>';
    return;
  }
  tbody.innerHTML = models.map(m => `<tr>
    <td>${esc(m.model_key)}<br><span class="admin-hint">${esc(m.model_id || '')}</span></td>
    <td>${m.turns}</td>
    <td>${_obsPct(m.share)}</td>
    <td>${m.p95_ms}</td>
    <td>$${Number(m.cost || 0).toFixed(4)}</td>
    <td>${_obsPct(m.citation_rate)}</td>
    <td>${_obsPct(m.error_rate)}</td>
  </tr>`).join('');
}

function renderObsTurns(turns) {
  const tbody = document.querySelector('#obs-turn-table tbody');
  if (!tbody) return;
  if (!turns.length) {
    tbody.innerHTML = '<tr><td colspan="7">No turns recorded yet</td></tr>';
    return;
  }
  tbody.innerHTML = turns.map(t => `<tr>
    <td>${esc(_obsFmtTime(t.started_at))}</td>
    <td>${esc(t.model_key || '…')}</td>
    <td><span class="obs-status obs-status-${esc(t.status)}">${esc(t.status)}</span></td>
    <td>${t.latency_ms || 0} ms</td>
    <td>${t.tools_count || 0}</td>
    <td>${t.citations || 0}</td>
    <td>$${Number(t.cost || 0).toFixed(4)}</td>
  </tr>`).join('');
}

function renderObsCalibration(data) {
  const el = document.getElementById('obs-calibration-line');
  if (!el) return;
  const latest = data && data.latest;
  const labels = (data && data.human_labeled_turns) || 0;
  if (!latest) {
    el.textContent = `Judge-human calibration: not run yet (${labels} human-labeled turns). Use scripts/calibrate_judge.py.`;
    return;
  }
  el.textContent = `Judge-human calibration: QWK ${Number(latest.qwk || 0).toFixed(3)} `
    + `· Spearman ${Number(latest.spearman || 0).toFixed(3)} · MAE ${Number(latest.mae || 0).toFixed(2)} `
    + `· n=${latest.n} · judge ${latest.judge_model || '…'}`;
}

function renderObsEval(data) {
  const cards = document.getElementById('obs-eval-kpis');
  const tbody = document.querySelector('#obs-eval-table tbody');
  if (!cards || !tbody) return;
  const summary = (data && data.summary) || {};
  const fb = (data && data.feedback) || {};
  const items = [
    { label: 'Avg judge score', value: summary.avg != null ? `${summary.avg}/5` : '…' },
    { label: 'Scored turns', value: summary.count || 0 },
    { label: 'Low scores (<3)', value: summary.low_count || 0 },
    { label: 'Low-score rate', value: _obsPct(summary.low_rate) },
    { label: '👍 votes', value: fb.up || 0 },
    { label: '👎 votes', value: fb.down || 0 },
    { label: 'Positive rate', value: _obsPct(fb.positive_rate) },
  ];
  cards.innerHTML = items.map(item => `
    <div class="kpi-card">
      <div class="kpi-value">${esc(String(item.value))}</div>
      <div class="kpi-label">${esc(item.label)}</div>
    </div>
  `).join('');

  const rows = (data && data.recent) || [];
  tbody.innerHTML = rows.length ? rows.map(r => `<tr>
    <td>${esc(_obsFmtTime(r.created_at))}</td>
    <td>${esc(r.judge_model || '…')}</td>
    <td>${Number(r.score || 0).toFixed(2)}</td>
    <td>${esc((r.issues || []).join('; ') || '…')}</td>
    <td><code>${esc(r.turn_id)}</code></td>
  </tr>`).join('') : '<tr><td colspan="5">No judged turns yet — run an evaluation.</td></tr>';
}

function renderObsRetrieval(retrieval) {
  const el = document.getElementById('obs-retrieval-line');
  if (!el) return;
  const latest = retrieval && retrieval.latest;
  if (!latest) {
    el.textContent = 'No retrieval runs yet. Run scripts/eval_retrieval.py --gold … --apply';
    return;
  }
  const pct = (v) => `${(Number(v || 0) * 100).toFixed(1)}%`;
  el.textContent = `Latest (${_obsFmtTime(latest.created_at)}): Recall@${latest.k} ${pct(latest.mean_recall)} · `
    + `Recall@${latest.stage1_k} ceiling ${pct(latest.mean_recall_stage1)} · `
    + `nDCG@${latest.k} ${pct(latest.mean_ndcg)} · MRR ${pct(latest.mean_mrr)} · ${latest.queries} queries`;
}

async function runObsEval() {
  const btn = document.getElementById('obs-eval-run-btn');
  const status = document.getElementById('obs-eval-status');
  const dry = document.getElementById('obs-eval-dry');
  const tok = window.getIdToken ? window.getIdToken() : '';
  if (!tok || !btn || !status) return;
  btn.disabled = true;
  status.className = 'running';
  status.textContent = 'Starting evaluation…';
  try {
    const resp = await fetch('/api/admin/obs/eval/run', {
      method: 'POST',
      headers: { Authorization: `Bearer ${tok}`, 'Content-Type': 'application/json' },
      body: JSON.stringify({ sample: 10, samples: 3, days: 30, apply: !(dry && dry.checked) }),
    });
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      throw new Error(err.error || `HTTP ${resp.status}`);
    }
    const { job_id: jobId } = await resp.json();
    status.textContent = 'Evaluation running (judge calls)…';
    const deadline = Date.now() + 10 * 60 * 1000;
    while (Date.now() < deadline) {
      await new Promise(resolve => setTimeout(resolve, 3000));
      const poll = await fetch(`/api/admin/obs/eval/run/status/${jobId}`, { headers: { Authorization: `Bearer ${tok}` } });
      if (!poll.ok) throw new Error(`status HTTP ${poll.status}`);
      const job = await poll.json();
      if (job.status === 'done') {
        const report = job.report || {};
        status.className = 'done';
        status.textContent = `Done: ${report.scored || 0}/${report.sampled || 0} scored · avg ${report.avg ?? '…'} · ${report.dry_run ? 'dry run' : 'saved'}`;
        break;
      }
      if (job.status === 'error') throw new Error(job.error || 'eval failed');
    }
    await loadObservability();
  } catch (err) {
    status.className = 'error';
    status.textContent = `Eval failed: ${err.message}`;
  } finally {
    btn.disabled = false;
  }
}

// ── Human calibration: rate judged answers one by one (blind) ───────────────
const obsCalState = { queue: [], index: 0, selected: 0 };

async function _obsAdminFetch(url, options) {
  const tok = window.getIdToken ? window.getIdToken() : '';
  const headers = Object.assign({ Authorization: `Bearer ${tok}` }, (options && options.headers) || {});
  const resp = await fetch(url, Object.assign({}, options, { headers }));
  if (!resp.ok) {
    let msg = `HTTP ${resp.status}`;
    try { const err = await resp.json(); msg = err.error || msg; } catch { /* ignore */ }
    throw new Error(msg);
  }
  return resp.json();
}

function _obsCalProgressText(progress) {
  if (!progress) return '';
  return `Judged: ${progress.judged || 0} · Labeled: ${progress.labeled || 0} · Remaining: ${progress.remaining || 0}`;
}

async function loadCalibrationQueue() {
  const progressEl = document.getElementById('obs-cal-progress');
  const resultEl = document.getElementById('obs-cal-result');
  const card = document.getElementById('obs-cal-card');
  if (resultEl) resultEl.textContent = 'Loading…';
  try {
    const data = await _obsAdminFetch('/api/admin/obs/calibration/queue?limit=10');
    obsCalState.queue = data.queue || [];
    obsCalState.index = 0;
    if (progressEl) progressEl.textContent = _obsCalProgressText(data.progress);
    if (!obsCalState.queue.length) {
      if (card) card.style.display = 'none';
      if (resultEl) resultEl.textContent = 'No unlabeled judged turns left. Run an evaluation first (or compute QWK).';
      return;
    }
    if (resultEl) resultEl.textContent = '';
    renderCalibrationCard();
  } catch (err) {
    if (resultEl) resultEl.textContent = `Queue error: ${err.message}`;
  }
}

function renderCalibrationCard() {
  const item = obsCalState.queue[obsCalState.index];
  const card = document.getElementById('obs-cal-card');
  if (!card) return;
  if (!item) {
    card.style.display = 'none';
    const resultEl = document.getElementById('obs-cal-result');
    if (resultEl) resultEl.textContent = 'Queue complete. Click "Compute QWK" to see agreement.';
    return;
  }
  card.style.display = '';
  obsCalState.selected = 0;
  const meta = document.getElementById('obs-cal-meta');
  const question = document.getElementById('obs-cal-question');
  const answer = document.getElementById('obs-cal-answer');
  const evidence = document.getElementById('obs-cal-evidence');
  const evidenceWrap = document.getElementById('obs-cal-evidence-wrap');
  const notes = document.getElementById('obs-cal-notes');
  const reveal = document.getElementById('obs-cal-reveal');
  if (meta) meta.textContent = `${obsCalState.index + 1}/${obsCalState.queue.length} · ${item.model_id || 'unknown model'} · turn ${item.turn_id}`;
  if (question) question.textContent = item.question || '';
  if (answer) answer.textContent = item.answer || '';
  if (evidence) evidence.textContent = item.evidence || '(no tool evidence stored for this turn)';
  if (evidenceWrap) evidenceWrap.open = false;
  if (notes) notes.value = '';
  if (reveal) { reveal.textContent = ''; reveal.className = 'admin-hint'; }
  const buttons = document.getElementById('obs-cal-buttons');
  if (buttons) {
    buttons.innerHTML = '';
    for (let score = 1; score <= 5; score++) {
      const btn = document.createElement('button');
      btn.className = 'btn btn-xs';
      btn.textContent = String(score);
      btn.title = `Rate ${score}/5`;
      btn.addEventListener('click', () => selectCalScore(score));
      buttons.appendChild(btn);
    }
  }
}

function selectCalScore(score) {
  obsCalState.selected = score;
  const buttons = document.getElementById('obs-cal-buttons');
  if (!buttons) return;
  buttons.querySelectorAll('button').forEach((btn, idx) => {
    btn.classList.toggle('active', idx + 1 === score);
  });
}

function nextCalibration() {
  obsCalState.index += 1;
  if (obsCalState.index >= obsCalState.queue.length) {
    renderCalibrationCard(); // hides card + completion message
    return;
  }
  renderCalibrationCard();
}

async function submitCalibration() {
  const item = obsCalState.queue[obsCalState.index];
  const reveal = document.getElementById('obs-cal-reveal');
  const notes = document.getElementById('obs-cal-notes');
  if (!item) return;
  if (!obsCalState.selected) {
    if (reveal) { reveal.className = 'admin-hint bad'; reveal.textContent = 'Pick 1–5 first.'; }
    return;
  }
  try {
    const data = await _obsAdminFetch('/api/admin/obs/calibration/label', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        turn_id: item.turn_id,
        score: obsCalState.selected,
        notes: notes ? notes.value : '',
      }),
    });
    if (reveal) {
      const sign = data.diff > 0 ? '+' : '';
      reveal.className = `admin-hint ${Math.abs(data.diff) >= 1 ? 'bad' : 'good'}`;
      reveal.textContent = `Judge: ${data.judge_score}/5 (${sign}${data.diff}) · ${data.judge_model}`;
    }
    const progressEl = document.getElementById('obs-cal-progress');
    if (progressEl) progressEl.textContent = _obsCalProgressText(data.progress);
    setTimeout(nextCalibration, 1400);
  } catch (err) {
    if (reveal) { reveal.className = 'admin-hint bad'; reveal.textContent = `Save failed: ${err.message}`; }
  }
}

async function computeCalibration() {
  const resultEl = document.getElementById('obs-cal-result');
  if (resultEl) resultEl.textContent = 'Computing…';
  try {
    const data = await _obsAdminFetch('/api/admin/obs/calibration/score', { method: 'POST' });
    const m = data.metrics || {};
    if (resultEl) {
      resultEl.textContent = `QWK ${Number(m.qwk || 0).toFixed(3)} · Spearman ${Number(m.spearman || 0).toFixed(3)} · MAE ${Number(m.mae || 0).toFixed(2)} · n=${m.n} · ${(m.interpretation || {}).verdict || ''}`;
    }
    const line = document.getElementById('obs-calibration-line');
    if (line) {
      line.textContent = `Judge-human calibration: QWK ${Number(m.qwk || 0).toFixed(3)} · Spearman ${Number(m.spearman || 0).toFixed(3)} · MAE ${Number(m.mae || 0).toFixed(2)} · n=${m.n} · judge ${data.judge_model || '…'}`;
    }
  } catch (err) {
    if (resultEl) resultEl.textContent = `Calibration error: ${err.message}`;
  }
}

function _bindObsCalibration() {
  const start = document.getElementById('obs-cal-start');
  if (start && !start.dataset.bound) {
    start.dataset.bound = '1';
    start.addEventListener('click', loadCalibrationQueue);
  }
  const scoreBtn = document.getElementById('obs-cal-score');
  if (scoreBtn && !scoreBtn.dataset.bound) {
    scoreBtn.dataset.bound = '1';
    scoreBtn.addEventListener('click', computeCalibration);
  }
  const submit = document.getElementById('obs-cal-submit');
  if (submit && !submit.dataset.bound) {
    submit.dataset.bound = '1';
    submit.addEventListener('click', submitCalibration);
  }
  const skip = document.getElementById('obs-cal-skip');
  if (skip && !skip.dataset.bound) {
    skip.dataset.bound = '1';
    skip.addEventListener('click', nextCalibration);
  }
}

// ── Retrieval golden-set labeling ───────────────────────────────────────────
const obsRetrievalState = { query: null };

function _obsRetProgressText(progress) {
  if (!progress) return '';
  return `Queries: ${progress.labeled_queries || 0}/${progress.queries || 0} · `
    + `Candidates: ${progress.labeled_candidates || 0}/${progress.candidates || 0} · `
    + `Relevant: ${progress.relevant || 0}`;
}

function _renderRetrievalCards() {
  const q = obsRetrievalState.query;
  const card = document.getElementById('obs-ret-label-card');
  const meta = document.getElementById('obs-ret-label-meta');
  const queryEl = document.getElementById('obs-ret-label-query');
  const list = document.getElementById('obs-ret-label-candidates');
  if (!card || !list) return;
  if (!q) {
    card.style.display = 'none';
    return;
  }
  card.style.display = '';
  if (meta) meta.textContent = `${q.query_id} · ${q.country || '…'} · ${q.candidates.length} candidates`;
  if (queryEl) queryEl.textContent = q.query || '';
  list.innerHTML = '';
  for (const c of q.candidates) {
    const row = document.createElement('label');
    row.className = 'obs-ret-row';
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.value = c.report_id;
    cb.checked = Number(c.relevant) === 1;
    const text = document.createElement('span');
    text.className = 'obs-ret-title';
    text.textContent = `${c.title || c.report_id} (${(c.date || '').slice(0, 10)})`;
    row.appendChild(cb);
    row.appendChild(text);
    const url = String(c.url || '');
    if (/^https?:\/\//.test(url)) {
      const a = document.createElement('a');
      a.className = 'obs-ret-link';
      a.href = url;
      a.target = '_blank';
      a.rel = 'noopener noreferrer';
      a.textContent = '↗';
      row.appendChild(a);
    }
    list.appendChild(row);
  }
}

async function loadRetrievalLabeling() {
  const progressEl = document.getElementById('obs-ret-label-progress');
  const resultEl = document.getElementById('obs-ret-label-result');
  try {
    const data = await _obsAdminFetch('/api/admin/obs/retrieval/queue');
    if (progressEl) progressEl.textContent = _obsRetProgressText(data.progress);
    obsRetrievalState.query = data.query || null;
    _renderRetrievalCards();
    if (!data.query && resultEl) resultEl.textContent = 'All retrieval queries are labeled.';
  } catch (err) {
    if (resultEl) resultEl.textContent = `Retrieval queue error: ${err.message}`;
  }
}

async function saveRetrievalLabels() {
  const q = obsRetrievalState.query;
  const resultEl = document.getElementById('obs-ret-label-result');
  if (!q) return;
  const checked = [...document.querySelectorAll('#obs-ret-label-candidates input:checked')].map(x => x.value);
  try {
    const data = await _obsAdminFetch('/api/admin/obs/retrieval/label', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ query_id: q.query_id, relevant: checked }),
    });
    if (resultEl) resultEl.textContent = `Saved ${q.query_id} (${data.relevant} relevant).`;
    await loadRetrievalLabeling();
  } catch (err) {
    if (resultEl) resultEl.textContent = `Save error: ${err.message}`;
  }
}

async function exportRetrievalGoldenSet() {
  const resultEl = document.getElementById('obs-ret-label-result');
  try {
    const data = await _obsAdminFetch('/api/admin/obs/retrieval/export');
    const blob = new Blob([JSON.stringify(data.golden_set, null, 2)], { type: 'application/json' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = 'golden_set.json';
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 2000);
    if (resultEl) resultEl.textContent = `Exported ${data.golden_set.length} labeled queries.`;
  } catch (err) {
    if (resultEl) resultEl.textContent = `Export error: ${err.message}`;
  }
}

function _bindObsRetrievalLabeling() {
  const start = document.getElementById('obs-ret-label-start');
  if (start && !start.dataset.bound) {
    start.dataset.bound = '1';
    start.addEventListener('click', loadRetrievalLabeling);
  }
  const save = document.getElementById('obs-ret-label-save');
  if (save && !save.dataset.bound) {
    save.dataset.bound = '1';
    save.addEventListener('click', saveRetrievalLabels);
  }
  const exp = document.getElementById('obs-ret-label-export');
  if (exp && !exp.dataset.bound) {
    exp.dataset.bound = '1';
    exp.addEventListener('click', exportRetrievalGoldenSet);
  }
}

// ── Error monitoring dashboard ──────────────────────────────────────────────
async function loadErrors() {
  const statusEl = document.getElementById('err-status');
  if (statusEl) { statusEl.className = 'admin-hint'; statusEl.textContent = 'Loading…'; }
  try {
    const [summary, groups, recent] = await Promise.all([
      _obsAdminFetch('/api/admin/errors/summary?days=7'),
      _obsAdminFetch('/api/admin/errors/groups?days=7'),
      _obsAdminFetch('/api/admin/errors/recent?days=7&limit=25'),
    ]);
    renderErrorKpis(summary);
    renderErrorGroups(groups.groups || []);
    renderErrorRecent(recent.events || []);
    const line = document.getElementById('err-health-line');
    if (line) {
      line.textContent = `Last 7d: ${summary.errors || 0} errors · ${summary.fingerprints || 0} groups · `
        + `${summary.users || 0} users · 5xx rate ${_obsPct(summary.error_rate)} · release ${window.SIGHTLINE_RELEASE || 'dev'}`;
    }
    if (statusEl) statusEl.textContent = `Updated ${new Date().toLocaleTimeString()}`;
  } catch (err) {
    if (statusEl) { statusEl.className = 'admin-hint bad'; statusEl.textContent = `Error dashboard unavailable: ${err.message}`; }
  }
  _bindErrors();
}

function renderErrorKpis(summary) {
  const el = document.getElementById('err-kpi-cards');
  if (!el) return;
  const items = [
    { label: 'Errors (7d)', value: summary.errors ?? 0 },
    { label: 'Unresolved', value: summary.unresolved ?? 0 },
    { label: 'Groups', value: summary.fingerprints ?? 0 },
    { label: 'Affected users', value: summary.users ?? 0 },
    { label: 'Requests (7d)', value: summary.requests ?? 0 },
    { label: '5xx rate', value: _obsPct(summary.error_rate) },
  ];
  el.innerHTML = items.map(item => `
    <div class="kpi-card">
      <div class="kpi-value">${esc(String(item.value))}</div>
      <div class="kpi-label">${esc(item.label)}</div>
    </div>
  `).join('');
}

function _errKindBadge(kind) {
  return `<span class="err-kind err-${esc(kind || 'backend')}">${esc(kind || 'backend')}</span>`;
}

function renderErrorGroups(groups) {
  const tbody = document.querySelector('#err-groups-table tbody');
  if (!tbody) return;
  if (!groups.length) {
    tbody.innerHTML = '<tr><td colspan="8">No errors recorded. Good news (or nothing exercised yet).</td></tr>';
    return;
  }
  tbody.innerHTML = groups.map(g => `<tr>
    <td>${_errKindBadge(g.kind)}</td>
    <td><code>${esc(g.route || '…')}</code></td>
    <td>${g.count || 0}</td>
    <td>${g.users || 0}</td>
    <td>${esc(_obsFmtTime(g.first_ts))}</td>
    <td>${esc(_obsFmtTime(g.last_ts))}</td>
    <td class="err-sample">${esc((g.sample_message || g.exception_type || '').slice(0, 120))}</td>
    <td>${g.resolved ? '<span class="admin-hint">resolved</span>' : `<button class="btn btn-xs" data-err-resolve="${esc(g.fingerprint)}">Resolve</button>`}</td>
  </tr>`).join('');
  tbody.querySelectorAll('[data-err-resolve]').forEach(btn => {
    btn.addEventListener('click', () => resolveError(btn.dataset.errResolve));
  });
}

function renderErrorRecent(events) {
  const tbody = document.querySelector('#err-recent-table tbody');
  if (!tbody) return;
  if (!events.length) {
    tbody.innerHTML = '<tr><td colspan="6">No recent error events.</td></tr>';
    return;
  }
  tbody.innerHTML = events.map(ev => `<tr>
    <td>${esc(_obsFmtTime(ev.ts))}</td>
    <td>${_errKindBadge(ev.kind)}</td>
    <td><code>${esc(ev.route || '…')}</code></td>
    <td>${ev.status || '…'}</td>
    <td><code>${esc(ev.request_id || '…')}</code></td>
    <td class="err-sample">${esc((ev.message || '').slice(0, 140))}</td>
  </tr>`).join('');
}

async function resolveError(fingerprint) {
  try {
    await _obsAdminFetch(`/api/admin/errors/${encodeURIComponent(fingerprint)}/resolve`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ resolved: true }),
    });
    await loadErrors();
  } catch (err) {
    const statusEl = document.getElementById('err-status');
    if (statusEl) { statusEl.className = 'admin-hint bad'; statusEl.textContent = `Resolve failed: ${err.message}`; }
  }
}

async function createTestError() {
  try {
    await _obsAdminFetch('/api/admin/errors/test', { method: 'POST' });
    await loadErrors();
  } catch (err) {
    const statusEl = document.getElementById('err-status');
    if (statusEl) { statusEl.className = 'admin-hint bad'; statusEl.textContent = `Test error failed: ${err.message}`; }
  }
}

function _bindErrors() {
  const refresh = document.getElementById('err-refresh-btn');
  if (refresh && !refresh.dataset.bound) {
    refresh.dataset.bound = '1';
    refresh.addEventListener('click', loadErrors);
  }
  const test = document.getElementById('err-test-btn');
  if (test && !test.dataset.bound) {
    test.dataset.bound = '1';
    test.addEventListener('click', createTestError);
  }
}

function _bindObsEvalButton() {
  const btn = document.getElementById('obs-eval-run-btn');
  if (btn && !btn.dataset.bound) {
    btn.dataset.bound = '1';
    btn.addEventListener('click', runObsEval);
  }
}

async function loadObservability() {
  const tok = window.getIdToken ? window.getIdToken() : '';
  if (!tok) return;
  const headers = { Authorization: `Bearer ${tok}` };
  const getJson = async (url) => {
    const resp = await fetch(url, { headers });
    if (!resp.ok) throw new Error(`${url} → HTTP ${resp.status}`);
    return resp.json();
  };
  try {
    const [summary, series, tools, models, turns, health, evalData, calibData] = await Promise.all([
      getJson('/api/admin/obs/summary?days=7'),
      getJson('/api/admin/obs/timeseries?days=14'),
      getJson('/api/admin/obs/tools?days=7'),
      getJson('/api/admin/obs/models?days=7'),
      getJson('/api/admin/obs/turns?limit=25'),
      getJson('/api/admin/obs/health'),
      getJson('/api/admin/obs/eval?days=30'),
      getJson('/api/admin/obs/calibration'),
    ]);
    renderObsKpis(summary);
    renderObsHealth(health, summary);
    const points = series.series || [];
    const labels = points.map(p => p.date.slice(5));
    renderLineChart('chart-obs-turns', labels, points.map(p => p.turns), 'Turns');
    renderLineChart('chart-obs-p50', labels, points.map(p => p.p50_ms), 'P50 ms');
    renderLineChart('chart-obs-p95', labels, points.map(p => p.p95_ms), 'P95 ms');
    renderLineChart('chart-obs-cost', labels, points.map(p => p.cost), 'USD');
    renderObsTools(tools.tools || []);
    renderObsModels(models.models || []);
    renderObsTurns(turns.turns || []);
    renderObsEval(evalData);
    renderObsCalibration(calibData);
    renderObsRetrieval(evalData.retrieval);
    _bindObsEvalButton();
    _bindObsCalibration();
    _bindObsRetrievalLabeling();
    loadRetrievalLabeling();
  } catch (err) {
    console.error('Observability load error:', err);
    const cards = document.getElementById('obs-kpi-cards');
    if (cards) {
      cards.innerHTML = '<div class="kpi-card"><div class="kpi-value">Unavailable</div><div class="kpi-label">Observability API</div></div>';
    }
    const line = document.getElementById('obs-health-line');
    if (line) line.textContent = `Observability API unavailable: ${err.message}`;
  }
}
window.loadObservability = loadObservability;

// Chart.js helpers
function _getOrCreateChartCtx(canvasId) {
  const ctx = document.getElementById(canvasId);
  if (!ctx) return null;
  if (!window._analyticsCharts) window._analyticsCharts = {};
  if (window._analyticsCharts[canvasId]) window._analyticsCharts[canvasId].destroy();
  return ctx;
}

function renderLineChart(canvasId, labels, data, label) {
  const ctx = _getOrCreateChartCtx(canvasId);
  if (!ctx) return;
  window._analyticsCharts[canvasId] = new Chart(ctx, {
    type: 'line',
    data: { labels, datasets: [{ label, data, borderColor: '#4f9eff', backgroundColor: 'rgba(79,158,255,0.1)', tension: 0.3 }] },
    options: { responsive: true, plugins: { legend: { display: false } } }
  });
}

function renderBarChart(canvasId, labels, data, label) {
  const ctx = _getOrCreateChartCtx(canvasId);
  if (!ctx) return;
  window._analyticsCharts[canvasId] = new Chart(ctx, {
    type: 'bar',
    data: { labels, datasets: [{ label, data, backgroundColor: '#4f9eff' }] },
    options: { responsive: true, plugins: { legend: { display: false } } }
  });
}

function renderDoughnutChart(canvasId, labels, data) {
  const ctx = _getOrCreateChartCtx(canvasId);
  if (!ctx) return;
  window._analyticsCharts[canvasId] = new Chart(ctx, {
    type: 'doughnut',
    data: { labels, datasets: [{ data, backgroundColor: ['#4f9eff', '#ff6b6b', '#4ecdc4', '#f7df1e', '#a55eea', '#fd7e14', '#26de81', '#fc5c65', '#45aaf2', '#fd9644'] }] },
    options: { responsive: true }
  });
}
window.renderLineChart = renderLineChart;
window.renderBarChart = renderBarChart;
window.renderDoughnutChart = renderDoughnutChart;

/* ── MCP quotas, premium assignment, access requests, SITREP quality ───── */
async function loadAdminMCPAccess() {
  const quotaStatus = document.getElementById('admin-quota-status');
  const quotaBody = document.getElementById('admin-quota-tbody');
  const requestsStatus = document.getElementById('admin-requests-status');
  const requestsBody = document.getElementById('admin-requests-tbody');
  const qualityCards = document.getElementById('admin-sitrep-quality-cards');
  const assignedEl = document.getElementById('admin-assigned-list');
  if (!quotaBody) return;

  // Quotas + assigned tiers
  try {
    const resp = await api('/api/admin/mcp/quotas');
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    const order = ['free', 'verified_org', 'sponsored', 'byok', 'premium', 'admin'];
    const tiers = data.tiers || {};
    quotaBody.innerHTML = order
      .filter(t => tiers[t])
      .map(t => {
        const v = tiers[t];
        const fmt = n => (n >= 1e9 ? 'unlimited' : n);
        return `<tr><td><code>${esc(t)}</code></td><td>${fmt(v.index)}</td><td>${fmt(v.live)}</td><td>${fmt(v.generate)}</td></tr>`;
      })
      .join('') || '<tr><td colspan="4" class="admin-loading">No tiers</td></tr>';
    const assigned = data.assigned || {};
    const tierEntries = Object.entries(assigned.tiers || {});
    const overrideEntries = Object.entries(assigned.overrides || {});
    if (quotaStatus) quotaStatus.textContent = `${tierEntries.length} assigned tier(s) · ${overrideEntries.length} override account(s)`;
    if (assignedEl) {
      assignedEl.textContent =
        'Assigned tiers: ' + (tierEntries.map(([uid, t]) => `${uid}=${t}`).join(', ') || '—') +
        ' · overrides: ' + (overrideEntries.map(([uid, groups]) => `${uid}=${Object.entries(groups).map(([g, n]) => `${g}:${n}`).join('/')}`).join(', ') || '—');
    }
  } catch {
    if (quotaStatus) quotaStatus.textContent = 'Failed to load quotas';
  }

  // Access requests
  try {
    const resp = await api('/api/admin/access-requests');
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    const rows = data.requests || [];
    if (requestsStatus) requestsStatus.textContent = `${data.total || rows.length} request(s)`;
    requestsBody.innerHTML = rows.length
      ? rows.map(r => `<tr>
          <td>${esc(r.email)}</td>
          <td>${esc(r.organization || '—')}</td>
          <td>${esc(r.requested || '—')}</td>
          <td style="max-width:320px">${esc((r.use_case || '').slice(0, 160))}</td>
          <td>${esc(r.at || '')}</td>
        </tr>`).join('')
      : '<tr><td colspan="5" class="admin-loading">No requests yet</td></tr>';
  } catch {
    if (requestsStatus) requestsStatus.textContent = 'Failed to load requests';
  }

  // SITREP draft quality
  try {
    const resp = await api('/api/admin/mcp/sitrep-quality?days=30');
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const d = await resp.json();
    if (qualityCards) {
      const n = d.submissions || 0;
      qualityCards.innerHTML = [
        { label: 'Submissions', value: n },
        { label: 'Average score', value: n ? d.average_score : '—' },
        { label: 'Median score', value: n ? d.median_score : '—' },
        { label: 'Pass rate', value: n ? `${Math.round((d.pass_rate || 0) * 100)}%` : '—' },
        { label: 'Uncited sentences', value: d.uncited_sentences ?? 0 },
      ].map(k => `<div class="kpi-card"><div class="kpi-value">${esc(String(k.value))}</div><div class="kpi-label">${esc(k.label)}</div></div>`).join('');
    }
    const recentEl = document.getElementById('admin-sitrep-quality-recent');
    if (recentEl) {
      recentEl.textContent = (d.recent || []).length
        ? 'Recent: ' + d.recent.map(r => `${r.at.slice(0, 16)} ${r.score}${r.passed ? '✓' : '✗'}`).join(' · ')
        : 'No drafts scored yet.';
    }
  } catch {
    if (qualityCards) qualityCards.innerHTML = '<div class="kpi-card"><div class="kpi-value">—</div><div class="kpi-label">Quality unavailable</div></div>';
  }
}

async function saveAdminUserTier() {
  const uid = (document.getElementById('admin-tier-uid') || {}).value || '';
  const tier = (document.getElementById('admin-tier-select') || {}).value || '';
  if (!uid.trim()) { toast('Enter an account uid', 'info'); return; }
  try {
    const resp = await api('/api/admin/mcp/user-tier', {
      method: 'POST',
      body: JSON.stringify({ uid: uid.trim(), tier }),
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    toast(`Tier ${tier} assigned`, 'success');
    await loadAdminMCPAccess();
  } catch {
    toast('Could not assign tier', 'error');
  }
}

async function saveAdminQuotaOverride() {
  const uid = (document.getElementById('admin-override-uid') || {}).value || '';
  const group = (document.getElementById('admin-override-group') || {}).value || 'generate';
  const limit = Number((document.getElementById('admin-override-limit') || {}).value || '');
  if (!uid.trim() || !Number.isFinite(limit) || limit < 0) {
    toast('Enter an account uid and a non-negative limit', 'info');
    return;
  }
  try {
    const resp = await api('/api/admin/mcp/quota-overrides', {
      method: 'POST',
      body: JSON.stringify({ uid: uid.trim(), group, limit }),
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    toast(`${group} limit set to ${limit}`, 'success');
    await loadAdminMCPAccess();
  } catch {
    toast('Could not set the limit', 'error');
  }
}

(function bindAdminMCPAccess() {
  const tryBind = () => {
    const reload = document.getElementById('admin-quota-reload-btn');
    const requests = document.getElementById('admin-requests-reload-btn');
    const tierBtn = document.getElementById('admin-tier-save-btn');
    const overrideBtn = document.getElementById('admin-override-save-btn');
    if (!reload || reload.dataset.bound) return false;
    reload.dataset.bound = '1';
    reload.addEventListener('click', loadAdminMCPAccess);
    if (requests) requests.addEventListener('click', loadAdminMCPAccess);
    if (tierBtn) tierBtn.addEventListener('click', saveAdminUserTier);
    if (overrideBtn) overrideBtn.addEventListener('click', saveAdminQuotaOverride);
    loadAdminMCPAccess();
    return true;
  };
  if (!tryBind()) {
    const timer = setInterval(() => { if (tryBind()) clearInterval(timer); }, 1500);
  }
})();

// ─────────────────────────────────────────────────────────────────────────────
// ADMIN PANEL — Data overview (aggregate store state; no row contents)
// ─────────────────────────────────────────────────────────────────────────────

let _adminDataCache = null;

function _dataFmtBytes(n) {
  if (n === null || n === undefined) return '';
  const units = ['B', 'KB', 'MB', 'GB'];
  let v = Number(n), i = 0;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
  return `${v.toFixed(i ? 1 : 0)} ${units[i]}`;
}

function _dataFmtTime(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return esc(iso);
  return esc(d.toISOString().slice(0, 16).replace('T', ' ')) + ' UTC';
}

function _dataBadge(status) {
  const s = String(status || 'never');
  return `<span class="data-badge data-${esc(s)}">${esc(s)}</span>`;
}

function _renderDataStores(stores) {
  const el = document.getElementById('admin-data-stores');
  if (!el) return;
  el.innerHTML = (stores || []).map(st => {
    const tables = (st.tables || []).map(t => {
      if (t.missing) return `<div class="data-row"><span>${esc(t.table)}</span><span>not created yet</span></div>`;
      const range = t.oldest ? ` · ${esc(t.oldest)} → ${esc(t.newest)}` : '';
      return `<div class="data-row"><span>${esc(t.table)}</span><span>${Number(t.rows).toLocaleString()} rows${range}</span></div>`;
    }).join('');
    const r = st.retention;
    let ret = '';
    if (r) {
      const rule = r.rule === 'expiry' ? 'expiry-based' : (r.enabled === false ? 'disabled' : `${r.days} days`);
      const state = r.ok ? 'within window' : `${Number(r.rows_past_window).toLocaleString()} rows past window`;
      const kept = r.latest_readings_kept ? ` · ${Number(r.latest_readings_kept).toLocaleString()} latest readings kept` : '';
      ret = `<div class="data-row"><span>Retention</span><span class="${r.ok ? '' : 'data-warn-text'}">${esc(rule)} · ${esc(state)}${kept}</span></div>`;
    }
    const size = st.size_bytes !== null && st.size_bytes !== undefined ? ` · ${_dataFmtBytes(st.size_bytes)}` : '';
    return `<div class="data-store-card">
      <h4>${esc(st.label)}</h4>
      <div class="admin-hint">${esc(st.file)}${size}</div>
      ${tables}
      <div class="data-row"><span>Last write</span><span>${_dataFmtTime(st.last_write)}</span></div>
      ${ret}
    </div>`;
  }).join('') || '<p class="admin-hint">No stores available</p>';
}

function _renderDataSources(sources) {
  const tbody = document.getElementById('admin-data-sources');
  if (!tbody) return;
  tbody.innerHTML = (sources || []).map(s => {
    const rows = s.last_run_accepted === null || s.last_run_accepted === undefined
      ? Number(s.records || 0).toLocaleString()
      : `${Number(s.records || 0).toLocaleString()} (+${Number(s.last_run_accepted).toLocaleString()} last run)`;
    const err = [s.last_error_class, s.last_error_detail].filter(Boolean).join(': ');
    return `<tr>
      <td>${esc(s.label)}</td>
      <td>${_dataBadge(s.status)}</td>
      <td>${_dataFmtTime(s.last_success_at || s.fetched_at)}</td>
      <td>${_dataFmtTime(s.last_attempt_at)}</td>
      <td>${rows}</td>
      <td>${esc(s.latest_observation || '—')}</td>
      <td class="data-err">${esc(err || '—')}</td>
    </tr>`;
  }).join('') || '<tr><td colspan="7" class="admin-loading">No sources</td></tr>';
}

function _renderDataGrid(coverage) {
  const head = document.getElementById('admin-data-grid-head');
  const body = document.getElementById('admin-data-grid');
  const all = document.getElementById('admin-data-all-countries');
  if (!head || !body) return;
  if (!coverage) { body.innerHTML = '<tr><td class="admin-loading">Coverage unavailable</td></tr>'; return; }
  const cols = coverage.sources || [];
  head.innerHTML = `<tr><th>Country</th>${cols.map(c => `<th>${esc(c.label)}</th>`).join('')}</tr>`;
  const showAll = all && all.checked;
  const rows = (coverage.countries || [])
    .filter(c => showAll || c.priority)
    .sort((a, b) => (b.priority - a.priority) || a.iso3.localeCompare(b.iso3));
  body.innerHTML = rows.map(c => `<tr>
    <td><strong>${esc(c.iso3)}</strong></td>
    ${cols.map(col => {
      const cell = (c.cells || {})[col.key];
      if (!cell) return '<td class="data-cell data-empty" title="No data">·</td>';
      const tip = `${col.label}: ${cell.rows} rows, latest ${cell.latest || 'n/a'}, fetched ${cell.fetched_at || 'n/a'}`;
      return `<td class="data-cell data-${esc(cell.status)}" title="${esc(tip)}">${esc(cell.latest || '✓')}</td>`;
    }).join('')}
  </tr>`).join('') || `<tr><td colspan="${cols.length + 1}" class="admin-loading">No countries</td></tr>`;
}

async function loadAdminData() {
  const statusEl = document.getElementById('admin-data-status');
  const alertsEl = document.getElementById('admin-data-alerts');
  const reloadBtn = document.getElementById('admin-data-reload-btn');
  const allToggle = document.getElementById('admin-data-all-countries');
  if (!statusEl) return;
  if (reloadBtn && !reloadBtn.dataset.bound) {
    reloadBtn.dataset.bound = '1';
    reloadBtn.addEventListener('click', loadAdminData);
  }
  if (allToggle && !allToggle.dataset.bound) {
    allToggle.dataset.bound = '1';
    allToggle.addEventListener('change', () => _renderDataGrid(_adminDataCache && _adminDataCache.coverage));
  }
  statusEl.textContent = 'Loading…';
  try {
    const resp = await api('/api/admin/data/overview');
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    _adminDataCache = data;
    const alerts = data.alerts || [];
    statusEl.textContent = `Generated ${data.generated_at ? new Date(data.generated_at).toISOString().slice(0, 16).replace('T', ' ') + ' UTC' : ''} · ` +
      (alerts.length ? `${alerts.length} issue(s)` : 'no issues');
    if (alertsEl) {
      alertsEl.innerHTML = alerts.length
        ? alerts.map(a => `<li class="data-alert data-alert-${esc(a.level)}">${esc(a.message)}</li>`).join('')
        : '<li class="data-alert data-alert-ok">All stores and sources look healthy</li>';
    }
    _renderDataStores(data.stores);
    _renderDataSources(data.sources);
    _renderDataGrid(data.coverage);
  } catch {
    statusEl.textContent = 'Failed to load data overview';
  }
}
window.loadAdminData = loadAdminData;
