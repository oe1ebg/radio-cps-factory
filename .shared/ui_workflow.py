"""UI-workflow results of rcf-analyze: one private file in the oracle repository that records how existing programming
software behaves for the operator, one observation per step (docs/analyze.md, UI-workflow questions).

Pure functions on dicts. The gates of rcf-analyze (analyze_gates.py) call them; an observation enters the file only
through merge_proposals (verify) and validate (result-check), which fail closed.

The file (JSON):

    {"schema_version": 1,
     "observations": [{"id": "UI-0001", "workflow": "<neutral name of the survey>", "order": 1,
                       "description": "<neutral, one line>",
                       "branches": [{"condition": "<neutral>", "next": "UI-0003"}],
                       "prerequisite": "", "validation": "", "confirmation": "", "transfer_scope": "", "recovery": "",
                       "scope": {"cps_version": "", "models": ["<model>"], "firmware": ""},
                       "grade": "C" | "E" | "?", "evidence_type": "documented" | "bench-observed" | "",
                       "evidence": [{"root": "data" | "ui", "file": "<manifest path>", "sha256": "<its hash>"}],
                       "inference": "", "gap": "", "gap_kind": "<an analyze.OBSERVATION_KINDS entry>" | "",
                       "conflicts_with": ["UI-0002"]}],
     "vendor": {"UI-0001": {"wording": ["<the software's own words>"], "locations": ["<where in the evidence>"]}}}

`workflow` groups the steps of one survey (a read/write transfer, navigation, grid or form editing, bulk operations,
import and export, defaults); a model-specific difference is an entry that differs in `scope`. Every field outside
`vendor` is neutral: the vendor's words and where they are in the evidence go only into `vendor`.

A lane proposes an observation as the same fields without `id`, with exactly one of `ref` (`new-<n>`: a new entry)
and `id` (an update of an entry graded E or ?), and with its own `vendor: {wording, locations}`. Branches and conflicts
may name the refs of the same output. Problems name rule codes and numbers, never text.

What leaves the oracle repository about a run's observations is outbound(): their IDs, grades, gap kinds and
conflicts, as parts for leakguard.compose (the outbound allowlist), which refuses any other value.
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable

from analyze import BENCH_KINDS, GRADES, OBSERVATION_KINDS, one_line  # noqa: F401 - BENCH_KINDS for the gates
import leakguard

KIND = "ui-workflow"
SCHEMA_VERSION = 1
ID = re.compile(r"UI-(\d{4,})")
REF = re.compile(r"new-\d{1,4}")
ROOTS = ("data", "ui")  # the data folder and the UI evidence folder of the policy (analyze.ui_workflow.evidence_env)
EVIDENCE_TYPES = ("documented", "bench-observed")
STEP_FIELDS = ("prerequisite", "validation", "confirmation", "transfer_scope", "recovery")
NEUTRAL_FIELDS = ("workflow", "description", *STEP_FIELDS, "inference", "gap")
FIELDS = ("workflow", "order", "description", "branches", *STEP_FIELDS, "scope", "grade", "evidence_type", "evidence",
          "inference", "gap", "gap_kind", "conflicts_with")
PROPOSAL_KEYS = {"id", "ref", "vendor", *FIELDS}
SCOPE_KEYS = {"cps_version", "models", "firmware"}
VENDOR_KEYS = {"wording", "locations"}
WORKFLOW_MAX, DESCRIPTION_MAX, TEXT_MAX, SCOPE_MAX = 80, 200, 300, 100
ORDER_MAX, LIST_MAX, EVIDENCE_MAX, PATH_MAX = 10000, 10, 10, 1000
# The rule codes of a refusal (analyze_gates.REFUSED_CODES holds them too).
CODES = ("ui_shape", "ui_grade", "ui_evidence", "ui_id", "ui_branch", "ui_conflict", "ui_update", "ui_neutral",
         "ui_raw")
COMMIT_SUBJECT = "docs: record UI-workflow observations of an analysis run"
RULES_TEXT = ("Grade C needs at least one evidence file, an evidence_type and a scope that names a model or a CPS "
              "version. Grade E needs an evidence_type and a stated inference. Grade ? needs a stated gap. A gap needs "
              "its gap_kind, and a gap_kind its gap. An evidence file is {root, file, sha256}: root data or ui, and "
              "the file with its hash exactly as that root's manifest lists it. An entry graded C cannot change; a "
              "different observation is a new entry with conflicts_with.")


def empty() -> dict[str, Any]:
    return {"schema_version": SCHEMA_VERSION, "observations": [], "vendor": {}}


def number(item_id: str) -> int:
    return int(ID.fullmatch(item_id).group(1))  # type: ignore[union-attr]


def format_id(n: int) -> str:
    return "UI-" + str(n).zfill(4)


def parse(content: bytes) -> dict[str, Any]:
    """The file's content as a document; no file (b"") is an empty one. Not JSON of the right outline raises."""
    if not content:
        return empty()
    try:
        doc = json.loads(content.decode("utf-8"))
    except (UnicodeError, ValueError):
        raise ValueError("The UI-workflow result is not JSON") from None
    if (not isinstance(doc, dict) or set(doc) != {"schema_version", "observations", "vendor"}
            or doc["schema_version"] != SCHEMA_VERSION or not isinstance(doc["observations"], list)
            or not isinstance(doc["vendor"], dict) or not all(isinstance(o, dict) for o in doc["observations"])):
        raise ValueError("The UI-workflow result does not have the outline of schema_version 1")
    return doc


def texts(values: Any, longest: int, empty_ok: bool = False) -> bool:
    return (isinstance(values, list) and len(values) <= LIST_MAX * 2
            and all(one_line(v, longest, empty=empty_ok) for v in values))


def observation_problems(item: Any, manifests: dict[str, dict[str, str]] | None = None) -> set[str]:
    """The rule codes one observation (its fields, without id) breaks. manifests (root -> path -> sha256): also check
    that each evidence file is one of an admitted root's manifest; None leaves that out (an entry of an earlier run)."""
    if not isinstance(item, dict) or set(item) != set(FIELDS):
        return {"ui_shape"}
    problems: set[str] = set()
    scope, branches, evidence = item["scope"], item["branches"], item["evidence"]
    if (not one_line(item["workflow"], WORKFLOW_MAX) or not one_line(item["description"], DESCRIPTION_MAX)
            or type(item["order"]) is not int or not 1 <= item["order"] <= ORDER_MAX
            or not all(one_line(item[k], TEXT_MAX, empty=True) for k in (*STEP_FIELDS, "inference", "gap"))
            or item["grade"] not in GRADES or item["evidence_type"] not in ("", *EVIDENCE_TYPES)
            or item["gap_kind"] not in ("", *OBSERVATION_KINDS)
            or not isinstance(scope, dict) or set(scope) != SCOPE_KEYS
            or not one_line(scope.get("cps_version"), SCOPE_MAX, empty=True)
            or not one_line(scope.get("firmware"), SCOPE_MAX, empty=True) or not texts(scope.get("models"), SCOPE_MAX)
            or not isinstance(branches, list) or len(branches) > LIST_MAX
            or not all(isinstance(b, dict) and set(b) == {"condition", "next"} and one_line(b["condition"], DESCRIPTION_MAX)
                       and isinstance(b["next"], str) for b in branches)
            or not isinstance(item["conflicts_with"], list) or len(item["conflicts_with"]) > LIST_MAX
            or not all(isinstance(c, str) for c in item["conflicts_with"])
            or not isinstance(evidence, list) or len(evidence) > EVIDENCE_MAX
            or not all(isinstance(e, dict) and set(e) == {"root", "file", "sha256"}
                       and all(isinstance(e[k], str) and len(e[k]) <= PATH_MAX for k in e) for e in evidence)):
        return {"ui_shape"}
    grade = item["grade"]
    if ((grade == "C" and not (evidence and item["evidence_type"] and (scope["models"] or scope["cps_version"].strip())))
            or (grade == "E" and not (item["evidence_type"] and item["inference"].strip()))
            or (grade == "?" and not item["gap"].strip())
            or bool(item["gap"].strip()) != bool(item["gap_kind"])):
        problems.add("ui_grade")
    if manifests is not None:
        seen = set()
        for entry in evidence:
            key = (entry["root"], entry["file"])
            if (entry["root"] not in manifests or manifests[entry["root"]].get(entry["file"]) != entry["sha256"]
                    or key in seen):
                problems.add("ui_evidence")
            seen.add(key)
    return problems


def vendor_problems(value: Any) -> set[str]:
    if not (isinstance(value, dict) and set(value) == VENDOR_KEYS and texts(value["wording"], TEXT_MAX)
            and texts(value["locations"], TEXT_MAX)):
        return {"ui_shape"}
    return set()


def entries(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(o.get("id")): o for o in doc["observations"]}


def fields_of(entry: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in entry.items() if k != "id"}


def validate(doc: dict[str, Any], head: dict[str, Any], manifests: dict[str, dict[str, str]] | None,
             new_ids: list[str] = ()) -> list[dict[str, Any]]:
    """Every problem of a document against the one at HEAD, as {rule, ids}: IDs well formed and unique; every ID at
    HEAD still there; an entry graded C at HEAD unchanged; the IDs that HEAD does not have are exactly the next ones
    after HEAD's highest, with no gap; new_ids (what this run assigned) not taken at HEAD; each entry's shape and
    grade rules, and for the entries that differ from HEAD (manifests given) their evidence; branches and conflicts
    name another known ID; vendor holds known IDs only. Empty: the document passes."""
    problems: list[dict[str, Any]] = []

    def add(rule: str, ids: list[str]) -> None:
        problems.append({"rule": rule, "ids": sorted(set(ids))})
    ids = [str(o.get("id")) for o in doc["observations"]]
    bad = [i for i in ids if not ID.fullmatch(i)] + [i for n, i in enumerate(ids) if i in ids[:n]]
    if bad:
        add("ui_id", bad)
        return problems
    own, before = entries(doc), entries(head)
    if set(before) - set(own):
        add("ui_id", sorted(set(before) - set(own)))
    if set(new_ids) & set(before):
        add("ui_id", sorted(set(new_ids) & set(before)))
    highest = max(map(number, before), default=0)
    added = sorted((i for i in own if i not in before), key=number)
    if [number(i) for i in added] != list(range(highest + 1, highest + 1 + len(added))):
        add("ui_id", added)
    changed = [i for i in own if i not in before or own[i] != before[i]]
    locked = [i for i in changed if i in before and before[i].get("grade") == "C"]
    if locked:
        add("ui_update", locked)
    for item_id, entry in own.items():
        for rule in sorted(observation_problems(fields_of(entry), manifests if item_id in changed else None)):
            add(rule, [item_id])
        if not isinstance(entry.get("branches"), list) or not isinstance(entry.get("conflicts_with"), list):
            continue
        if any(not isinstance(b, dict) or b.get("next") not in own or b.get("next") == item_id for b in entry["branches"]):
            add("ui_branch", [item_id])
        if any(c not in own or c == item_id for c in entry["conflicts_with"]):
            add("ui_conflict", [item_id])
    unknown = [k for k in doc["vendor"] if k not in own]
    malformed = [k for k, v in doc["vendor"].items() if vendor_problems(v)]
    if unknown or malformed:
        add("ui_shape", unknown + malformed)
    return problems


def new_inventory() -> dict[str, Any]:
    """What a run adds to the file: its entries by ID, their vendor mapping, and the IDs it assigned."""
    return {"schema_version": SCHEMA_VERSION, "observations": {}, "vendor": {}, "new": []}


def merge_proposals(inventory: dict[str, Any], head: dict[str, Any], proposals: Any,
                    manifests: dict[str, dict[str, str]], scan: Callable[[str], list[str]],
                    raw: Callable[[str], list[str]], limit: int) -> tuple[dict[str, Any], list[dict[str, Any]], int]:
    """verify: one lane output's proposals into the run's inventory. A proposal with a problem is refused as a whole,
    and so is every proposal that names a refused ref. scan (the leak filter of the neutral fields) and raw (raw data,
    for the vendor fields) return reason codes. The accepted new entries get the next free IDs in proposal order; an
    ID is assigned once and kept in the inventory. Returns the inventory, the problems ({proposal, rules}) and how many
    proposals were accepted."""
    inventory = json.loads(json.dumps(inventory))
    if not isinstance(proposals, list):
        return inventory, [{"proposal": 0, "rules": ["ui_shape"]}], 0
    current = {**entries(head), **inventory["observations"]}
    refs = [p.get("ref") for p in proposals if isinstance(p, dict) and isinstance(p.get("ref"), str) and p.get("ref")]
    rules: dict[int, set[str]] = {}
    own_ref: dict[int, str] = {}
    for n, proposal in enumerate(proposals, 1):
        found: set[str] = set()
        if not isinstance(proposal, dict) or set(proposal) != PROPOSAL_KEYS:
            rules[n] = {"ui_shape"}
            continue
        target, ref = proposal["id"], proposal["ref"]
        if not isinstance(target, str) or not isinstance(ref, str) or bool(target) == bool(ref) or n > limit:
            found.add("ui_shape")
        elif ref and (not REF.fullmatch(ref) or refs.count(ref) > 1):
            found.add("ui_shape")
        elif target and target not in current:
            found.add("ui_id")
        elif target and current[target].get("grade") not in ("E", "?"):
            found.add("ui_update")
        item = {k: proposal[k] for k in FIELDS}
        found |= observation_problems(item, manifests) | vendor_problems(proposal["vendor"])
        if "ui_shape" not in found:
            me = target or ref
            if any(b["next"] == me or b["next"] not in current and b["next"] not in refs for b in item["branches"]):
                found.add("ui_branch")
            if any(c == me or c not in current and c not in refs for c in item["conflicts_with"]):
                found.add("ui_conflict")
            if any(scan(item[k]) for k in NEUTRAL_FIELDS) or any(scan(b["condition"]) for b in item["branches"]):
                found.add("ui_neutral")
            if any(raw(t) for k in ("wording", "locations") for t in proposal["vendor"][k]) or any(
                    raw(t) for t in item["scope"]["models"] + [item["scope"]["cps_version"], item["scope"]["firmware"]]):
                found.add("ui_raw")
        rules[n] = found
        own_ref[n] = ref
    # A proposal that names a refused ref goes too, until nothing changes.
    while True:
        refused_refs = {own_ref[n] for n in rules if rules[n] and own_ref.get(n)}
        cascade = [n for n in rules if not rules[n] and any(
            b["next"] in refused_refs for b in proposals[n - 1]["branches"])]
        cascade_c = [n for n in rules if not rules[n] and set(proposals[n - 1]["conflicts_with"]) & refused_refs]
        if not cascade and not cascade_c:
            break
        for n in cascade:
            rules[n].add("ui_branch")
        for n in cascade_c:
            rules[n].add("ui_conflict")
    accepted = [n for n in rules if not rules[n]]
    following = max([number(i) for i in current] + [number(i) for i in inventory["new"]], default=0) + 1
    assigned: dict[str, str] = {}
    for n in accepted:
        if own_ref[n]:
            assigned[own_ref[n]] = format_id(following)
            following += 1
    for n in accepted:
        proposal = proposals[n - 1]
        item_id = proposal["id"] or assigned[proposal["ref"]]
        item = {k: proposal[k] for k in FIELDS}
        item["branches"] = [{"condition": b["condition"].strip(), "next": assigned.get(b["next"], b["next"])}
                            for b in item["branches"]]
        item["conflicts_with"] = [assigned.get(c, c) for c in item["conflicts_with"]]
        inventory["observations"][item_id] = {"id": item_id, **item}
        if proposal["vendor"]["wording"] or proposal["vendor"]["locations"]:
            inventory["vendor"][item_id] = {k: list(proposal["vendor"][k]) for k in sorted(VENDOR_KEYS)}
        if proposal["ref"]:
            inventory["new"].append(item_id)
    problems = [{"proposal": n, "rules": sorted(r)} for n, r in rules.items() if r]
    return inventory, problems, len(accepted)


def merged(head: dict[str, Any], inventory: dict[str, Any]) -> dict[str, Any]:
    """The document with the run's entries in place, in ID order."""
    observations = {**entries(head), **inventory["observations"]}
    vendor = {**head["vendor"], **inventory["vendor"]}
    ordered = sorted(observations, key=number)
    return {"schema_version": SCHEMA_VERSION, "observations": [observations[i] for i in ordered],
            "vendor": {i: vendor[i] for i in sorted(vendor, key=lambda k: number(k) if ID.fullmatch(k) else 0)}}


def render(head: dict[str, Any], inventory: dict[str, Any]) -> bytes:
    """The file's bytes: deterministic, so the gate can tell its own rendering from an edit."""
    return (json.dumps(merged(head, inventory), indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def open_questions(items: list[dict[str, Any]], limit: int | None = None,
                   first: tuple[str, ...] = ()) -> list[dict[str, str]]:
    """The gaps of the run's entries in the shape of analyze.open_questions, the subject being the observation's ID:
    the kinds in first before all others, then ? before E before C, then ID order."""
    rank = {"?": 0, "E": 1, "C": 2}
    gaps = sorted((e for e in items if e["gap"].strip()),
                  key=lambda e: (e["gap_kind"] not in first, rank[e["grade"]], number(e["id"])))
    return [{"subject": e["id"], "property": "step", "unknown": e["gap"].strip(), "kind": e["gap_kind"],
             "observation": e["gap"].strip()} for e in gaps][:limit]


def counts(inventory: dict[str, Any]) -> dict[str, int]:
    """The counts of a run's observations: new, updated, graded ? and with a conflict."""
    items = list(inventory["observations"].values())
    return {"new": len(inventory["new"]), "updated": len(items) - len(inventory["new"]),
            "open": sum(e["grade"] == "?" for e in items), "conflicts": sum(bool(e["conflicts_with"]) for e in items)}


HEADER = leakguard.Template("| Observation | Grade | Gap kind | Conflicts with |\n|---|---|---|---|")
ROW = leakguard.Template("| {id} | {grade} | {gap_kind} | {conflicts} |",
                         {"id": leakguard.ident(ID), "grade": leakguard.code(GRADES),
                          "gap_kind": leakguard.code(OBSERVATION_KINDS, empty="-"),
                          "conflicts": leakguard.ident(ID, many=True, empty="-")})


def outbound(inventory: dict[str, Any]) -> list[tuple[leakguard.Template, dict[str, Any]]]:
    """The run's observations as parts for leakguard.compose: a table of ID, grade, gap kind and conflicts, in ID
    order. The values go in as the entries hold them, so the allowlist refuses a bad one; nothing is cleaned here."""
    rows = [(ROW, {"id": e["id"], "grade": e["grade"], "gap_kind": e["gap_kind"], "conflicts": e["conflicts_with"]})
            for _, e in sorted(inventory["observations"].items(), key=lambda kv: number(kv[0]) if ID.fullmatch(kv[0]) else 0)]
    return [(HEADER, {}), *rows]


def report(doc: dict[str, Any], inventory: dict[str, Any]) -> str:
    """ui/report.md in the run's artifacts, for the owner's review: the run's IDs, grades and conflict pairs."""
    lines = ["# UI-workflow observations of this run", "",
             "The result file in the checkout holds every field. New: " + ", ".join(inventory["new"] or ["none"]), ""]
    own = entries(doc)
    for item_id in sorted(inventory["observations"], key=number):
        entry = own[item_id]
        conflict = " conflicts with " + ", ".join(entry["conflicts_with"]) if entry["conflicts_with"] else ""
        lines.append("- " + item_id + " grade " + entry["grade"] + conflict)
    return "\n".join(lines) + "\n"
