"""Run declarative proposal checks on explicitly attached development data."""

import hashlib
import json
import math
import operator
import re


POLICY_VERSION = 2
MAX_INPUT_BYTES = 1_000_000
MAX_ROWS = 20_000
MAX_CHECKS = 8
OPERATORS = {"lt": operator.lt, "le": operator.le, "gt": operator.gt,
             "ge": operator.ge, "eq": operator.eq, "ne": operator.ne}
IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")

RUBRIC = """
Classify development preflight even when no development data is attached. Add a
top-level preflight object {status:"required"|"not_required", reason, checks:[...]}.
A critical empirical prerequisite is an observable fact needed for the proposed
main experiment to be informative within its constraints. Examples include an
available eligible target, a reachable control or a measurable effect at the
planned sensitivity. This is different from expecting a favorable main result.
Require a minimal development-only check if the design depends on such a fact,
even when it already has a stop rule. Evidence or a plan in prose is not a pass.
If both eligibility and a successful full control are prerequisites, register
both checks. Passing an eligibility screen cannot establish a later control.
The backend requires coverage for every core claim whose type is comparative,
threshold or estimation. Register at least one executable development check per
such claim. Use not_required with no checks only for a proof-only proposal with
no empirical prerequisite. Inspect previously required checks; do not drop
them, weaken their criteria, or replace them with a different premise.

Each check has {id, claim_id, premise, success_reason, dataset_id, rows_path,
conditions:[{path, op, value} OR {path, op, other_path}], min_rows, min_matches,
min_fraction?, also_required_for?}. Use a stable id; bind it to the relevant
current core claim ID. If the same measurement genuinely applies to multiple
claims, also_required_for lists the additional current claim IDs. Do not reuse
a measurement for a claim whose prerequisite or protected scope it does not test.
Paths are JSON key/index arrays: rows_path selects an array of records or a
single record/value, and conditions select a value relative to a record. Empty
path selects the whole value. Numeric comparisons and boolean eq/ne are
supported (lt,le,gt,ge,eq,ne). All conditions must match for a record to count.
Pick the minimum evaluated rows and matching rows the question actually needs;
optional min_fraction applies to the fraction of matching records. Choose
criteria from the proposal and explain their connection in success_reason.
Use an id for the necessary missing development dataset if unavailable and state
what raw records or measured quantities it must contain. Never select held-out,
test or formal results, and never substitute a toy control for a critical real
prerequisite or the desired primary outcome. If the required measurement needs
a computation beyond these predicates, specify the measured intermediate
fields required from a development-only runner. Do not supply code or numbers
as observations. Keep the actual study's authority, costs and scope intact.
"""

REVIEW_RUBRIC = """
Independent development preflight review. For each check, decide whether the
backend outcome establishes the critical prerequisite at the required scope.
Distinguish checks on a declared subset from results on the intended setting;
check protected thresholds, units, baseline, sample independence, budget,
dataset provenance, known-truth controls, and earlier required tests where
applicable. The backend owns counts and comparisons; never override a failed
or blocked measurement. If the check is inadequate, say what development-only
evidence is missing or what design change in scope could remedy it.
Canonical digests describe the parsed JSON payload (or the packet including
provenance), not the original file bytes. Their values need not match a
source-file hash in the attachment provenance.
Return only {checks:[{id,status:"accepted"|"open",reason,requirement}]} covering
each check exactly once. Accept only adequate measured passes. A failed,
missing, ambiguous or unsupported check must stay open. No proposal editing.
"""


def packet_digest(value):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def identifier(value):
    return isinstance(value, str) and bool(IDENTIFIER.fullmatch(value))


def message(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 1600:
        raise ValueError("Preflight explanations must contain 1–1600 characters.")
    return value.strip()


def inputs(value):
    """The proposal supplies data, never server paths, executable commands or credentials."""
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as error:
        raise ValueError("Development inputs must be finite JSON.") from error
    if not isinstance(value, list) or len(value) > 8 or len(encoded) > MAX_INPUT_BYTES:
        raise ValueError("Attach up to eight development datasets totaling no more than 1 MB.")
    result = {}
    for row in value:
        if (not isinstance(row, dict) or set(row) != {"id", "split", "provenance", "data"}
                or not identifier(row["id"]) or row["id"] in result or row["split"] != "development"):
            raise ValueError("Development datasets need unique IDs, development scope, provenance and data.")
        result[row["id"]] = {"provenance": message(row["provenance"]), "data": row["data"]}
    return result


def describe_inputs(datasets):
    def structure(value, depth=0):
        if depth == 6:
            return type(value).__name__
        if isinstance(value, list):
            return [structure(value[0], depth + 1)] if value else []
        if isinstance(value, dict):
            return {key[:80]: structure(item, depth + 1) for key, item in list(value.items())[:20]}
        return type(value).__name__

    return [{"id": key, "split": "development", "provenance": data["provenance"],
             "schema": structure(data["data"])} for key, data in datasets.items()]


def path(value):
    if (not isinstance(value, list) or len(value) > 10
            or any(not (type(part) is int and 0 <= part < MAX_ROWS
                        or isinstance(part, str) and 0 < len(part) <= 100) for part in value)):
        raise ValueError("Preflight paths must contain JSON object keys or nonnegative list indices.")
    return value


def scalar(value):
    return type(value) is bool or type(value) in (int, float) and abs(value) <= 1e100 and math.isfinite(value)


def required_claims(claims):
    return {claim["id"] for claim in claims if claim.get("claim_type") != "theoretical"}


def bound_claims(check):
    return {check["claim_id"], *check.get("also_required_for", [])}


def plan(value, claim_ids, prior):
    if not isinstance(value, dict) or value.get("status") not in ("required", "not_required"):
        raise ValueError("Judge has not determined whether development preflight is required.")
    reason = message(value.get("reason"))
    checks = value.get("checks")
    if not isinstance(checks, list) or len(checks) > MAX_CHECKS or bool(checks) != (value["status"] == "required"):
        raise ValueError("Required development preflight needs one or more executable checks.")
    result = {}
    for row in checks:
        if (not isinstance(row, dict) or not identifier(row.get("id")) or row["id"] in result
                or not identifier(row.get("claim_id")) or row["claim_id"] not in claim_ids
                or not identifier(row.get("dataset_id"))):
            raise ValueError("Preflight checks need unique IDs, core claim IDs and development dataset IDs.")
        shared = row.get("also_required_for", [])
        if (not isinstance(shared, list)
                or any(not identifier(key) or key not in claim_ids or key == row["claim_id"] for key in shared)
                or len(set(shared)) != len(shared)):
            raise ValueError("Shared preflight checks must refer to distinct current core claims.")
        conditions = row.get("conditions")
        if not isinstance(conditions, list) or not 1 <= len(conditions) <= MAX_CHECKS:
            raise ValueError("Each preflight check needs record conditions.")
        predicates = []
        for condition in conditions:
            if (not isinstance(condition, dict) or not isinstance(condition.get("op"), str)
                    or condition["op"] not in OPERATORS):
                raise ValueError("Invalid development preflight comparison.")
            predicate = {"path": path(condition.get("path")), "op": condition["op"]}
            if set(condition) == {"path", "op", "other_path"}:
                predicate["other_path"] = path(condition["other_path"])
            elif set(condition) == {"path", "op", "value"} and scalar(condition["value"]):
                predicate["value"] = condition["value"]
            else:
                raise ValueError("Compare a numeric or boolean field to a bound or another field.")
            predicates.append(predicate)
        counts = {key: row.get(key) for key in ("min_rows", "min_matches")}
        if any(type(count) is not int or not 1 <= count <= MAX_ROWS for count in counts.values()):
            raise ValueError("Preflight minimum counts are out of range.")
        fraction = row.get("min_fraction", 0)
        if type(fraction) not in (int, float) or not 0 <= fraction <= 1:
            raise ValueError("Preflight minimum fraction must be between zero and one.")
        result[row["id"]] = {
            "id": row["id"], "claim_id": row["claim_id"], "dataset_id": row["dataset_id"],
            "premise": message(row.get("premise")), "success_reason": message(row.get("success_reason")),
            "rows_path": path(row.get("rows_path")), "conditions": predicates,
            **counts, "min_fraction": fraction,
        }
        if shared:
            result[row["id"]]["also_required_for"] = shared
    if any(check["id"] not in result or result[check["id"]]["claim_id"] != check["claim_id"]
           or not bound_claims(check) <= bound_claims(result[check["id"]]) for check in prior):
        raise ValueError("Preserve each previously required preflight check and its core claim.")
    return {"status": value["status"], "reason": reason, "checks": list(result.values())}


def keep_frozen_checks(registration, previous, datasets=None):
    measured = {result["id"]: result for result in previous.get("observations", [])
                if result["status"] in {"passed", "failed"}}
    old_checks = {check["id"]: check for check in (previous.get("plan") or {}).get("checks", [])
                  if check["id"] in measured}
    for check in registration["checks"]:
        old = old_checks.get(check["id"])
        if not old:
            continue
        if check["dataset_id"] != old["dataset_id"]:
            data = (datasets or {}).get(check["dataset_id"])
            if data is None or measured[check["id"]].get("canonical_data_sha256") != packet_digest(data["data"]):
                continue
        if (check["rows_path"] != old["rows_path"]
                or any(condition not in check["conditions"] for condition in old["conditions"])
                or any(check[key] < old[key] for key in ("min_rows", "min_matches", "min_fraction"))):
            raise ValueError("Preserve the frozen criteria when rechecking previously measured development evidence.")


def field(value, segments):
    for key in segments:
        if type(key) is str and isinstance(value, dict) or type(key) is int and isinstance(value, list):
            value = value[key]
        else:
            raise TypeError("Development field does not match its declared path.")
    return value


def compare(record, predicate):
    left = field(record, predicate["path"])
    right = field(record, predicate["other_path"]) if "other_path" in predicate else predicate["value"]
    op = predicate["op"]
    if (not scalar(left) or not scalar(right) or (type(left) is bool) != (type(right) is bool)
            or type(left) is bool and op not in {"eq", "ne"}):
        raise ValueError("Development fields do not match the numeric or boolean comparison.")
    return OPERATORS[op](left, right), left


def measure(check, datasets):
    dataset = datasets.get(check["dataset_id"])
    result = {"id": check["id"], "status": "blocked"}
    if dataset is None:
        return {**result, "reason": f"Missing development dataset: {check['dataset_id']}."}
    result["canonical_packet_sha256"] = packet_digest(dataset)
    result["canonical_data_sha256"] = packet_digest(dataset["data"])
    try:
        data = field(dataset["data"], check["rows_path"])
        rows = data if isinstance(data, list) else [data]
        if not check["min_rows"] <= len(rows) <= MAX_ROWS:
            return {**result, "rows": len(rows), "reason": "Development sample does not meet the frozen row count."}
        counts = [0] * len(check["conditions"])
        extrema = [[None, None] for _ in counts]
        matches = 0
        for row in rows:
            outcomes = [compare(row, predicate) for predicate in check["conditions"]]
            for index, (outcome, observed) in enumerate(outcomes):
                counts[index] += outcome
                bounds = extrema[index]
                if bounds[0] is None:
                    bounds[:] = (observed, observed)
                else:
                    bounds[:] = (min(bounds[0], observed), max(bounds[1], observed))
            matches += all(outcome for outcome, _ in outcomes)
    except (KeyError, IndexError, TypeError, ValueError):
        return {**result, "reason": "Development evidence lacks a valid value for a required field."}
    passed = matches >= check["min_matches"] and matches / len(rows) >= check["min_fraction"]
    reason = f"{matches}/{len(rows)} development records meet every condition."
    return {**result, "status": "passed" if passed else "failed", "rows": len(rows),
            "matches": matches, "condition_matches": counts, "observed_ranges": extrema, "reason": reason}


def decisions(value, results):
    rows = value.get("checks")
    if not isinstance(rows, list) or len(rows) != len(results):
        raise ValueError("Preflight Judge must address each backend result.")
    by_id = {item["id"]: item for item in results}
    output = {}
    for row in rows:
        if not isinstance(row, dict) or not identifier(row.get("id")):
            raise ValueError("Invalid development preflight review.")
        aid = row["id"]
        if aid not in by_id or aid in output or row.get("status") not in ("accepted", "open"):
            raise ValueError("Invalid development preflight review.")
        if row["status"] == "accepted" and by_id[aid]["status"] != "passed":
            output[aid] = {"id": aid, "status": "open", "reason": "The backend measurement did not pass.",
                           "requirement": "Resolve the measured development blocker and verify it again."}
            continue
        output[aid] = {"id": aid, "status": row["status"], "reason": message(row.get("reason")),
                       "requirement": message(row.get("requirement")) if row["status"] == "open" else ""}
    return list(output.values())


def receipt(draft, review):
    check = review.get("preflight") or {}
    if (check.get("status") not in {"passed", "not_required"}
            or check.get("policy_version") not in {1, POLICY_VERSION}
            or check.get("version") != draft["version"]
            or check.get("proposal_sha256") != hashlib.sha256(draft["text"].encode("utf-8")).hexdigest()
            or check.get("inputs_sha256") != packet_digest(draft.get("development_inputs", {}))):
        return None
    claims = review.get("claim_checks", [])
    if not claims:
        return None
    registered = (check.get("plan") or {}).get("checks", [])
    if (check["status"] == "not_required") != (not registered):
        return None
    required = required_claims(claims)
    if check["policy_version"] == POLICY_VERSION and check.get("required_claim_ids") != sorted(required):
        return None
    passed = {item["id"] for item in check.get("observations", []) if item["status"] == "passed"}
    accepted = {item["id"] for item in check.get("decisions", []) if item["status"] == "accepted"}
    if any(item["id"] not in passed or item["id"] not in accepted for item in registered):
        return None
    if required - {key for item in registered for key in bound_claims(item)}:
        return None
    return packet_digest(check)
