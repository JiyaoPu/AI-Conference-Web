import { useEffect, useRef, useState } from 'react';

// Mirrors the gateway's Research Command payload (commands.py). Nothing here is simulated:
// every status comes from Pi Web's run registry and session transcripts via the gateway.
export type CommandStatus = 'submitting' | 'planning' | 'awaiting_confirmation' | 'executing' | 'awaiting_input' | 'completed' | 'failed' | 'cancelled' | 'rejected' | 'submit_failed' | 'unknown';
export type CommandStage = 'proposal' | 'experiments' | 'paper' | 'review' | 'general';
export interface CommandEvent { time: string | null; kind: 'prompt' | 'message' | 'tool' | 'result' | 'error'; title: string; detail?: string; tool?: string; role?: string; error?: boolean; phase?: number; phaseKind?: string }
export interface CommandArtifact { name: string; bytes: number; modified: string | null; url: string }
export interface Confirmation { summary: string; actions: string[]; tools: string[]; estimatedCost: string; risk: string; modifies: string[]; unparsed: boolean }
export interface CommandPhase { index: number; kind: string; sessionId: string; toolMode: 'none' | 'full'; startedAt: string; state: string; model: string | null; artifact?: string }
export interface HandoffLock {
  draft_id: string;
  version: number | string;
  proposal_sha256: string;
  requirements_sha256: string;
  bundle_sha256?: string;
  bundleDir?: string;
  lockedAt?: string;
}
export interface HandoffVerification {
  present?: boolean;
  ready?: boolean;
  status?: string;
  draft_id?: string | null;
  version?: number | null;
  proposal_sha256?: string | null;
  actual_proposal_sha256?: string | null;
  requirements_sha256?: string | null;
  actual_requirements_sha256?: string | null;
  bundle_sha256?: string | null;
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
  fingerprint?: HandoffLock | null;
}
export interface ResearchCommand {
  id: string; project: string; stage: CommandStage; text: string; createdAt: string; finishedAt?: string | null; status: CommandStatus;
  decision: { status: string; at: string; note: string; executionError?: string } | null; confirmation: Confirmation | null;
  ask: { question: string; options: string[]; multi: boolean } | null; current: { tool: string; role: string; detail: string } | null;
  handoff?: HandoffLock | null;
  phases: CommandPhase[]; agent: string; cost: number; tokens: number; jobIds: string[]; artifacts: CommandArtifact[];
  error?: string | null; recent: CommandEvent[]; piwebReachable: boolean; events?: CommandEvent[];
}

async function send<T>(path: string, body?: unknown): Promise<T> {
  const response = await fetch(path, body === undefined ? undefined : {
    method: 'POST', headers: { 'Content-Type': 'application/json', 'X-AIConf-Request': '1' }, body: JSON.stringify(body),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error((data as { error?: string }).error || `Request failed (${response.status})`);
  return data as T;
}
export const commandApi = {
  operator: () => send<{ configured: boolean; authorized: boolean; proposalLoop?: boolean }>('/api/operator'),
  unlock: (passcode: string) => send<{ authorized: boolean }>('/api/operator/login', { passcode }),
  list: (project: string) => send<{ commands: ResearchCommand[] }>(`/api/commands?project=${encodeURIComponent(project)}`),
  detail: (id: string) => send<ResearchCommand>(`/api/commands/${id}`),
  create: (
    project: string,
    stage: CommandStage,
    text: string,
    options?: HandoffLock | { handoff?: HandoffLock; require_handoff?: boolean },
  ) => {
    const payload: Record<string, unknown> = { project, stage, text };
    if (options) {
      if ('draft_id' in options) {
        payload.handoff = options;
        payload.require_handoff = true;
      } else {
        if (options.handoff) payload.handoff = options.handoff;
        if (options.require_handoff) payload.require_handoff = true;
      }
    }
    return send<ResearchCommand>('/api/commands', payload);
  },
  decide: (id: string, decision: 'approve' | 'reject', note: string) => send<ResearchCommand>(`/api/commands/${id}/decision`, { decision, note }),
  reply: (id: string, message: string) => send<ResearchCommand>(`/api/commands/${id}/reply`, { message }),
  cancel: (id: string) => send<ResearchCommand>(`/api/commands/${id}/cancel`, {}),
};

export type StreamState = 'connecting' | 'live' | 'polling' | 'unavailable';
/** Live command list + research-record change notifications for one real project (SSE, polling fallback). */
export function useProjectStream(project: string | null, onRecords: () => void) {
  const [commands, setCommands] = useState<ResearchCommand[]>([]);
  const [state, setState] = useState<StreamState>('connecting');
  const recordsRef = useRef(onRecords); recordsRef.current = onRecords;
  useEffect(() => {
    setCommands([]);
    if (!project) return;
    let closed = false; let poll: ReturnType<typeof setInterval> | undefined; let failures = 0;
    const startPolling = () => {
      if (poll) return; setState('polling');
      const tick = () => commandApi.list(project).then(r => { if (!closed) setCommands(r.commands); }).catch(() => { if (!closed) setState('unavailable'); });
      tick(); poll = setInterval(tick, 4000);
    };
    setState('connecting');
    const source = new EventSource(`/api/stream?project=${encodeURIComponent(project)}`);
    source.addEventListener('commands', e => { failures = 0; setState('live'); try { setCommands(JSON.parse((e as MessageEvent).data)); } catch { /* ignore */ } });
    source.addEventListener('records', () => recordsRef.current());
    source.onerror = () => { failures++; if (failures >= 3) { source.close(); startPolling(); } };
    return () => { closed = true; source.close(); if (poll) clearInterval(poll); };
  }, [project]);
  const upsert = (c: ResearchCommand) => setCommands(cs => [c, ...cs.filter(x => x.id !== c.id)].sort((a, b) => b.createdAt.localeCompare(a.createdAt)));
  return { commands, state, upsert };
}

export const STATUS_LABEL: Record<CommandStatus, string> = {
  submitting: 'Submitting to PiWeb', planning: 'Planning · no tools', awaiting_confirmation: 'Needs your confirmation', executing: 'Executing approved plan',
  awaiting_input: 'Agent is asking you', completed: 'Completed', failed: 'Failed', cancelled: 'Cancelled', rejected: 'Plan rejected', submit_failed: 'Not accepted by PiWeb', unknown: 'PiWeb unreachable',
};
export const ACTIVE: CommandStatus[] = ['submitting', 'planning', 'executing', 'awaiting_confirmation', 'awaiting_input'];
