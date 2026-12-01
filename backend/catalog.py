"""Read-only, evidence-bound APD/APR catalog adapter. No model or pipeline calls.

Builds the project snapshot served at ``/api/live/catalog`` from existing APD/APR
records. Projects, archive layouts and known caveats are described per project in
the projects configuration (see ``config/projects.example.json``), never hard-coded.
"""
from pathlib import Path
import hashlib
import json
import re
import sqlite3
from datetime import datetime, timezone
import yaml

import settings

HERE = Path(__file__).resolve().parent
DEFAULT_ROOT = settings.research_root()


def load_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def text(value):
    return str(value.get('primary', '')) if isinstance(value, dict) else str(value or '')


def iso(value):
    if type(value) in (float, int):
        dt = datetime.fromtimestamp(value, timezone.utc)
    else:
        raw = str(value or '').replace(' UTC', '+00:00').replace('Z', '+00:00')
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return ''
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec='microseconds')


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class Catalog:
    def __init__(self, root=None):
        root = settings.research_root() if root is None else root
        self.root = Path(root).resolve()
        self.assets = {}
        self.warnings = []

    def asset(self, path, kind='source'):
        path = Path(path).resolve()
        if not path.is_relative_to(self.root) or not path.is_file():
            return None
        key = hashlib.sha256(str(path).encode()).hexdigest()[:24]
        self.assets[key] = (path, kind, sha(path) if kind == 'pdf' else None)
        return {'url': '/api/artifacts/' + key, 'label': str(path.relative_to(self.root))}

    def source(self, path, kind='source'):
        return self.asset(path, kind)

    def jobs(self):
        path = settings.jobs_db()
        if not path.exists():
            self.warnings.append('APD/APR job database is unavailable; archive-only view.')
            return []
        try:
            with sqlite3.connect(f'file:{path}?mode=ro', uri=True, timeout=5) as db:
                db.row_factory = sqlite3.Row
                rows = [dict(r) for r in db.execute('SELECT id,request_id,kind,status,project,created,finished,result,sources FROM jobs ORDER BY created')]
            for row in rows:
                for k in ('result', 'sources'):
                    try:
                        row[k] = json.loads(row[k] or '{}')
                    except (ValueError, TypeError):
                        row[k] = {}
            return rows
        except sqlite3.Error:
            self.warnings.append('Job database could not be read; archive-only view.')
            return []

    def review(self, path, job_id, date, version, seen, binding='Review text binding not verified against PDF'):
        pkg = load_json(path, {})
        if pkg.get('metadata', {}).get('review_mode') != 'llm_review':
            return None
        scores = pkg.get('dimension_scores', [])
        dims = {d['dimension']: d['score'] for d in scores if isinstance(d, dict) and 'dimension' in d and type(d.get('score')) in (int, float)}
        # Partial, duplicate, unknown or invalid rubrics must not masquerade as a SAR mean.
        expected = {'claims_supported', 'community_value', 'experimental_soundness', 'importance_of_research_question', 'originality', 'prior_work_contextualization', 'writing_clarity'}
        valid = len(scores) == 7 and set(dims) == expected and all(1 <= v <= 10 for v in dims.values())
        issues = pkg.get('issues', [])
        sig = hashlib.sha256(json.dumps([pkg.get('manuscript', {}).get('sha256', ''), sorted(dims.items()), sorted(text(i.get('title')) for i in issues)]).encode()).hexdigest()
        duplicate = seen.get(sig)
        seen[sig] = seen.get(sig, job_id)
        findings_path = Path(path).with_name('findings.json')
        findings = load_json(findings_path, {}).get('findings', [])
        reasons = [text(i.get('title') or i.get('required_action')) for i in findings[:3]]
        if not reasons:
            reasons = [text(i.get('title')) for i in issues[:3] if text(i.get('title'))]
        report_path = Path(path).with_name('review_report.md')
        return {'id': job_id, 'version': version, 'date': iso(date), 'score': round(sum(dims.values()) / 7, 2) if valid else None,
                'dimensions': dims, 'outcomes': {v['id']: v.get('outcome') for v in pkg.get('venue_conclusions', [])},
                'duplicateOf': duplicate, 'binding': binding, 'findingsCount': len(findings) or len(issues),
                'reasons': reasons, 'source': self.source(path), 'report': self.source(report_path),
                'findingsSource': self.source(findings_path),
                'signature': sig}

    def feedback(self, job, paper):
        """Record revision inputs, not a claim that feedback was successfully fixed."""
        for rel in job.get('sources', {}):
            if 'evidence/feedback/' in rel and rel.endswith('findings.json'):
                p = paper / rel if not Path(rel).is_absolute() else Path(rel)
                p = p.resolve()
                if not p.is_relative_to(paper.resolve() / 'evidence/feedback'):
                    continue
                fs = load_json(p, {}).get('findings', [])
                reasons = [text(f.get('title') or f.get('required_action')) for f in fs[:3]]
                if reasons:
                    return reasons, self.source(p), 'Revision input · reviewer requests (not verified fixes)'
        return [], None, 'No structured revision rationale recorded'

    def manifest_versions(self, paper, jobs, config):
        """Archive with ``manifest.json`` listing versions (PDF hash) and APR reviews."""
        archive = self.root / config['archivePath']
        manifest = load_json(archive / 'manifest.json', {})
        if not manifest:
            self.warnings.append(f"{config.get('name', config['id'])}: version manifest unavailable.")
        versions = []
        for item in manifest.get('versions', []):
            j = jobs.get(item.get('write_job'), {})
            reasons, source, reason_kind = self.feedback(j, paper)
            pdf = archive / item['pdf_file']
            # Manifest is trusted metadata, but a downloadable file must match its hash.
            asset = self.asset(pdf, 'pdf') if pdf.is_file() and sha(pdf) == item.get('pdf_sha256') else None
            versions.append({'id': item['version'], 'date': iso(item.get('pdf_time_utc')), 'jobId': item.get('write_job'),
                             'pdfHash': item.get('pdf_sha256'), 'pdf': asset, 'pages': item.get('pages'),
                             'source': self.source(archive / 'versions' / item['tag'] / 'version.json'),
                             'kind': 'Archived build', 'reasons': reasons, 'reasonSource': source, 'reasonKind': reason_kind, 'reviews': []})
        by_id = {v['id']: v for v in versions}
        seen = {}
        reviews = []
        for rec in sorted(manifest.get('reviews', []), key=lambda r: r.get('finished_utc', '')):
            if not rec.get('dir'):
                continue
            r = self.review(archive / rec['dir'] / 'review_package.json', rec['job_id'], rec.get('finished_utc'), rec['for_version'], seen)
            if r:
                reviews.append(r)
                if r['version'] in by_id:
                    by_id[r['version']]['reviews'].append(r)
        return versions, reviews, self.source(archive / 'manifest.json')

    @staticmethod
    def _repair_issues(result):
        issues = []
        pages, target = result.get('pages'), result.get('target_pages')
        if result.get('length_status') == 'over_length' and pages and target:
            issues.append(f'Length: {pages} pages vs target {target} pages (over_length)')
        for item in result.get('editorial_issues') or []:
            if not isinstance(item, dict):
                continue
            kind = item.get('kind')
            if kind == 'length':
                continue
            if kind == 'typesetting_overflow':
                issues.append(f"Typesetting overflow: {item.get('count', '?')} overfull box warning(s)")
            elif kind == 'image_review':
                issues.append(f"Image review ({item.get('id', 'figure')}): {item.get('verdict') or item.get('status')}")
            elif kind == 'required_figures' and item.get('missing_roles'):
                issues.append(f"Missing required figures: {', '.join(item['missing_roles'])}")
            elif kind == 'recovery' and item.get('stop_reason'):
                rem = len(item.get('remaining') or [])
                issues.append(f"Layout recovery stopped ({item['stop_reason']}; {rem} remaining item(s))")
        return issues

    def job_versions(self, paper, rows, config):
        """Versions from completed and repair-needed APD write jobs that produced a compiled PDF."""
        versions = []
        by_job = {}
        # Include completed builds AND draft_needs_*_repair builds that produced a compiled PDF.
        # Genuine crash/transport failures without a PDF artifact remain excluded.
        prefix = config.get('requestPrefix', '')
        writes = []
        for j in rows:
            if j['kind'] != 'write':
                continue
            if prefix and not (j.get('request_id') or '').startswith(prefix):
                continue
            delivery_status = str((j.get('result') or {}).get('status') or '')
            if j['status'] == 'completed' or (j['status'] == 'failed' and 'repair' in delivery_status):
                writes.append(j)
        archive = self.root / config.get('archivePath', '.')
        archived = config.get('archivedBuilds', {})
        current = paper / 'build/paper.pdf'
        current_hash = sha(current) if current.is_file() else None
        for j in writes:
            res = j.get('result') or {}
            artifact = next((a for a in res.get('artifacts', []) if a.get('path') == 'build/paper.pdf'), None)
            if not artifact:
                continue
            is_repair = j['status'] != 'completed'
            build_status = 'needs_repair' if is_repair else 'completed'
            delivery_status = str(res.get('status') or ('draft_needs_layout_repair' if is_repair else 'completed'))
            name = (j.get('request_id') or j['id']).removeprefix(prefix)
            pdf_hash = artifact.get('sha256')
            pdf_path = archive / archived.get(name, '_missing') / 'paper.pdf'
            pdf = None
            if pdf_path.is_file() and sha(pdf_path) == pdf_hash:
                pdf = self.asset(pdf_path, 'pdf')
            elif pdf_hash == current_hash:
                pdf = self.asset(current, 'pdf')
            reasons, source, reason_kind = self.feedback(j, paper)
            repair_issues = self._repair_issues(res) if is_repair else []
            is_current = bool(pdf and pdf['label'] == str(current.relative_to(self.root)))
            if is_repair:
                kind = 'Draft · needs layout repair' if pdf else 'Draft · needs layout repair (PDF not retained)'
            else:
                kind = ('Current verified build' if is_current else 'Archived build') if pdf else 'Build record · PDF not retained'
            v = {'id': name, 'jobId': j['id'], 'date': iso(j.get('finished') or j['created']), 'pdfHash': pdf_hash, 'pdf': pdf,
                 'pages': res.get('pages'), 'targetPages': res.get('target_pages'),
                 'buildStatus': build_status, 'deliveryStatus': delivery_status, 'repairIssues': repair_issues,
                 'kind': kind,
                 'source': None, 'reasons': reasons, 'reasonSource': source, 'reasonKind': reason_kind, 'reviews': []}
            versions.append(v)
            by_job[j['id']] = v
        versions.sort(key=lambda v: v['date'])
        seen, reviews = {}, []
        review_rows = [j for j in rows if j['kind'] == 'review' and j['status'] == 'completed']
        for j in review_rows:
            # A review is associated with the latest completed build before review started;
            # this is disclosed as chronological association, not source-text equivalence.
            candidates = [v for v in versions if v['date'] <= iso(j['created'])]
            v = candidates[-1] if candidates else None
            label = v['id'] if v else (j.get('request_id') or 'unbound review')
            binding = config.get('bindingOverrides', {}).get(
                j['id'], 'Chronological build association only; reviewed draft may differ from PDF')
            r = self.review(paper / 'evidence/mcp' / j['id'] / 'review_package.json', j['id'], j.get('finished'), label, seen, binding)
            if r:
                reviews.append(r)
                if v:
                    v['reviews'].append(r)
        return versions, reviews, self.source(archive / config.get('versionIndex', 'VERSIONS.md'))

    def build(self):
        self.assets = {}
        self.warnings = []
        registry = settings.projects()
        jobs = self.jobs() if registry else []
        projects = []
        for config in registry:
            paper = self.root / (config.get('paperPath') or f"apd-apr/runs/{config['runId']}/workspace/paper")
            warnings = []
            try:
                metadata = yaml.safe_load((paper / 'paper.yaml').read_text()) or {}
            except (OSError, yaml.YAMLError):
                metadata = {}
                warnings.append('Paper metadata unavailable. Title and contributions cannot be verified.')
            rows = [j for j in jobs if j['project'] == str(paper)]
            if config.get('versionSource', 'jobs') == 'manifest':
                versions, reviews, version_source = self.manifest_versions(paper, {j['id']: j for j in rows}, config)
            else:
                versions, reviews, version_source = self.job_versions(paper, rows, config)
            versions.sort(key=lambda v: v['date'])
            reviews.sort(key=lambda r: r['date'])
            for v in versions:
                v['reviews'].sort(key=lambda r: r['date'])
                if not v['reasons'] and v['reviews']:
                    r = v['reviews'][-1]
                    v['reasons'], v['reasonSource'] = r['reasons'], r['findingsSource'] or r['source']
                    v['reasonKind'] = 'Review concerns for this version · not confirmed changes'
            independent = [r for r in reviews if not r['duplicateOf'] and r['score'] is not None]
            contributions = metadata.get('contributions', [])
            innovations = []
            for position, index in enumerate(config.get('contributionIndices', [])):
                if index < len(contributions):
                    hashes = config.get('contributionHashes', [])
                    if position >= len(hashes) or hashlib.sha256(text(contributions[index]).encode()).hexdigest() != hashes[position]:
                        warnings.append('Contribution evidence changed; curated innovation withheld pending verification.')
                        continue
                    innovations.append({'title': config['innovationTitles'][position], 'summary': config['innovationSummaries'][position],
                                        'evidence': contributions[index], 'sourceIndex': index + 1, 'source': self.source(paper / 'paper.yaml')})
            if len(innovations) != len(config.get('contributionIndices', [])) or not innovations:
                warnings.append('Source-supported contributions are not all available; none have been invented.')
            hold = paper.parent / 'WRITE_HOLD'
            control = paper.parent / 'LOOP_CONTROL.md'
            status = 'Paused' if hold.exists() else 'Recorded activity'
            status_note = 'WRITE_HOLD marker present' if hold.exists() else 'No canonical live status API; latest recorded activity only'
            warnings.extend(config.get('warnings', []))
            proposal = self.asset(self.root / config['proposal'], 'proposal') if config.get('proposal') else None
            updated = max([v['date'] for v in versions] + [r['date'] for r in reviews], default=None)
            projects.append({'id': config['id'], 'name': config.get('name', config['id']), 'subtitle': config.get('subtitle', 'Research project'), 'title': metadata.get('title') or 'Research title unavailable',
                             'mappingNote': config.get('mappingNote'), 'requestedAlias': config.get('requestedAlias'),
                             'runId': config.get('runId'), 'status': status, 'statusNote': status_note,
                             'statusSource': self.source(hold if hold.exists() else control), 'updated': updated,
                             'proposal': proposal, 'proposalVersion': config.get('proposalVersion', ''), 'innovations': innovations,
                             'versions': versions, 'reviews': reviews, 'latestReview': independent[-1] if independent else None,
                             'versionCount': len(versions), 'archivedCount': sum(bool(v['pdf']) for v in versions),
                             'latestVersion': versions[-1]['id'] if versions else None,
                             'versionSource': version_source, 'warnings': warnings})
        return {'generatedAt': datetime.now(timezone.utc).isoformat(), 'demo': False, 'projects': projects,
                'warnings': self.warnings, 'scoreDefinition': 'Mean of seven SAR dimensions, each scored 1–10. APR assigns no official overall score. APD self-review and static checks excluded.'}
