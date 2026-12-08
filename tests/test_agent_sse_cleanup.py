"""Tests for SSE streaming cleanup, deduplication, and resource bookkeeping.

Covers fixes in:
- blueprints/agent_bp.py (tool_start dedup, iterations accounting, semaphore & busy-flag cleanup)
- static/chat/chat-core.js (finalizeToolInd pending-only match, !resp.ok handling, premature EOF & trailing buf flush)
"""

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask

try:
    import pypdf  # noqa: F401
except ImportError:
    sys.modules.setdefault("pypdf", SimpleNamespace(PdfReader=object))

REPO_ROOT = Path(__file__).resolve().parent.parent
CHAT_CORE_JS = REPO_ROOT / "static" / "chat" / "chat-core.js"
CHAT_OBS_JS = REPO_ROOT / "static" / "chat" / "chat-obs.js"


def _parse_sse(raw_bytes: bytes) -> list[dict]:
    events = []
    for line in raw_bytes.decode("utf-8").splitlines():
        if line.startswith("data: "):
            events.append(json.loads(line[6:]))
    return events


@pytest.fixture()
def isolated_chat_env(tmp_path, monkeypatch):
    import auth
    import blueprints.agent_bp as agent_bp
    import blueprints.helpers as helpers
    import config

    chats_db = tmp_path / "chats.db"
    monkeypatch.setattr(config, "CHATS_DB_PATH", chats_db, raising=False)
    monkeypatch.setattr(helpers, "CHATS_DB_PATH", chats_db, raising=False)
    monkeypatch.setattr(helpers, "_chats_schema_ready", False, raising=False)

    # Clear in-memory state around each test
    with helpers._user_agent_busy_lock:
        helpers._user_agent_busy.clear()
        helpers._user_agent_busy_since.clear()
        agent_bp._chat_sem_holders.clear()
        agent_bp._user_agent_last_yield.clear()

    # Stub non-essential side effects so tests stay fast and offline
    monkeypatch.setattr(agent_bp, "gated_recall", lambda *a, **kw: "")
    monkeypatch.setattr(agent_bp, "remember_turn", lambda *a, **kw: None)
    monkeypatch.setattr(agent_bp, "maybe_consolidate", lambda *a, **kw: None)
    monkeypatch.setattr(agent_bp, "_generate_chat_title", lambda *a, **kw: None)
    monkeypatch.setattr(agent_bp, "record_chat_turn", lambda *a, **kw: None)
    monkeypatch.setattr(agent_bp, "_log_event", lambda *a, **kw: None)
    monkeypatch.setattr(agent_bp, "resolve_credential", lambda uid: None)
    monkeypatch.setattr(agent_bp, "model_available_for_provider", lambda *a, **kw: True)
    monkeypatch.setattr(auth, "_dev_mode", lambda: True)

    app = Flask(__name__)
    app.config["TESTING"] = True
    app.register_blueprint(agent_bp.agent_bp)

    return app, agent_bp, helpers


def _patch_fake_agent(monkeypatch, stream_items):
    import agent.model as agent_model
    import agent.relief_agent as relief_agent

    class _FakeAgent:
        def stream(self, *args, **kwargs):
            for item in stream_items:
                if isinstance(item, Exception):
                    raise item
                yield item

    monkeypatch.setattr(agent_model, "build_chat_model", lambda *a, **kw: object())
    monkeypatch.setattr(relief_agent, "build_agent", lambda *a, **kw: _FakeAgent())


def test_tool_start_dedup_by_id_and_index_and_reset_across_iterations(isolated_chat_env, monkeypatch):
    app, _agent_bp, _helpers = isolated_chat_env

    stream_items = [
        # Iteration 1: duplicate chunks for call_1 / index 0, plus distinct call_2 / index 1
        (
            SimpleNamespace(
                content="",
                tool_call_chunks=[{"id": "call_1", "index": 0, "name": "hdx_get_country_overview"}],
            ),
            {"langgraph_node": "llm_call"},
        ),
        (
            SimpleNamespace(
                content="",
                tool_call_chunks=[{"id": "call_1", "index": 0, "name": "hdx_get_country_overview"}],
            ),
            {"langgraph_node": "llm_call"},
        ),
        (
            SimpleNamespace(
                content="",
                tool_call_chunks=[{"id": None, "index": 0, "name": "hdx_get_country_overview"}],
            ),
            {"langgraph_node": "llm_call"},
        ),
        (
            SimpleNamespace(
                content="",
                tool_call_chunks=[{"id": "call_2", "index": 1, "name": "hdx_get_country_overview"}],
            ),
            {"langgraph_node": "llm_call"},
        ),
        (SimpleNamespace(name="hdx_get_country_overview", content="Sudan data."), {"langgraph_node": "tool_node"}),
        (SimpleNamespace(name="hdx_get_country_overview", content="Syria data."), {"langgraph_node": "tool_node"}),
        # Iteration 2: index 0 reused in a new LLM call must emit tool_start again
        (
            SimpleNamespace(
                content="",
                tool_call_chunks=[{"id": "call_3", "index": 0, "name": "hdx_get_country_overview"}],
            ),
            {"langgraph_node": "llm_call"},
        ),
        (SimpleNamespace(name="hdx_get_country_overview", content="Yemen data."), {"langgraph_node": "tool_node"}),
        # Iteration 3: final text
        (SimpleNamespace(content="Final answer."), {"langgraph_node": "llm_call"}),
    ]
    _patch_fake_agent(monkeypatch, stream_items)

    client = app.test_client()
    resp = client.post("/api/agent/chat", json={"message": "Compare Sudan and Syria"})
    assert resp.status_code == 200

    events = _parse_sse(resp.data)
    tool_starts = [e for e in events if e.get("type") == "tool_start"]
    assert len(tool_starts) == 3
    assert [e["name"] for e in tool_starts] == ["hdx_get_country_overview"] * 3


def test_iterations_reflects_llm_calls_not_usage_chunks(isolated_chat_env, monkeypatch):
    app, _agent_bp, _helpers = isolated_chat_env

    stream_items = [
        # Iteration 1 emits 3 chunks with usage_metadata
        (
            SimpleNamespace(content="", usage_metadata={"input_tokens": 10, "output_tokens": 2}),
            {"langgraph_node": "llm_call"},
        ),
        (
            SimpleNamespace(content="", usage_metadata={"input_tokens": 10, "output_tokens": 4}),
            {"langgraph_node": "llm_call"},
        ),
        (
            SimpleNamespace(
                content="",
                usage_metadata={"input_tokens": 10, "output_tokens": 6},
                tool_call_chunks=[{"id": "c1", "index": 0, "name": "search_reports"}],
            ),
            {"langgraph_node": "llm_call"},
        ),
        (SimpleNamespace(name="search_reports", content="Result."), {"langgraph_node": "tool_node"}),
        # Iteration 2 emits 2 chunks with usage_metadata
        (
            SimpleNamespace(content="Hello ", usage_metadata={"input_tokens": 20, "output_tokens": 5}),
            {"langgraph_node": "llm_call"},
        ),
        (
            SimpleNamespace(content="world.", usage_metadata={"input_tokens": 20, "output_tokens": 10}),
            {"langgraph_node": "llm_call"},
        ),
    ]
    _patch_fake_agent(monkeypatch, stream_items)

    client = app.test_client()
    resp = client.post("/api/agent/chat", json={"message": "Test iterations"})
    assert resp.status_code == 200

    events = _parse_sse(resp.data)
    done_evts = [e for e in events if e.get("type") == "done"]
    assert len(done_evts) == 1
    assert done_evts[0]["iterations"] == 2


def test_generate_finally_pops_chat_sem_holder_on_success_and_error(isolated_chat_env, monkeypatch):
    app, agent_bp, helpers = isolated_chat_env

    # Success path
    _patch_fake_agent(
        monkeypatch,
        [(SimpleNamespace(content="All good."), {"langgraph_node": "llm_call"})],
    )
    client = app.test_client()
    resp = client.post("/api/agent/chat", json={"message": "Hello"})
    assert resp.status_code == 200
    _ = resp.data  # consume full stream
    assert agent_bp._chat_sem_holders == {}
    assert helpers._user_agent_busy.get("dev-local") is False

    # Error path inside generate()
    _patch_fake_agent(monkeypatch, [RuntimeError("boom")])
    resp2 = client.post("/api/agent/chat", json={"message": "Trigger error"})
    assert resp2.status_code == 200
    events = _parse_sse(resp2.data)
    assert any(e.get("type") == "error" for e in events)
    assert agent_bp._chat_sem_holders == {}
    assert helpers._user_agent_busy.get("dev-local") is False


def test_guest_401_resets_busy_flag_and_sem_holder(isolated_chat_env, monkeypatch):
    import auth
    from blueprints import guest as guest_preview

    app, agent_bp, helpers = isolated_chat_env
    monkeypatch.setattr(auth, "_dev_mode", lambda: False)

    gid = "c" * 32
    guest_uid = f"guest-{gid[:12]}"
    with app.test_request_context(environ_base={"REMOTE_ADDR": "203.0.113.42"}):
        for _ in range(3):
            assert guest_preview.consume(gid)["allowed"] is True

    client = app.test_client()
    client.set_cookie("sightline_guest", gid)
    resp = client.post("/api/agent/chat", json={"message": "One too many"})
    assert resp.status_code == 401
    assert resp.get_json()["login_required"] is True
    assert helpers._user_agent_busy.get(guest_uid) is False
    assert agent_bp._chat_sem_holders == {}


def _run_node_chat_core(js_test_body: str) -> dict:
    """Execute a small behavioral test against static/chat/chat-core.js in Node."""
    harness = r"""
const fs = require('fs');
const vm = require('vm');

class ClassList {
  constructor(str = '') {
    this._set = new Set(str.split(/\s+/).filter(Boolean));
  }
  add(...cls) { cls.forEach(c => this._set.add(c)); }
  remove(...cls) { cls.forEach(c => this._set.delete(c)); }
  contains(c) { return this._set.has(c); }
  toggle(c, force) {
    if (force === undefined) {
      if (this._set.has(c)) { this._set.delete(c); return false; }
      this._set.add(c); return true;
    }
    if (force) this._set.add(c); else this._set.delete(c);
    return !!force;
  }
  toString() { return Array.from(this._set).join(' '); }
}

class FakeElement {
  constructor(tag = 'div') {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.dataset = {};
    this._classList = new ClassList();
    this._innerHTML = '';
    this.textContent = '';
    this.style = {};
    this.disabled = false;
    this.value = '';
    this.scrollTop = 0;
    this.scrollHeight = 0;
    this.attributes = {};
    this.open = false;
  }
  get className() { return this._classList.toString(); }
  set className(val) { this._classList = new ClassList(String(val || '')); }
  get classList() { return this._classList; }
  get innerHTML() { return this._innerHTML; }
  set innerHTML(val) {
    this._innerHTML = String(val || '');
    // Create simple child stubs for .msg-body / .tool-ind-label / .spin when set via HTML
    this.children = [];
    if (this._innerHTML.includes('class="msg-body"')) {
      const body = new FakeElement('div');
      body.className = 'msg-body';
      this.appendChild(body);
    }
    if (this._innerHTML.includes('class="spin"')) {
      const sp = new FakeElement('div');
      sp.className = 'spin';
      this.appendChild(sp);
    }
    if (this._innerHTML.includes('class="tool-ind-label"')) {
      const lbl = new FakeElement('span');
      lbl.className = 'tool-ind-label';
      this.appendChild(lbl);
    }
  }
  appendChild(el) {
    el.parentNode = this;
    this.children.push(el);
    return el;
  }
  insertBefore(el, ref) {
    el.parentNode = this;
    const idx = this.children.indexOf(ref);
    if (idx === -1) {
      this.children.push(el);
    } else {
      this.children.splice(idx, 0, el);
    }
    return el;
  }
  remove() {
    if (!this.parentNode) return;
    this.parentNode.children = this.parentNode.children.filter(c => c !== this);
    this.parentNode = null;
  }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  insertAdjacentHTML(_pos, html) { this._innerHTML += String(html || ''); }
  addEventListener() {}
  closest(sel) {
    let cur = this;
    while (cur) {
      if (cur._matches(sel)) return cur;
      cur = cur.parentNode;
    }
    return null;
  }
  _matches(sel) {
    const [tagPart, ...clsParts] = sel.split('.');
    if (tagPart && this.tagName !== tagPart.toUpperCase()) return false;
    return clsParts.filter(Boolean).every(p => this._classList.contains(p));
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = (node) => {
      for (const ch of node.children) {
        if (ch._matches(sel)) out.push(ch);
        walk(ch);
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

const chatDiv = new FakeElement('div');
const chatInput = new FakeElement('textarea');
const sendBtn = new FakeElement('button');
const busyDot = new FakeElement('span');
const obsErrors = [];
const obsFooters = [];

const sandbox = {
  console,
  window: {},
  document: {
    createElement: (tag) => new FakeElement(tag),
    getElementById: () => null,
    querySelectorAll: () => [],
  },
  TextDecoder,
  TextEncoder,
  setTimeout: () => 0,
  chatDiv,
  chatInput,
  sendBtn,
  busyDot,
  chatState: { isStreaming: false, selectedModel: 'flash', mode: 'analyst', currentAiEl: null, currentAiText: '' },
  ADMIN_EMAIL: 'admin@example.com',
  esc: (s) => String(s ?? ''),
  md: (s) => String(s ?? ''),
  sanitizeHtml: (s) => String(s ?? ''),
  toast: () => {},
  resetObsTrace: () => {},
  addObsLlm: () => {},
  finalizeObsLlm: () => {},
  addObsStep: () => {},
  finalizeObsStep: () => {},
  obsTraceError: (msg) => { obsErrors.push(msg); },
  renderObsFooter: (evt) => { obsFooters.push(evt); },
  refreshObsTotals: () => {},
  loadChatSidebar: () => {},
  loadChatList: () => {},
  api: async () => { throw new Error('unmocked api'); },
  __obsErrors: obsErrors,
  __obsFooters: obsFooters,
};
sandbox.globalThis = sandbox;

const code = fs.readFileSync(process.argv[1], 'utf8');
vm.createContext(sandbox);
vm.runInContext(code, sandbox, { filename: 'chat-core.js' });

(async () => {
  const result = await vm.runInContext(`(async () => { ${process.argv[2]} })()`, sandbox);
  process.stdout.write(JSON.stringify(result));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        ["node", "-e", harness, str(CHAT_CORE_JS), js_test_body],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def test_js_finalize_tool_ind_only_matches_pending():
    res = _run_node_chat_core(
        """
        const p1 = addToolInd('hdx_get_country_overview');
        finalizeToolInd('hdx_get_country_overview', { status: 'ok', summary: 'Sudan', duration_ms: 1200 });
        const p2 = addToolInd('hdx_get_country_overview');
        finalizeToolInd('hdx_get_country_overview', { status: 'ok', summary: 'Syria', duration_ms: 900 });
        return {
          p1Done: p1.classList.contains('done'),
          p1Pending: p1.classList.contains('pending'),
          p1Label: p1.querySelector('.tool-ind-label').innerHTML,
          p2Done: p2.classList.contains('done'),
          p2Pending: p2.classList.contains('pending'),
          p2Label: p2.querySelector('.tool-ind-label').innerHTML,
          remainingPending: chatDiv.querySelectorAll('.tool-ind.pending').length,
        };
        """
    )
    assert res["p1Done"] is True
    assert res["p1Pending"] is False
    assert "Sudan" in res["p1Label"]
    assert res["p2Done"] is True
    assert res["p2Pending"] is False
    assert "Syria" in res["p2Label"]
    assert res["remainingPending"] == 0


def test_js_send_message_handles_non_ok_http_response():
    res = _run_node_chat_core(
        """
        let readerCalled = false;
        api = async () => ({
          ok: false,
          status: 503,
          json: async () => ({ error: 'The assistant is at capacity right now.' }),
          body: { getReader: () => { readerCalled = true; throw new Error('must not read'); } },
        });
        chatInput.value = 'Check Sudan';
        await sendMessage();
        const bodies = chatDiv.querySelectorAll('.msg-body');
        const aiBody = bodies[bodies.length - 1];
        return {
          readerCalled,
          html: aiBody ? aiBody.innerHTML : '',
          hasRetry: !!aiBody.querySelector('.btn-retry'),
          pendingPills: chatDiv.querySelectorAll('.tool-ind.pending').length,
          obsErrors: __obsErrors,
        };
        """
    )
    assert res["readerCalled"] is False
    assert "at capacity" in res["html"]
    assert res["hasRetry"] is True
    assert res["pendingPills"] == 0
    assert len(res["obsErrors"]) == 1


def test_js_send_message_premature_eof_clears_pending_and_renders_retryable_error():
    res = _run_node_chat_core(
        """
        const enc = new TextEncoder();
        const chunks = [
          enc.encode('data: {"type":"tool_start","name":"hdx_get_country_overview"}\\n\\n'),
        ];
        let idx = 0;
        api = async () => ({
          ok: true,
          status: 200,
          body: {
            getReader: () => ({
              read: async () => idx < chunks.length
                ? { done: false, value: chunks[idx++] }
                : { done: true, value: undefined },
            }),
          },
        });
        chatInput.value = 'write ?';
        await sendMessage();
        const bodies = chatDiv.querySelectorAll('.msg-body');
        const aiBody = bodies[bodies.length - 1];
        return {
          html: aiBody ? aiBody.innerHTML : '',
          hasRetry: !!aiBody.querySelector('.btn-retry'),
          pendingPills: chatDiv.querySelectorAll('.tool-ind.pending').length,
          obsErrors: __obsErrors,
        };
        """
    )
    assert "Stream interrupted before the answer finished. Please try again." in res["html"]
    assert res["hasRetry"] is True
    assert res["pendingPills"] == 0
    assert res["obsErrors"] == ["Stream interrupted before the answer finished. Please try again."]


def test_js_send_message_flushes_trailing_buffer_without_newline():
    res = _run_node_chat_core(
        """
        const enc = new TextEncoder();
        const chunks = [
          enc.encode('data: {"type":"token","text":"Hello"}\\n\\n'),
          enc.encode('data: {"type":"done","iterations":1}'),  // no trailing newline
        ];
        let idx = 0;
        api = async () => ({
          ok: true,
          status: 200,
          body: {
            getReader: () => ({
              read: async () => idx < chunks.length
                ? { done: false, value: chunks[idx++] }
                : { done: true, value: undefined },
            }),
          },
        });
        chatInput.value = 'hi';
        await sendMessage();
        const bodies = chatDiv.querySelectorAll('.msg-body');
        const aiBody = bodies[bodies.length - 1];
        return {
          html: aiBody ? aiBody.innerHTML : '',
          obsErrors: __obsErrors,
          obsFootersCount: __obsFooters.length,
        };
        """
    )
    assert "Hello" in res["html"]
    assert "Stream interrupted" not in res["html"]
    assert res["obsErrors"] == []
    assert res["obsFootersCount"] == 1


def test_js_tool_trace_created_on_tool_start_and_collapses_on_done():
    res = _run_node_chat_core(
        """
        const enc = new TextEncoder();
        const chunks = [
          enc.encode('data: {"type":"tool_start","name":"hdx_get_country_overview"}\\n\\n'),
          enc.encode('data: {"type":"tool_start","name":"search_reports"}\\n\\n'),
          enc.encode('data: {"type":"tool_done","name":"hdx_get_country_overview","status":"ok","summary":"Sudan","duration_ms":420}\\n\\n'),
          enc.encode('data: {"type":"tool_done","name":"search_reports","status":"ok","summary":"3 reports","duration_ms":1200}\\n\\n'),
          enc.encode('data: {"type":"token","text":"Here is the answer."}\\n\\n'),
          enc.encode('data: {"type":"done","iterations":2}\\n\\n'),
        ];
        let idx = 0;
        let midState = null;
        api = async () => ({
          ok: true,
          status: 200,
          body: {
            getReader: () => ({
              read: async () => {
                if (idx === 2) {
                  const t = chatDiv.querySelector('details.tool-trace');
                  midState = t ? {
                    open: t.open,
                    isRunning: t.classList.contains('is-running'),
                    label: t.querySelector('.tool-trace-label').textContent,
                    pendingCount: t.querySelectorAll('.tool-ind.pending').length,
                  } : null;
                }
                return idx < chunks.length
                  ? { done: false, value: chunks[idx++] }
                  : { done: true, value: undefined };
              },
            }),
          },
        });
        chatInput.value = 'Sudan update';
        await sendMessage();
        const trace = chatDiv.querySelector('details.tool-trace');
        const msgWrap = trace ? trace.parentNode : null;
        const bodyIdx = msgWrap ? msgWrap.children.findIndex(c => c.classList.contains('msg-body')) : -1;
        const traceIdx = msgWrap ? msgWrap.children.indexOf(trace) : -1;
        const rows = trace ? trace.querySelectorAll('.tool-ind.done') : [];
        return {
          midState,
          traceExists: !!trace,
          traceBeforeBody: traceIdx !== -1 && bodyIdx !== -1 && traceIdx < bodyIdx,
          traceOpen: trace ? trace.open : null,
          isRunning: trace ? trace.classList.contains('is-running') : null,
          isDone: trace ? trace.classList.contains('is-done') : null,
          summaryLabel: trace ? trace.querySelector('.tool-trace-label').textContent : '',
          doneRowCount: rows.length,
          pendingRowCount: chatDiv.querySelectorAll('.tool-ind.pending').length,
          firstRowHtml: rows[0] ? rows[0].querySelector('.tool-ind-label').innerHTML : '',
          secondRowHtml: rows[1] ? rows[1].querySelector('.tool-ind-label').innerHTML : '',
        };
        """
    )
    assert res["midState"] is not None
    assert res["midState"]["open"] is True
    assert res["midState"]["isRunning"] is True
    assert "Running 2 tools" in res["midState"]["label"]
    assert res["midState"]["pendingCount"] == 2

    assert res["traceExists"] is True
    assert res["traceBeforeBody"] is True
    assert res["traceOpen"] is False
    assert res["isRunning"] is False
    assert res["isDone"] is True
    assert res["summaryLabel"] == "Used 2 tools · 1.6s"
    assert res["doneRowCount"] == 2
    assert res["pendingRowCount"] == 0
    assert "HDX · Country overview" in res["firstRowHtml"]
    assert "420ms" in res["firstRowHtml"]
    assert "Search reports" in res["secondRowHtml"]
    assert "1.2s" in res["secondRowHtml"]


def test_js_tool_trace_premature_eof_clears_pending_and_collapses_completed():
    res = _run_node_chat_core(
        """
        const enc = new TextEncoder();
        const chunks = [
          enc.encode('data: {"type":"tool_start","name":"search_reports"}\\n\\n'),
          enc.encode('data: {"type":"tool_done","name":"search_reports","status":"ok","summary":"2 hits","duration_ms":600}\\n\\n'),
          enc.encode('data: {"type":"tool_start","name":"hdx_get_country_overview"}\\n\\n'),
        ];
        let idx = 0;
        api = async () => ({
          ok: true,
          status: 200,
          body: {
            getReader: () => ({
              read: async () => idx < chunks.length
                ? { done: false, value: chunks[idx++] }
                : { done: true, value: undefined },
            }),
          },
        });
        chatInput.value = 'check';
        await sendMessage();
        const trace = chatDiv.querySelector('details.tool-trace');
        return {
          traceExists: !!trace,
          traceOpen: trace ? trace.open : null,
          isRunning: trace ? trace.classList.contains('is-running') : null,
          isDone: trace ? trace.classList.contains('is-done') : null,
          summaryLabel: trace ? trace.querySelector('.tool-trace-label').textContent : '',
          pendingRows: chatDiv.querySelectorAll('.tool-ind.pending').length,
          doneRows: trace ? trace.querySelectorAll('.tool-ind.done').length : 0,
        };
        """
    )
    assert res["traceExists"] is True
    assert res["traceOpen"] is False
    assert res["isRunning"] is False
    assert res["isDone"] is True
    assert res["summaryLabel"] == "Checked 1 source · 600ms"
    assert res["pendingRows"] == 0
    assert res["doneRows"] == 1


def test_tool_start_parallel_calls_with_repeated_index_zero(isolated_chat_env, monkeypatch):
    """Providers like Gemini may emit distinct call IDs all with index=0."""
    app, _agent_bp, _helpers = isolated_chat_env

    stream_items = [
        (
            SimpleNamespace(
                content="",
                tool_call_chunks=[{"id": "call_a", "index": 0, "name": "hdx_get_country_overview"}],
            ),
            {"langgraph_node": "llm_call"},
        ),
        # Duplicate chunk for call_a must still be suppressed
        (
            SimpleNamespace(
                content="",
                tool_call_chunks=[{"id": "call_a", "index": 0, "name": "hdx_get_country_overview"}],
            ),
            {"langgraph_node": "llm_call"},
        ),
        # Second parallel tool call with distinct id but index=0 must NOT be dropped
        (
            SimpleNamespace(
                content="",
                tool_call_chunks=[{"id": "call_b", "index": 0, "name": "hdx_get_country_overview"}],
            ),
            {"langgraph_node": "llm_call"},
        ),
        (SimpleNamespace(name="hdx_get_country_overview", content="Sudan."), {"langgraph_node": "tool_node"}),
        (SimpleNamespace(name="hdx_get_country_overview", content="Syria."), {"langgraph_node": "tool_node"}),
        (SimpleNamespace(content="Done."), {"langgraph_node": "llm_call"}),
    ]
    _patch_fake_agent(monkeypatch, stream_items)

    client = app.test_client()
    resp = client.post("/api/agent/chat", json={"message": "Compare Sudan and Syria"})
    assert resp.status_code == 200

    events = _parse_sse(resp.data)
    tool_starts = [e for e in events if e.get("type") == "tool_start"]
    assert len(tool_starts) == 2
    assert [e["name"] for e in tool_starts] == ["hdx_get_country_overview", "hdx_get_country_overview"]


def test_stuck_reset_recovers_only_leaked_slot_not_current_turn(isolated_chat_env, monkeypatch):
    """Auto-resetting a stuck turn must not release the new turn's own semaphore slot."""
    import agent.model as agent_model
    import agent.relief_agent as relief_agent

    app, agent_bp, helpers = isolated_chat_env

    sem = threading.BoundedSemaphore(2)
    monkeypatch.setattr(agent_bp, "_chat_sem", sem)

    # Simulate a leaked prior turn for dev-local: 1 slot held, busy & silent past timeout
    assert sem.acquire(blocking=False) is True
    with helpers._user_agent_busy_lock:
        helpers._user_agent_busy["dev-local"] = True
        helpers._user_agent_busy_since["dev-local"] = time.time() - (helpers._AGENT_BUSY_TIMEOUT + 60)
        agent_bp._chat_sem_holders["leaked-tok"] = "dev-local"

    observed_during_stream = {}

    class _InspectingAgent:
        def stream(self, *args, **kwargs):
            with helpers._user_agent_busy_lock:
                observed_during_stream["holders"] = dict(agent_bp._chat_sem_holders)
                observed_during_stream["sem_value"] = sem._value
            yield (SimpleNamespace(content="Recovered."), {"langgraph_node": "llm_call"})

    monkeypatch.setattr(agent_model, "build_chat_model", lambda *a, **kw: object())
    monkeypatch.setattr(relief_agent, "build_agent", lambda *a, **kw: _InspectingAgent())

    client = app.test_client()
    resp = client.post("/api/agent/chat", json={"message": "After stuck turn"})
    assert resp.status_code == 200
    events = _parse_sse(resp.data)
    assert any(e.get("type") == "done" for e in events)

    # During streaming: leaked-tok was removed, new turn's token was still tracked,
    # and exactly 1 slot was held (value == 1 out of 2).
    assert "leaked-tok" not in observed_during_stream["holders"]
    assert list(observed_during_stream["holders"].values()) == ["dev-local"]
    assert observed_during_stream["sem_value"] == 1

    # After streaming finishes: holder popped and semaphore back to full capacity (2).
    assert agent_bp._chat_sem_holders == {}
    assert sem._value == 2


def test_generate_chat_title_failure_does_not_abort_done_event(isolated_chat_env, monkeypatch):
    app, agent_bp, _helpers = isolated_chat_env

    def _boom(*args, **kwargs):
        raise RuntimeError("title llm timeout")

    monkeypatch.setattr(agent_bp, "_generate_chat_title", _boom)
    _patch_fake_agent(
        monkeypatch,
        [(SimpleNamespace(content="Valid answer."), {"langgraph_node": "llm_call"})],
    )

    client = app.test_client()
    resp = client.post("/api/agent/chat", json={"message": "First message"})
    assert resp.status_code == 200

    events = _parse_sse(resp.data)
    assert any(e.get("type") == "done" for e in events)
    assert not any(e.get("type") == "error" for e in events)


def test_js_render_obs_footer_clears_leftover_pending_spinners():
    harness = r"""
const fs = require('fs');
const vm = require('vm');

class ClassList {
  constructor(str = '') { this._set = new Set(str.split(/\s+/).filter(Boolean)); }
  add(...cls) { cls.forEach(c => this._set.add(c)); }
  remove(...cls) { cls.forEach(c => this._set.delete(c)); }
  contains(c) { return this._set.has(c); }
  toString() { return Array.from(this._set).join(' '); }
}

class FakeElement {
  constructor(tag = 'div') {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.dataset = {};
    this._classList = new ClassList();
    this._innerHTML = '';
    this.scrollTop = 0;
    this.scrollHeight = 0;
  }
  get className() { return this._classList.toString(); }
  set className(val) { this._classList = new ClassList(String(val || '')); }
  get classList() { return this._classList; }
  get innerHTML() { return this._innerHTML; }
  set innerHTML(val) {
    this._innerHTML = String(val || '');
    this.children = [];
    if (this._innerHTML.includes('class="spin"')) {
      const sp = new FakeElement('div');
      sp.className = 'spin';
      this.appendChild(sp);
    }
    if (this._innerHTML.includes('class="obs-llm-tools"')) {
      const tc = new FakeElement('div');
      tc.className = 'obs-llm-tools';
      this.appendChild(tc);
    }
  }
  appendChild(el) { el.parentNode = this; this.children.push(el); return el; }
  remove() {
    if (!this.parentNode) return;
    this.parentNode.children = this.parentNode.children.filter(c => c !== this);
    this.parentNode = null;
  }
  _matches(sel) {
    const [tagPart, ...clsParts] = sel.split('.');
    if (tagPart && this.tagName !== tagPart.toUpperCase()) return false;
    return clsParts.filter(Boolean).every(p => this._classList.contains(p));
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = (node) => {
      for (const ch of node.children) {
        if (ch._matches(sel)) out.push(ch);
        walk(ch);
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

const trace = new FakeElement('div');
const footer = new FakeElement('div');
const byId = { 'obs-trace': trace, 'obs-footer': footer };

const sandbox = {
  console,
  document: {
    createElement: (tag) => new FakeElement(tag),
    getElementById: (id) => byId[id] || null,
    querySelector: () => null,
  },
  esc: (s) => String(s ?? ''),
  fmtTokens: (n) => String(n),
};
sandbox.globalThis = sandbox;

const code = fs.readFileSync(process.argv[1], 'utf8');
vm.createContext(sandbox);
vm.runInContext(code, sandbox, { filename: 'chat-obs.js' });

vm.runInContext(`
  addObsLlm(1);
  addObsStep('hdx_get_country_overview');
  renderObsFooter({ tools: [{ tool: 'hdx_get_country_overview' }], latency_ms: 500 });
`, sandbox);

const result = {
  pendingLlm: trace.querySelectorAll('.obs-llm.pending').length,
  pendingStep: trace.querySelectorAll('.obs-step.pending').length,
  spinsLeft: trace.querySelectorAll('.spin').length,
  doneLlm: trace.querySelectorAll('.obs-llm.done').length,
  doneStep: trace.querySelectorAll('.obs-step.done').length,
};
process.stdout.write(JSON.stringify(result));
"""
    proc = subprocess.run(
        ["node", "-e", harness, str(CHAT_OBS_JS)],
        capture_output=True,
        text=True,
        check=True,
    )
    res = json.loads(proc.stdout)
    assert res["pendingLlm"] == 0
    assert res["pendingStep"] == 0
    assert res["spinsLeft"] == 0
    assert res["doneLlm"] == 1
    assert res["doneStep"] == 1
