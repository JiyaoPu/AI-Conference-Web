import type { ResearchApi, WorkspaceState } from './types';
import { seedProject } from './demo';
export const STORAGE_KEY='ai-conference-workspace-v1';
const statuses=new Set(['Pending','Running','Completed','Waiting','Failed','Paused','Cancelled']);
const stages=new Set(['overview','proposal','experiments','paper','review','history','final']);
type RecordValue=Record<string,unknown>;
const record=(v:unknown):v is RecordValue=>!!v&&typeof v==='object'&&!Array.isArray(v);
const strings=(v:RecordValue,keys:string[])=>keys.every(k=>typeof v[k]==='string');
const finite=(v:unknown)=>typeof v==='number'&&Number.isFinite(v);
const list=(v:unknown,test:(x:RecordValue)=>boolean)=>Array.isArray(v)&&v.every(x=>record(x)&&test(x));
const candidate=(v:RecordValue)=>strings(v,['id','title','focus','innovation','method','benefit','risk'])&&finite(v.revision)&&Array.isArray(v.scores)&&v.scores.length===5&&v.scores.every(finite);
function validProject(p:RecordValue):boolean {
 return strings(p,['id','title','objective','domain','createdAt','updatedAt','constraints','budget','dataset','keywords','conference','selected'])
 && ['references','resolved'].every(k=>Array.isArray(p[k])&&(p[k] as unknown[]).every(x=>typeof x==='string'))
 && record(p.run)&&strings(p.run,['id'])&&stages.has(String(p.run.stage))&&statuses.has(String(p.run.status))&&finite(p.run.experimentTarget)
 && list(p.proposals,candidate)&&(p.proposals as RecordValue[]).some(v=>v.id===p.selected)
 && list(p.snapshots,v=>strings(v,['id','approvedAt'])&&record(v.proposal)&&candidate(v.proposal))
 && list(p.experiments,v=>strings(v,['proposal','method','dataset','parameters','startedAt'])&&['id','accuracy','latency','energy','duration'].every(k=>finite(v[k]))&&statuses.has(String(v.status)))
 && list(p.papers,v=>finite(v.id)&&strings(v,['createdAt','proposal','change'])&&Array.isArray(v.experiments)&&v.experiments.every(finite)&&record(v.sections)&&['Abstract','Introduction','Related Work','Methodology','Experiments','Results','Discussion','Conclusion','References'].every(k=>typeof (v.sections as RecordValue)[k]==='string'))
 && list(p.reviews,v=>strings(v,['id'])&&finite(v.paper)&&record(v.scores)&&Object.values(v.scores).every(finite)&&list(v.findings,f=>strings(f,['id','category','comment','suggestion','section'])&&['Major','Minor'].includes(String(f.severity))))
 && list(p.events,v=>strings(v,['id','title','time','detail'])&&stages.has(String(v.stage)))
 && list(p.decisions,v=>strings(v,['id','title','reason','recommendation','impact'])&&['pending','approved','rejected'].includes(String(v.status)))
 && list(p.tasks,v=>strings(v,['id','agent','summary','updatedAt'])&&statuses.has(String(v.status)));
}
export const api: ResearchApi = {
 async load() { const raw=localStorage.getItem(STORAGE_KEY); if(!raw) return {schema:1,projects:[seedProject()]}; const parsed:unknown=JSON.parse(raw); if(!record(parsed)||parsed.schema!==1||!list(parsed.projects,validProject)) throw new Error('Unsupported or damaged saved workspace. Export or reset local demo data in Settings.'); return parsed as unknown as WorkspaceState; },
 async save(state) { localStorage.setItem(STORAGE_KEY,JSON.stringify(state)); },
 async live(signal) { const response=await fetch('/api/live/catalog',{signal}); if(!response.ok) throw new Error(`Read-only gateway returned ${response.status}. Start server.py and retry. Demo remains available.`); const data=await response.json(); if(!record(data)||!list(data.projects,p=>strings(p,['id','title','status'])&&['versions','reviews','innovations','warnings'].every(k=>Array.isArray(p[k]))))throw new Error('The gateway returned an unsupported catalog. Demo remains available.'); return data as unknown as Awaited<ReturnType<ResearchApi['live']>>; }
};
export function download(name: string, content: string, type='application/json') { const url=URL.createObjectURL(new Blob([content],{type})); const a=document.createElement('a');a.href=url;a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000); }
export function assetUrl(url: string) { const path=url.replace('/api/artifacts/','/api/live/artifacts/'); return /^\/api\/live\/artifacts\/[a-f0-9]{24}$/.test(path)?path:'#'; }
