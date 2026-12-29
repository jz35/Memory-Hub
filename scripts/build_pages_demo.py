"""Build a standalone, CSP-strict interactive demo.html from web_dist assets."""

from __future__ import annotations

import argparse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

CSP = (
    "default-src 'none'; "
    "script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; "
    "img-src data:; "
    "connect-src 'none'; "
    "form-action 'none'; "
    "base-uri 'none'"
)

MOCK_SHIM = r"""
(() => {
  const qs = new URLSearchParams(location.search);
  const langParam = qs.get('lang');
  if (langParam === 'zh-CN' || langParam === 'en') {
    try { localStorage.setItem('memory-hub.language', langParam); } catch {}
  } else {
    try {
      if (!localStorage.getItem('memory-hub.language')) {
        localStorage.setItem('memory-hub.language', 'en');
      }
    } catch {}
  }

  let theme = qs.get('theme') || '';
  if (!['dark', 'light', 'system'].includes(theme)) {
    try { theme = localStorage.getItem(window === window.top ? 'mh-demo-theme' : 'mh-embed-theme') || 'dark'; }
    catch { theme = 'dark'; }
  }
  document.documentElement.dataset.theme = theme;

  const isZh = () => document.documentElement.lang === 'zh-CN';
  const pick = (zh, en) => (isZh() ? zh : en);
  const now = Date.UTC(2026, 11, 29, 8, 40, 0);
  const iso = minsAgo => new Date(now - minsAgo * 60000).toISOString();

  const projects = [
    {
      id: '0',
      name: 'Atlas Console',
      enabled: 1,
      archived: false,
      pinned: true,
      pin_version: 1,
      paths: ['~/Projects/atlas-console'],
      primary_path: '~/Projects/atlas-console',
      devices: ['macbook-pro', 'win-workstation'],
      messages: 19,
      conversations: 6,
      turns: 10,
      content_version: '19:19:0:0',
      cursor_candidates: [{path: '~/Projects/atlas-console/.cursor/agent-transcripts', label: '这个项目目录', exists: true}],
    },
    {
      id: '1',
      name: 'Memory Hub',
      enabled: 1,
      archived: false,
      pinned: false,
      pin_version: 0,
      paths: ['~/Projects/memory-hub'],
      primary_path: '~/Projects/memory-hub',
      devices: ['macbook-pro'],
      messages: 0,
      conversations: 0,
      turns: 0,
      content_version: '0:0:0:0',
      cursor_candidates: [],
    },
  ];

  const topics = [
    {
      id: 't-auth',
      name: 'Auth & OTP Expiry',
      state: 'confirmed',
      session_count: 4,
      first_at: iso(190),
      last_at: iso(12),
      representative_question: 'Should verification codes expire strictly at 300s?',
    },
    {
      id: 't-perf',
      name: 'Targeted Incremental Sync',
      state: 'confirmed',
      session_count: 2,
      first_at: iso(420),
      last_at: iso(68),
      representative_question: 'How do we cut single-file append below 10 ms?',
    },
  ];

  const convs = [
    {
      id: 'codex:demo-0',
      tool: 'codex',
      kind: 'main',
      parent_id: null,
      subagent_count: 0,
      pinned: true,
      archived: false,
      can_rename: true,
      preview: 'Shorten OTP expiry to 300s & atomic consume',
      latest_at: iso(12),
      device_id: 'macbook-pro',
      is_remote: false,
      topic_ids: ['t-auth'],
      topic_labels: [{id: 't-auth', name: 'Auth & OTP Expiry'}],
      pages: [
        [
          {
            role: 'user',
            text: 'Shorten the email verification code lifetime from **10 minutes** to **5 minutes**. Keep the retry limit at `5`, hold rollout, and document the boundary condition.',
          },
          {
            role: 'assistant',
            text: [
              'Updated `auth/otp/service.py` so every newly issued code is valid only when:',
              '',
              '$$t_{\\text{now}} - t_{\\text{issued}} < 300\\,\\text{s}$$',
              '',
              '```python',
              'def consume_otp(conn, user_id: str, code_hash: str, now_s: int) -> bool:',
              '    cur = conn.execute(',
              '        "UPDATE otp_tokens SET used_at = ? "',
              '        "WHERE user_id = ? AND code_hash = ? AND used_at IS NULL AND expires_at > ?",',
              '        (now_s, user_id, code_hash, now_s),',
              '    )',
              '    return cur.rowcount == 1',
              '```',
              '',
              '| Setting | Before | After | Status |',
              '| --- | ---: | ---: | --- |',
              '| Code TTL | `600s` | `300s` | Updated |',
              '| Max retries | `5` | `5` | Unchanged |',
              '| Boundary test (`t = 300s`) | — | Pending | Hand off to Cursor |',
              '',
              '> **Note:** Existing active codes retain their original `expires_at`. Load page 2 below for the handoff summary.',
            ].join('\n'),
          },
        ],
        [
          {
            role: 'user',
            text: 'Confirm the API payload shape and leave a clear follow-up for the next agent.',
          },
          {
            role: 'assistant',
            text: [
              'Response schema stays backward-compatible — clients keep reading `expires_in` (`300`).',
              '',
              '- **Confirmed:** `consume_otp` checks and marks `used_at` in one atomic SQLite `UPDATE`.',
              '- **Pending:** Verify `299s` (pass), `300s` (reject), and `301s` (reject), plus concurrent replay.',
              '- **Handoff created:** `#001` assigned to **Cursor**.',
            ].join('\n'),
          },
        ],
      ],
    },
    {
      id: 'antigravity:demo-ag',
      tool: 'antigravity',
      kind: 'main',
      parent_id: null,
      subagent_count: 1,
      pinned: false,
      archived: false,
      can_rename: true,
      preview: 'Verify Antigravity hooks & rollout checklist',
      latest_at: iso(34),
      device_id: 'win-workstation',
      is_remote: true,
      topic_ids: ['t-auth', 't-perf'],
      topic_labels: [{id: 't-auth', name: 'Auth & OTP Expiry'}, {id: 't-perf', name: 'Targeted Incremental Sync'}],
      pages: [[
        {
          role: 'user',
          text: 'Check our rollout checklist across Codex, Cursor, and Claude Code. Confirm `PreInvocation` debounce and verify no tool-only empty pages remain in the reader.',
        },
        {
          role: 'assistant',
          text: [
            'Reviewed the latest workspace evidence from `conversation_summaries.db` and `transcript_full.jsonl`:',
            '',
            '- **Hook debounce:** `PreInvocation` skips injection when `invocationNum > 0`.',
            '- **Truncated fields recovered:** 8 long planner responses restored from sibling `transcript_full.jsonl`.',
            '- **Reader paging:** UI requests `roles=user,assistant`, removing hidden `tool`-only gaps.',
            '',
            '```json',
            '{ "injectSteps": [{ "systemMessage": { "systemMessage": "Recovered active task context (Atlas Console)" } }] }',
            '```',
            '',
            'Delegated a child subagent trace to double-check `expires_in` compatibility.',
          ].join('\n'),
        },
      ]],
    },
    {
      id: 'antigravity:demo-ag-sub',
      tool: 'antigravity',
      kind: 'subagent',
      parent_id: 'antigravity:demo-ag',
      subagent_count: 0,
      pinned: false,
      archived: false,
      can_rename: false,
      preview: 'Subagent: inspect expires_in client contract',
      latest_at: iso(30),
      device_id: 'win-workstation',
      is_remote: true,
      topic_ids: ['t-auth'],
      topic_labels: [{id: 't-auth', name: 'Auth & OTP Expiry'}],
      pages: [[
        {
          role: 'user',
          text: 'Scan frontend API consumers for `expires_in` assumptions.',
        },
        {
          role: 'assistant',
          text: 'Checked `LoginCountdown.tsx` and `session.ts`. Both derive the countdown directly from `expires_in` in seconds with no hardcoded `600` constant.',
        },
      ]],
    },
    {
      id: 'cursor:demo-1',
      tool: 'cursor',
      kind: 'main',
      parent_id: null,
      subagent_count: 0,
      pinned: false,
      archived: false,
      can_rename: true,
      preview: 'Boundary tests: 299s / 300s / 301s',
      latest_at: iso(58),
      device_id: 'macbook-pro',
      is_remote: false,
      topic_ids: ['t-auth'],
      topic_labels: [{id: 't-auth', name: 'Auth & OTP Expiry'}],
      pages: [[
        {
          role: 'user',
          text: 'Picked up handoff `#001`. Test the exact 300-second expiry boundary and concurrent replay.',
        },
        {
          role: 'assistant',
          text: [
            'All three boundary assertions passed via `pytest -q tests/auth/test_otp.py`:',
            '',
            '- `t = 299s`: **200 OK** (accepted, row marked `used_at`)',
            '- `t = 300s`: **401 Expired** (strictly rejected)',
            '- `t = 301s`: **401 Expired** (strictly rejected)',
            '- Concurrent double-submit: 1 winner (`rowcount == 1`), 1 loser (`401`).',
          ].join('\n'),
        },
      ]],
    },
    {
      id: 'claude:demo-2',
      tool: 'claude',
      kind: 'main',
      parent_id: null,
      subagent_count: 0,
      pinned: false,
      archived: false,
      can_rename: true,
      preview: 'Security review: OTP replay race condition',
      latest_at: iso(95),
      device_id: 'macbook-pro',
      is_remote: false,
      topic_ids: ['t-auth'],
      topic_labels: [{id: 't-auth', name: 'Auth & OTP Expiry'}],
      pages: [[
        {
          role: 'user',
          text: 'Review `auth/otp/service.py` for race conditions or token leakage.',
        },
        {
          role: 'assistant',
          text: [
            'The earlier read-then-write check had a TOCTOU race under parallel requests.',
            '',
            '- Switching to a single conditional `UPDATE ... WHERE used_at IS NULL AND expires_at > ?` closes it.',
            '- Return a generic error after 5 failed attempts so callers cannot enumerate valid accounts.',
          ].join('\n'),
        },
      ]],
    },
    {
      id: 'codex:demo-3',
      tool: 'codex',
      kind: 'main',
      parent_id: null,
      subagent_count: 0,
      pinned: false,
      archived: false,
      can_rename: true,
      preview: 'Benchmark: targeted incremental append (9.13 ms)',
      latest_at: iso(180),
      device_id: 'win-workstation',
      is_remote: true,
      topic_ids: ['t-perf'],
      topic_labels: [{id: 't-perf', name: 'Targeted Incremental Sync'}],
      pages: [[
        {
          role: 'user',
          text: 'Compare v0.7.3 full rescan vs v0.8.0 `TargetedScheduler` on Scale-S (10K msgs / 100 files).',
        },
        {
          role: 'assistant',
          text: [
            '| Metric | v0.7.3 | v0.8.0 | Speedup |',
            '| --- | ---: | ---: | ---: |',
            '| Single-file append P50 | `191.61 ms` | `9.13 ms` | **21.0×** |',
            '| Single-file append P95 | `214.49 ms` | `10.93 ms` | **19.6×** |',
            '| FTS5 search (warm) | `20.75 ms` | `~1.6 ms` | **13.0×** |',
            '| Dir scans / append | `100` | `0` | Zero scans |',
          ].join('\n'),
        },
      ]],
    },
  ];

  const asConversation = c => ({
    id: c.id,
    tool: c.tool,
    kind: c.kind,
    parent_id: c.parent_id,
    subagent_count: c.subagent_count,
    pinned: c.pinned,
    archived: c.archived,
    can_rename: c.can_rename,
    preview: c.preview,
    title: c.preview,
    latest_at: c.latest_at,
    device_id: c.device_id,
    is_remote: c.is_remote,
    topic_ids: c.topic_ids,
    topic_labels: c.topic_labels,
    messages: c.pages.reduce((n, p) => n + p.length, 0),
    turns: c.pages.reduce((n, p) => n + p.filter(m => m.role === 'user').length, 0),
  });

  const discovery = [
    {id: 'd-codex', project_id: '0', tool: 'codex', root: '~/.codex/sessions', enabled: 1, has_messages: true, counts: {imported: 6, pending: 0, baseline: 0}},
    {id: 'd-cursor', project_id: '0', tool: 'cursor', root: '~/.cursor/agent-transcripts', enabled: 1, has_messages: true, counts: {imported: 3, pending: 0, baseline: 0}},
    {id: 'd-claude', project_id: '0', tool: 'claude', root: '~/.claude/projects/atlas', enabled: 1, has_messages: true, counts: {imported: 2, pending: 0, baseline: 0}},
    {id: 'd-ag', project_id: '0', tool: 'antigravity', root: '~/.gemini/antigravity', enabled: 1, has_messages: true, counts: {imported: 4, pending: 0, baseline: 0}},
  ];

  const cap = (supported, available, authorized, reason = '') => ({
    supported, available, authorized, effective: supported && available && authorized, reason,
  });
  const agentCapabilities = {
    '0': [
      {agent_id: 'codex', display_name: 'Codex', experimental: false, capabilities: {capture: cap(true, true, true), recall: cap(true, true, true), handoff: cap(true, true, true), execute: cap(true, true, true), review: cap(true, true, true)}},
      {agent_id: 'cursor', display_name: 'Cursor', experimental: false, capabilities: {capture: cap(true, true, true), recall: cap(true, true, true), handoff: cap(true, true, true), execute: cap(true, true, true), review: cap(true, true, false, 'policy_disabled')}},
      {agent_id: 'claude', display_name: 'Claude Code', experimental: false, capabilities: {capture: cap(true, true, true), recall: cap(true, true, true), handoff: cap(true, true, true), execute: cap(true, true, false, 'policy_disabled'), review: cap(true, true, true)}},
      {agent_id: 'antigravity', display_name: 'Antigravity', experimental: false, capabilities: {capture: cap(true, true, true), recall: cap(true, true, true), handoff: cap(true, true, true), execute: cap(false, false, false, 'unsupported'), review: cap(false, false, false, 'unsupported')}},
    ],
  };

  const handoffs = [
    {
      id: '001',
      project_id: '0',
      topic_id: 't-auth',
      from_tool: 'codex',
      to_tool: 'cursor',
      title: 'Test exact 300-second OTP expiry boundary',
      status: 'accepted',
      source_session_id: 'codex:demo-0',
      created_at: iso(62),
      updated_at: iso(55),
      summary: 'TTL reduced from 600s to 300s and consume_otp rewritten as a single atomic UPDATE. Verify 299s / 300s / 301s and concurrent double-submit.',
      next_steps: ['Run pytest tests/auth/test_otp.py', 'Confirm generic 401 message after 5 retries'],
      files: ['auth/otp/service.py', 'tests/auth/test_otp.py'],
      topic_excerpts: [{id: 'codex:demo-0:1', session_id: 'codex:demo-0', role: 'assistant', timestamp: iso(12), text: 'UPDATE otp_tokens SET used_at = ? WHERE ... AND expires_at > ?'}],
    },
    {
      id: '002',
      project_id: '0',
      topic_id: 't-perf',
      from_tool: 'antigravity',
      to_tool: 'claude',
      title: 'Review v0.8.0 role-filtered reader paging',
      status: 'open',
      source_session_id: 'antigravity:demo-ag',
      created_at: iso(25),
      updated_at: iso(25),
      summary: 'Confirm cursor scope isolation when switching between unfiltered MCP reads and UI roles=user,assistant paging.',
      next_steps: ['Verify tool-only sessions return empty items without 400', 'Check cross-project isolation'],
      files: ['src/memory_hub/retrieval/conversations.py', 'frontend/src/App.tsx'],
      topic_excerpts: [],
    },
  ];

  const tasks = [
    {id: 'task-01', goal: 'Atomic OTP consume & 300s boundary test', lead: 'codex', runner: 'cursor', state: 'active', review_state: 'pending', execution_state: 'succeeded', readonly: 1, wait_reason: null, waiting_since: null, execution_seconds: 18, revision: 2, state_version: 3, created_at: iso(90), updated_at: iso(15), rework_count: 0, rework_limit: 2},
    {id: 'task-02', goal: 'Antigravity hook PreInvocation debounce check', lead: 'antigravity', runner: 'codex', state: 'completed', review_state: 'approved', execution_state: 'succeeded', readonly: 1, wait_reason: null, waiting_since: null, execution_seconds: 9, revision: 1, state_version: 4, created_at: iso(160), updated_at: iso(34), rework_count: 0, rework_limit: 2},
    {id: 'task-03', goal: 'Audit redirected global config dir junction check', lead: 'claude', runner: 'codex', state: 'authorized', review_state: 'none', execution_state: 'none', readonly: 1, wait_reason: 'awaiting_run', waiting_since: iso(22), execution_seconds: 0, revision: 1, state_version: 1, created_at: iso(24), updated_at: iso(22), rework_count: 0, rework_limit: 2},
    {id: 'task-04', goal: 'Scale-M benchmark verification (100K messages)', lead: 'codex', runner: 'claude', state: 'proposed', review_state: 'none', execution_state: 'none', readonly: 1, wait_reason: null, waiting_since: null, execution_seconds: 0, revision: 1, state_version: 1, created_at: iso(110), updated_at: iso(105), rework_count: 0, rework_limit: 2},
  ];

  const hookSummary = {
    activity: [
      {project_id: '0', tool: 'antigravity', event: 'PreInvocation', mode: 'auto', native_session_id: 'demo-ag', last_context_digest: 'a91f4c2e', status: 'injected', detail: 'debounce ready', updated_at: iso(8)},
      {project_id: '0', tool: 'codex', event: 'Stop', mode: 'auto', native_session_id: 'demo-0', last_context_digest: '7bd0183a', status: 'checkpoint_saved', detail: 'automatic checkpoint', updated_at: iso(12)},
      {project_id: '0', tool: 'cursor', event: 'sessionStart', mode: 'auto', native_session_id: 'demo-1', last_context_digest: '4f29e1c0', status: 'injected', detail: 'overview loaded', updated_at: iso(58)},
    ],
    active_tasks: {'0': 2},
    latest_checkpoints: {'0': {automatic: iso(12), semantic: iso(34)}},
  };

  const jsonRes = (obj, status = 200) => new Response(JSON.stringify(obj), {
    status, headers: {'Content-Type': 'application/json'},
  });

  window.fetch = async (url, opt = {}) => {
    const u = new URL(url, 'https://demo.invalid');
    const route = u.pathname.split('/').pop();
    const q = u.searchParams;
    let b = {};
    try { b = JSON.parse(opt.body || '{}'); } catch {}

    if (route === 'session') return jsonRes({csrf: 'demo-csrf'});
    if (route === 'bootstrap') return jsonRes({projects: projects.map(({id, name, archived}) => ({id, name, archived})), ui_theme: theme});
    if (route === 'state') {
      return jsonRes({
        version: '0.8.0',
        projects,
        ui_theme: theme,
        hook_mode: 'auto',
        hooks: hookSummary,
        collaboration: {'0': {status: 'ready', reason: ''}, '1': {status: 'disabled', reason: 'disabled'}},
        sources: [],
        discovery,
        device_sources: [{tool: 'antigravity', path: '~/.gemini/antigravity', enabled: true, project_id: null}],
        unassigned: [],
        agent_capabilities: agentCapabilities,
        integrations: [
          {journal_id: 'j-ag', project_id: null, tool: 'antigravity', status: 'applied', root: '~'},
          {journal_id: 'j-ag-h', project_id: null, tool: 'antigravity-hooks', status: 'applied', root: '~'},
        ],
        messages: 19,
        defaults: {codex_root: '~/.codex/sessions', cursor_root: '~/.cursor/agent-transcripts', claude_root: '~/.claude/projects', antigravity_root: '~/.gemini/antigravity'},
        auto: {roots: ['~/Projects'], projects: [], include_history: false},
        agent_labels: {codex: 'Codex', cursor: 'Cursor', claude: 'Claude Code', antigravity: 'Antigravity'},
        device_names: {'macbook-pro': 'MacBook Pro', 'win-workstation': 'Windows Workstation'},
        allow_agent_handoff_writes: true,
        last_mcp_call: {time: iso(3), method: 'search_context'},
      });
    }
    if (route === 'conversations') {
      const pid = q.get('project_id');
      const parent = q.get('parent_session_id');
      const toolFilter = q.get('tool') || '';
      const deviceFilter = q.get('device_id') || '';
      const topicFilter = q.get('topic_id') || '';
      const needle = (q.get('query') || '').toLowerCase();
      const incSub = q.get('include_subagents') === 'true';
      const arch = q.get('archive_filter') || 'active';
      const filtered = pid !== '0' ? [] : convs.filter(c => {
        if (parent) return c.parent_id === parent;
        if (!incSub && c.kind !== 'main') return false;
        if (arch === 'active' && c.archived) return false;
        if (arch === 'archived' && !c.archived) return false;
        if (toolFilter && c.tool !== toolFilter) return false;
        if (deviceFilter && c.device_id !== deviceFilter) return false;
        if (topicFilter && !c.topic_ids.includes(topicFilter)) return false;
        if (needle) {
          const blob = (c.preview + ' ' + c.pages.flat().map(m => m.text).join(' ')).toLowerCase();
          return blob.includes(needle);
        }
        return true;
      });
      return jsonRes({items: filtered.map(asConversation), next_offset: null, snapshot: 1, pin_version: 1, archive_version: 0});
    }
    if (route === 'messages') {
      const c = convs.find(x => x.id === q.get('session_id'));
      if (!c) return jsonRes({items: [], next_cursor: null, archived: false});
      const pageIdx = Number(q.get('cursor') || 0);
      const msgs = c.pages[pageIdx] || [];
      const next = pageIdx + 1 < c.pages.length ? String(pageIdx + 1) : null;
      return jsonRes({
        items: msgs.map((m, idx) => ({
          id: `${c.id}:${pageIdx}-${idx}`,
          role: m.role,
          text: m.text,
          timestamp: new Date(Date.parse(c.latest_at) + (pageIdx * 2 + idx) * 45000).toISOString(),
          event_at: new Date(Date.parse(c.latest_at) + (pageIdx * 2 + idx) * 45000).toISOString(),
          time_basis: 'timestamp',
          source: c.tool === 'antigravity' ? '~/.gemini/antigravity/brain/demo/transcript.jsonl' : `${c.tool}-session.jsonl`,
          session_id: c.id,
          device_id: c.device_id,
          is_remote: c.is_remote,
          evidence: c.tool === 'antigravity' ? {workspace_uri: 'file:///Projects/atlas-console', truncated_recovered: true} : {line: pageIdx * 2 + idx + 1},
        })),
        archived: c.archived,
        next_cursor: next,
      });
    }
    if (route === 'topics') return jsonRes({items: q.get('project_id') === '0' ? topics : [], next_cursor: null});
    if (route === 'handoffs') {
      if (b.operation === 'create') {
        const created = {id: String(handoffs.length + 1).padStart(3, '0'), project_id: b.project_id || '0', from_tool: b.from_tool || 'codex', to_tool: b.to_tool || 'antigravity', title: b.title || 'New handoff', summary: b.summary || '', next_steps: b.next_steps || [], files: b.files || [], status: 'open', source_session_id: null, topic_id: null, created_at: iso(0), updated_at: iso(0), topic_excerpts: []};
        handoffs.unshift(created);
        return jsonRes(created);
      }
      if (b.operation === 'status') {
        const h = handoffs.find(x => x.id === b.handoff_id);
        if (h) { h.status = b.status; h.updated_at = iso(0); return jsonRes({id: h.id, status: h.status, updated_at: h.updated_at}); }
      }
      const single = q.get('handoff_id');
      if (single) return jsonRes(handoffs.find(x => x.id === single) || handoffs[0]);
      const st = q.get('status');
      return jsonRes({items: handoffs.filter(x => x.project_id === (q.get('project_id') || '0') && (!st || x.status === st)), next_cursor: null});
    }
    if (route === 'agent-runs') return jsonRes({items: [], can_retry: false});
    if (route === 'collaboration-tasks') {
      const view = q.get('view') || 'board';
      const needle = (q.get('query') || '').toLowerCase();
      return jsonRes({
        items: q.get('project_id') === '0' ? tasks.filter(tk => (view === 'board' || (view === 'history' && tk.state === 'completed') || tk.state === view) && tk.goal.toLowerCase().includes(needle)) : [],
        next_cursor: null,
      });
    }
    if (route === 'collaboration-task') {
      const tk = tasks.find(x => x.id === q.get('task_id')) || tasks[0];
      return jsonRes({
        ...tk,
        project_id: '0',
        last_seq: 3,
        attempt_id: null,
        integration_id: null,
        code_digest: 'sha256:9d4a2f...c81e',
        resume_summary: tk.goal,
        evidence_refs: {test_log: 'ev-01'},
        policy: {root: '~/Projects/atlas-console', model: null, rules_digest: null, rework_limit: 2, checks: {pytest: 'pass'}},
        sessions: [{role: 'lead', tool: tk.lead, native_id: 'demo-0', session_id: 'codex:demo-0'}],
        spec: {goal: tk.goal, acceptance: 'Boundary assertions at 299s, 300s, and 301s pass cleanly.', worker_runner: tk.runner, lead_ref: {lead_tool: tk.lead}, policy_revision: 1, allowed_paths: ['auth/otp/service.py', 'tests/auth/test_otp.py'], allowed_commands: ['pytest'], selected_untracked: [], history_evidence_refs: [], rework_limit: 2, readonly: true},
      });
    }
    if (route === 'collaboration-events') return jsonRes({items: [], next_seq: 3, has_more: false});
    if (route === 'discovery' && b.operation === 'toggle') {
      const d = discovery.find(x => x.id === b.id);
      if (d) d.enabled = b.enabled ? 1 : 0;
      return jsonRes({status: 'updated'});
    }
    if (route === 'integration') {
      const isGlobal = b.operation === 'preview_global' || b.operation === 'preview_global_hooks';
      const tool = b.tool || 'antigravity';
      if (b.operation === 'apply') return jsonRes({status: 'configured', changed: true, journal_id: 'demo-j'});
      if (b.operation === 'preview_global_hooks' || b.operation === 'preview_hooks') {
        const file = tool === 'antigravity' ? (isGlobal ? '.gemini/config/hooks.json' : '.agents/hooks.json') : `.${tool}/hooks.json`;
        const content = tool === 'antigravity'
          ? JSON.stringify({'memory-hub': {SessionStart: [{type: 'command', command: 'memory-hub-hook --tool antigravity', timeout: 5}], PreInvocation: [{type: 'command', command: 'memory-hub-hook --tool antigravity', timeout: 5}], Stop: [{type: 'command', command: 'memory-hub-hook --tool antigravity', timeout: 5}]}}, null, 2)
          : JSON.stringify({hooks: {SessionStart: [{type: 'command', command: `memory-hub-hook --tool ${tool}`, timeout: 5}]}}, null, 2);
        return jsonRes({id: 'demo-preview', root: isGlobal ? '~' : '~/Projects/atlas-console', files: [{path: file, changed: true, content}], note: pick('这是交互演示预览，不会改动本机文件。', 'Interactive demo preview — no local files are modified.')});
      }
      const cfgFile = tool === 'antigravity' ? '.gemini/config/mcp_config.json' : tool === 'cursor' ? '.cursor/mcp.json' : '.codex/config.toml';
      const cfgBody = tool === 'codex'
        ? '[mcp_servers.memory-hub]\nurl = "http://127.0.0.1:8765/mcp"\nhttp_headers = { Authorization = "Bearer <read-token hidden>" }\n'
        : JSON.stringify({mcpServers: {'memory-hub': {url: 'http://127.0.0.1:8765/mcp', headers: {Authorization: 'Bearer <read-token hidden>'}}}}, null, 2);
      return jsonRes({id: 'demo-preview', root: isGlobal ? '~' : '~/Projects/atlas-console', files: [{path: cfgFile, changed: true, content: cfgBody}], note: pick('演示模式：令牌已脱敏，未写入任何本机配置。', 'Demo mode: token redacted, no local files touched.')});
    }
    if (route === 'sync' && !b.operation) return jsonRes({state: 'disabled', projects, devices: [], remote_unbound: [], device_id: 'macbook-pro', base_url: ''});
    if (route === 'action') {
      if (b.action === 'appearance_settings') {
        theme = b.ui_theme || 'dark';
        document.documentElement.dataset.theme = theme;
        try { localStorage.setItem(window === window.top ? 'mh-demo-theme' : 'mh-embed-theme', theme); } catch {}
        return jsonRes({ui_theme: theme});
      }
      if (b.action === 'scan') return jsonRes({status: 'scanned'});
      if (b.action === 'project_pin' || b.action === 'project_rename') {
        const p = projects.find(x => x.id === b.project_id);
        if (p) { if (b.name) p.name = b.name; else p.pinned = !p.pinned; }
        return jsonRes({});
      }
      if (b.action === 'handoff_settings' || b.action === 'hook_settings') return jsonRes(b);
    }
    return jsonRes({error: pick('此操作需要本机 Memory Hub 服务。', 'This operation requires the local Memory Hub service.')}, 403);
  };

  const clickTab = section => {
    const map = {
      conversations: ['.tabs button:nth-child(1)', '.topbar-back'],
      handoffs: ['.tabs button:nth-child(2)'],
      collaboration: ['.tabs button:nth-child(3)'],
      tools: ['.project-links .shortcut-btn:nth-child(1)'],
      settings: ['.project-links .shortcut-btn:nth-child(2)'],
      tasks: ['.sidebar-secondary .global-settings:nth-child(1)'],
    };
    for (const sel of map[section] || []) {
      const btn = document.querySelector(sel);
      if (btn) { btn.click(); return true; }
    }
    return false;
  };

  const clickSession = sessionId => {
    const target = convs.find(c => c.id === sessionId);
    if (!target) return false;
    for (const card of document.querySelectorAll('.session-card')) {
      const h3 = card.querySelector('h3');
      if (h3 && h3.textContent && h3.textContent.includes(target.preview.slice(0, 18))) {
        card.click();
        return true;
      }
    }
    return false;
  };

  window.addEventListener('message', event => {
    const msg = event.data;
    if (!msg || typeof msg !== 'object' || msg.type !== 'mh-demo') return;
    if (msg.theme === 'dark' || msg.theme === 'light' || msg.theme === 'system') {
      theme = msg.theme;
      document.documentElement.dataset.theme = theme;
      try { localStorage.setItem(window === window.top ? 'mh-demo-theme' : 'mh-embed-theme', theme); } catch {}
    }
    if (msg.section) {
      clickTab(msg.section);
      if (msg.sessionId) setTimeout(() => clickSession(msg.sessionId), 120);
    } else if (msg.sessionId) {
      clickSession(msg.sessionId);
    }
  });

  document.addEventListener('click', e => {
    if (e.target.closest('a.brand')) { e.preventDefault(); clickTab('conversations'); }
  });

  const wantedSection = qs.get('section') || '';
  const wantedSession = qs.get('session') || 'codex:demo-0';
  let ticks = 0;
  const boot = setInterval(() => {
    ticks += 1;
    const ready = document.querySelector('.session-card');
    if (ready) {
      clearInterval(boot);
      if (wantedSection && wantedSection !== 'conversations') {
        clickTab(wantedSection);
      } else if (!clickSession(wantedSession)) {
        ready.click();
      }
    } else if (ticks > 80) {
      clearInterval(boot);
    }
  }, 50);
})();
"""


def build(out_path: Path) -> Path:
    assets_dir = ROOT / "src" / "memory_hub" / "web_dist" / "assets"
    css_files = sorted(assets_dir.glob("index-*.css"))
    js_files = sorted(assets_dir.glob("index-*.js"))
    if len(css_files) != 1 or len(js_files) != 1:
        raise SystemExit(
            f"Expected exactly one index-*.css and one index-*.js in {assets_dir}, "
            f"found {css_files} and {js_files}"
        )
    css = css_files[0].read_text(encoding="utf-8").replace("</style", "<\\/style")
    js = js_files[0].read_text(encoding="utf-8").replace("</script", "<\\/script")
    shim = MOCK_SHIM.strip().replace("</script", "<\\/script")
    html = (
        "<!doctype html>"
        '<html lang="en">'
        "<head>"
        '<meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<meta http-equiv="Content-Security-Policy" content="{CSP}">'
        "<title>Memory Hub v0.8.0 · Interactive demo</title>"
        f"<style>{css}</style>"
        "</head>"
        "<body>"
        '<div id="root"></div>'
        f"<script>{shim}</script>"
        f'<script type="module">{js}</script>'
        "</body>"
        "</html>\n"
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html, encoding="utf-8")
    return out_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate standalone Memory Hub GitHub Pages demo.html")
    parser.add_argument("--out", type=Path, required=True, help="Output HTML file path")
    args = parser.parse_args()
    target = build(args.out.resolve())
    print(f"Built {target} ({target.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
