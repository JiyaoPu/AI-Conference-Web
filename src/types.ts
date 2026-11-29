export type Stage = 'overview' | 'proposal' | 'experiments' | 'paper' | 'review' | 'history' | 'final';
export type Status = 'Pending' | 'Running' | 'Completed' | 'Waiting' | 'Failed' | 'Paused' | 'Cancelled';
export interface Artifact { id: string; name: string; kind: 'proposal'|'experiment'|'paper'|'review'; url?: string; }
export interface ProposalVersion { id: string; title: string; focus: string; innovation: string; method: string; benefit: string; risk: string; scores: number[]; revision: number; note?: string; }
export interface ProposalSnapshot { id: string; proposal: ProposalVersion; approvedAt: string; }
export interface ExperimentRun { id: number; proposal: string; method: string; dataset: string; accuracy: number; latency: number; energy: number; duration: number; status: Status; parameters: string; startedAt: string; error?: string; }
export interface PaperVersion { id: number; createdAt: string; proposal: string; experiments: number[]; change: string; sections: Record<string,string>; }
export interface ReviewFinding { id: string; category: string; severity: 'Major'|'Minor'; comment: string; suggestion: string; section: string; experiment?: number; }
export interface ReviewResult { id: string; paper: number; scores: Record<string,number>; findings: ReviewFinding[]; }
export interface AgentTask { id: string; agent: string; summary: string; status: Status; updatedAt: string; }
export interface TaskEvent { id: string; title: string; time: string; stage: Stage; detail: string; artifact?: Artifact; }
export interface HumanDecision { id: string; title: string; reason: string; recommendation: string; impact: string; status: 'pending'|'approved'|'rejected'; }
export interface ResearchRun { id: string; status: Status; stage: Stage; experimentTarget: number; pausedFrom?: Status; }
export interface Project { id: string; title: string; objective: string; domain: string; createdAt: string; updatedAt: string; constraints: string; budget: string; dataset: string; keywords: string; conference: string; references: string[]; run: ResearchRun; proposals: ProposalVersion[]; selected: string; snapshots: ProposalSnapshot[]; experiments: ExperimentRun[]; papers: PaperVersion[]; reviews: ReviewResult[]; events: TaskEvent[]; decisions: HumanDecision[]; resolved: string[]; tasks: AgentTask[]; }
export interface WorkspaceState { schema: 1; projects: Project[]; }
export interface ResearchApi { load(): Promise<WorkspaceState>; save(state: WorkspaceState): Promise<void>; live(signal?: AbortSignal): Promise<LiveCatalog>; }
export interface LiveAsset { url: string; label: string; }
export interface LiveReview { id: string; version: string; date: string; dimensions: Record<string,number>; binding: string; reasons: string[]; report?: LiveAsset; source?: LiveAsset; }
export interface LiveProject { id: string; name?: string; title: string; status: string; statusNote?: string; proposal?: LiveAsset; versions: {id: string; date: string; kind: string; pdf?: LiveAsset; reasons: string[]}[]; reviews: LiveReview[]; innovations: {title: string; summary: string; source?: LiveAsset}[]; warnings: string[]; [key: string]: unknown; }
export interface LiveCatalog { projects: LiveProject[]; warnings?: string[]; generatedAt?: string; }
