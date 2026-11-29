import { useEffect, useState } from 'react';
import { Activity, AlertTriangle, Ban, Bot, Check, ChevronRight, CircleDot, ExternalLink, FileText, KeyRound, Loader2, Lock, Send, ShieldCheck, Sparkles, X } from 'lucide-react';
import type { Stage } from './types';
import { ACTIVE, commandApi, STATUS_LABEL, type CommandStage, type ResearchCommand, type StreamState } from './commands';
import { Card, Modal } from './ui';
import { Markdown } from './RealProject';

const STAGES: { id: CommandStage; label: string; hint: string }[] = [
  { id: 'proposal', label: 'Proposal', hint: 'e.g. Tighten the novelty argument of contribution 2 against the latest APR concerns.' },
  { id: 'experiments', label: 'Experiment', hint: 'e.g. Plan an additional ablation that addresses the single-seed concern.' },
  { id: 'paper', label: 'Paper', hint: 'e.g. Revise the introduction so the main claim matches the held-out results.' },
  { id: 'review', label: 'APR iteration', hint: 'e.g. Turn the latest APR findings into the next revision round.' },
  { id: 'general', label: 'General', hint: 'e.g. Summarize what changed between the last two builds and why.' },
];
export const stageForPage = (s: Stage): CommandStage => s === 'proposal' ? 'proposal' : s === 'experiments' ? 'experiments' : s === 'paper' || s === 'final' ? 'paper' : s === 'review' ? 'review' : 'general';
const fmt = (s?: string | null) => s ? new Date(s).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }) : '—';
const ago = (s?: string | null) => { if (!s) return ''; const d = (Date.now() - new Date(s).getTime()) / 1000; return d < 60 ? `${Math.max(1, Math.round(d))}s ago` : d < 3600 ? `${Math.round(d / 60)}m ago` : fmt(s); };

function StatusPill({ c }: { c: ResearchCommand }) {
  const tone = c.status === 'completed' ? 'green' : ['failed', 'submit_failed', 'unknown'].includes(c.status) ? 'red' : ['awaiting_confirmation', 'awaiting_input'].includes(c.status) ? 'amber' : ['cancelled', 'rejected'].includes(c.status) ? '' : 'indigo';
  const Icon = c.status === 'completed' ? Check : ['planning', 'executing', 'submitting'].includes(c.status) ? Loader2 : ['failed', 'submit_failed', 'unknown'].includes(c.status) ? AlertTriangle : ['cancelled', 'rejected'].includes(c.status) ? Ban : CircleDot;
  return <span className={`cmd-status ${tone}`}><Icon size={12} className={['planning', 'executing', 'submitting'].includes(c.status) ? 'spin' : ''} />{STATUS_LABEL[c.status] ?? c.status}</span>;
}

function Stepper({ c }: { c: ResearchCommand }) {
  const executed = c.phases.some(p => p.kind.startsWith('execute'));
  const needs = !!c.confirmation || executed || c.decision;
  const steps = [
    { label: 'Submitted', done: c.phases.length > 0, active: c.status === 'submitting' },
    { label: 'Plan · no tools', done: c.phases.some(p => p.kind.startsWith('plan') && p.state === 'finished'), active: c.status === 'planning' },
    ...(needs ? [{ label: 'Human confirmation', done: c.decision?.status === 'approved' || c.decision?.status === 'rejected', active: c.status === 'awaiting_confirmation' },
      { label: 'Execute · full tools', done: executed && c.status === 'completed', active: c.status === 'executing' }] : []),
    { label: c.status === 'failed' ? 'Failed' : c.status === 'cancelled' ? 'Cancelled' : c.status === 'rejected' ? 'Rejected' : 'Done', done: ['completed', 'failed', 'cancelled', 'rejected'].includes(c.status), active: false },
  ];
  return <ol className="cmd-stepper">{steps.map((s, i) => <li key={i} className={`${s.done ? 'done' : ''} ${s.active ? 'active' : ''}`}><span>{s.done ? <Check size={10} /> : i + 1}</span>{s.label}</li>)}</ol>;
}

function ArtifactModal({ c, name, onClose }: { c: ResearchCommand; name: string; onClose: () => void }) {
  const a = c.artifacts.find(x => x.name === name)!;
  const [text, setText] = useState<string | null>(null); const [error, setError] = useState('');
  useEffect(() => { fetch(a.url).then(r => r.ok ? r.text() : Promise.reject(new Error(`HTTP ${r.status}`))).then(setText).catch(e => setError(e.message)); }, [a.url]);
  return <Modal title={`${name} · command ${c.id}`} onClose={onClose} wide><p className="muted source-path">Saved by the gateway from the agent's own output · <a href={a.url} target="_blank" rel="noreferrer">raw <ExternalLink size={11} /></a></p>{error && <div className="error-box">{error}</div>}{text === null && !error && <div className="loading-state" role="status">Reading artifact…</div>}{text !== null && <div className="document-scroll">{/\.md$/i.test(name) ? <Markdown text={text.replace(/^<!--.*?-->\s*/s, '')} /> : <pre>{text}</pre>}</div>}</Modal>;
}

function ActivityLog({ id }: { id: string }) {
  const [detail, setDetail] = useState<ResearchCommand | null>(null); const [error, setError] = useState('');
  useEffect(() => { commandApi.detail(id).then(setDetail).catch(e => setError(e.message)); }, [id]);
  if (error) return <div className="error-box">{error}</div>;
  if (!detail) return <div className="loading-state" role="status">Reading PiWeb transcript…</div>;
  return <div className="cmd-log">{(detail.events ?? []).map((e, i) => <div key={i} className={`cmd-log-row ${e.kind} ${e.error ? 'err' : ''}`}><span className="t">{e.time ? new Date(e.time).toLocaleTimeString() : ''}</span><span className="p">P{e.phase}</span><div><strong>{e.title}</strong>{e.detail && <pre>{e.detail}</pre>}</div></div>)}<p className="muted">Structured transcript from PiWeb: instructions, agent messages, tool calls and results. Model reasoning is not shown.</p></div>;
}

export function CommandCard({ c, authorized, onUpdate, blockedReason, compact = false }: { c: ResearchCommand; authorized: boolean; onUpdate: (c: ResearchCommand) => void; blockedReason?: string | null; compact?: boolean }) {
  const [note, setNote] = useState(''); const [reply, setReply] = useState(''); const [busy, setBusy] = useState(''); const [error, setError] = useState(''); const [artifact, setArtifact] = useState<string | null>(null); const [log, setLog] = useState(false);
  const act = async (label: string, fn: () => Promise<ResearchCommand>) => { setBusy(label); setError(''); try { onUpdate(await fn()); } catch (e) { setError((e as Error).message); } finally { setBusy(''); } };
  const active = ACTIVE.includes(c.status); const lastPhase = c.phases.at(-1);
  return <article className={`cmd-card status-${c.status}`} data-command={c.id}>
    <header><StatusPill c={c} /><span className="tag">{c.stage.toUpperCase()}</span><span className="subtle">{c.id} · {ago(c.createdAt)}</span>{active && authorized && <button className="text-button danger-text" disabled={!!busy} onClick={() => act('cancel', () => commandApi.cancel(c.id))}><X size={13} /> Cancel</button>}</header>
    <p className="cmd-text">{c.text}</p>
    {!compact && <Stepper c={c} />}
    <div className="cmd-agent"><Bot size={14} /><span><strong>{c.agent}</strong>{lastPhase && <> · session <code>{lastPhase.sessionId.slice(0, 8)}</code> · {lastPhase.toolMode === 'none' ? 'no tools (planning)' : 'full tools (approved execution)'}</>}</span>{c.tokens > 0 && <span className="subtle">{c.tokens.toLocaleString()} tokens{c.cost > 0 ? ` · $${c.cost.toFixed(2)} est.` : ''}</span>}</div>
    {c.current && <div className="cmd-current"><Activity size={14} /><span><strong>{c.current.role}</strong> · {c.current.tool}{c.current.detail ? ` — ${c.current.detail}` : ''}</span></div>}
    {c.status === 'planning' && !c.current && <div className="cmd-current"><Sparkles size={14} /><span>The agent is reading the injected project records and drafting a response. It has no tools in this step.</span></div>}
    {!c.piwebReachable && <div className="notice"><AlertTriangle size={14} /> PiWeb is currently unreachable; status may be stale.</div>}
    {c.status === 'awaiting_confirmation' && c.confirmation && <div className="cmd-confirm"><h4><ShieldCheck size={15} /> The agent proposes actions. Nothing has been executed.</h4><p><strong>{c.confirmation.summary}</strong></p>{c.confirmation.actions.length > 0 && <ol>{c.confirmation.actions.map(a => <li key={a}>{a}</li>)}</ol>}<dl>{c.confirmation.tools.length > 0 && <><dt>Tools</dt><dd>{c.confirmation.tools.join(', ')}</dd></>}{c.confirmation.estimatedCost && <><dt>Estimated cost</dt><dd>{c.confirmation.estimatedCost}</dd></>}{c.confirmation.risk && <><dt>Risk</dt><dd>{c.confirmation.risk}</dd></>}{c.confirmation.modifies.length > 0 && <><dt>Would create / change</dt><dd>{c.confirmation.modifies.join(', ')}</dd></>}</dl>{blockedReason && <div className="error-box">{blockedReason}</div>}{authorized ? <><textarea aria-label="Operator note" placeholder="Optional note or constraint for the execution…" value={note} onChange={e => setNote(e.target.value)} /><div className="button-group"><button className="primary" disabled={!!busy || !!blockedReason} onClick={() => act('approve', () => commandApi.decide(c.id, 'approve', note))}><Check size={14} /> Approve & execute</button><button disabled={!!busy} onClick={() => act('reject', () => commandApi.decide(c.id, 'reject', note))}><X size={14} /> Reject</button></div></> : <p className="muted"><Lock size={12} /> Unlock operator access to approve or reject.</p>}</div>}
    {c.status === 'awaiting_input' && c.ask && <div className="cmd-confirm"><h4>The agent asks: {c.ask.question}</h4>{authorized ? <div className="button-group">{c.ask.options.map(o => <button key={o} disabled={!!busy} onClick={() => act('reply', () => commandApi.reply(c.id, o))}>{o}</button>)}</div> : <p className="muted"><Lock size={12} /> Unlock operator access to answer.</p>}</div>}
    {authorized && ['awaiting_input', 'awaiting_confirmation'].includes(c.status) && <form className="cmd-reply" onSubmit={e => { e.preventDefault(); if (reply.trim()) act('reply', () => commandApi.reply(c.id, reply)).then(() => setReply('')); }}><input aria-label="Reply to the agent" placeholder={c.status === 'awaiting_confirmation' ? 'Ask the agent to revise the plan…' : 'Type an answer…'} value={reply} onChange={e => setReply(e.target.value)} /><button disabled={!reply.trim() || !!busy}><Send size={13} /></button></form>}
    {busy === 'approve' && <div className="cmd-current"><Loader2 size={14} className="spin" /><span>Approved. PiWeb is starting the execution session…</span></div>}
    {c.decision && <p className="muted">Decision: <strong>{c.decision.status}</strong> {fmt(c.decision.at)}{c.decision.note ? ` — “${c.decision.note}”` : ''}{c.decision.executionError ? ` · ${c.decision.executionError}` : ''}</p>}
    {c.error && ['failed', 'submit_failed'].includes(c.status) && <div className="error-box">{c.error}</div>}
    {!compact && c.recent.length > 0 && <ul className="cmd-recent">{c.recent.map((e, i) => <li key={i} className={e.error ? 'err' : ''}><span>{e.time ? new Date(e.time).toLocaleTimeString() : ''}</span>{e.title}{e.detail ? <em> — {e.detail.slice(0, 140)}</em> : null}</li>)}</ul>}
    {c.artifacts.length > 0 && <div className="cmd-artifacts"><span className="eyebrow">OUTPUTS</span>{c.artifacts.map(a => <button key={a.name} onClick={() => setArtifact(a.name)}><FileText size={13} />{a.name}<small>{(a.bytes / 1024).toFixed(1)} KB</small></button>)}</div>}
    {c.jobIds.length > 0 && <p className="muted">APD/APR/Gemcp job ids reported by the execution: {c.jobIds.map(j => <code key={j}>{j.slice(0, 12)}</code>)}</p>}
    {error && <div className="error-box" role="alert">{error}</div>}
    {!compact && <button className="text-button" onClick={() => setLog(!log)}><ChevronRight size={13} className={log ? 'rot' : ''} /> Activity log</button>}
    {log && <ActivityLog id={c.id} />}
    {artifact && <ArtifactModal c={c} name={artifact} onClose={() => setArtifact(null)} />}
  </article>;
}

export function ResearchCommandPanel({ project, projectName, page, commands, stream, authorized, setAuthorized, configured, onUpdate, blockedReason }: { project: string; projectName: string; page: Stage; commands: ResearchCommand[]; stream: StreamState; authorized: boolean; setAuthorized: (v: boolean) => void; configured: boolean; onUpdate: (c: ResearchCommand) => void; blockedReason: string | null }) {
  const [stage, setStage] = useState<CommandStage>(stageForPage(page)); const [text, setText] = useState(''); const [busy, setBusy] = useState(false); const [error, setError] = useState(''); const [ok, setOk] = useState(''); const [pass, setPass] = useState(''); const [showAll, setShowAll] = useState(false);
  useEffect(() => setStage(stageForPage(page)), [page]);
  const submit = async () => { setBusy(true); setError(''); setOk(''); try { const c = await commandApi.create(project, stage, text); onUpdate(c); setText(''); setOk(`Accepted by PiWeb as ${c.id}. Planning has started.`); } catch (e) { setError((e as Error).message); } finally { setBusy(false); } };
  const unlock = async () => { setError(''); try { await commandApi.unlock(pass); setAuthorized(true); setPass(''); } catch (e) { setError((e as Error).message); } };
  const recentCount = page === 'overview' ? 2 : 0;
  const visible = showAll ? commands : commands.filter(c => ACTIVE.includes(c.status)).concat(commands.filter(c => !ACTIVE.includes(c.status)).slice(0, recentCount));
  return <Card className={`research-command ${page === 'overview' ? '' : 'compact'}`}><div className="section-heading"><div><span className="eyebrow">RESEARCH COMMAND · {projectName}</span><h3>Tell the AI Conference agents what to do next</h3><p className="cmd-intro">Instructions go to the existing PiWeb agents. They first plan without tools; anything that runs experiments, APD, APR or edits files waits for your approval.</p></div><span className={`stream-pill ${stream}`}>{stream === 'live' ? 'Live' : stream === 'polling' ? 'Polling' : stream === 'connecting' ? 'Connecting…' : 'Offline'}</span></div>
    {!configured ? <div className="notice"><Lock size={14} /> Research commands are not enabled on this gateway.</div> : <>
      <div className="cmd-stage-row" role="radiogroup" aria-label="Command target">{STAGES.map(s => <button key={s.id} role="radio" aria-checked={stage === s.id} className={stage === s.id ? 'active' : ''} onClick={() => setStage(s.id)}>{s.label}</button>)}</div>
      <div className="cmd-composer"><textarea aria-label="Research command" value={text} maxLength={4000} onChange={e => setText(e.target.value)} placeholder={STAGES.find(s => s.id === stage)!.hint} onKeyDown={e => { if (e.key === 'Enter' && (e.metaKey || e.ctrlKey) && authorized && text.trim()) submit(); }} />
        {authorized ? <button className="primary" disabled={busy || !text.trim()} onClick={submit}>{busy ? <Loader2 size={15} className="spin" /> : <Send size={15} />} Send to PiWeb</button>
          : <div className="cmd-unlock"><KeyRound size={14} /><input type="password" aria-label="Operator passcode" placeholder="Operator passcode" value={pass} onChange={e => setPass(e.target.value)} onKeyDown={e => { if (e.key === 'Enter') unlock(); }} /><button onClick={unlock} disabled={!pass}>Unlock</button></div>}
      </div>
      <p className="muted cmd-foot">{authorized ? 'Operator access active for this browser session. ⌘/Ctrl + Enter to send.' : 'Viewing is open to testers; sending, approving and answering need the operator passcode.'} {blockedReason && <><br /><AlertTriangle size={11} /> {blockedReason}</>}</p>
      {ok && <div className="notice ok" role="status"><Check size={14} /> {ok}</div>}{error && <div className="error-box" role="alert">{error}</div>}
    </>}
    {commands.length > 0 && <div className="cmd-list">{visible.map(c => <CommandCard key={c.id} c={c} authorized={authorized} onUpdate={onUpdate} blockedReason={blockedReason} />)}{commands.length > visible.length && <button className="text-button cmd-more" onClick={() => setShowAll(true)}>{visible.length ? `Show all ${commands.length} commands` : `Show ${commands.length} previous command${commands.length > 1 ? 's' : ''}`}</button>}{showAll && <button className="text-button" onClick={() => setShowAll(false)}>Show fewer</button>}</div>}
  </Card>;
}

export function CommandOutputs({ commands, stage, authorized, onUpdate }: { commands: ResearchCommand[]; stage: CommandStage; authorized: boolean; onUpdate: (c: ResearchCommand) => void }) {
  const relevant = commands.filter(c => c.stage === stage && c.artifacts.length > 0);
  if (!relevant.length) return null;
  return <Card><div className="section-heading"><div><h3>Outputs from Research Commands · {stage}</h3><p>Artifacts produced by PiWeb agents for this stage. They are new files; historical research records are not modified.</p></div></div><div className="cmd-list">{relevant.slice(0, 6).map(c => <CommandCard key={c.id} c={c} authorized={authorized} onUpdate={onUpdate} compact />)}</div></Card>;
}

export function CommandActivityPanel({ commands, onClose }: { commands: ResearchCommand[]; onClose: () => void }) {
  const live = commands.filter(c => ACTIVE.includes(c.status)); const done = commands.filter(c => !ACTIVE.includes(c.status)).slice(0, 6);
  return <aside className="activity-panel real-activity"><div className="activity-title"><h3><Activity size={17} /> PiWeb activity</h3><button className="icon-button" aria-label="Close activity panel" onClick={onClose}><X size={16} /></button></div><div className="activity-scroll">
    <span className="eyebrow">IN PROGRESS · {live.length}</span>{live.length ? live.map(c => <div className="act-item" key={c.id}><strong>{STATUS_LABEL[c.status]}</strong><p>{c.text.slice(0, 120)}</p>{c.current && <small>{c.current.role} · {c.current.tool}</small>}{c.recent.slice(-3).map((e, i) => <small key={i} className={e.error ? 'err' : ''}>{e.time ? new Date(e.time).toLocaleTimeString() : ''} · {e.title}</small>)}</div>) : <p className="muted">No command is running. Statuses come from PiWeb's run registry.</p>}
    <span className="eyebrow">RECENT</span>{done.map(c => <div className="act-item" key={c.id}><strong>{STATUS_LABEL[c.status]}</strong><p>{c.text.slice(0, 100)}</p><small>{c.id} · {c.artifacts.length} outputs</small></div>)}
  </div></aside>;
}
