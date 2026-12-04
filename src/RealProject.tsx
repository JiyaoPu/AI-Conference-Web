import { useEffect, useMemo, useState, type ReactNode } from 'react';
import { ArrowUpRight, CheckCircle2, Database, Download, ExternalLink, FileCode2, FileText, FlaskConical, GitBranch, History, Lock, ShieldAlert, ShieldCheck, Table2, Target } from 'lucide-react';
import { ResponsiveContainer, LineChart, Line, XAxis, YAxis, CartesianGrid, Tooltip, Legend, BarChart, Bar } from 'recharts';
import type { Stage } from './types';
import { assetUrl } from './api';
import { AXES } from './demo';
import { Card, Empty, Modal, Stat } from './ui';
import { ProposalLoop } from './ProposalLoop';
import { commandApi, type HandoffVerification, type ResearchCommand } from './commands';

// ---------- Types: mirror the read-only gateway payload; nothing is synthesized here.
export interface Asset { url: string; label: string }
type Binding = { status: 'verified' | 'mismatch' | 'unverifiable'; matched?: number; total?: number; sourceSet?: string; note: string };
export interface RReview { id: string; version: string; date: string; score: number | null; dimensions: Record<string, number>; outcomes: Record<string, string>; duplicateOf: string | null; binding: string; findingsCount: number; reasons: string[]; source?: Asset | null; report?: Asset | null; findingsSource?: Asset | null; textBinding?: Binding }
interface LatexSet { kind: string; label: string; title: string; note: string; fileCount: number }
export interface RVersion { id: string; date: string; jobId?: string; pdfHash?: string; pdf?: Asset | null; pages?: number; targetPages?: number; buildStatus?: 'completed' | 'needs_repair'; deliveryStatus?: string; repairIssues?: string[]; kind: string; source?: Asset | null; reasons: string[]; reasonSource?: Asset | null; reasonKind?: string; reviews: RReview[]; origin?: string; apdInternalReview?: { round: string; score: number; n_findings: number }[]; latex?: LatexSet[] }
interface RDoc { title: string; asset: Asset; bytes: number; modified: string }
interface RTable { name: string; asset: Asset; modified: string; columns: string[]; rows: number; groups: { name: string; rows: number }[] }
interface RHandoff { time: string; identity: string; kind: string; protocolSha?: string; sealOk?: boolean; summary: string; claims: string[]; export?: string }
interface RJob { id: string; request: string; kind: string; status: string; created: string; finished: string | null }
export interface RealProjectData { id: string; name: string; subtitle: string; title: string; mappingNote?: string; requestedAlias?: string; runId: string; status: string; statusNote: string; statusSource?: Asset | null; updated: string | null; proposal?: Asset | null; proposalVersion: string; innovations: { title: string; summary: string; evidence: unknown; sourceIndex: number; source?: Asset | null }[]; versions: RVersion[]; reviews: RReview[]; latestReview: RReview | null; versionCount: number; archivedCount: number; latestVersion: string | null; versionSource?: Asset | null; warnings: string[]; real?: { workspace: string; handoff?: HandoffVerification | null; documents: Record<string, RDoc[]>; handoffs: RHandoff[]; tables: RTable[]; jobs: RJob[]; jobCounts: Record<string, number>; runningJobs: RJob[]; stats: Record<string, number>; warnings: string[] } }

const DIM_ORDER = ['originality', 'importance_of_research_question', 'claims_supported', 'experimental_soundness', 'writing_clarity', 'community_value', 'prior_work_contextualization'];
const COLORS = ['#6366f1', '#0ea5e9', '#22b8a0', '#f59e0b', '#ef4444', '#a855f7', '#64748b'];
const fmt = (s?: string | null) => s ? new Date(s).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }) : 'Not recorded';
const day = (s?: string | null) => s ? new Date(s).toLocaleDateString([], { dateStyle: 'medium' }) : '—';
const plain = (v: unknown): string => typeof v === 'string' ? v : v && typeof v === 'object' && 'primary' in v ? String((v as { primary: unknown }).primary) : '';
const sorted = <T,>(xs: T[], key: (x: T) => string) => xs.slice().sort((a, b) => key(a).localeCompare(key(b)));
export const realStats = (p: RealProjectData) => p.real?.stats ?? {};
const scored = (p: RealProjectData) => sorted(p.reviews.filter(r => r.score !== null && !r.duplicateOf), r => r.date);
const latestBuild = (p: RealProjectData) => sorted(p.versions, v => v.date).at(-1);
export const realStatusLabel = (p: RealProjectData) => p.status === 'Paused' ? 'Paused' : 'Recorded activity';

// ---------- Fetch helpers (GET only, cached per session)
const textCache = new Map<string, string>();
function useText(url?: string | null) {
  const [state, setState] = useState<{ text?: string; error?: string; loading: boolean }>({ loading: !!url });
  useEffect(() => {
    if (!url) { setState({ loading: false }); return; }
    if (textCache.has(url)) { setState({ text: textCache.get(url), loading: false }); return; }
    const ctrl = new AbortController(); setState({ loading: true });
    fetch(url, { signal: ctrl.signal }).then(async r => { if (!r.ok) throw new Error(`Source returned ${r.status}`); const t = await r.text(); textCache.set(url, t); setState({ text: t, loading: false }); })
      .catch(e => { if (e.name !== 'AbortError') setState({ error: e.message, loading: false }); });
    return () => ctrl.abort();
  }, [url]);
  return state;
}
const art = (a?: Asset | null) => a ? assetUrl(a.url) : undefined;

// ---------- Safe, minimal Markdown rendering (no HTML injection, safe http/https links)
function inline(text: string): ReactNode[] {
  const tokenRe = /(`[^`]+`|\*\*[^*]+\*\*|\[[^\]]+\]\(https?:\/\/[^)\s]+\))/g;
  return text.split(tokenRe).filter(Boolean).map((part, i) => {
    if (part.startsWith('`') && part.endsWith('`')) return <code key={i}>{part.slice(1, -1)}</code>;
    if (part.startsWith('**') && part.endsWith('**')) return <strong key={i}>{part.slice(2, -2)}</strong>;
    const m = /^\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)$/.exec(part);
    if (m) {
      return (
        <a key={i} className="md-link" href={m[2]} target="_blank" rel="noopener noreferrer">
          {m[1]}
        </a>
      );
    }
    return <span key={i}>{part}</span>;
  });
}
export function Markdown({ text }: { text: string }) {
  const out: ReactNode[] = []; const lines = text.split('\n'); let i = 0; let para: string[] = [];
  const flush = () => { if (para.length) { out.push(<p key={out.length}>{inline(para.join(' '))}</p>); para = []; } };
  while (i < lines.length) {
    const line = lines[i];
    if (line.startsWith('```')) { flush(); const code: string[] = []; i++; while (i < lines.length && !lines[i].startsWith('```')) code.push(lines[i++]); i++; out.push(<pre key={out.length}>{code.join('\n')}</pre>); continue; }
    const h = /^(#{1,6})\s+(.*)$/.exec(line);
    if (h) { flush(); const level = Math.min(h[1].length + 1, 6); const Tag = `h${level}` as 'h2'; out.push(<Tag key={out.length}>{inline(h[2])}</Tag>); i++; continue; }
    if (line.trim().startsWith('|')) { flush(); const rows: string[][] = []; while (i < lines.length && lines[i].trim().startsWith('|')) { const cells = lines[i].trim().replace(/^\||\|$/g, '').split('|').map(c => c.trim()); if (!cells.every(c => /^:?-{2,}:?$/.test(c))) rows.push(cells); i++; } out.push(<div className="table-scroll" key={out.length}><table><thead><tr>{rows[0]?.map((c, k) => <th key={k}>{inline(c)}</th>)}</tr></thead><tbody>{rows.slice(1).map((r, k) => <tr key={k}>{r.map((c, n) => <td key={n}>{inline(c)}</td>)}</tr>)}</tbody></table></div>); continue; }
    const li = /^\s*([-*+]|\d+\.)\s+(.*)$/.exec(line);
    if (li) { flush(); const items: string[] = []; const ordered = /\d/.test(li[1]); while (i < lines.length) { const m = /^\s*([-*+]|\d+\.)\s+(.*)$/.exec(lines[i]); if (m) { items.push(m[2]); i++; } else if (lines[i].trim() && /^\s{2,}/.test(lines[i]) && items.length) { items[items.length - 1] += ' ' + lines[i].trim(); i++; } else break; } const L = ordered ? 'ol' : 'ul'; out.push(<L key={out.length}>{items.map((t, k) => <li key={k}>{inline(t)}</li>)}</L>); continue; }
    if (!line.trim()) { flush(); i++; continue; }
    para.push(line.trim()); i++;
  }
  flush();
  return <div className="markdown-body">{out}</div>;
}

function Source({ asset, children }: { asset?: Asset | null; children?: ReactNode }) {
  return asset ? <a className="source-link" href={art(asset)} target="_blank" rel="noreferrer" title={asset.label}>{children ?? 'Source'} <ExternalLink size={11} /></a> : null;
}
export function DocumentModal({ doc, onClose }: { doc: { title: string; asset: Asset }; onClose: () => void }) {
  const { text, error, loading } = useText(art(doc.asset));
  return <Modal title={doc.title} onClose={onClose} wide><p className="muted source-path"><Database size={12} /> {doc.asset.label} · <Source asset={doc.asset}>Open raw file</Source></p>{loading && <div role="status" className="loading-state">Reading source…</div>}{error && <div className="error-box" role="alert">{error}</div>}{text !== undefined && <div className="document-scroll">{/\.md$/i.test(doc.asset.label) ? <Markdown text={text} /> : <pre>{text}</pre>}</div>}</Modal>;
}
function BindingBadge({ b }: { b?: Binding }) {
  if (!b) return <span className="tag">BINDING NOT CHECKED</span>;
  return <span className={`tag ${b.status === 'verified' ? 'green' : b.status === 'mismatch' ? 'amber' : ''}`} title={b.note}>{b.status === 'verified' ? `TEXT VERIFIED ${b.matched}/${b.total}` : b.status === 'mismatch' ? `TEXT MISMATCH ${b.matched}/${b.total}` : 'TEXT UNVERIFIABLE'}</span>;
}
const DocList = ({ docs, open }: { docs?: RDoc[]; open: (d: RDoc) => void }) => docs?.length ? <div className="doc-list">{docs.map(d => <button key={d.asset.url} onClick={() => open(d)}><FileText size={16} /><span><strong>{d.title}</strong><small>{(d.bytes / 1024).toFixed(0)} KB · modified {fmt(d.modified)}</small></span><ArrowUpRight size={14} /></button>)}</div> : <p className="muted">No documents of this type are registered.</p>;

// ---------- Project card for All Projects
export function RealProjectCard({ p, onOpen }: { p: RealProjectData; onOpen: () => void }) {
  const s = realStats(p); const r = p.latestReview;
  return <button className="real-project-card" onClick={onOpen} aria-label={`Open real project ${p.name}`}><div className="project-card-top"><span className="project-icon real"><Lock size={20} /></span><span className="tag green">REAL PROJECT · READ ONLY</span><ArrowUpRight size={18} /></div><span className="eyebrow">{p.name} · {p.subtitle}</span><h2>{p.title}</h2><div className="project-metrics"><div><span>Recorded status</span><strong>{realStatusLabel(p)}</strong></div><div><span>Paper versions</span><strong>{p.versionCount}</strong></div><div><span>APR reviews</span><strong>{p.reviews.length}</strong></div></div>{r && <div className="project-apr"><span>Latest APR · {r.version} · {day(r.date)}</span><div>{DIM_ORDER.slice(0, 3).map(k => <span key={k}>{AXES[k]} <b>{r.dimensions[k]}/10</b></span>)}</div><small>+ 4 dimensions · from recorded review package</small></div>}<div className="project-footer"><span className="tag">{s.pdfRetained ?? p.archivedCount} PDFs · {s.latexRetained ?? 0} LaTeX sets retained</span><span>Updated {day(p.updated)}</span></div></button>;
}

// ---------- Workspace
export function RealWorkspace({
  p,
  stage,
  navigate,
  operatorConfigured = false,
  operatorAuthorized = false,
  onCommandCreated,
}: {
  p: RealProjectData;
  stage: Stage;
  navigate: (s: Stage) => void;
  operatorConfigured?: boolean;
  operatorAuthorized?: boolean;
  onCommandCreated?: (cmd: ResearchCommand) => void;
}) {
  const [doc, setDoc] = useState<RDoc | null>(null);
  const [version, setVersion] = useState<string>(latestBuild(p)?.id ?? '');
  const [review, setReview] = useState<string>(scored(p).at(-1)?.id ?? p.reviews.at(-1)?.id ?? '');
  const openVersion = (id: string) => { setVersion(id); navigate('paper'); };
  const openReview = (id: string) => { setReview(id); navigate('review'); };
  return <>
    <div className="notice real-notice"><ShieldCheck size={17} /><span>{stage === 'proposal' ? <><strong>Real research records · Proposal Loop connected.</strong> Reads live drafts, APR Merit, RQ Contract &amp; citations from the local Proposal Loop service; write actions require operator unlock.</> : <><strong>Real research records · read only.</strong> Every value below is read from existing APD/APR files and the job database. Nothing is generated, executed or written. Missing records are shown as missing.</>}</span></div>
    {p.mappingNote && <div className="notice slim">{p.mappingNote}</div>}
    {stage === 'overview' && <RealOverview p={p} navigate={navigate} openVersion={openVersion} openReview={openReview} />}
    {stage === 'proposal' && <RealProposal p={p} open={setDoc} onCommandCreated={onCommandCreated} />}
    {stage === 'experiments' && <RealExperiments p={p} open={setDoc} />}
    {(stage === 'paper' || stage === 'final') && <RealPaper p={p} selected={stage === 'final' ? latestBuild(p)?.id ?? '' : version} setSelected={setVersion} final={stage === 'final'} openReview={openReview} open={setDoc} />}
    {stage === 'review' && <RealReview p={p} selected={review} setSelected={setReview} openVersion={openVersion} operatorConfigured={operatorConfigured} operatorAuthorized={operatorAuthorized} onCommandCreated={onCommandCreated} />}
    {stage === 'history' && <RealHistory p={p} openVersion={openVersion} openReview={openReview} />}
    {doc && <DocumentModal doc={doc} onClose={() => setDoc(null)} />}
  </>;
}

function StatusFacts({ p }: { p: RealProjectData }) {
  const running = p.real?.runningJobs ?? [];
  return <div className="status-facts"><div><span>Status marker</span><strong>{p.status}</strong><small>{p.statusNote} <Source asset={p.statusSource} /></small></div><div><span>Job database</span><strong>{running.length ? `${running.length} job${running.length > 1 ? 's' : ''} recorded as running` : 'No job recorded as running'}</strong><small>{running.map(j => `${j.kind} ${j.request} since ${fmt(j.created)}`).join(' · ') || 'Recorded job states only; not a live process check.'}</small></div><div><span>Latest recorded activity</span><strong>{fmt(p.updated)}</strong><small>Latest build or APR record timestamp</small></div></div>;
}

function RealOverview({ p, navigate, openVersion, openReview }: { p: RealProjectData; navigate: (s: Stage) => void; openVersion: (id: string) => void; openReview: (id: string) => void }) {
  const s = realStats(p); const r = p.latestReview; const v = latestBuild(p); const jc = p.real?.jobCounts ?? {};
  return <>
    <Card className="real-hero"><span className="tag green">{p.name} · REAL PROJECT</span><h2>{p.title}</h2><p className="muted">{p.subtitle} · APD run <code>{p.runId}</code> · Proposal {p.proposalVersion}</p><StatusFacts p={p} /></Card>
    <div className="stats-grid">
      <Stat label="Paper versions (APD builds)" value={s.versions ?? p.versionCount} detail={`${s.pdfRetained ?? p.archivedCount} PDFs and ${s.latexRetained ?? 0} LaTeX sets retained`} />
      <Stat label="APR reviews" value={s.reviews ?? p.reviews.length} detail={`${s.bindingsVerified ?? 0} reviewed-text hashes verified · ${s.reviewsDuplicate ?? 0} duplicate`} />
      <Stat label="Experiment records" value={s.handoffs ? `${s.handoffs} hand-offs` : `${s.resultTables ?? 0} tables`} detail={`${s.resultTables ?? 0} exported result tables · ${(s.resultRows ?? 0).toLocaleString()} rows`} />
      <Stat label="APD / APR jobs" value={(s.writeJobs ?? 0) + (s.reviewJobs ?? 0)} detail={Object.entries(jc).map(([k, n]) => `${k} ${n}`).join(' · ') || 'No job records'} />
    </div>
    <Card><div className="section-heading"><div><h3>Recorded research loop</h3><p>Counts come from the archive, job database and exported records.</p></div><button className="text-button" onClick={() => navigate('history')}>Open full history <ArrowUpRight size={14} /></button></div><div className="workflow-strip">{([['proposal', Target, `Proposal ${p.proposalVersion}`, `${p.innovations.length} source-backed contributions`], ['experiments', FlaskConical, 'Experiments', s.handoffs ? `${s.handoffs} hand-offs` : `${s.resultTables} result tables`], ['paper', FileText, 'APD builds', `${s.versions} versions · latest ${v?.id ?? '—'}`], ['review', CheckCircle2, 'APR reviews', `${s.reviews} reviews · latest ${r?.version ?? '—'}`]] as [Stage, typeof Target, string, string][]).map(([id, Icon, label, detail]) => <div key={id}><button className="workflow-step" onClick={() => navigate(id)}><span><Icon /></span><strong>{label}</strong><small>{detail}</small></button></div>)}</div></Card>
    <div className="two-columns">
      <Card><h3>Core contributions</h3><p className="muted">Titles are curated labels; the evidence is quoted verbatim from <code>paper.yaml</code> and hash-checked.</p>{p.innovations.map((n, i) => <div className="live-innovation" key={n.title}><span>0{i + 1}</span><div><h4>{n.title}</h4><p>{n.summary}</p><blockquote>{plain(n.evidence)}</blockquote><Source asset={n.source}>paper.yaml contribution {n.sourceIndex}</Source></div></div>)}{!p.innovations.length && <p>No verified contribution mapping is available; none has been invented.</p>}</Card>
      <Card><h3>Latest APR · {r ? `${r.version} · ${fmt(r.date)}` : 'none'}</h3>{r ? <><div className="mini-scores">{DIM_ORDER.map(k => <div key={k}><span>{AXES[k]}</span><strong>{r.dimensions[k] ?? '—'}<small>/10</small></strong></div>)}</div><p className="muted">Seven-dimension mean {r.score?.toFixed(2) ?? '—'} (derived by the dashboard; APR itself records no overall score).</p><BindingBadge b={r.textBinding} /><div className="button-group"><button onClick={() => openReview(r.id)}>Open review</button>{v && <button onClick={() => openVersion(v.id)}>Open latest build {v.id}</button>}</div></> : <p>No scored APR review is recorded.</p>}</Card>
    </div>
    {Object.entries([...p.warnings, ...(p.real?.warnings ?? [])].reduce<Record<string, number>>((m, w) => ({ ...m, [w]: (m[w] ?? 0) + 1 }), {})).map(([w, n]) => <div className="notice" key={w}><ShieldAlert size={15} /> {w}{n > 1 ? ` (×${n})` : ''}</div>)}
  </>;
}

function RealProposal({ p, open, onCommandCreated }: { p: RealProjectData; open: (d: RDoc) => void; onCommandCreated?: (cmd: ResearchCommand) => void }) {
  const [fallbackOnly, setFallbackOnly] = useState(false);
  const [hasLoopDraft, setHasLoopDraft] = useState(true);
  const { text, error, loading } = useText(art(p.proposal));

  useEffect(() => {
    setFallbackOnly(false);
    setHasLoopDraft(true);
  }, [p.id]);

  return <>
    <ProposalLoop
      project={p}
      onFallbackOnly={() => setFallbackOnly(true)}
      onHasDraftChange={setHasLoopDraft}
      onCommandCreated={onCommandCreated}
    />
    {(fallbackOnly || !hasLoopDraft) && (
      <Card>
        <div className="section-heading">
          <div>
            <span className="eyebrow">RESEARCH PROPOSAL {p.proposalVersion.toUpperCase()}</span>
            <h3>{p.proposal?.label ?? 'Proposal not registered'}</h3>
          </div>
          <Source asset={p.proposal}>Raw file</Source>
        </div>
        {loading && <div className="loading-state" role="status">Reading proposal…</div>}
        {error && <div className="error-box" role="alert">{error}</div>}
        {text !== undefined && <div className="document-scroll tall"><Markdown text={text} /></div>}
        {!p.proposal && <Empty title="No proposal file registered" description="The registry does not point to a proposal for this project." />}
      </Card>
    )}
    <div className="two-columns proposal-real">
      <Card>
        <h3>Core innovations</h3>
        {p.innovations.map((n, i) => <div className="live-innovation" key={n.title}><span>0{i + 1}</span><div><h4>{n.title}</h4><blockquote>{plain(n.evidence)}</blockquote><Source asset={n.source}>paper.yaml #{n.sourceIndex}</Source></div></div>)}
        {!p.innovations.length && <p className="muted">No verified contribution mapping in <code>paper.yaml</code> yet.</p>}
      </Card>
      <Card>
        <h3>Proposal iterations &amp; program documents</h3>
        <DocList docs={p.real?.documents.proposal} open={open} />
      </Card>
    </div>
  </>;
}

// ---------- Experiments
function parseCsv(text: string): string[][] {
  const rows: string[][] = []; let row: string[] = []; let cell = ''; let quoted = false;
  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    if (quoted) { if (c === '"' && text[i + 1] === '"') { cell += '"'; i++; } else if (c === '"') quoted = false; else cell += c; }
    else if (c === '"') quoted = true; else if (c === ',') { row.push(cell); cell = ''; } else if (c === '\n') { row.push(cell); rows.push(row); row = []; cell = ''; } else if (c !== '\r') cell += c;
  }
  if (cell || row.length) { row.push(cell); rows.push(row); }
  return rows;
}
function TableViewer({ table }: { table: RTable }) {
  const { text, error, loading } = useText(art(table.asset));
  const [group, setGroup] = useState(table.groups[0]?.name ?? '');
  const rows = useMemo(() => text ? parseCsv(text) : [], [text]);
  const header = rows[0] ?? []; const gi = header.indexOf('group'); const vi = header.indexOf('value'); const mi = header.indexOf('method'); const di = header.indexOf('dataset'); const ki = header.indexOf('metric');
  const body = rows.slice(1).filter(r => r.length > 1 && (gi < 0 || !group || r[gi] === group));
  const chart = vi >= 0 && mi >= 0 && body.length <= 40 && body.every(r => r[vi] !== '' && !isNaN(Number(r[vi]))) ? body.map(r => ({ name: [r[mi], di >= 0 ? r[di] : '', ki >= 0 ? r[ki] : ''].filter(Boolean).join(' · ').slice(0, 60), value: Number(r[vi]) })) : null;
  return <div className="table-viewer"><div className="section-heading"><div><h3><Table2 size={16} /> {table.name}</h3><p>{table.rows.toLocaleString()} rows · {table.columns.length} columns · exported {fmt(table.modified)} · <Source asset={table.asset}>raw CSV</Source></p></div>{table.groups.length > 0 && <select aria-label="Result group" value={group} onChange={e => setGroup(e.target.value)}>{table.groups.map(g => <option key={g.name} value={g.name}>{g.name} ({g.rows})</option>)}</select>}</div>{loading && <div role="status" className="loading-state">Reading CSV…</div>}{error && <div className="error-box" role="alert">{error}</div>}{chart && <div className="chart" role="img" aria-label={`Recorded values for ${group}`}><ResponsiveContainer width="100%" height={Math.max(160, chart.length * 26)}><BarChart data={chart} layout="vertical" margin={{ left: 10, right: 20 }}><CartesianGrid horizontal={false} strokeDasharray="3 3" /><XAxis type="number" /><YAxis type="category" dataKey="name" width={260} tick={{ fontSize: 10 }} /><Tooltip /><Bar dataKey="value" fill="#6366f1" isAnimationActive={false} /></BarChart></ResponsiveContainer><p className="muted">Recorded <code>value</code> column only; uncertainty columns are in the table.</p></div>}{rows.length > 0 && <div className="table-scroll"><table><thead><tr>{header.map(h => <th key={h}>{h}</th>)}</tr></thead><tbody>{body.slice(0, 300).map((r, i) => <tr key={i}>{header.map((_, k) => <td key={k}>{r[k]}</td>)}</tr>)}</tbody></table></div>}{body.length > 300 && <p className="muted">Showing first 300 of {body.length} rows in this group. Open the raw CSV for all rows.</p>}</div>;
}
function RealExperiments({ p, open }: { p: RealProjectData; open: (d: RDoc) => void }) {
  const real = p.real; const [table, setTable] = useState<string>(real?.tables[0]?.name ?? ''); const [query, setQuery] = useState(''); const [all, setAll] = useState(false);
  if (!real) return <Card><Empty title="Experiment records unavailable" description="The gateway did not return real-project records." /></Card>;
  const t = real.tables.find(x => x.name === table); const handoffs = sorted(real.handoffs, h => h.time).reverse();
  const tables = real.tables.filter(x => x.name.toLowerCase().includes(query.toLowerCase()));
  return <>
    <div className="stats-grid"><Stat label="Experiment hand-offs" value={real.handoffs.length || '—'} detail={real.handoffs.length ? `${real.handoffs.filter(h => h.sealOk).length} with seal_ok = true` : 'No structured hand-off file'} /><Stat label="Exported result tables" value={real.tables.length} detail={`${real.stats.resultRows.toLocaleString()} rows used by APD`} /><Stat label="Experiment documents" value={real.documents.experiments?.length ?? 0} detail="Logs, protocols, sealed results" /><Stat label="Reruns triggered here" value="0" detail="Read-only view; nothing is executed" /></div>
    {real.handoffs.length > 0 && <Card><div className="section-heading"><div><h3>Experiment hand-offs · {real.handoffs.length}</h3><p>Structured records from <code>HANDOFF.jsonl</code>, newest first. Seal status and protocol hashes are as recorded.</p></div></div><div className="handoff-list">{(all ? handoffs : handoffs.slice(0, 8)).map((h, i) => <details key={i} className="handoff"><summary><span className={`tag ${h.sealOk ? 'green' : 'amber'}`}>{h.sealOk ? 'SEAL OK' : 'SEAL NOT OK'}</span><strong>{h.identity}</strong><span className="subtle">{h.kind} · {fmt(h.time)}</span></summary><p>{h.summary}</p>{h.claims.length > 0 && <ul>{h.claims.map((c, k) => <li key={k}>{c}</li>)}</ul>}<small className="muted">Protocol {h.protocolSha?.slice(0, 16) ?? 'not recorded'}… · {h.export ?? 'no export recorded'}</small></details>)}</div>{handoffs.length > 8 && <button onClick={() => setAll(!all)}>{all ? 'Show fewer' : `Show all ${handoffs.length} hand-offs`}</button>}</Card>}
    <Card><div className="section-heading"><div><h3>Exported experiment results</h3><p>CSV tables in <code>paper/data/</code>, the exact inputs APD binds into the paper.</p></div><input aria-label="Filter result tables" placeholder="Filter tables…" value={query} onChange={e => setQuery(e.target.value)} /></div><div className="results-layout"><div className="results-list">{tables.map(x => <button key={x.name} className={x.name === table ? 'active' : ''} onClick={() => setTable(x.name)}><strong>{x.name.replace(/\.csv$/, '')}</strong><small>{x.rows} rows · {x.groups.length || 'no'} groups</small></button>)}</div>{t ? <TableViewer key={t.name} table={t} /> : <Empty title="No result table selected" description="Choose a table to view its recorded values." />}</div></Card>
    <Card><h3>Experiment logs, protocols & sealed results</h3><DocList docs={real.documents.experiments} open={open} /></Card>
  </>;
}

// ---------- APD: versions, PDF, LaTeX
function LatexBrowser({ p, v }: { p: RealProjectData; v: RVersion }) {
  const listing = useText(v.latex?.length ? `/api/live/latex/${encodeURIComponent(p.id)}/${encodeURIComponent(v.id)}` : null);
  const data = useMemo(() => { try { return listing.text ? JSON.parse(listing.text) as { sets: (LatexSet & { files: { name: string; size: number; sha256: string; url: string }[] })[] } : null; } catch { return null; } }, [listing.text]);
  const [file, setFile] = useState<{ set: number; name: string; url: string } | null>(null);
  useEffect(() => { const s = data?.sets[0]; const f = s?.files.find(f => /abstract\.tex$/.test(f.name)) ?? s?.files[0]; setFile(f ? { set: 0, name: f.name, url: f.url } : null); }, [data]);
  const content = useText(file?.url);
  if (!v.latex?.length) return <Empty title="LaTeX source not retained for this build" description="The archive keeps no source files for this version. Nothing is reconstructed." />;
  return <div className="latex-browser"><div className="latex-files">{listing.loading && <div className="loading-state" role="status">Listing sources…</div>}{listing.error && <div className="error-box">{listing.error}</div>}{data?.sets.map((s, si) => <div key={si}><span className="eyebrow">{s.title}</span><small className="muted">{s.note}</small>{s.files.map(f => <button key={f.name} className={file?.url === f.url ? 'active' : ''} onClick={() => setFile({ set: si, name: f.name, url: f.url })}><FileCode2 size={13} />{f.name}</button>)}</div>)}</div><div className="latex-view">{file && <div className="latex-head"><strong>{file.name}</strong><a href={file.url} target="_blank" rel="noreferrer">Raw <ExternalLink size={11} /></a></div>}{content.loading && <div className="loading-state" role="status">Reading file…</div>}{content.error && <div className="error-box">{content.error}</div>}{content.text !== undefined && <pre className="latex-source">{content.text}</pre>}</div></div>;
}
function RealPaper({ p, selected, setSelected, final, openReview, open }: { p: RealProjectData; selected: string; setSelected: (id: string) => void; final: boolean; openReview: (id: string) => void; open: (d: RDoc) => void }) {
  const versions = sorted(p.versions, x => x.date).reverse(); const v = p.versions.find(x => x.id === selected) ?? versions[0];
  const [tab, setTab] = useState<'PDF' | 'LaTeX' | 'Context'>(v?.pdf ? 'PDF' : 'LaTeX'); const [filter, setFilter] = useState('all');
  if (!v) return <Card><Empty title="No paper builds recorded" description="No APD build record exists for this project." /></Card>;
  const shown = versions.filter(x => filter === 'all' || (filter === 'pdf' ? x.pdf : filter === 'latex' ? x.latex?.length : x.reviews.length));
  return <>
    {final && <div className="notice"><ShieldAlert size={15} /> The backend records no final or submitted version. This page shows the latest recorded build, {v.id}.</div>}
    <div className="paper-real-layout">
      {!final && <Card className="version-rail"><div className="section-heading"><h3>{p.versions.length} versions</h3><select aria-label="Filter versions" value={filter} onChange={e => setFilter(e.target.value)}><option value="all">All builds</option><option value="pdf">With PDF</option><option value="latex">With LaTeX</option><option value="reviewed">With APR</option></select></div><div className="version-scroll">{shown.map(x => <button key={x.id} className={x.id === v.id ? 'active' : ''} onClick={() => setSelected(x.id)}><strong>{x.id}</strong><small>{day(x.date)} · {x.pages ? `${x.pages} pp` : 'pages n/a'}</small><span><span className={`tag ${x.buildStatus === 'needs_repair' ? 'amber' : 'green'}`}>{x.buildStatus === 'needs_repair' ? 'NEEDS REPAIR' : 'COMPLETED'}</span>{x.pdf ? <i className="dot ok" title="PDF retained" /> : <i className="dot" title="No PDF retained" />}{x.latex?.length ? <i className="dot tex" title="LaTeX retained" /> : null}{x.reviews.length ? <b>{x.reviews.length} APR</b> : null}</span></button>)}</div></Card>}
      <Card className="version-detail"><div className="section-heading"><div><span className="eyebrow">{v.kind.toUpperCase()}</span><div className="proposal-inline-head"><h3>{v.id} · {fmt(v.date)}</h3><span className={`tag ${v.buildStatus === 'needs_repair' ? 'amber' : 'green'}`}>{v.buildStatus === 'needs_repair' ? 'NEEDS LAYOUT REPAIR' : 'COMPLETED'}</span></div><p className="muted">{v.pages ? `${v.pages}${v.targetPages ? ` / ${v.targetPages} target` : ''} pages · ` : ''}{v.origin ? `origin ${v.origin} · ` : ''}{v.jobId ? <>APD job <code>{v.jobId.slice(0, 12)}</code></> : 'no APD job recorded'}</p></div><div className="tabs">{(['PDF', 'LaTeX', 'Context'] as const).map(t => <button key={t} className={tab === t ? 'active' : ''} onClick={() => setTab(t)}>{t}</button>)}</div></div>
        {v.buildStatus === 'needs_repair' && <div className="notice"><ShieldAlert size={16} /><div><strong>Draft compiled · needs layout repair ({v.deliveryStatus || 'draft_needs_layout_repair'}).</strong>{v.repairIssues && v.repairIssues.length > 0 && <ul>{v.repairIssues.map(issue => <li key={issue}>{issue}</li>)}</ul>}</div></div>}
        {tab === 'PDF' && (v.pdf ? <><div className="pdf-actions"><span className="tag green">SHA-256 VERIFIED {v.pdfHash?.slice(0, 12)}</span><a className="button" href={art(v.pdf)} target="_blank" rel="noreferrer"><Download size={14} /> Open / download PDF</a></div><iframe className="real-pdf" title={`Paper ${v.id} PDF`} src={art(v.pdf)} /></> : <Empty title="PDF not retained for this build" description={`The build record exists${v.pdfHash ? ` (recorded hash ${v.pdfHash.slice(0, 12)}…)` : ''}, but no file with that hash is retained. Nothing is reconstructed.`} />)}
        {tab === 'LaTeX' && <LatexBrowser p={p} v={v} />}
        {tab === 'Context' && <div className="context-grid"><div><h4>Revision inputs recorded for this build</h4><p className="muted">{v.reasonKind}</p>{v.reasons.length ? <ul>{v.reasons.map(r => <li key={r}>{r}</li>)}</ul> : <p>None recorded.</p>}<Source asset={v.reasonSource}>Source</Source></div><div><h4>APR reviews of this build</h4>{v.reviews.length ? v.reviews.map(r => <button key={r.id} className="review-chip" onClick={() => openReview(r.id)}>{fmt(r.date)} · mean {r.score?.toFixed(2) ?? '—'} <BindingBadge b={p.reviews.find(x => x.id === r.id)?.textBinding} /></button>) : <p>No APR review is associated with this build.</p>}</div>{v.apdInternalReview && v.apdInternalReview.length > 0 && <div><h4>APD internal self-review</h4><p className="muted">APD's own pre-release check, not APR.</p>{v.apdInternalReview.map(a => <p key={a.round}>{a.round}: {a.score} · {a.n_findings} findings</p>)}</div>}<div><h4>Provenance</h4><p className="muted">PDF: {v.pdf?.label ?? 'not retained'}</p>{v.latex?.map(s => <p className="muted" key={s.label}>{s.title}: {s.label} ({s.fileCount} files)</p>)}<Source asset={v.source}>version.json</Source> <Source asset={p.versionSource}>Version index</Source></div></div>}
      </Card>
    </div>
    {!final && <Card><h3>APD logs</h3><DocList docs={p.real?.documents.apd} open={open} /></Card>}
  </>;
}

// ---------- APR
function RealReview({
  p,
  selected,
  setSelected,
  openVersion,
  operatorConfigured = false,
  operatorAuthorized = false,
  onCommandCreated,
}: {
  p: RealProjectData;
  selected: string;
  setSelected: (id: string) => void;
  openVersion: (id: string) => void;
  operatorConfigured?: boolean;
  operatorAuthorized?: boolean;
  onCommandCreated?: (cmd: ResearchCommand) => void;
}) {
  const [dims, setDims] = useState<string[]>(DIM_ORDER); const [showMean, setShowMean] = useState(true);
  const [handoffBusy, setHandoffBusy] = useState(false);
  const [handoffCmdId, setHandoffCmdId] = useState<string | null>(null);
  const [handoffErr, setHandoffErr] = useState<string | null>(null);
  const reviews = sorted(p.reviews, r => r.date); const r = p.reviews.find(x => x.id === selected) ?? reviews.at(-1);
  const data = reviews.filter(x => x.score !== null).map((x, i) => ({ n: i + 1, label: `${x.version}`, date: day(x.date), mean: x.score, ...x.dimensions }));
  const report = useText(art(r?.report));
  if (!r) return <Card><Empty title="No APR reviews recorded" description="No APR review package exists for this project." /></Card>;
  const s = realStats(p);
  const hs = p.real?.handoff ?? null;
  const handoffReady = hs?.ready === true && Boolean(hs.fingerprint);
  const handoffBadgeText = handoffReady
    ? 'HANDOFF READY'
    : hs?.status === 'frozen_incomplete'
      ? 'FROZEN · NOT EXECUTABLE'
      : hs?.present
        ? 'HANDOFF INVALID'
        : 'NO VERIFIED HANDOFF';
  const handoffBadgeCls = handoffReady ? 'green' : hs?.status === 'frozen_incomplete' ? 'amber' : 'red';
  const launchAprRevisionHandoff = async () => {
    if (!handoffReady || !hs?.fingerprint) return;
    setHandoffBusy(true);
    setHandoffErr(null);
    try {
      const scoreSummary = r.score !== null ? `7-dim mean ${r.score.toFixed(2)}/10` : 'unscored';
      const prompt = [
        `Execute the next closed-loop revision round addressing APR review ${r.id.slice(0, 12)} of ${r.version} (${scoreSummary}, ${r.findingsCount} recorded findings):`,
        `1. Inspect the APR findings (${r.findingsSource?.label ?? 'findings.json'}) and review report (${r.report?.label ?? 'review_report.md'}) alongside the immutable verified handoff bundle (draft ${hs.fingerprint.draft_id} v${hs.fingerprint.version}, protocol_sha ${hs.fingerprint.requirements_sha256.slice(0, 12)}, bundle_sha ${hs.fingerprint.bundle_sha256?.slice(0, 12) ?? ''}).`,
        `2. Run targeted follow-up experiments/ablations to resolve major experimental or statistical findings, export clean APD long-format CSVs into paper/data/ aligned 1:1 with presentation.chart_requests, and append a new sealed experiment hand-off entry to HANDOFF.jsonl superseding the prior round.`,
        `3. Update paper/paper.yaml (keeping non-ledger execution-record.json out of writing.material_files, and keeping visuals.images enabled with composition_library: builtin), then run apd_write_paper and apr_review_paper for the revised build.`,
      ].join('\n');
      const cmd = await commandApi.create(p.id, 'review', prompt, {
        handoff: hs.fingerprint,
        require_handoff: true,
      });
      setHandoffCmdId(cmd.id);
      onCommandCreated?.(cmd);
    } catch (err) {
      setHandoffErr((err as Error).message);
    } finally {
      setHandoffBusy(false);
    }
  };
  return <>
    <div className="stats-grid"><Stat label="APR reviews" value={reviews.length} detail={`${s.reviewsScored} with seven valid dimensions`} /><Stat label="Reviewed text verified" value={s.bindingsVerified} detail={`${s.bindingsMismatch} mismatches · rest unverifiable`} /><Stat label="Latest seven-dimension mean" value={p.latestReview?.score?.toFixed(2) ?? '—'} detail="Dashboard-derived; APR has no overall score" /><Stat label="APR job failures recorded" value={p.real?.jobCounts['review:failed'] ?? 0} detail="Failed jobs produce no review" /></div>
    <Card><div className="section-heading"><div><h3>Score evolution across {data.length} scored reviews</h3><p>Each point is one recorded APR review, in time order. Reviewer variance means a change is not by itself proof of improvement.</p></div><label className="check"><input type="checkbox" checked={showMean} onChange={e => setShowMean(e.target.checked)} /> Mean (derived)</label></div><div className="dim-toggles">{DIM_ORDER.map((k, i) => <button key={k} className={dims.includes(k) ? 'active' : ''} style={{ borderColor: COLORS[i] }} onClick={() => setDims(d => d.includes(k) ? d.filter(x => x !== k) : [...d, k])}>{AXES[k]}</button>)}</div><div className="chart" role="img" aria-label="APR dimension scores by review"><ResponsiveContainer width="100%" height={320}><LineChart data={data} margin={{ top: 10, right: 20, left: -10, bottom: 0 }}><CartesianGrid strokeDasharray="4 4" vertical={false} /><XAxis dataKey="n" tickFormatter={n => data[n - 1]?.label ?? ''} interval="preserveStartEnd" /><YAxis domain={[0, 10]} ticks={[2, 4, 6, 8, 10]} /><Tooltip labelFormatter={n => `${data[Number(n) - 1]?.label} · ${data[Number(n) - 1]?.date}`} /><Legend />{DIM_ORDER.map((k, i) => dims.includes(k) && <Line key={k} type="stepAfter" dataKey={k} name={AXES[k]} stroke={COLORS[i]} dot={false} strokeWidth={1.6} isAnimationActive={false} />)}{showMean && <Line type="monotone" dataKey="mean" name="Mean (derived)" stroke="#111827" strokeWidth={2.4} dot={{ r: 2 }} isAnimationActive={false} />}</LineChart></ResponsiveContainer></div></Card>
    <div className="review-real-layout">
      <Card className="version-rail"><h3>Reviews</h3><div className="version-scroll">{reviews.slice().reverse().map(x => <button key={x.id} className={x.id === r.id ? 'active' : ''} onClick={() => setSelected(x.id)}><strong>{x.version}</strong><small>{fmt(x.date)}</small><span>{x.score !== null ? <b>{x.score.toFixed(2)}</b> : <b>invalid</b>}{x.duplicateOf && <em>duplicate</em>}<BindingBadge b={x.textBinding} /></span></button>)}</div></Card>
      <Card className="version-detail"><div className="section-heading"><div><span className="eyebrow">APR REVIEW · JOB {r.id.slice(0, 12)}</span><h3>{r.version} · {fmt(r.date)}</h3><p className="muted">Archive association: {r.binding}{r.textBinding?.status === 'verified' ? ' — superseded by the SHA-256 text check below.' : ''}</p></div><div className="button-group"><span className={`tag ${handoffBadgeCls}`}>{handoffBadgeText}</span><button onClick={() => openVersion(r.version)}>Open reviewed build</button>{operatorConfigured && <button className="primary" disabled={handoffBusy || !operatorAuthorized || !handoffReady} title={!handoffReady ? (hs?.errors?.join('; ') || 'Verified proposal handoff package required before dispatching next loop') : !operatorAuthorized ? 'Unlock operator access in Research Command panel first' : undefined} onClick={() => void launchAprRevisionHandoff()}><FlaskConical size={14} /> {handoffBusy ? 'Dispatching…' : 'Handoff findings to next loop'}</button>}</div></div>
        {!handoffReady && operatorConfigured && <div className="notice slim"><ShieldAlert size={14} /> <span>Next-loop handoff blocked until the workspace handoff package passes live verification: {hs?.errors?.join('; ') || 'missing finalized proposal handoff package'}.</span></div>}
        {handoffCmdId && <div className="notice slim"><CheckCircle2 size={14} /> Dispatched next-round revision command <code>{handoffCmdId}</code> to PiWeb. Review its Plan in the <strong>Research Command</strong> panel above and click <strong>Approve &amp; execute</strong>.</div>}
        {handoffErr && <div className="error-box" role="alert">{handoffErr}</div>}
        <div className="notice"><BindingBadge b={r.textBinding} /> <span>{r.textBinding?.note}</span></div>
        <div className="mini-scores">{DIM_ORDER.map(k => <div key={k}><span>{AXES[k]}</span><strong>{r.dimensions[k] ?? '—'}<small>/10</small></strong></div>)}</div>
        {Object.keys(r.outcomes).length > 0 && <div className="venue-row">{Object.entries(r.outcomes).map(([k, o]) => <span key={k} className="tag">{k} · {o.replace(/_/g, ' ')}</span>)}</div>}
        <p className="muted">{r.findingsCount} findings recorded{r.duplicateOf ? ` · duplicate of review ${r.duplicateOf.slice(0, 8)}` : ''}. <Source asset={r.findingsSource}>findings.json</Source> <Source asset={r.source}>review_package.json</Source></p>
        <h4>Full APR report</h4>{report.loading && <div className="loading-state" role="status">Reading report…</div>}{report.error && <div className="error-box">{report.error}</div>}{report.text !== undefined && <div className="document-scroll"><Markdown text={report.text} /></div>}{!r.report && <p>No report file is retained.</p>}
      </Card>
    </div>
  </>;
}

// ---------- History
type Ev = { time: string; type: 'build' | 'review' | 'experiment' | 'job'; title: string; detail: string; act?: () => void };
function RealHistory({ p, openVersion, openReview }: { p: RealProjectData; openVersion: (id: string) => void; openReview: (id: string) => void }) {
  const [types, setTypes] = useState<Ev['type'][]>(['build', 'review', 'experiment', 'job']); const [limit, setLimit] = useState(80);
  const events: Ev[] = useMemo(() => [
    ...p.versions.map(v => ({ time: v.date, type: 'build' as const, title: `APD build ${v.id}`, detail: `${v.kind}${v.pages ? ` · ${v.pages} pages` : ''}${v.reasons.length ? ` · inputs: ${v.reasons.slice(0, 2).join('; ')}` : ''}`, act: () => openVersion(v.id) })),
    ...p.reviews.map(r => ({ time: r.date, type: 'review' as const, title: `APR review of ${r.version}`, detail: `mean ${r.score?.toFixed(2) ?? 'invalid'} · ${r.findingsCount} findings · text ${r.textBinding?.status ?? 'not checked'}`, act: () => openReview(r.id) })),
    ...(p.real?.handoffs ?? []).map(h => ({ time: h.time, type: 'experiment' as const, title: `Experiment hand-off · ${h.identity}`, detail: h.summary })),
    ...(p.real?.jobs ?? []).filter(j => j.status !== 'completed').map(j => ({ time: j.created, type: 'job' as const, title: `${j.kind} job ${j.status}`, detail: `${j.request}${j.finished ? ` · ended ${fmt(j.finished)}` : ' · no end time recorded'}` })),
  ].filter(e => e.time).sort((a, b) => b.time.localeCompare(a.time)), [p, openVersion, openReview]);
  const shown = events.filter(e => types.includes(e.type));
  const icon = { build: <FileText size={14} />, review: <CheckCircle2 size={14} />, experiment: <FlaskConical size={14} />, job: <History size={14} /> };
  const first = events.at(-1)?.time; const perDay = useMemo(() => { const m = new Map<string, { day: string; builds: number; reviews: number }>(); [...events].reverse().forEach(e => { if (e.type !== 'build' && e.type !== 'review') return; const d = e.time.slice(0, 10); const x = m.get(d) ?? { day: d, builds: 0, reviews: 0 }; e.type === 'build' ? x.builds++ : x.reviews++; m.set(d, x); }); return [...m.values()]; }, [events]);
  return <>
    <Card><div className="section-heading"><div><h3>Iteration activity by day</h3><p>Recorded APD builds and APR reviews since {day(first)}.</p></div></div><div className="chart"><ResponsiveContainer width="100%" height={220}><BarChart data={perDay}><CartesianGrid strokeDasharray="3 3" vertical={false} /><XAxis dataKey="day" tick={{ fontSize: 10 }} /><YAxis allowDecimals={false} /><Tooltip /><Legend /><Bar dataKey="builds" name="APD builds" fill="#6366f1" isAnimationActive={false} /><Bar dataKey="reviews" name="APR reviews" fill="#22b8a0" isAnimationActive={false} /></BarChart></ResponsiveContainer></div></Card>
    <Card><div className="section-heading"><div><h3>Full recorded chronology · {shown.length} events</h3><p>Builds, reviews, experiment hand-offs and non-completed jobs, newest first.</p></div><div className="dim-toggles">{(['build', 'review', 'experiment', 'job'] as const).map(t => <button key={t} className={types.includes(t) ? 'active' : ''} onClick={() => setTypes(x => x.includes(t) ? x.filter(y => y !== t) : [...x, t])}>{t}</button>)}</div></div><div className="timeline real-timeline">{shown.slice(0, limit).map((e, i) => <button key={i} onClick={e.act} disabled={!e.act}><i className={`ev-${e.type}`}>{icon[e.type]}</i><div><strong>{e.title}</strong><small>{e.detail}</small><span>{fmt(e.time)}</span></div>{e.act && <ArrowUpRight size={14} />}</button>)}</div>{shown.length > limit && <button onClick={() => setLimit(l => l + 120)}>Show more ({shown.length - limit} remaining)</button>}</Card>
  </>;
}
export const RealIcon = GitBranch;
