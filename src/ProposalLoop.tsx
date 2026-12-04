import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  ArrowUpRight,
  BookOpen,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Edit3,
  FileCheck2,
  FlaskConical,
  GitCompare,
  Lock,
  RefreshCw,
  RotateCcw,
  ShieldCheck,
  Sparkles,
  Upload,
} from 'lucide-react';
import { commandApi, type ResearchCommand } from './commands';
import { diffProposalMarkdown, type DiffBlock } from './proposalDiff';
import { Card, Empty } from './ui';
import { Markdown, type RealProjectData } from './RealProject';

interface ProposalListItem {
  id: string;
  title: string;
  filename: string;
  original_ext: string;
  ui_state: 'draft' | 'running_round' | 'awaiting_confirmation' | 'finalized' | 'error';
  version: number;
  updated_at: number;
  versions_count: number;
}

interface AprMeritSummary {
  model: string;
  sha256: string;
  elapsed_seconds: number;
  composite_j?: number;
  outcome_screen?: { total_units: number; excluded_count: number };
  review_4dim?: { scores: Record<string, number | null>; mean: number | null };
  axes: Record<string, number | null>;
  six_dim_mean: number | null;
  seats: { specialist: number; neighbor: number; chair: number; holistic: number };
  conditional_priority: number;
  strength: string;
  objection: string;
}

interface RqFidelity {
  elements: Array<{ element: string; status: string; original?: string; candidate?: string; evidence_quote?: string }>;
  answers_core_rq: 'fully' | 'partially' | 'no';
  fidelity_score: number;
  verdict: 'preserved' | 'narrowed' | 'replaced';
  drift_summary: string;
  repair_instructions: string[];
  gate_passed?: boolean;
  gate_reason?: string;
}

interface RqContract {
  core_rq: string;
  sub_rqs: Array<{ id: string; question: string; role: string }>;
  unit_of_study: string;
  requires_human_participants: boolean;
  intervention_or_object: string;
  target_construct: { name: string; dimensions: string[] };
  primary_outcome: string;
  scope: string;
  value_commitments: string[];
  invariants: string[];
  permitted_changes: string[];
}

interface RqContractRecord {
  status: 'auto_extracted' | 'human_confirmed' | 'human_edited';
  contract: RqContract;
  fingerprint: string;
  confirmed_at?: number | null;
}

interface ElevationCandidateSummary {
  strategy: string;
  title: string;
  composite_j: number;
  selection_score?: number | null;
  rq_gate_passed?: boolean | null;
  rq_fidelity?: RqFidelity | null;
  holistic: number | null;
  chair: number | null;
  conditional_priority: number | null;
  review4_mean: number | null;
  axes: Record<string, number | null>;
  words: number;
  is_winner: boolean;
}

interface ElevationReport {
  round: number;
  at: number;
  prev_j: number;
  winner_strategy: string;
  winner_j: number;
  delta_j: number;
  rolled_back: boolean;
  sources_count: number;
  candidates: ElevationCandidateSummary[];
}

interface ProposalVersionEntry {
  version: number;
  label: string;
  text: string;
  note?: string;
  summary?: string;
  apr_merit?: AprMeritSummary | null;
  rq_fidelity?: RqFidelity | null;
}

interface PendingCandidate {
  text: string;
  reason: string;
  apr_merit: AprMeritSummary | null;
  rq_fidelity?: RqFidelity | null;
}

interface ProposalDetail {
  id: string;
  title: string;
  filename: string;
  ui_state: 'draft' | 'running_round' | 'awaiting_confirmation' | 'finalized' | 'error';
  phase?: 'phase_a_elevation' | 'phase_b_preregistration' | 'finalized';
  version: number;
  text: string;
  last_error?: string | null;
  apr_merit?: AprMeritSummary | null;
  baseline_apr_merit?: AprMeritSummary | null;
  elevation_report?: ElevationReport | null;
  rq_contract?: RqContractRecord | null;
  rq_fidelity?: RqFidelity | null;
  pending_candidate?: PendingCandidate | null;
  citation_audit?: {
    ok: boolean;
    has_references: boolean;
    reference_count: number;
    duplicate_count: number;
    gaps?: number[];
    out_of_order?: number[];
    leftover_s_ids?: string[];
    broken_cites?: string[];
    crammed_lines_count?: number;
  } | null;
  literature_sources?: Array<{
    id: string;
    canonical_id?: string;
    arxiv_id?: string | null;
    doi?: string | null;
    url?: string;
    title: string;
    year?: number | string;
    provider?: string;
  }>;
  workflow: {
    status: string | null;
    round: number;
    current_stage: string | null;
    reason: string;
    model_calls: number;
  };
  versions: ProposalVersionEntry[];
  handoff_summary?: {
    present?: boolean;
    ready?: boolean;
    status?: string;
    draft_id?: string | null;
    version?: number | null;
    proposal_sha256?: string | null;
    actual_proposal_sha256?: string | null;
    requirements_sha256?: string | null;
    actual_requirements_sha256?: string | null;
    requirements_status?: string | null;
    claims_count?: number;
    confirmed_at?: number | null;
    artifacts?: Record<string, string>;
    autonomous_execution_authorized?: boolean;
    missing_files?: string[];
    unresolved_claims?: Array<{
      id: string;
      claim_type?: string;
      missing_fields?: string[];
      gap?: string;
    }>;
    errors?: string[];
    fingerprint?: {
      draft_id: string;
      version: number | string;
      proposal_sha256: string;
      requirements_sha256: string;
    } | null;
  } | null;
}

const AXES_ZH: Record<string, string> = {
  importance: '重要性',
  novelty: '新颖度',
  conditional_value: '条件价值',
  mechanism: '机制',
  testability: '可检验性',
  reach: '社区影响',
};

const FIDELITY_LABEL: Record<string, { text: string; cls: string }> = {
  preserved: { text: 'RQ 保真通过', cls: 'green' },
  narrowed: { text: 'RQ 范围收窄', cls: 'amber' },
  replaced: { text: 'RQ 发生漂移', cls: 'red' },
};

async function apiJson<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, init);
  const raw = await res.text();
  let data: unknown = {};
  try {
    data = raw ? JSON.parse(raw) : {};
  } catch {
    data = { error: raw.slice(0, 300) };
  }
  if (!res.ok) {
    const msg = (data as { error?: string })?.error || `HTTP ${res.status}`;
    const err = new Error(msg) as Error & { status?: number };
    err.status = res.status;
    throw err;
  }
  return data as T;
}

function fileToBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const result = String(reader.result || '');
      resolve(result.includes(',') ? result.split(',')[1] : result);
    };
    reader.onerror = () => reject(reader.error || new Error('Failed to read file'));
    reader.readAsDataURL(file);
  });
}

function DiffBlocksView({ oldText, newText, split }: { oldText: string; newText: string; split: boolean }) {
  const diffResult = useMemo(() => diffProposalMarkdown(oldText, newText), [oldText, newText]);
  const blocks: DiffBlock[] = diffResult.blocks;
  if (split) {
    return (
      <div className="proposal-diff-split">
        <div className="proposal-diff-col">
          <span className="eyebrow">BEFORE</span>
          {blocks.map((b, i) => (
            <div key={i} className={`proposal-diff-block kind-${b.status}`}>
              {b.status === 'added' ? <span className="muted">—</span> : b.oldText}
            </div>
          ))}
        </div>
        <div className="proposal-diff-col">
          <span className="eyebrow">AFTER</span>
          {blocks.map((b, i) => (
            <div key={i} className={`proposal-diff-block kind-${b.status}`}>
              {b.status === 'removed' ? <span className="muted">—</span> : b.newText}
            </div>
          ))}
        </div>
      </div>
    );
  }
  return (
    <div className="proposal-diff-inline">
      {blocks.map((b, i) => {
        if (b.status === 'unchanged') {
          return (
            <div key={i} className="proposal-diff-block kind-unchanged">
              <Markdown text={b.newText} />
            </div>
          );
        }
        if (b.status === 'added') {
          return (
            <div key={i} className="proposal-diff-block kind-added">
              <Markdown text={b.newText} />
            </div>
          );
        }
        if (b.status === 'removed') {
          return (
            <div key={i} className="proposal-diff-block kind-removed">
              <del>{b.oldText}</del>
            </div>
          );
        }
        return (
          <div key={i} className="proposal-diff-block kind-modified">
            {b.inlineSpans ? (
              <p>
                {b.inlineSpans.map((sp, j) =>
                  sp.kind === 'added' ? (
                    <ins key={j}>{sp.text}</ins>
                  ) : sp.kind === 'removed' ? (
                    <del key={j}>{sp.text}</del>
                  ) : (
                    <span key={j}>{sp.text}</span>
                  ),
                )}
              </p>
            ) : (
              <Markdown text={b.newText} />
            )}
          </div>
        );
      })}
    </div>
  );
}

export function ProposalLoop({
  project,
  onFallbackOnly,
  onHasDraftChange,
  onCommandCreated,
}: {
  project: RealProjectData;
  onFallbackOnly?: () => void;
  onHasDraftChange?: (hasDraft: boolean) => void;
  onCommandCreated?: (cmd: ResearchCommand) => void;
}) {
  const pid = project.id;
  const q = `project=${encodeURIComponent(pid)}`;

  const [serviceUnavailable, setServiceUnavailable] = useState<string | null>(null);
  const [list, setList] = useState<ProposalListItem[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<ProposalDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const [viewVersion, setViewVersion] = useState<number | 'candidate' | null>(null);
  const [compareVersion, setCompareVersion] = useState<number | null>(null);
  const [viewMode, setViewMode] = useState<'read' | 'inline_diff' | 'split_diff' | 'edit'>('read');
  const [editText, setEditText] = useState('');
  const [feedback, setFeedback] = useState('');
  const [litOpen, setLitOpen] = useState(false);
  const [rqOpen, setRqOpen] = useState(true);
  const [rqEditing, setRqEditing] = useState(false);
  const [rqCoreDraft, setRqCoreDraft] = useState('');
  const [rqUnitDraft, setRqUnitDraft] = useState('');
  const [rqOutcomeDraft, setRqOutcomeDraft] = useState('');
  const [rqInvariantsDraft, setRqInvariantsDraft] = useState('');

  // Operator unlock state (matches AI-Conference-Web's existing operator passcode cookie)
  const [opConfigured, setOpConfigured] = useState(false);
  const [opAuthorized, setOpAuthorized] = useState(false);
  const [opPasscode, setOpPasscode] = useState('');
  const [opUnlocking, setOpUnlocking] = useState(false);
  const [handoffBusy, setHandoffBusy] = useState(false);
  const [handoffCmdId, setHandoffCmdId] = useState<string | null>(null);

  const uploadInputRef = useRef<HTMLInputElement | null>(null);

  const loadOperator = useCallback(async () => {
    try {
      const st = await apiJson<{ configured: boolean; authorized: boolean }>('/api/operator');
      setOpConfigured(Boolean(st.configured));
      setOpAuthorized(Boolean(st.authorized));
    } catch {
      /* ignore */
    }
  }, []);

  const loadDetail = useCallback(
    async (draftId: string) => {
      const d = await apiJson<ProposalDetail>(`/api/proposals/${encodeURIComponent(draftId)}?${q}`);
      setDetail(d);
      setViewVersion((prev) => {
        if (prev === 'candidate' && d.pending_candidate) return 'candidate';
        if (typeof prev === 'number' && d.versions.some((v) => v.version === prev)) return prev;
        return d.version;
      });
      return d;
    },
    [q],
  );

  const refresh = useCallback(async () => {
    setError(null);
    try {
      const res = await apiJson<{ proposals: ProposalListItem[] }>(`/api/proposals?${q}`);
      setServiceUnavailable(null);
      const items = res.proposals || [];
      setList(items);
      if (items.length > 0) {
        onHasDraftChange?.(true);
        const nextId = selectedId && items.some((x) => x.id === selectedId) ? selectedId : items[0].id;
        setSelectedId(nextId);
        await loadDetail(nextId);
      } else {
        onHasDraftChange?.(false);
        setSelectedId(null);
        setDetail(null);
      }
    } catch (e) {
      const err = e as Error & { status?: number };
      if (err.status === 503 || err.status === 502) {
        setServiceUnavailable(err.message);
        onHasDraftChange?.(false);
        onFallbackOnly?.();
      } else {
        setError(err.message);
      }
    } finally {
      setLoading(false);
    }
  }, [q, selectedId, loadDetail, onFallbackOnly, onHasDraftChange]);

  useEffect(() => {
    setLoading(true);
    setSelectedId(null);
    setDetail(null);
    setViewVersion(null);
    setCompareVersion(null);
    setViewMode('read');
    void loadOperator();
    void refresh();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pid]);

  // Live polling while a Proposal Loop round is running
  useEffect(() => {
    if (!selectedId || detail?.ui_state !== 'running_round') return;
    const timer = window.setInterval(() => {
      void loadDetail(selectedId).catch(() => {});
    }, 3000);
    return () => window.clearInterval(timer);
  }, [selectedId, detail?.ui_state, loadDetail]);

  const unlockOperator = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!opPasscode.trim()) return;
    setOpUnlocking(true);
    setError(null);
    try {
      await apiJson('/api/operator/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-AIConf-Request': '1' },
        body: JSON.stringify({ passcode: opPasscode.trim() }),
      });
      setOpAuthorized(true);
      setOpPasscode('');
      setNotice('Operator access unlocked for Proposal Loop actions.');
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setOpUnlocking(false);
    }
  };

  const runDecision = async (action: string, extra: Record<string, unknown> = {}) => {
    if (!detail) return;
    setBusyAction(action);
    setError(null);
    setNotice(null);
    try {
      const updated = await apiJson<ProposalDetail>(
        `/api/proposals/${encodeURIComponent(detail.id)}/decision?${q}`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-AIConf-Request': '1' },
          body: JSON.stringify({ action, note: feedback.trim(), ...extra }),
        },
      );
      setDetail(updated);
      setViewVersion(updated.version);
      if (action === 'edit') setViewMode('read');
      if (action === 'rq_contract_confirm') setRqEditing(false);
      if (action === 'approve_continue' || action === 'start') setFeedback('');
      setNotice(
        action === 'canonicalize_citations'
          ? '已规范文献去重、顺序编号与可点击网页超链接。'
          : action === 'rq_contract_extract' || action === 'rq_contract_regenerate'
            ? 'RQ Contract 已从原稿提取并更新保真判定。'
            : action === 'rq_contract_confirm'
              ? 'RQ Contract 已确认锁定。'
              : action === 'rq_fidelity_check'
                ? '全版本 RQ 保真核查已完成。'
                : action === 'finalize'
                  ? '已定稿导出 proposal.md / execution-protocol.json / rq-contract.json。'
                  : null,
      );
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusyAction(null);
    }
  };

  const importExistingProposal = async (existingPath: string) => {
    setBusyAction('import');
    setError(null);
    try {
      const created = await apiJson<ProposalDetail>(`/api/proposals?${q}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-AIConf-Request': '1' },
        body: JSON.stringify({ existing_path: existingPath, title: project.name, auto_start: false }),
      });
      setSelectedId(created.id);
      setDetail(created);
      setViewVersion(created.version);
      await refresh();
      setNotice(`已导入 ${existingPath} 进入 Proposal Loop。`);
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusyAction(null);
    }
  };

  const handleUploadFile = async (file: File) => {
    setBusyAction('upload');
    setError(null);
    try {
      const content_base64 = await fileToBase64(file);
      const created = await apiJson<ProposalDetail>(`/api/proposals?${q}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-AIConf-Request': '1' },
        body: JSON.stringify({
          filename: file.name,
          title: file.name.replace(/\.[^.]+$/, ''),
          content_base64,
          auto_start: false,
        }),
      });
      setSelectedId(created.id);
      setDetail(created);
      setViewVersion(created.version);
      await refresh();
      setNotice(`已上传 ${file.name} 并创建 Proposal 草稿。`);
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusyAction(null);
    }
  };

  const startRqEdit = () => {
    const c = detail?.rq_contract?.contract;
    if (!c) return;
    setRqCoreDraft(c.core_rq || '');
    setRqUnitDraft(c.unit_of_study || '');
    setRqOutcomeDraft(c.primary_outcome || '');
    setRqInvariantsDraft((c.invariants || []).join('\n'));
    setRqEditing(true);
    setRqOpen(true);
  };

  const saveRqContract = () => {
    const c = detail?.rq_contract?.contract;
    if (!c) return;
    void runDecision('rq_contract_confirm', {
      contract: {
        ...c,
        core_rq: rqCoreDraft.trim(),
        unit_of_study: rqUnitDraft.trim(),
        primary_outcome: rqOutcomeDraft.trim(),
        invariants: rqInvariantsDraft
          .split('\n')
          .map((s) => s.trim())
          .filter(Boolean),
      },
    });
  };

  const showingCandidate = viewVersion === 'candidate' && Boolean(detail?.pending_candidate);
  const activeVersionEntry = useMemo(() => {
    if (!detail) return null;
    if (showingCandidate) return null;
    const target = typeof viewVersion === 'number' ? viewVersion : detail.version;
    return detail.versions.find((v) => v.version === target) ?? detail.versions[detail.versions.length - 1] ?? null;
  }, [detail, viewVersion, showingCandidate]);

  const activeText = showingCandidate ? detail?.pending_candidate?.text ?? '' : activeVersionEntry?.text ?? detail?.text ?? '';
  const prevVersionEntry = useMemo(() => {
    if (!detail || !detail.versions.length) return null;
    if (compareVersion !== null) {
      return detail.versions.find((v) => v.version === compareVersion) ?? null;
    }
    if (showingCandidate) {
      return detail.versions.find((v) => v.version === detail.version) ?? detail.versions[detail.versions.length - 1];
    }
    const idx = detail.versions.findIndex((v) => v.version === (activeVersionEntry?.version ?? detail.version));
    return idx > 0 ? detail.versions[idx - 1] : detail.versions[0];
  }, [detail, compareVersion, showingCandidate, activeVersionEntry]);

  if (serviceUnavailable) {
    return (
      <div className="notice">
        <AlertTriangle size={16} />
        <span>Proposal Loop 后台服务未连接（{serviceUnavailable}），当前展示下方只读 proposal.md。</span>
      </div>
    );
  }

  const displayedApr =
    (showingCandidate ? detail?.pending_candidate?.apr_merit : null) ?? activeVersionEntry?.apr_merit ?? detail?.apr_merit ?? null;
  const baselineApr = detail?.baseline_apr_merit ?? null;
  const displayedFid =
    (showingCandidate ? detail?.pending_candidate?.rq_fidelity : null) ?? activeVersionEntry?.rq_fidelity ?? detail?.rq_fidelity ?? null;

  const isRunning = detail?.ui_state === 'running_round';
  const needOperator = opConfigured && !opAuthorized;

  return (
    <div className="proposal-loop-root">
      <Card className="proposal-loop-header-card">
        <div className="proposal-loop-toolbar">
          <div className="proposal-loop-title-group">
            <span className="eyebrow">PROPOSAL LOOP · LIVE ENGINE</span>
            <div className="proposal-loop-selector-row">
              {list.length > 0 ? (
                <select
                  aria-label="Select proposal draft"
                  value={selectedId ?? ''}
                  onChange={(e) => {
                    const id = e.target.value;
                    setSelectedId(id);
                    void loadDetail(id);
                  }}
                >
                  {list.map((item) => (
                    <option key={item.id} value={item.id}>
                      {item.title} (v{item.version})
                    </option>
                  ))}
                </select>
              ) : (
                <strong>尚未建立闭环草稿</strong>
              )}
              {detail && (
                <span className={`tag ${detail.phase === 'finalized' ? 'green' : detail.phase === 'phase_b_preregistration' ? 'indigo' : 'amber'}`}>
                  {detail.phase === 'finalized'
                    ? '已定稿导出'
                    : detail.phase === 'phase_b_preregistration'
                      ? 'Phase B · 预注册锁定'
                      : 'Phase A · APR 升维'}
                </span>
              )}
              {isRunning && (
                <span className="tag indigo">
                  ⏳ 运行中 · {detail?.workflow?.current_stage || 'processing'}
                </span>
              )}
            </div>
          </div>

          <div className="button-group">
            <input
              ref={uploadInputRef}
              type="file"
              accept=".md,.markdown,.txt,.pdf,.docx"
              style={{ display: 'none' }}
              onChange={(e) => {
                const f = e.target.files?.[0];
                if (f) void handleUploadFile(f);
                e.target.value = '';
              }}
            />
            <button
              type="button"
              disabled={Boolean(busyAction) || needOperator}
              onClick={() => uploadInputRef.current?.click()}
              title={needOperator ? '请先在下方解锁 Operator Passcode' : '上传 MD / PDF / DOCX 启动闭环'}
            >
              <Upload size={14} /> 上传 MD/PDF
            </button>
            {list.length === 0 && project.proposal && (
              <button
                type="button"
                className="primary"
                disabled={Boolean(busyAction) || needOperator}
                onClick={() => void importExistingProposal('proposal.md')}
              >
                <Sparkles size={14} /> 导入当前 proposal.md 启动闭环
              </button>
            )}
            <button type="button" onClick={() => void refresh()} disabled={loading} title="刷新 Proposal Loop 状态">
              <RefreshCw size={14} /> 刷新
            </button>
          </div>
        </div>

        {needOperator && (
          <form className="proposal-operator-bar" onSubmit={unlockOperator}>
            <Lock size={14} />
            <span>查看免密；执行升维、规范文献、确认 RQ 契约或定稿需解锁操作员口令：</span>
            <input
              type="password"
              value={opPasscode}
              onChange={(e) => setOpPasscode(e.target.value)}
              placeholder="Operator passcode"
              aria-label="Proposal Loop operator passcode"
            />
            <button type="submit" className="primary" disabled={opUnlocking || !opPasscode.trim()}>
              {opUnlocking ? '解锁中…' : '解锁'}
            </button>
          </form>
        )}

        {error && (
          <div className="error-box" role="alert">
            {error}
          </div>
        )}
        {notice && (
          <div className="notice">
            <CheckCircle2 size={15} />
            <span>{notice}</span>
          </div>
        )}
        {detail?.last_error && (
          <div className="error-box" role="alert">
            最近一次闭环错误：{detail.last_error}
          </div>
        )}
      </Card>

      {loading && !detail ? (
        <Card>
          <div className="loading-state" role="status">
            正在加载 Proposal Loop 闭环状态…
          </div>
        </Card>
      ) : !detail ? (
        <Card>
          <Empty
            title="当前项目尚未初始化 Proposal 闭环草稿"
            description="点击上方「导入当前 proposal.md 启动闭环」或「上传 MD/PDF」，即可开启 APR 立项评分、RQ Contract 保真门、文献去重超链接与多版本 Diff 迭代。"
          />
        </Card>
      ) : (
        <>
          {/* 1. APR 立项潜力评分卡 */}
          {displayedApr && (
            <Card className="proposal-guard-card">
              <div className="section-heading">
                <div>
                  <span className="eyebrow">APR 立项潜力 · {displayedApr.model}</span>
                  <h3>
                    Composite J {displayedApr.composite_j?.toFixed(2) ?? '—'} · Holistic {displayedApr.seats.holistic.toFixed(2)} · Priority{' '}
                    {displayedApr.conditional_priority.toFixed(2)}
                    {displayedApr.review_4dim?.mean != null ? ` · 4维 Review ${displayedApr.review_4dim.mean.toFixed(2)}` : ''}
                  </h3>
                </div>
                <div className="proposal-chip-row">
                  <span className="tag">Specialist {displayedApr.seats.specialist.toFixed(2)}</span>
                  <span className="tag">Neighbor {displayedApr.seats.neighbor.toFixed(2)}</span>
                  <span className="tag">Chair {displayedApr.seats.chair.toFixed(2)}</span>
                  {(displayedApr.outcome_screen?.excluded_count ?? 0) > 0 && (
                    <span className="tag amber">outcome_screen 过滤 {displayedApr.outcome_screen?.excluded_count} 句</span>
                  )}
                </div>
              </div>
              <div className="proposal-axes-grid">
                {Object.entries(AXES_ZH).map(([key, label]) => {
                  const val = displayedApr.axes?.[key];
                  const base = baselineApr?.axes?.[key];
                  const delta = val != null && base != null ? val - base : null;
                  return (
                    <div key={key} className="proposal-axis-chip">
                      <span>{label}</span>
                      <strong>{val != null ? val.toFixed(1) : '—'}</strong>
                      {delta !== null && Math.abs(delta) >= 0.05 && (
                        <small className={delta > 0 ? 'delta-up' : 'delta-down'}>
                          {delta > 0 ? `+${delta.toFixed(1)}` : delta.toFixed(1)}
                        </small>
                      )}
                    </div>
                  );
                })}
              </div>
              {(displayedApr.strength || displayedApr.objection) && (
                <div className="proposal-apr-notes">
                  {displayedApr.strength && (
                    <p>
                      <strong className="delta-up">Strength:</strong> {displayedApr.strength}
                    </p>
                  )}
                  {displayedApr.objection && (
                    <p>
                      <strong className="delta-down">Sharpest Objection:</strong> {displayedApr.objection}
                    </p>
                  )}
                </div>
              )}
            </Card>
          )}

          {/* 2. RQ Contract & RQ 保真门卡 (Hard Guard D) */}
          <Card className="proposal-guard-card">
            <div className="section-heading">
              <div className="proposal-inline-head">
                <ShieldCheck size={16} />
                <h3>RQ Contract &amp; 研究问题保真门 (Hard Guard D)</h3>
                {detail.rq_contract ? (
                  <span className={`tag ${detail.rq_contract.status === 'auto_extracted' ? 'amber' : 'green'}`}>
                    {detail.rq_contract.status === 'human_confirmed'
                      ? '已人工确认'
                      : detail.rq_contract.status === 'human_edited'
                        ? '已人工修订'
                        : '自动提取 · 待确认'}
                  </span>
                ) : (
                  <span className="tag">尚未提取契约</span>
                )}
                {displayedFid && (
                  <span className={`tag ${FIDELITY_LABEL[displayedFid.verdict]?.cls || ''}`}>
                    {FIDELITY_LABEL[displayedFid.verdict]?.text || displayedFid.verdict} · {displayedFid.fidelity_score.toFixed(1)}/5
                  </span>
                )}
              </div>
              <div className="button-group">
                {!detail.rq_contract ? (
                  <button
                    type="button"
                    disabled={Boolean(busyAction) || needOperator}
                    onClick={() => void runDecision('rq_contract_extract')}
                  >
                    {busyAction === 'rq_contract_extract' ? '提取中…' : '提取 RQ 契约'}
                  </button>
                ) : (
                  <>
                    <button
                      type="button"
                      disabled={Boolean(busyAction) || needOperator}
                      onClick={() => void runDecision('rq_contract_confirm')}
                    >
                      <Check size={13} /> 确认契约
                    </button>
                    <button type="button" disabled={Boolean(busyAction) || needOperator} onClick={startRqEdit}>
                      <Edit3 size={13} /> 编辑
                    </button>
                    <button
                      type="button"
                      disabled={Boolean(busyAction) || needOperator}
                      onClick={() => void runDecision('rq_fidelity_check', { all_versions: true })}
                    >
                      {busyAction === 'rq_fidelity_check' ? '核查中…' : '核查全版本保真'}
                    </button>
                    <button
                      type="button"
                      disabled={Boolean(busyAction) || needOperator}
                      onClick={() => void runDecision('rq_contract_regenerate')}
                    >
                      重提
                    </button>
                  </>
                )}
                <button type="button" onClick={() => setRqOpen((v) => !v)} aria-label="Toggle RQ Contract details">
                  {rqOpen ? <ChevronUp size={14} /> : <ChevronDown size={14} />}
                </button>
              </div>
            </div>

            {rqOpen && detail.rq_contract?.contract && !rqEditing && (
              <div className="proposal-rq-body">
                <p>
                  <strong>Core RQ:</strong> {detail.rq_contract.contract.core_rq}
                </p>
                <div className="proposal-rq-meta">
                  <span>
                    <strong>研究对象 (Unit):</strong> {detail.rq_contract.contract.unit_of_study || '—'}
                  </span>
                  <span>
                    <strong>核心构念 (Construct):</strong> {detail.rq_contract.contract.target_construct?.name || '—'}
                  </span>
                  <span>
                    <strong>主要结果 (Outcome):</strong> {detail.rq_contract.contract.primary_outcome || '—'}
                  </span>
                </div>
                {detail.rq_contract.contract.invariants?.length > 0 && (
                  <p className="muted">
                    <strong>不可变约束 (Invariants):</strong> {detail.rq_contract.contract.invariants.join('；')}
                  </p>
                )}
                {displayedFid?.drift_summary && (
                  <div className={`proposal-drift-box ${displayedFid.gate_passed === false ? 'failed' : 'passed'}`}>
                    <strong>
                      {displayedFid.gate_passed === false ? '⚠️ RQ 保真门未通过：' : '✓ 保真摘要：'}
                    </strong>
                    {displayedFid.drift_summary}
                  </div>
                )}
              </div>
            )}

            {rqEditing && (
              <div className="proposal-rq-editor">
                <label>
                  Core RQ
                  <textarea rows={2} value={rqCoreDraft} onChange={(e) => setRqCoreDraft(e.target.value)} />
                </label>
                <label>
                  Unit of Study
                  <input value={rqUnitDraft} onChange={(e) => setRqUnitDraft(e.target.value)} />
                </label>
                <label>
                  Primary Outcome
                  <input value={rqOutcomeDraft} onChange={(e) => setRqOutcomeDraft(e.target.value)} />
                </label>
                <label>
                  Invariants（每行一条）
                  <textarea rows={3} value={rqInvariantsDraft} onChange={(e) => setRqInvariantsDraft(e.target.value)} />
                </label>
                <div className="button-group">
                  <button type="button" className="primary" disabled={Boolean(busyAction)} onClick={saveRqContract}>
                    保存并确认 RQ Contract
                  </button>
                  <button type="button" onClick={() => setRqEditing(false)}>
                    取消
                  </button>
                </div>
              </div>
            )}
          </Card>

          {/* 3. 文献引用完整性校验条 (Hard Guard C) + 检索文献抽屉 */}
          <Card className="proposal-citation-card">
            <div className="proposal-citation-bar">
              <div>
                {detail.citation_audit && detail.citation_audit.has_references ? (
                  detail.citation_audit.ok ? (
                    <span className="citation-ok">
                      📚 引用校验通过 · {detail.citation_audit.reference_count} 篇（零重复 · [1..{detail.citation_audit.reference_count}] 顺序编号 · 含网页超链接）
                    </span>
                  ) : (
                    <span className="citation-bad">
                      ⚠️ 引用异常：
                      {[
                        detail.citation_audit.duplicate_count > 0 ? `重复 ${detail.citation_audit.duplicate_count} 篇` : '',
                        (detail.citation_audit.leftover_s_ids?.length ?? 0) > 0
                          ? `残留 ${detail.citation_audit.leftover_s_ids?.join(',')}`
                          : '',
                        (detail.citation_audit.gaps?.length ?? 0) > 0 ? `缺号 ${detail.citation_audit.gaps?.length} 处` : '',
                        (detail.citation_audit.out_of_order?.length ?? 0) > 0 ? '正文引用乱序' : '',
                        (detail.citation_audit.crammed_lines_count ?? 0) > 0
                          ? `单条混写多篇 ${detail.citation_audit.crammed_lines_count} 处`
                          : '',
                        (detail.citation_audit.broken_cites?.length ?? 0) > 0
                          ? `悬空引用 ${detail.citation_audit.broken_cites?.join(',')}`
                          : '',
                      ]
                        .filter(Boolean)
                        .join(' · ') || '请检查参考文献格式'}
                    </span>
                  )
                ) : (
                  <span className="muted">📚 尚未检测到 References 章节</span>
                )}
              </div>
              <div className="button-group">
                <button
                  type="button"
                  disabled={Boolean(busyAction) || needOperator}
                  onClick={() => void runDecision('canonicalize_citations')}
                >
                  {busyAction === 'canonicalize_citations' ? '规范化中…' : '🧹 一键规范引用并加超链接'}
                </button>
                <button type="button" onClick={() => setLitOpen((v) => !v)}>
                  <BookOpen size={13} /> 检索文献 {detail.literature_sources?.length ?? 0} 篇
                </button>
              </div>
            </div>

            {litOpen && (
              <div className="proposal-lit-drawer">
                {detail.literature_sources && detail.literature_sources.length > 0 ? (
                  <ul>
                    {detail.literature_sources.map((s) => {
                      const href =
                        s.url ||
                        (s.arxiv_id ? `https://arxiv.org/abs/${s.arxiv_id}` : s.doi ? `https://doi.org/${s.doi}` : '');
                      return (
                        <li key={s.id + (s.canonical_id || '')}>
                          <code>[{s.id}]</code> <strong>{s.title}</strong>
                          {s.year ? ` (${s.year})` : ''}
                          {s.arxiv_id ? ` · arXiv:${s.arxiv_id}` : ''}
                          {href && (
                            <>
                              {' '}
                              <a href={href} target="_blank" rel="noopener noreferrer" className="md-link">
                                打开原文 <ArrowUpRight size={11} />
                              </a>
                            </>
                          )}
                        </li>
                      );
                    })}
                  </ul>
                ) : (
                  <p className="muted">暂无持久化检索文献记录。</p>
                )}
              </div>
            )}
          </Card>

          {/* 4. Phase A 双正交候选择优对比卡 */}
          {detail.elevation_report && detail.elevation_report.candidates?.length > 0 && (
            <Card className="proposal-guard-card">
              <div className="section-heading">
                <div>
                  <span className="eyebrow">PHASE A ROUND {detail.elevation_report.round} · 双正交候选择优</span>
                  <h3>
                    J: {detail.elevation_report.prev_j.toFixed(2)} → {detail.elevation_report.winner_j.toFixed(2)}{' '}
                    {detail.elevation_report.rolled_back ? (
                      <span className="tag amber">↩ 单调/RQ 保护已回滚</span>
                    ) : (
                      <span className="tag green">✓ 胜出已提交</span>
                    )}
                  </h3>
                </div>
                {detail.pending_candidate && (
                  <button
                    type="button"
                    onClick={() => {
                      setViewVersion('candidate');
                      setViewMode('inline_diff');
                    }}
                  >
                    <GitCompare size={13} /> 预览待采纳候选 Diff
                  </button>
                )}
              </div>
              <div className="proposal-candidates-grid">
                {detail.elevation_report.candidates.map((c) => (
                  <div key={c.strategy} className={`proposal-candidate-tile ${c.is_winner ? 'winner' : ''}`}>
                    <div className="proposal-inline-head">
                      <strong>
                        {c.is_winner ? '🏆 ' : ''}
                        {c.strategy === 'mechanism_hardened' ? 'A · 机理加固+强基线' : 'B · 概念跃迁+广Reach'}
                      </strong>
                      {c.rq_gate_passed === false && <span className="tag red">RQ 漂移拦截</span>}
                      {c.rq_gate_passed === true && <span className="tag green">RQ 保真</span>}
                    </div>
                    <small className="muted">
                      J={c.composite_j.toFixed(2)}
                      {c.selection_score != null ? ` · Sel=${c.selection_score.toFixed(2)}` : ''} · Rev4=
                      {c.review4_mean?.toFixed(2) ?? '—'} · Pri={c.conditional_priority?.toFixed(2) ?? '—'} · Hol=
                      {c.holistic?.toFixed(2) ?? '—'}
                    </small>
                  </div>
                ))}
              </div>
            </Card>
          )}

          {/* 5. 正文阅读 / Diff / 在线微调 */}
          <Card className="proposal-reader-card">
            <div className="proposal-reader-toolbar">
              <div className="proposal-reader-controls">
                <label>
                  查看版本
                  <select
                    aria-label="Proposal version"
                    value={viewVersion === 'candidate' ? 'candidate' : String(activeVersionEntry?.version ?? detail.version)}
                    onChange={(e) => {
                      const val = e.target.value;
                      setViewVersion(val === 'candidate' ? 'candidate' : Number(val));
                    }}
                  >
                    {detail.versions.map((v) => (
                      <option key={v.version} value={String(v.version)}>
                        {v.label || `v${v.version}`}
                      </option>
                    ))}
                    {detail.pending_candidate && <option value="candidate">待采纳候选改写稿</option>}
                  </select>
                </label>

                {(viewMode === 'inline_diff' || viewMode === 'split_diff') && (
                  <label>
                    对比基线
                    <select
                      aria-label="Compare baseline version"
                      value={compareVersion !== null ? String(compareVersion) : 'auto'}
                      onChange={(e) => setCompareVersion(e.target.value === 'auto' ? null : Number(e.target.value))}
                    >
                      <option value="auto">上一版本</option>
                      {detail.versions.map((v) => (
                        <option key={v.version} value={String(v.version)}>
                          {v.label || `v${v.version}`}
                        </option>
                      ))}
                    </select>
                  </label>
                )}
              </div>

              <div className="tabs">
                {(
                  [
                    ['read', '阅读'],
                    ['inline_diff', '内联 Diff'],
                    ['split_diff', '分栏 Diff'],
                    ['edit', '微调正文'],
                  ] as const
                ).map(([m, lbl]) => (
                  <button
                    key={m}
                    type="button"
                    className={viewMode === m ? 'active' : ''}
                    onClick={() => {
                      if (m === 'edit') setEditText(activeText);
                      setViewMode(m);
                    }}
                  >
                    {lbl}
                  </button>
                ))}
              </div>
            </div>

            {viewMode === 'edit' ? (
              <div className="proposal-editor-box">
                <textarea
                  rows={18}
                  value={editText}
                  onChange={(e) => setEditText(e.target.value)}
                  aria-label="Edit proposal markdown"
                />
                <div className="button-group">
                  <button
                    type="button"
                    className="primary"
                    disabled={Boolean(busyAction) || needOperator || !editText.trim()}
                    onClick={() => void runDecision('edit', { text: editText })}
                  >
                    {busyAction === 'edit' ? '保存重评中…' : '保存新版本并重评'}
                  </button>
                  <button type="button" onClick={() => setViewMode('read')}>
                    取消
                  </button>
                </div>
              </div>
            ) : viewMode === 'inline_diff' || viewMode === 'split_diff' ? (
              <div className="document-scroll tall">
                <DiffBlocksView
                  oldText={prevVersionEntry?.text ?? ''}
                  newText={activeText}
                  split={viewMode === 'split_diff'}
                />
              </div>
            ) : (
              <div className="document-scroll tall">
                <Markdown text={activeText} />
              </div>
            )}
          </Card>

          {/* 6. 底部人类决策控制区 */}
          <Card className="proposal-action-card">
            <label>
              <span className="eyebrow">HUMAN IN THE LOOP · 下一轮指导</span>
              <textarea
                rows={2}
                value={feedback}
                onChange={(e) => setFeedback(e.target.value)}
                placeholder="（可选）输入你的修改要求、预算约束或审稿批注，点击下方继续下一轮闭环…"
              />
            </label>
            <div className="button-group proposal-action-buttons">
              <button
                type="button"
                className="primary"
                disabled={isRunning || Boolean(busyAction) || needOperator}
                onClick={() => void runDecision('approve_continue')}
              >
                <Sparkles size={14} /> {isRunning ? '本轮运行中…' : '继续下一轮 Phase A 升维'}
              </button>

              {detail.pending_candidate && (
                <button
                  type="button"
                  disabled={isRunning || Boolean(busyAction) || needOperator}
                  onClick={() => {
                    const fid = detail.pending_candidate?.rq_fidelity;
                    if (fid && fid.gate_passed === false) {
                      const ok = window.confirm(
                        `候选稿偏离了原稿的核心研究问题（${fid.gate_reason ?? fid.verdict}）。\n\n${fid.drift_summary}\n\n确定要改变研究问题并采纳吗？`,
                      );
                      if (!ok) return;
                      void runDecision('accept_candidate', { override_rq_drift: true });
                      return;
                    }
                    void runDecision('accept_candidate');
                  }}
                >
                  <Check size={14} /> 采纳候选改写
                </button>
              )}

              {detail.phase !== 'phase_b_preregistration' && detail.phase !== 'finalized' && (
                <button
                  type="button"
                  disabled={isRunning || Boolean(busyAction) || needOperator}
                  onClick={() => void runDecision('switch_to_phase_b')}
                >
                  <Lock size={14} /> 锁定方案进入 Phase B
                </button>
              )}

              {detail.versions.length > 1 && (
                <button
                  type="button"
                  disabled={isRunning || Boolean(busyAction) || needOperator}
                  onClick={() => void runDecision('revert')}
                >
                  <RotateCcw size={14} /> 回退上一版
                </button>
              )}

              <button
                type="button"
                disabled={isRunning || Boolean(busyAction) || needOperator}
                onClick={() => void runDecision('finalize')}
              >
                <FileCheck2 size={14} /> 确认定稿导出
              </button>
            </div>
          </Card>

          {/* 7. 定稿下游交接卡片（Experiments → APD → APR） */}
          {(detail.phase === 'finalized' || detail.ui_state === 'finalized') && (() => {
            const hs = detail.handoff_summary;
            const handoffReady = hs?.ready === true;
            const isFrozenIncomplete = !handoffReady && hs?.status === 'frozen_incomplete';
            const badgeText = handoffReady
              ? 'HANDOFF READY'
              : isFrozenIncomplete
                ? 'FROZEN · NOT EXECUTABLE'
                : 'HANDOFF INVALID';
            const badgeCls = handoffReady ? 'green' : isFrozenIncomplete ? 'amber' : 'red';
            const missingFiles = hs?.missing_files ?? [];
            const unresolvedClaims = hs?.unresolved_claims ?? [];
            const errors = hs?.errors ?? [];
            return (
              <Card className="proposal-action-card">
                <div className="section-heading">
                  <div>
                    <span className="eyebrow">DOWNSTREAM HANDOFF · 定稿提案交接至实验与论文闭环</span>
                    <h3>
                      {handoffReady
                        ? `已实时校验通过标准交接包（${hs?.claims_count ?? 0} 条已确认 Claim）`
                        : isFrozenIncomplete
                          ? '提案已冻结保存，但实验协议不完整（不可派发自动执行）'
                          : '交接包实时校验未通过（产物缺失或哈希不一致）'}
                    </h3>
                    <p className="muted">
                      包含 <code>proposal.md</code>、<code>proposal-requirements.json</code>（schema v2{' '}
                      <code>planned_protocol</code>）、<code>execution-protocol.json</code>、
                      <code>proposal_finalization.json</code>、<code>rq-contract.json</code>、
                      <code>workspace-capabilities.json</code> 与 <code>HANDOFF.jsonl</code>。
                      {hs?.requirements_sha256 && (
                        <>
                          {' '}
                          协议校验码 <code>{hs.requirements_sha256.slice(0, 12)}</code>。
                        </>
                      )}
                    </p>
                  </div>
                  <span className={`tag ${badgeCls}`}>{badgeText}</span>
                </div>

                {!handoffReady && (
                  <div className="notice slim">
                    <AlertTriangle size={14} />
                    <div>
                      <strong>当前禁止派发下游执行：</strong>
                      {missingFiles.length > 0 && (
                        <span>缺失文件：{missingFiles.map((f) => ` ${f}`).join('、')}。</span>
                      )}
                      {unresolvedClaims.length > 0 && (
                        <span>
                          {' '}
                          协议缺项：
                          {unresolvedClaims
                            .map((c) => `${c.id}(${(c.missing_fields ?? []).join('/') || c.gap || 'unresolved'})`)
                            .join('；')}
                          。
                        </span>
                      )}
                      {missingFiles.length === 0 && unresolvedClaims.length === 0 && (
                        <span>{errors.join('；') || '请重新确认定稿并检查工作区交接产物。'}</span>
                      )}
                    </div>
                  </div>
                )}

                {handoffCmdId && (
                  <div className="notice slim">
                    <CheckCircle2 size={14} /> 已向 PiWeb 派发下游闭环指令 <code>{handoffCmdId}</code>，请在上方{' '}
                    <strong>Research Command</strong> 卡片查看 Plan 并点击 <strong>Approve &amp; execute</strong> 启动实验与 APD/APR。
                  </div>
                )}

                <div className="button-group">
                  {opConfigured ? (
                    <button
                      type="button"
                      className="primary"
                      disabled={handoffBusy || needOperator || !handoffReady}
                      onClick={async () => {
                        if (!handoffReady || !hs?.fingerprint) return;
                        setHandoffBusy(true);
                        setError(null);
                        try {
                          const sha = hs.fingerprint.proposal_sha256.slice(0, 12);
                          const reqSha = hs.fingerprint.requirements_sha256.slice(0, 12);
                          const prompt = [
                            `Execute the finalized research proposal v${detail.version} ("${detail.title}") end-to-end from the confirmed handoff package in this project workspace:`,
                            `1. Read proposal.md (sha256 ${sha}), proposal-requirements.json (protocol_sha ${reqSha}), execution-protocol.json, rq-contract.json, workspace-capabilities.json, and proposal-literature.json.`,
                            `2. Implement and run all planned experiments, baselines, controls, and ablations covering every confirmed claim in proposal-requirements.json within workspace hardware/runtime limits; export clean APD long-format CSVs (group,method,dataset,metric,value,std,n,unit,higher_is_better,uncertainty,protocol) into paper/data/ aligned 1:1 with presentation.chart_requests, and append a sealed experiment hand-off JSONL entry to HANDOFF.jsonl bound to protocol_sha.`,
                            `3. Bootstrap/update paper/paper.yaml (enabling visuals.images with composition_library: builtin and omitting any non-ledger execution-record.json from writing.material_files) and paper/idea.md, then run APD paper drafting (apd_write_paper) and APR review (apr_review_paper).`,
                          ].join('\n');
                          const cmd = await commandApi.create(pid, 'experiments', prompt, hs.fingerprint);
                          setHandoffCmdId(cmd.id);
                          setNotice(`已派发下游实验与 APD/APR 交接指令 ${cmd.id}（已锁定协议 ${reqSha}），等待 Plan 确认后执行。`);
                          onCommandCreated?.(cmd);
                        } catch (err) {
                          setError((err as Error).message);
                        } finally {
                          setHandoffBusy(false);
                        }
                      }}
                    >
                      <FlaskConical size={14} />{' '}
                      {handoffBusy
                        ? '正在向 PiWeb 派发交接指令…'
                        : handoffReady
                          ? '一键交接并启动实验 + APD/APR（PiWeb Plan → 审批 → 执行）'
                          : '交接包未就绪，暂不可派发执行'}
                    </button>
                  ) : (
                    <span className="muted">
                      当前网关未启用 PiWeb Research Commands（需配置 <code>AICONF_OPERATOR_HASH_FILE</code> 与{' '}
                      <code>AICONF_PIWEB_URL</code> 才可从网页派发下游执行）。
                    </span>
                  )}
                </div>
              </Card>
            );
          })()}
        </>
      )}
    </div>
  );
}
