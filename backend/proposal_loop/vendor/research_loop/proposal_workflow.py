"""Proposal enhancement before the existing independent acceptance gate."""

import json

from . import proposal_finalizer as finalizer
from . import proposal_handoff as handoff
from . import proposal_preflight as preflight
from .proposal_judge import (
    CLAIM_INVENTORY_RUBRIC, checked_text, claim_inventory, follow_up_literature,
    grounded_quote, literature_search, priority_claims, revision_targets,
)
from .redaction import redact_secrets
from .structured import parse_single_object

VERSION = 3
MAX_CANDIDATES = 3
MAX_MODEL_CALLS = 28


class BudgetExhausted(Exception):
    pass


class StageChanged(RuntimeError):
    pass


def model_json(judge, draft, instruction, data, *, editing=False):
    if editing and draft["execution"]["executor"] == "claude":
        model = judge.service.run_config(draft["settings"])["role_models"]["writer"]
        draft = {**draft, "execution": {**draft["execution"], "model": model}}
    response = judge.complete(draft, instruction + "\nStage input:\n" + json.dumps(data, ensure_ascii=False),
                              editing=editing, workflow_task=True)
    return parse_single_object(response)


def text(value, label, *, required=True):
    if value is None and not required:
        value = ""
    return checked_text(value, label, maximum=2400, required=required)


def objects(value, label, maximum):
    if not isinstance(value, list) or len(value) > maximum or any(not isinstance(row, dict) for row in value):
        raise ValueError(f"Invalid {label} list.")
    return value


def references(value, known, label):
    if (not isinstance(value, list) or any(not isinstance(key, str) or key not in known for key in value)
            or len(value) != len(set(value))):
        raise ValueError(f"Invalid {label} references.")
    return value


def search_suggestions(value, *, required=False):
    if value is None:
        value = ""
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        value = "\n".join(value)
    value = checked_text(value, "suggested public search queries", maximum=440, required=required)
    if len(value.splitlines()) > 3:
        raise ValueError("Provide at most three suggested public search queries.")
    return value


def configuration(judge, draft, data, *, intent_only=False):
    instruction = CLAIM_INVENTORY_RUBRIC + """
Extract claims and priority IDs from original_proposal. Also return research_question,
evaluation_focus, and items [{kind, quote, interpretation}] from the original/current proposal
or researcher note. Identify fixed requirements, design choices, asserted novelty, cited
references and unresolved questions. Use kind fixed|design|novelty|reference|unknown.
Quotes must be exact. Empty quotes are permitted only for unknowns. Preserve the full
scope and every original claim regardless of labels; no entitlement or change of scope
can be inferred from a preference. Reply in the proposal language; use at most 16 items.
"""
    if intent_only:
        instruction += """
This intake step only records the researcher's intent and existing commitments before searching.
Use evaluation_focus for what the proposal wants to establish or what the search needs to clarify.
Describe design choices only if already present in the input. Treat asserted novelty as unverified.
Do not judge the proposal, design a new test or proof, or resolve an uncertainty yourself.
"""
    result = model_json(judge, draft, instruction, data)
    original = data["original_proposal"]
    encoded = json.dumps(result, ensure_ascii=False)
    claims = claim_inventory(encoded, original)
    priority = priority_claims(encoded, claims)
    material = {"original_proposal": original, "current_proposal": data["current_proposal"],
                "researcher_note": data["researcher_note"]}
    items = []
    for item in objects(result.get("items"), "configuration items", 16):
        kind = item.get("kind")
        if kind not in ("fixed", "design", "novelty", "reference", "unknown"):
            raise ValueError("Unknown configuration item type.")
        raw = text(item.get("quote", ""), "configuration quote", required=kind != "unknown")
        located = next(((name, span) for name, value in material.items()
                        if (span := grounded_quote(raw, value, "configuration quote", maximum=2400))),
                       None)
        if raw and not located:
            raise ValueError("Configuration quote is absent from the input.")
        items.append({"kind": kind, "source": located[0] if located else "model_inference",
                      "quote": located[1] if located else "",
                      "interpretation": text(item.get("interpretation"), "configuration interpretation")})
    return {"original_sha256": handoff.text_sha256(original), "purpose": data["purpose"],
            "research_question": text(result.get("research_question"), "research question"),
            "evaluation_focus": text(result.get("evaluation_focus"), "evaluation focus"),
            "claims": claims, "priority_claims": priority, "items": items}


def explore(judge, draft, data, *, update_understanding=False):
    if data["follow_up"]:
        lookup = {**draft, "review": {"suggested_search": data["follow_up"]}}
        sources, search = follow_up_literature(lookup, data["sources"], data["search"], [], exploration=True)
    else:
        sources, search = literature_search(data["public_search_terms"], draft["text"])
    instruction = """
Map the supplied literature to this proposal. Examine closest work, possible contradictions,
limits and opportunities to improve the test. Return {findings:[{source_id, quote, takeaway}],
coverage, suggested_search}. Up to six findings, each with a verbatim excerpt from the
source abstract. Metadata-only and cited-but-unretrieved works cannot support a finding.
If nothing was retrieved, state the coverage gap without claiming novelty.
Return suggested_search as a newline-separated string of up to three follow-up queries.
Use only words in supplied public queries and retrieved public abstracts/titles.
"""
    if update_understanding:
        instruction += """
Also return understanding: {interpretation, updates:[{claim_ids, source_ids, interpretation,
design_implication}], remaining_uncertainty}. After reviewing the retrieved literature, say how
it changes or confirms the understanding of the proposal, what that implies for later design,
and what remains uncertain. Each update must refer to source IDs also used in findings.
An update can apply to the whole study (empty claim_ids) or to existing anchored claim IDs.
Leave updates empty if evidence was insufficient and explain why. Do not infer novelty from
limited coverage. Treat the user's original goals, claims and fixed constraints as the baseline.
Keep the interpretation of evidence separate from proposing a concrete proof or experiment.
"""
    result = model_json(judge, draft, instruction, {**data, "sources": sources, "search": search})
    by_id = {source["id"]: source for source in sources}
    findings = []
    for item in objects(result.get("findings"), "literature findings", 6):
        source_id = text(item.get("source_id"), "source ID")
        excerpt = by_id.get(source_id, {}).get("excerpt", "")
        quote = grounded_quote(item.get("quote", ""), excerpt, "literature excerpt")
        if not quote:
            # Skip any finding whose quote wasn't an exact substring rather than crashing the round
            continue
        findings.append({"source_id": source_id, "quote": quote,
                         "takeaway": text(item.get("takeaway"), "literature takeaway")})
    evidence = {"sources": sources, "search": search, "findings": findings,
                "coverage": text(result.get("coverage"), "search coverage"),
                "suggested_search": search_suggestions(result.get("suggested_search"))}
    if update_understanding:
        understanding = result.get("understanding")
        if not isinstance(understanding, dict):
            raise ValueError("Literature exploration must update the research understanding before design.")
        claim_ids = {claim["id"] for claim in data["configuration"]["claims"]}
        source_ids = {finding["source_id"] for finding in findings}
        updates = []
        for item in objects(understanding.get("updates"), "evidence-based updates", 6):
            raw_sids = [sid for sid in (item.get("source_ids") or []) if isinstance(sid, str) and sid in source_ids]
            if not raw_sids:
                continue
            cited = list(dict.fromkeys(raw_sids))
            updates.append({"source_ids": cited,
                            "claim_ids": references(item.get("claim_ids"), claim_ids, "anchored claim"),
                            "interpretation": text(item.get("interpretation"), "evidence interpretation"),
                            "design_implication": text(item.get("design_implication"), "design implication")})
        evidence["understanding"] = {
            "interpretation": text(understanding.get("interpretation"), "updated understanding"),
            "updates": updates,
            "remaining_uncertainty": text(understanding.get("remaining_uncertainty"), "remaining uncertainty"),
        }
    return evidence


def design_input(draft, intent, literature, review):
    payload = {**snapshot(draft), "configuration": intent, "literature": literature,
               "findings": revision_targets(review),
               "opportunities": [{"id": item["id"], "next_step": item["next_step"]}
                                 for item in review["dimensions"]],
               "preflight": review.get("preflight")}
    if draft.get("apr_merit"):
        payload["apr_merit"] = draft["apr_merit"]
    return payload


def generate(judge, draft, data):
    instruction = """
Generate concrete design improvements for the submitted proposal. Return {candidates:[{
title, change, scientific_gain, validation, tradeoff, finding_ids, source_ids}], reason}.
Return at most three distinct candidates, or an empty list with a reason when no material
in-scope change is available. A candidate can fix a blocker or proactively strengthen an
otherwise adequate study. Explain a discriminating test or proof obligation, evidence still
needed, and cost at the original total budget. Cite only supplied IDs. Keep all original
scientific commitments. Never invent a citation, validation result, or permission.
"""
    if "understanding" in data["literature"]:
        instruction += """
Use literature.understanding to turn grounded design implications into concrete proof or
experiment options. Give the proof steps, comparison, control, outcome, or decision rule
that matters for the claim. Distinguish literature-backed facts from new deductions or
untested assumptions. Explain which remaining uncertainties affect each option.
"""
    if data.get("apr_merit"):
        instruction += """
An independent pre-experimental proposal review (apr_merit) is supplied, scoring six axes
(importance, novelty, conditional_value, mechanism, testability, reach) plus its sharpest
objection. Prioritize raising conceptual merit and research impact alongside experimental rigor:
1. Directly counter apr_merit.objection and lift low or missing axes (especially novelty,
   importance, conditional_value, mechanism, and reach). Do not spend the whole revision on
   statistical boilerplate while leaving a weak or tautological core untouched.
2. Sharpen the conceptual delta (novelty) against named/retrieved alternatives or stronger
   comparators (e.g., stronger in-budget baseline, diagnostic ablation, or mechanism-separating
   contrast) instead of comparing only against a weak strawman.
3. Make the mechanism non-tautological and clarify what transferable scientific insight holds
   under both positive and negative outcomes (conditional_value).
4. Include a concrete adoption and reuse pathway (reach): who in the research or practitioner
   community can reuse the method, protocol, or artifact, what practical barrier it lowers, and
   how findings generalize beyond the immediate benchmark.
5. Never propose defensive self-defeating disclaimers (such as 'no novelty claim', 'originality
   left open', or 'does not generalize beyond this single task/model'), and keep development
   preflight outcomes out of the prospective proposal prose.
6. If the current comparator or scope is genuinely too narrow to resolve apr_merit.objection
   within strict bounds, you may include one clearly labeled scope-elevating candidate (noting
   the authorization tradeoff so the researcher can approve it).
"""
    findings = {item["id"] for item in data["findings"]}
    sources = {item["source_id"] for item in data["literature"]["findings"]}
    result = model_json(judge, draft, instruction, data, editing=True)
    try:
        return parse_generation(result, findings, sources)
    except ValueError as error:
        correction = {
            "validation_error": str(error),
            "allowed_finding_ids": sorted(findings),
            "allowed_source_ids": sorted(sources),
        }
        retry = instruction + """
The previous response failed validation. Return the full JSON again with corrected fields.
Use only the literal IDs in allowed_finding_ids for finding_ids, and only the literal IDs
in allowed_source_ids for source_ids. Do not use a proposal claim ID unless it appears in
allowed_finding_ids. Each field must be an array of unique strings. Use [] when none apply.
Do not change scientific constraints or invent evidence to satisfy this output contract.
"""
        result = model_json(judge, draft, retry, {**data, "correction": correction}, editing=True)
        return parse_generation(result, findings, sources)


def parse_generation(result, findings, sources):
    candidates = []
    for index, item in enumerate(objects(result.get("candidates"), "enhancement candidates", MAX_CANDIDATES), 1):
        candidates.append({"id": f"enhancement_{index}",
                           **{key: text(item.get(key), key)
                              for key in ("title", "change", "scientific_gain", "validation", "tradeoff")},
                           "finding_ids": references(item.get("finding_ids"), findings, "review finding"),
                           "source_ids": references(item.get("source_ids"), sources, "literature")})
    return {"candidates": candidates,
            "reason": text(result.get("reason", ""), "generation reason", required=not candidates)}


def discuss(judge, draft, data):
    instruction = """
Simulate a short scientific discussion: make the strongest case for a candidate, challenge
it with a rival explanation or a counterexample, then reconcile the remaining scientific
and resource tradeoffs. Return {case, objection, reason, decision, candidate_id, queries}.
Decision is select|keep|search|needs_decision. Select at most one candidate (candidate_id).
Use keep when no defensible material improvement remains. Use search only for a concrete
evidence gap when follow_up_available and supply newline-separated public queries in queries.
Use needs_decision for a tradeoff that changes user scope or lacks indispensable user input.
The discussion is advice. Final acceptance is decided by an independent review.
"""
    if data.get("apr_merit"):
        instruction += """
When apr_merit is supplied, strongly prefer a candidate that resolves apr_merit.objection
and lifts conceptual advance (novelty, importance, conditional_value, mechanism, reach) in
addition to experimental testability—rather than piling procedural detail onto a weak core.
If a candidate adds stronger comparators, sharper mechanism separation, or an explicit
community reuse pathway (reach) while staying faithful to the core research question, select
it so the finalizer can draft the elevated proposal for independent review and researcher confirmation.
"""
    result = model_json(judge, draft, instruction, data, editing=True)
    decision = result.get("decision")
    if decision not in ("select", "keep", "search", "needs_decision"):
        raise ValueError("Invalid scientific discussion decision.")
    candidate = result.get("candidate_id")
    if decision == "select" and candidate not in [item["id"] for item in data["candidates"]]:
        raise ValueError("Discussion selected an unknown enhancement candidate.")
    queries = search_suggestions(result.get("queries"), required=decision == "search")
    if decision == "search" and not data["follow_up_available"]:
        raise ValueError("Discussion exceeded the literature follow-up budget.")
    return {"decision": decision, "candidate_id": candidate if decision == "select" else None,
            "queries": queries, **{key: text(result.get(key), key) for key in ("case", "objection", "reason")}}


def new_cycle(stepwise):
    return {"version": VERSION, "stepwise": stepwise, "status": "running",
            "next_stage": "research_intent", "round": 1, "handoffs": [], "follow_up_used": False,
            "model_calls": 0, "max_model_calls": MAX_MODEL_CALLS, "stalled_rounds": 0}


def snapshot(draft):
    return {"original_proposal": draft["original_text"], "current_proposal": draft["text"],
            "researcher_note": draft["note"], "purpose": draft["purpose"],
            "proposal_version": draft["version"],
            "development_inputs": preflight.describe_inputs(draft.get("development_inputs", {}))}


def measured_recheck_allowed(draft, review):
    return (review.get("scope_check", {}).get("status") == "within_scope"
            and (review.get("preflight") or {}).get("status") == "passed"
            and bool(preflight.receipt(draft, review))
            and {item["id"] for item in revision_targets(review)} == {"relative_validation"})


def execute_stage(judge, draft):
    cycle = draft["proposal_workflow"]
    stage = cycle["next_stage"]
    records = cycle["handoffs"]
    previous = {record["stage"]: record["output"] for record in records}
    combined = cycle["version"] == 2
    intent = previous.get("research_intent") or previous.get("configuration")
    evidence_design = previous.get("evidence_design", {})
    literature = evidence_design.get("literature") or previous.get("literature")
    generation = evidence_design.get("generation") or previous.get("candidates")
    data = snapshot(draft)
    next_stage = None
    outcome = None
    follow_up = cycle["follow_up_used"]
    stalled_rounds = cycle.get("stalled_rounds", 0)
    review_candidate = None
    if stage == "research_intent":
        result = configuration(judge, draft, data, intent_only=True)
        next_stage = "evidence_design" if combined else "literature"
    elif stage == "evidence_design":
        discussion = previous.get("discussion", {})
        queries = discussion["queries"] if discussion.get("decision") == "search" else ""
        data.update(configuration=intent, public_search_terms=draft["search_terms"], follow_up=queries,
                    previous_evidence=literature, previous_review=draft.get("review"),
                    review_history=draft["history"][-6:])
        if not literature or queries:
            search_input = {**snapshot(draft), "configuration": intent, "follow_up": queries,
                            "public_search_terms": draft["search_terms"], "sources": (literature or {}).get("sources", []),
                            "search": (literature or {}).get("search", {})}
            literature = explore(judge, draft, search_input, update_understanding=True)
        review = draft.get("review")
        baseline_review = None
        if review is None:
            review = baseline_review = judge.evaluate(draft, literature["sources"], literature["search"])
            review_candidate = draft
        generation = generate(judge, draft, design_input(draft, intent, literature, review))
        result = {"literature": literature, "baseline_review": baseline_review, "generation": generation}
        next_stage = "discussion"
    elif stage == "configuration":
        result = configuration(judge, draft, data)
        next_stage = "literature"
    elif stage == "literature":
        earlier = previous.get("literature", {})
        data.update(configuration=intent, public_search_terms=draft["search_terms"],
                    follow_up=previous["discussion"]["queries"] if earlier else "",
                    sources=earlier.get("sources", []), search=earlier.get("search", {}))
        result = explore(judge, draft, data, update_understanding=cycle["version"] == VERSION)
        next_stage = "candidates" if earlier else "baseline_review"
    elif stage in ("baseline_review", "acceptance", "measured_acceptance"):
        data.update(sources=literature["sources"], search=literature["search"],
                    anchored_claims=intent["claims"],
                    review_history=draft["history"][-6:])
        evaluated = draft
        if stage == "acceptance":
            edit = previous["revision"]
            evaluated = {**draft, "text": edit["proposal"], "version": draft["version"] + 1}
            data.update(current_proposal=edit["proposal"], proposal_version=evaluated["version"])
        if stage == "measured_acceptance":
            if not measured_recheck_allowed(draft, draft["review"]):
                raise ValueError("Measured acceptance requires a current verified development receipt.")
            data["verified_development_preflight"] = draft["review"]["preflight"]
        result = judge.evaluate(evaluated, data["sources"], data["search"], check_scope=stage != "baseline_review")
        if stage == "baseline_review":
            review_candidate = evaluated
            next_stage = "candidates"
        elif result["scope_check"]["status"] == "needs_decision":
            outcome = ("needs_decision", result["scope_check"]["reason"])
        elif judge.ready(evaluated, result):
            review_candidate = evaluated
            outcome = ("ready", "修订稿通过独立验收，等待确认定稿。")
        elif judge.ready(draft, draft["review"]):
            outcome = ("no_supported_gain", "增强稿未通过独立验收，保留已通过审查的版本。")
        elif stage == "acceptance" and cycle["version"] == VERSION and measured_recheck_allowed(evaluated, result):
            review_candidate = evaluated
            next_stage = "measured_acceptance"
        else:
            review_candidate = evaluated
            before = {item["id"] for item in revision_targets(draft["review"])}
            after = {item["id"] for item in revision_targets(result)}
            stalled_rounds = 0 if before - after else stalled_rounds + 1
            if cycle["round"] >= finalizer.MAX_REVISIONS:
                outcome = ("budget_exhausted", "达到修订上限，仍有验收阻塞。")
            elif stalled_rounds >= finalizer.MAX_STALLED_ROUNDS:
                outcome = ("no_progress", "连续两轮未关闭已有实质问题，保留独立验收结果。")
            else:
                next_stage = "evidence_design" if combined else "candidates"
    elif stage == "candidates":
        data = design_input(draft, intent, literature, draft["review"])
        result = generate(judge, draft, data)
        next_stage = "discussion"
    elif stage == "discussion":
        data.update(configuration=intent, literature=literature,
                    candidates=generation["candidates"],
                    findings=revision_targets(draft["review"]),
                    follow_up_available=not follow_up and bool(literature["search"].get("queries")))
        if draft.get("apr_merit"):
            data["apr_merit"] = draft["apr_merit"]
        result = discuss(judge, draft, data)
        if result["decision"] == "search":
            follow_up = True
            next_stage = "evidence_design" if combined else "literature"
        elif result["decision"] == "select":
            next_stage = "revision"
        else:
            state = "needs_decision" if result["decision"] == "needs_decision" else (
                "no_supported_gain" if judge.ready(draft, draft["review"]) else "no_progress")
            outcome = (state, result["reason"])
    elif stage == "revision":
        discussion = previous["discussion"]
        selected = next(item for item in generation["candidates"]
                        if item["id"] == discussion["candidate_id"])
        targets = revision_targets(draft["review"])
        data.update(selected=selected, discussion=discussion, literature=literature,
                    findings=targets, review=draft["review"])
        enhancement_ctx = {"selected": selected, "discussion": discussion}
        if draft.get("apr_merit"):
            data["apr_merit"] = draft["apr_merit"]
            enhancement_ctx["apr_merit"] = draft["apr_merit"]
        result = judge.propose_revision(draft, literature["sources"], targets, search=literature["search"],
                                        enhancement=enhancement_ctx)
        if result["status"] != "revise":
            outcome = (result["status"], result["reason"])
        elif " ".join(result["proposal"].split()) in {
                " ".join(turn["text"].split()) for turn in draft["history"]}:
            outcome = ("no_progress", "修订稿与已有评审版本相同。")
        else:
            next_stage = "acceptance"
    else:
        raise ValueError("Unknown proposal workflow stage.")

    def commit(state):
        workflow = state["proposal_workflow"]
        if (workflow["status"] != "running" or workflow["next_stage"] != stage
                or len(workflow["handoffs"]) != len(records) or state["version"] != draft["version"]):
            raise StageChanged("This proposal stage no longer owns the current version.")
        workflow["handoffs"].append({"stage": stage, "round": cycle["round"], "input": data, "output": result})
        if review_candidate is not None:
            changes = previous["revision"]["changes"] if stage in {"acceptance", "measured_acceptance"} else None
            if stage == "measured_acceptance":
                state["history"].pop()  # Keep the preceding assessment in its immutable handoff.
            review_result = result["baseline_review"] if stage == "evidence_design" else result
            judge.save_review(state, review_candidate, review_result, changes)
        workflow.update(next_stage=next_stage, follow_up_used=follow_up, stalled_rounds=stalled_rounds)
        if outcome:
            workflow.update(status=outcome[0], reason=outcome[1])
            state["revision_cycle"].update(status=outcome[0], reason=outcome[1])
            if outcome[0] == "needs_decision":
                state["revision_cycle"]["question"] = result.get("next_question") or result.get("question") or ""
                if stage in {"acceptance", "measured_acceptance"}:
                    state["revision_cycle"].update(candidate=data["current_proposal"], candidate_review=result)
            state["status"] = "reviewed" if state.get("review") else "review_failed"
        elif cycle["stepwise"]:
            workflow["status"] = "paused"
            state["status"] = "draft"
        if stage in {"acceptance", "measured_acceptance"} and next_stage and next_stage != "measured_acceptance":
            workflow["round"] += 1
        state["revision_cycle"]["rounds"] = workflow["round"]

    return judge.change(draft["id"], commit)


def run(judge, draft):
    try:
        while draft["proposal_workflow"]["status"] == "running":
            cycle = draft["proposal_workflow"]
            try:
                draft = execute_stage(judge, draft)
            except ValueError as error:
                count = len(cycle["handoffs"])
                if (cycle["version"] != VERSION
                        or any(item["handoff_count"] == count for item in cycle.get("stage_retries", []))):
                    raise

                def retry(state):
                    current = state["proposal_workflow"]
                    if (current["status"] != "running" or current["next_stage"] != cycle["next_stage"]
                            or len(current["handoffs"]) != count or state["version"] != draft["version"]):
                        raise StageChanged("This proposal stage no longer owns the current version.")
                    current.setdefault("stage_retries", []).append({
                        "stage": cycle["next_stage"], "handoff_count": count,
                        "reason": redact_secrets(str(error))[:700],
                    })

                draft = judge.change(draft["id"], retry)
    except StageChanged:
        return
    except Exception as error:
        reason = redact_secrets(str(error))[:700] or "Proposal workflow failed."

        exhausted = isinstance(error, BudgetExhausted)
        def fail(state):
            status = "budget_exhausted" if exhausted else "failed"
            state["proposal_workflow"].update(status=status, reason=reason)
            state["revision_cycle"].update(status=status, reason=reason)
            state.update(status="reviewed" if exhausted and state.get("review") else "review_failed",
                         last_error=None if exhausted else reason)

        judge.change(draft["id"], fail)
    finally:
        judge.slots.release()
