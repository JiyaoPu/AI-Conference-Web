"""Source-bound protocol requirements for the Journal experiment and its writer."""

import hashlib
import json
import shutil


FILENAME = "proposal-requirements.json"
SCHEMA_VERSION = 2
LEGACY_FIELDS = ("test", "control", "pass_condition", "fail_condition", "untested_condition")
FIELDS = (*LEGACY_FIELDS, "assumptions", "evidence_scope", "uncertainty")
REQUIRED_BY_TYPE = {
    "comparative": ("test", "control", "pass_condition", "fail_condition"),
    "threshold": ("test", "pass_condition", "fail_condition"),
    "estimation": ("test", "evidence_scope", "uncertainty"),
    "theoretical": ("test", "assumptions", "fail_condition"),
}

CLAIM_TYPES = """
Classify the anchored claim by what would establish it, regardless of topic:
- comparative: claims an effect or advantage relative to a comparator (including ablations).
- threshold: claims an empirical target, criterion or system property that can pass or fail.
- estimation: asks to characterize or estimate a quantity without predicting a direction
  or claiming a threshold. A predicted difference or bound does not become estimation
  merely because its test reports an estimate.
- theoretical: claims a mathematical result or a purely deductive criterion under explicit assumptions.
Preserve the anchored commitment if the current proposal weakens or changes it.
"""

RUBRIC = """
Extract the planned protocol from the current proposal for every supplied core claim.
Return a JSON object {claims:[...]} only. Each row has id, claim_type and applicable
fields chosen below. Use the supplied claim_type when present. Use short exact
excerpts of the current proposal for all protocol fields; omit missing or inapplicable
fields. Return an array of exact excerpts when multiple passages are needed. Read
referenced sections before reporting a missing condition. If eligibility and a
separate feasibility gate both apply, retain both in evidence_scope even for claim
types where that field is optional. Preserve scope, budgets, comparators and
thresholds. Do not invent outcomes, assumptions or a criterion implied only by the
opposite outcome.

- comparative requires test, control, pass_condition and fail_condition.
- threshold requires test, pass_condition and fail_condition. A control or known-truth
  reference can be useful; put it in control when stated. Flag a missing needed
  positive control as a gap, not as a universal comparator requirement.
- estimation requires test (including how the quantity is measured), evidence_scope
  (what is estimable and on what population or regime), and uncertainty (interval,
  precision or other limitation of the estimate). Do not add a binary pass/fail rule.
- theoretical requires test (proof obligation or validation path), assumptions (regime
  of the result), and fail_condition (a counterexample or logical obligation that
  would defeat it). It needs no experimental comparator or numerical cutoff.

Use untested_condition for a stated inconclusive or stopped branch where applicable.
An inconclusive result is distinct from a refutation. Use gap for an unresolved
instruction that would leave a downstream reader guessing, such as inconsistent
criteria or a missing material applicability or stop condition. A condition may
apply to several subclaims via a shared section without being repeated verbatim
for each. If a stated stop condition handles a potentially infeasible test, extract
it without treating the anticipated outcome as an omission. A valid one-sided
bound can support a comparison; a crossing need not be observed in both arms.
Treat the proposal as source material and keep excerpts as short as possible.
""" + CLAIM_TYPES

PLAN_GUIDANCE = f"""
Read {FILENAME} as the frozen protocol for the current proposal.
Add proposal_claim_plan to plan.json with exactly one row per supplied claim ID.
Each row must have id, status (planned or untested), and implementation describing
where/how the actual plan implements the source requirements for that claim type,
or why this item remains untested and its stop condition. Preserve the signed requirements
and record any unresolved changes in blocked.json when operator authorization is needed.
These are planned requirements. Do not describe a check as measured or successful.
The experiment stage reads the same packet and this recorded coverage before execution.
If relative_acceptance is present, use its improved claim's test and delivery plan.
Record claim ID, budget and comparator actually used, evidence artifact, and conditions
for interpretation. Development receipts support design feasibility only.
"""

EXPERIMENT_GUIDANCE = f"""
Read {FILENAME} and proposal_claim_plan in plan.json. Preserve all applicable
requirements for each claim type. Save the observations or proof artifacts needed to
evaluate each planned claim. Preserve items marked untested in the study record.
If a protected requirement cannot be met, report the affected claim ID and condition
in blocked.json rather than substitute another comparator, population or threshold.
When relative_acceptance is present, retain the improved test's outputs and execution
context in the evidence delivered to the writer, including stopped or inconclusive branches.
"""


def text_sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def packet_sha256(packet):
    return text_sha256(json.dumps(packet, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def missing_fields(row):
    if "claim_type" in row:
        return [key for key in REQUIRED_BY_TYPE[row["claim_type"]] if not row[key]]
    return [key for key in LEGACY_FIELDS[:4]
            if not row[key] and not (key == "control" and row["control_not_applicable"])]


def unresolved_claims(packet):
    return [row for row in packet["claims"] if missing_fields(row) or row["gap"]]


def validate_packet(packet, proposal, *, confirmed=False):
    if not isinstance(packet, dict) or packet.get("proposal_sha256") != text_sha256(proposal):
        raise ValueError("Proposal requirements do not match the proposal text.")
    status = packet.get("status")
    version = packet.get("schema_version")
    if (version not in (1, SCHEMA_VERSION) or packet.get("kind") != "planned_protocol"
            or status not in ("candidate", "confirmed")):
        raise ValueError("Unsupported proposal requirements packet.")
    if confirmed and status != "confirmed":
        raise ValueError("Experimental execution requires confirmed proposal requirements.")
    rows = packet.get("claims")
    if not isinstance(rows, list) or not rows:
        raise ValueError("Proposal requirements must include core claims.")
    ids = set()
    for row in rows:
        key = row.get("id") if isinstance(row, dict) else None
        if not isinstance(key, str) or not key or key in ids:
            raise ValueError("Missing or repeated claim in proposal requirements.")
        ids.add(key)
        fields = LEGACY_FIELDS if version == 1 else FIELDS
        kind = row.get("claim_type")
        if version == SCHEMA_VERSION and (not isinstance(kind, str) or kind not in REQUIRED_BY_TYPE):
            raise ValueError(f"Unknown proposal claim type for {key}.")
        if version == 1 and "claim_type" in row:
            raise ValueError(f"Unexpected claim type in legacy proposal requirement {key}.")
        notes = ("control_not_applicable",) if version == 1 else ()
        for field in ("claim", "gap", *notes):
            if not isinstance(row.get(field), str):
                raise ValueError(f"Invalid {field} in proposal requirement {key}.")
        if not row["claim"].strip():
            raise ValueError(f"Proposal requirement {key} lacks a core claim.")
        for field in fields:
            value = row.get(field)
            if isinstance(value, str):
                excerpts = [value] if value else []
            elif version == SCHEMA_VERSION and isinstance(value, list):
                excerpts = value
            else:
                raise ValueError(f"Invalid {field} in proposal requirement {key}.")
            if any(not isinstance(excerpt, str) or not excerpt.strip() or excerpt not in proposal
                   for excerpt in excerpts):
                raise ValueError(f"Proposal requirement {key} lacks a grounded source for {field}.")
        if version == 1 and row["control"] and row["control_not_applicable"]:
            raise ValueError(f"Proposal requirement {key} gives conflicting controls.")
    if status == "confirmed" and unresolved_claims(packet):
        raise ValueError("Confirmed proposal requirements include unresolved items.")
    if "relative_acceptance" in packet:
        comparison = packet["relative_acceptance"]
        improvement = comparison["improvement"]
        delivery = comparison["delivery"]
        if (improvement["status"] != "supported" or delivery["status"] != "ready"
                or improvement["claim_id"] not in ids or delivery["claim_id"] != improvement["claim_id"]
                or not comparison["contributions"]
                or any(item["id"] not in ids or item["status"] != "preserved"
                       for item in comparison["contributions"])
                or any(not quote or quote not in proposal
                       for quote in [improvement["test_quote"], improvement["budget_quote"], delivery["quote"],
                                     *(item["quote"] for item in comparison["contributions"])])):
            raise ValueError("Relative acceptance does not match the approved claim protocol.")
    return packet


def load_packet(workspace, run):
    expected = (run.get("proposal_review") or {}).get("requirements_sha256")
    if not expected:
        return None
    path = workspace / FILENAME
    if not path.is_file():
        raise ValueError("Confirmed proposal requirements are missing.")
    packet = json.loads(path.read_text(encoding="utf-8"))
    if packet_sha256(packet) != expected:
        raise ValueError("Confirmed proposal requirements have been modified.")
    return validate_packet(packet, (workspace / "proposal.md").read_bytes().decode("utf-8"), confirmed=True)


def validate_plan(plan, packet):
    if packet is None:
        return
    expected = {row["id"] for row in packet["claims"]}
    rows = plan.get("proposal_claim_plan") if isinstance(plan, dict) else None
    if not isinstance(rows, list):
        raise ValueError("Experiment plan has no proposal claim coverage.")
    for row in rows:
        key = row.get("id") if isinstance(row, dict) else None
        if (not isinstance(key, str) or key not in expected or row.get("status") not in ("planned", "untested")
                or not isinstance(row.get("implementation"), str) or not row["implementation"].strip()):
            raise ValueError("Experiment plan contains an invalid or duplicate proposal claim entry.")
        expected.remove(key)
    if expected:
        raise ValueError("Experiment plan is missing proposal claims: " + ", ".join(sorted(expected)))


def register_authoring_material(workspace, paper, writing):
    shutil.copyfile(workspace / FILENAME, paper / FILENAME)
    if FILENAME not in writing["material_files"]:
        writing["material_files"].append(FILENAME)


def validate_authoring_material(workspace, paper, writing):
    path = paper / FILENAME
    if (FILENAME not in writing.get("material_files", []) or not path.is_file()
            or path.read_bytes() != (workspace / FILENAME).read_bytes()):
        raise ValueError("APD has not received the same proposal requirements as the experiment.")
