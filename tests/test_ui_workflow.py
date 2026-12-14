"""rcf-analyze UI-workflow questions (docs/analyze.md, UI-workflow questions): the result file's gate, the question
kind, the admitted evidence folders, the owner's review and the allowlisted outbound texts. Names, models, screens and
hashes are invented."""
from __future__ import annotations

from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import sys
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / ".shared"))
import test_analyze as base  # noqa: E402  (the module: discovery would run its classes again)
import test_analyze_publish as publish  # noqa: E402
import analyze  # noqa: E402
import analyze_gates  # noqa: E402
import intake  # noqa: E402
import leakguard  # noqa: E402
import rcf  # noqa: E402
import ui_workflow as ui  # noqa: E402

FIXTURE = HERE.parent / "rcf-analyze" / "fixtures" / "ui-workflow.stubs.yaml"
UI_ENV = "RCF_TEST_UI_EVIDENCE"
RESULT = "records/ui-workflow.json"
QUESTION = "How does the operator read the radio?\nQuestion kind: ui-workflow\n"


def fixture_observations():
    """The fixture's ui stub. The test parser reads block YAML only, so it gets that stub's lines alone."""
    lines = FIXTURE.read_text(encoding="utf-8").splitlines(keepends=True)
    start = lines.index("ui:\n")
    end = next(n for n in range(start + 1, len(lines)) if lines[n][:1] not in (" ", "\n"))
    return base.contracts.parse_yaml("".join(lines[start:end]))["ui"]["observations"]


def manifests_of(proposals):
    found = {"data": {}, "ui": {}}
    for p in proposals:
        for e in p["evidence"]:
            found[e["root"]][e["file"]] = e["sha256"]
    return found


def no_scan(text):
    return []


def merge(proposals, inventory=None, head=None, manifests=None, scan=no_scan, raw=no_scan, limit=50):
    return ui.merge_proposals(inventory or ui.new_inventory(), head or ui.empty(), proposals,
                              manifests if manifests is not None else manifests_of(proposals), scan, raw, limit)


def proposal(ref="new-1", grade="C", **fields):
    item = {"id": "", "ref": ref, "workflow": "Read from radio", "order": 1, "description": "The operator opens a dialog.",
            "branches": [], "prerequisite": "", "validation": "", "confirmation": "", "transfer_scope": "",
            "recovery": "", "scope": {"cps_version": "", "models": ["Model A1"], "firmware": ""}, "grade": grade,
            "evidence_type": "documented" if grade != "?" else "",
            "evidence": [{"root": "ui", "file": "manual/read.txt", "sha256": "1" * 64}] if grade == "C" else [],
            "inference": "Inferred from the dialog." if grade == "E" else "", "gap": "Not known." if grade == "?" else "",
            "gap_kind": "capture" if grade == "?" else "", "conflicts_with": [],
            "vendor": {"wording": [], "locations": []}}
    item.update(fields)
    return item


def rules(problems):
    return {r for p in problems for r in p["rules"]}


def doc_of(*props):
    """A document of HEAD with the given proposals, as an earlier run committed it."""
    inventory, problems, _ = merge(list(props))
    assert not problems, problems
    return ui.merged(ui.empty(), inventory)


# ---------------------------------------------------------------- the module

class FixtureTests(unittest.TestCase):
    def test_the_fixtures_observations_pass_the_real_gate(self):
        proposals = fixture_observations()
        inventory, problems, accepted = merge(proposals)
        self.assertEqual((problems, accepted), ([], 6))
        doc = ui.parse(ui.render(ui.empty(), inventory))
        self.assertEqual(ui.validate(doc, ui.empty(), manifests_of(proposals), inventory["new"]), [])
        by_id = ui.entries(doc)
        self.assertEqual(list(by_id), ["UI-" + str(n).zfill(4) for n in range(1, 7)])
        self.assertEqual(sorted(e["order"] for e in by_id.values()), [1, 2, 2, 3, 4, 4])
        self.assertEqual(by_id["UI-0002"]["branches"][0]["next"], "UI-0004")
        self.assertEqual(by_id["UI-0006"]["conflicts_with"], ["UI-0005"])  # both kept
        self.assertEqual((by_id["UI-0002"]["scope"]["models"], by_id["UI-0003"]["scope"]["models"]),
                         (["Model A1"], ["Model A2"]))
        self.assertEqual({e["grade"] for e in by_id.values()}, {"C", "E", "?"})
        self.assertEqual(ui.open_questions(list(by_id.values())),
                         [{"subject": "UI-0004", "property": "step", "unknown": by_id["UI-0004"]["gap"],
                           "kind": "capture", "observation": by_id["UI-0004"]["gap"]}])
        self.assertEqual(set(doc["vendor"]), {"UI-0001", "UI-0002", "UI-0005", "UI-0006"})


class GradeTests(unittest.TestCase):
    def test_each_grade_needs_its_evidence(self):
        cases = {"C without evidence": proposal(evidence=[]),
                 "C without evidence type": proposal(evidence_type=""),
                 "C without a scope": proposal(scope={"cps_version": "", "models": [], "firmware": "1.0"}),
                 "E without inference": proposal(grade="E", inference=""),
                 "E without evidence type": proposal(grade="E", evidence_type=""),
                 "? without gap": proposal(grade="?", gap="", gap_kind=""),
                 "gap without kind": proposal(grade="?", gap_kind=""),
                 "kind without gap": proposal(gap_kind="capture")}
        for name, item in cases.items():
            with self.subTest(name):
                _, problems, accepted = merge([item], manifests={"ui": {"manual/read.txt": "1" * 64}, "data": {}})
                self.assertEqual((accepted, rules(problems)), (0, {"ui_grade"}))
        for grade in ("C", "E", "?"):
            self.assertEqual(merge([proposal(grade=grade)], manifests={"ui": {"manual/read.txt": "1" * 64}})[2], 1)

    def test_evidence_only_from_an_admitted_root_and_its_manifest(self):
        admitted = {"data": {"a.bin": "2" * 64}, "ui": {"manual/read.txt": "1" * 64}}
        for name, evidence in {"unknown root": {"root": "home", "file": "manual/read.txt", "sha256": "1" * 64},
                               "not in the manifest": {"root": "ui", "file": "other.txt", "sha256": "1" * 64},
                               "other root's file": {"root": "data", "file": "manual/read.txt", "sha256": "1" * 64},
                               "wrong hash": {"root": "ui", "file": "manual/read.txt", "sha256": "3" * 64}}.items():
            with self.subTest(name):
                _, problems, _ = merge([proposal(evidence=[evidence])], manifests=admitted)
                self.assertEqual(rules(problems), {"ui_evidence"})
        self.assertEqual(merge([proposal()], manifests={"data": admitted["data"]})[1][0]["rules"], ["ui_evidence"])


class IdTests(unittest.TestCase):
    def test_ids_are_assigned_once_and_kept_across_loops_and_a_resume(self):
        first, _, _ = merge([proposal("new-1"), proposal("new-2", grade="?")])
        saved = json.loads(json.dumps(first))  # what verify keeps in the run's artifacts
        second, problems, _ = merge([proposal("new-1", order=2), proposal("", id="UI-0002", grade="E")],
                                    inventory=saved)
        self.assertEqual(problems, [])
        self.assertEqual(sorted(second["observations"]), ["UI-0001", "UI-0002", "UI-0003"])
        self.assertEqual(second["new"], ["UI-0001", "UI-0002", "UI-0003"])
        self.assertEqual(second["observations"]["UI-0002"]["grade"], "E")
        head = ui.merged(ui.empty(), second)
        later, _, _ = merge([proposal("new-1")], head=head)  # a later run continues the sequence
        self.assertEqual(later["new"], ["UI-0004"])

    def test_a_c_entry_never_changes_and_an_unknown_id_is_no_update(self):
        head = doc_of(proposal("new-1"), proposal("new-2", grade="E"))
        _, problems, _ = merge([proposal("", id="UI-0001", description="Changed.")], head=head)
        self.assertEqual(rules(problems), {"ui_update"})
        _, problems, _ = merge([proposal("", id="UI-0009")], head=head)
        self.assertEqual(rules(problems), {"ui_id"})
        inventory, problems, _ = merge([proposal("", id="UI-0002")], head=head)
        self.assertEqual((problems, inventory["new"]), ([], []))

    def test_dropped_renumbered_reused_and_gapped_ids_are_refused(self):
        head = doc_of(proposal("new-1"), proposal("new-2", grade="E"))
        good = ui.merged(head, merge([proposal("new-1")], head=head)[0])
        self.assertEqual(ui.validate(good, head, None, ["UI-0003"]), [])
        dropped = deepcopy(good)
        del dropped["observations"][0]
        renumbered = deepcopy(good)
        renumbered["observations"][2]["id"] = "UI-0005"
        duplicate = deepcopy(good)
        duplicate["observations"][2]["id"] = "UI-0002"
        malformed = deepcopy(good)
        malformed["observations"][2]["id"] = "UI-3"
        changed = deepcopy(good)
        changed["observations"][0]["description"] = "Changed."
        for name, doc, new, rule in (("dropped", dropped, ["UI-0003"], "ui_id"),
                                     ("renumbered", renumbered, ["UI-0005"], "ui_id"),
                                     ("duplicate", duplicate, [], "ui_id"), ("malformed", malformed, [], "ui_id"),
                                     ("reused at HEAD", good, ["UI-0002"], "ui_id"),
                                     ("changed C at HEAD", changed, ["UI-0003"], "ui_update")):
            with self.subTest(name):
                self.assertIn(rule, {p["rule"] for p in ui.validate(doc, head, None, new)})


class ReferenceTests(unittest.TestCase):
    def test_branches_and_conflicts_name_another_known_step(self):
        for field, rule in (("branches", "ui_branch"), ("conflicts_with", "ui_conflict")):
            ref = lambda target: ([{"condition": "Always.", "next": target}] if field == "branches"  # noqa: E731
                                  else [target])
            for name, target in (("unknown", "UI-0009"), ("self", "new-1"), ("unknown ref", "new-7")):
                with self.subTest(field=field, case=name):
                    _, problems, _ = merge([proposal(**{field: ref(target)})])
                    self.assertEqual(rules(problems), {rule})
            doc = doc_of(proposal("new-1"), proposal("new-2", grade="?"))
            doc["observations"][1][field] = ref("UI-0002")
            self.assertIn(rule, {p["rule"] for p in ui.validate(doc, ui.empty(), None)})

    def test_a_conflicting_observation_is_a_new_entry_and_both_stay(self):
        head = doc_of(proposal("new-1"))
        inventory, problems, _ = merge([proposal("new-1", description="Another dialog.", conflicts_with=["UI-0001"])],
                                       head=head)
        doc = ui.merged(head, inventory)
        self.assertEqual(problems, [])
        self.assertEqual([e["description"] for e in doc["observations"]], ["The operator opens a dialog.", "Another dialog."])
        self.assertEqual(ui.counts(inventory)["conflicts"], 1)

    def test_a_proposal_that_names_a_refused_ref_is_refused_too(self):
        _, problems, accepted = merge([proposal("new-1", evidence=[]),
                                       proposal("new-2", grade="E", branches=[{"condition": "Then.", "next": "new-1"}]),
                                       proposal("new-3", grade="E", conflicts_with=["new-2"]),
                                       proposal("new-4", grade="E")])
        self.assertEqual(accepted, 1)
        self.assertEqual([(p["proposal"], p["rules"]) for p in problems],
                         [(1, ["ui_grade"]), (2, ["ui_branch"]), (3, ["ui_conflict"])])


class OutboundTests(unittest.TestCase):
    """outbound(): the run's observations as an allowlisted table of IDs, grades, gap kinds and conflicts."""

    def test_the_fixtures_inventory_serializes_to_its_table(self):
        inventory = merge(fixture_observations())[0]
        self.assertEqual(leakguard.compose(ui.outbound(inventory)), "\n".join([
            "| Observation | Grade | Gap kind | Conflicts with |", "|---|---|---|---|",
            "| UI-0001 | C | - | - |", "| UI-0002 | E | - | - |", "| UI-0003 | C | - | - |",
            "| UI-0004 | ? | capture | - |", "| UI-0005 | E | - | - |", "| UI-0006 | C | - | UI-0005 |"]))

    def test_vendor_wording_in_any_field_withholds_the_table(self):
        inventory = merge(fixture_observations())[0]
        for key, value in (("id", SCREEN), ("grade", FIELD), ("gap_kind", VENDOR), ("conflicts_with", [EVIDENCE_PATH]),
                           ("conflicts_with", ["UI-0001", "ab" * 30])):
            with self.subTest(key=key):
                tampered = deepcopy(inventory)
                tampered["observations"]["UI-0002"][key] = value
                with self.assertRaises(leakguard.Withheld) as caught:
                    leakguard.compose(ui.outbound(tampered))
                self.assertEqual(caught.exception.codes, ("allow_value",))


class LeakTests(unittest.TestCase):
    def test_vendor_words_only_in_vendor_and_raw_data_nowhere(self):
        terms = ["inventedvendortool"]
        scan = lambda text: leakguard.scan_text(text, terms, analyze_gates.LANE_TEXT_CODES)  # noqa: E731
        raw = lambda text: leakguard.scan_text(text, [], analyze_gates.DATA_CODES)  # noqa: E731
        allowed = proposal(vendor={"wording": ["inventedvendortool Read Dialog"], "locations": ["page 4"]})
        self.assertEqual(merge([allowed], scan=scan, raw=raw)[1], [])
        for name, item, rule in (
                ("deny term in a neutral field", proposal(description="Open inventedvendortool."), "ui_neutral"),
                ("path in a step field", proposal(recovery="See /Users/someone/manual.txt"), "ui_neutral"),
                ("raw data in a vendor field", proposal(vendor={"wording": ["ab" * 30], "locations": []}), "ui_raw"),
                ("raw data in a branch", proposal(branches=[{"condition": "cd" * 30, "next": "UI-0009"}]), "ui_neutral")):
            with self.subTest(name):
                self.assertIn(rule, rules(merge([item], scan=scan, raw=raw)[1]))


class KindLineTests(unittest.TestCase):
    def test_the_kind_line(self):
        self.assertEqual(intake.question_kind("Read the channel table."), "protocol")
        self.assertEqual(intake.question_kind("Read it.\n  question kind: `ui-workflow`\n"), "ui-workflow")
        self.assertEqual(intake.question_kind("Question kind: protocol"), "protocol")
        for text in ("Question kind: ui-workflow\nQuestion kind: ui-workflow", "Question kind: screens",
                     "Question kind:"):
            with self.subTest(text), self.assertRaisesRegex(ValueError, "kind_line_invalid"):
                intake.question_kind(text)


class PolicyTests(unittest.TestCase):
    def check(self, value, **overrides):
        policy = base.whole_policy(ui_workflow=value, **overrides)
        analyze.validate_analyze(policy, rcf.matches, rcf.validate_commands, rcf.safe_argv, rcf.plain_relative)

    def test_the_key_names_a_variable_and_one_result_file_outside_the_result_paths(self):
        self.check({"evidence_env": UI_ENV, "result_path": RESULT})
        cases = {"not an object": "x", "missing key": {"evidence_env": UI_ENV},
                 "extra key": {"evidence_env": UI_ENV, "result_path": RESULT, "root": "/x"},
                 "lower-case variable": {"evidence_env": "ui", "result_path": RESULT},
                 "reserved variable": {"evidence_env": "HOME", "result_path": RESULT},
                 "the data variable": {"evidence_env": base.DATA_ENV, "result_path": RESULT},
                 "absolute path": {"evidence_env": UI_ENV, "result_path": "/records/ui.json"},
                 "up": {"evidence_env": UI_ENV, "result_path": "../ui.json"},
                 "glob": {"evidence_env": UI_ENV, "result_path": "records/*.json"},
                 "not json": {"evidence_env": UI_ENV, "result_path": "records/ui.md"},
                 "in docs_paths": {"evidence_env": UI_ENV, "result_path": "docs/ui.json"},
                 "in test_paths": {"evidence_env": UI_ENV, "result_path": "tests/ui.json"},
                 "under .archon": {"evidence_env": UI_ENV, "result_path": ".archon/ui.json"},
                 "under .rcf-analyze": {"evidence_env": UI_ENV, "result_path": ".rcf-analyze/ui.json"}}
        for name, value in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                self.check(value)
        with self.assertRaises(ValueError):
            self.check({"evidence_env": UI_ENV, "result_path": "gen/ui.json"}, generated_paths=["gen/**"])


# ---------------------------------------------------------------- the gates

def lane(manifest_ui, manifest_data):
    """The ui lane's output on the test folders: four steps, a branch, two models, C, E and ?, a conflict, a gap."""
    ui_file, data_file = "manual/read.txt", "sample-a.bin"
    c = {"root": "ui", "file": ui_file, "sha256": manifest_ui[ui_file]}
    observed = {"root": "data", "file": data_file, "sha256": manifest_data[data_file]}
    return {"observations": [
        proposal("new-1", vendor={"wording": [SCREEN, FIELD], "locations": [EVIDENCE_PATH + " page 4"]}, evidence=[c]),
        proposal("new-2", grade="E", order=2, branches=[{"condition": "The operator reads every group.", "next": "new-3"}],
                 scope={"cps_version": "2.1", "models": ["Model A2"], "firmware": ""}),
        proposal("new-3", grade="?", order=3, gap="Whether a failed read keeps the file is not known."),
        proposal("new-4", order=4, evidence=[observed], evidence_type="bench-observed",
                 vendor={"wording": [VENDOR], "locations": []}),
        proposal("new-5", grade="E", order=4, conflicts_with=["new-4"]),
        proposal("new-6", grade="E", vendor={"wording": ["ab" * 30], "locations": []})]}  # raw data: refused


VENDOR = "inventedvendortool"
SCREEN = "Fetch Everything Screen"
FIELD = "Channel Alias Label"
EVIDENCE_PATH = "screens/invented-dialog.png"


class UiCase(base.AnalyzeCase):
    """A ui-workflow run: the policy's ui_workflow key, a UI evidence folder beside the data folder, and a deny term."""

    def setUp(self):
        super().setUp()
        self.evidence = self.root / "ui-evidence"
        (self.evidence / "manual").mkdir(parents=True)
        (self.evidence / "screens").mkdir()
        (self.evidence / "manual" / "read.txt").write_text("Invented manual: press " + SCREEN + ".\n", encoding="utf-8")
        (self.evidence / EVIDENCE_PATH).write_bytes(b"\x89PNG invented")
        self.env[UI_ENV] = str(self.evidence)
        deny = patch.dict(os.environ, {"RCF_TEST_DENY": VENDOR})
        deny.start()
        self.addCleanup(deny.stop)
        self.gates = self.make()

    def write_policy(self, **overrides):
        policy = base.whole_policy(ui_workflow={"evidence_env": UI_ENV, "result_path": RESULT}, max_hypotheses=10,
                                   **overrides)
        self.write(".archon/radio-cps-factory.json", json.dumps({**policy, "deny_list_env": ["RCF_TEST_DENY"]}))

    def started(self, message=QUESTION):
        result = self.gates.analyze_preflight({})
        self.assertTrue(result["ready"], result["problems"])
        self.gates.analyze_denials({})
        self.outputs = [result, self.gates.analyze_request({"message": message}), self.gates.analyze_intake({})]
        return result

    def looped(self, observations=None):
        self.started()
        start = self.gates.analyze_loop_start({"decision": "", "survey": None})
        end = self.gates.analyze_session_end({})
        output = observations or lane(analyze.manifest_index(self.artifact("ui-manifest.json")), self.files())
        verified = self.gates.analyze_verify({"static": "", "compare": "", "ui": json.dumps(output)})
        planned = self.gates.analyze_plan_result({})
        self.outputs += [start, end, verified, planned]
        return start, verified

    def settled(self):
        self.looped()
        settled = self.gates.analyze_settle({})
        ended = self.gates.analyze_review_end({})
        self.outputs += [settled, ended]
        return settled, ended


class UiGateTests(UiCase):
    def test_a_ui_run_records_the_file_and_commits_it_after_the_owner_approves(self):
        start, verified = self.looped()
        self.assertEqual([base.conforms(n, o) for n, o in (("request", self.outputs[1]), ("intake", self.outputs[2]),
                                                             ("loop-start", start), ("verify", verified))], [[]] * 4)
        self.assertEqual((start["kind"], start["ui_rules"]), ("ui-workflow", ui.RULES_TEXT))
        self.assertEqual(json.loads(Path(start["inventory"]).read_text(encoding="utf-8"))["observations"], [])
        self.assertEqual((verified["valid"], verified["refused"], verified["candidates"], verified["open"]), (5, 1, 5, 1))
        self.assertEqual(self.artifact("loops/1/ui.json")["problems"], [{"proposal": 6, "rules": ["ui_raw"]}])
        settled = self.gates.analyze_settle({})
        self.assertEqual(base.conforms("settle", settled), [])
        self.assertEqual((settled["write"], settled["review"], settled["kind"]), (True, False, "ui-workflow"))
        self.assertEqual(rcf.changed(self.repo), [RESULT])
        started = self.gates.analyze_review_start({})  # the review group runs without a write
        self.assertEqual((base.conforms("review-start", started), started["write"], started["done"]), ([], False, False))
        ended = self.gates.analyze_review_end({})
        self.assertEqual(base.conforms("review-end", ended), [])
        self.assertEqual((ended["ask"], ended["check"]), (True, False))
        self.assertEqual(self.gates.analyze_review_end({})["check"], True)  # the next iteration runs result-check
        with self.assertRaises(ValueError):  # no answer: a resume asks again
            self.gates.analyze_result_check({"decision": ""})
        checked = self.gates.analyze_result_check({"decision": {"decision": "approve", "text": ""}})
        self.assertEqual(base.conforms("result-check", checked), [])
        self.assertEqual((checked["status"], checked["files"]), ("COMMITTED", 1), checked["reason"])
        self.assertTrue(self.gates.analyze_review_start({})["done"])
        self.assertEqual(self.git("show", "--name-only", "--format=%s", "HEAD").split(),
                         ui.COMMIT_SUBJECT.split() + [RESULT])
        doc = ui.parse((self.repo / RESULT).read_bytes())
        self.assertEqual([e["id"] for e in doc["observations"]], ["UI-0001", "UI-0002", "UI-0003", "UI-0004", "UI-0005"])
        self.assertEqual(doc["vendor"]["UI-0001"]["wording"], [SCREEN, FIELD])

    def test_a_later_run_continues_the_sequence_and_keeps_every_entry(self):
        self.settled()
        self.gates.analyze_result_check({"decision": {"decision": "approve", "text": ""}})
        self.gates.analyze_finish({})
        self.setUp_next_run()
        self.started()
        self.gates.analyze_loop_start({"decision": "", "survey": None})
        self.gates.analyze_session_end({})
        update = proposal("", id="UI-0003", grade="E")  # the ? of the first run
        locked = proposal("", id="UI-0001", description="Changed.")
        verified = self.gates.analyze_verify({"ui": {"observations": [update, locked, proposal("new-1", grade="E")]}})
        self.assertEqual((verified["valid"], verified["refused"]), (2, 1))
        self.gates.analyze_plan_result({})
        self.gates.analyze_settle({})
        self.gates.analyze_review_end({})
        checked = self.gates.analyze_result_check({"decision": {"decision": "approve", "text": ""}})
        self.assertEqual(checked["status"], "COMMITTED", checked["reason"])
        doc = ui.parse((self.repo / RESULT).read_bytes())
        self.assertEqual([e["id"] for e in doc["observations"]][-1], "UI-0006")
        self.assertEqual(ui.entries(doc)["UI-0003"]["grade"], "E")

    def setUp_next_run(self):
        """A second run on the same checkout: a new run state and new artifacts."""
        shutil.rmtree(self.root / "artifacts")
        self.state = base.MemoryState()
        self.gates = self.make()

    def test_an_edit_of_the_file_or_another_changed_file_is_not_committed(self):
        for name, change in (("edit", lambda: self.write(RESULT, (self.repo / RESULT).read_text().replace("UI-0005", "UI-0007"))),
                             ("other file", lambda: self.write("docs/extra.md", "# Extra\n"))):
            with self.subTest(name):
                self.setUp()
                self.settled()
                change()
                checked = self.gates.analyze_result_check({"decision": {"decision": "approve", "text": ""}})
                self.assertEqual(checked["status"], "REFUSED")
                self.assertEqual(rcf.changed(self.repo), [])
        self.setUp()
        self.looped()
        self.write("docs/stray.md", "# Stray\n")  # there before settle, so in the owner's snapshot
        self.gates.analyze_settle({})
        self.gates.analyze_review_end({})
        checked = self.gates.analyze_result_check({"decision": {"decision": "approve", "text": ""}})
        self.assertEqual((checked["status"], self.state.value["result_codes"]), ("REFUSED", ["scope"]))

    def test_the_owner_can_withhold_the_file(self):
        self.settled()
        checked = self.gates.analyze_result_check({"decision": {"decision": "reject", "text": ""}})
        self.assertEqual((checked["status"], rcf.changed(self.repo)), ("REFUSED", []))

    def test_a_result_file_at_head_that_fails_its_gate_stops_the_loop(self):
        self.write(RESULT, json.dumps({"schema_version": 1, "observations": [{"id": "UI-0002"}], "vendor": {}}))
        self.git("add", "-A")
        self.git("commit", "-qm", "hand-written")
        self.started()
        with self.assertRaisesRegex(ValueError, "at HEAD does not pass"):
            self.gates.analyze_loop_start({"decision": "", "survey": None})

    def test_the_batch_approval_names_the_ids_it_is_meant_to_close_and_no_gap(self):
        self.looped()
        line = self.gates.ui_closing_line(1)
        self.assertEqual(line, "This batch is meant to close: UI-0003.")
        revision, state = self.state.get()
        state["loops"]["1"].update(verified={**state["loops"]["1"]["verified"], "plan": True})
        state["loops"]["1"].pop("plan_result")
        state["loop_open"] = 1
        self.state.put(revision, state)
        given = []

        class Bench:
            def bench_plan_result(self, data):
                given.append(data)
                return {"status": "PASS", "ask": "ASK-TEXT", "reason": ""}
        with patch.object(analyze_gates.AnalyzeGates, "bench", lambda self, number, create=True: Bench()):
            planned = self.gates.analyze_plan_result({})
        self.assertEqual(planned["ask"], "ASK-TEXT")
        self.assertEqual(given[0]["closing"], line)  # the bench gate puts it into the ask as a reason


class UiRootTests(UiCase):
    def link(self):
        (self.root / "link").symlink_to(self.evidence)
        return str(self.root / "link")

    def test_only_the_policys_folders_are_admitted(self):
        cases = {"relative": lambda: "ui-evidence", "inside the checkout": lambda: str(self.repo / "docs"),
                 "a link": self.link, "inside the data folder": lambda: str(self.data / "sub"),
                 "holds the data folder": lambda: self.env.update({base.DATA_ENV: str(self.evidence / "manual")})
                 or str(self.evidence), "unset": lambda: ""}
        for name, value in cases.items():
            with self.subTest(name):
                self.setUp()
                self.assertTrue(self.gates.analyze_preflight({})["ready"])
                self.gates.analyze_request({"message": QUESTION})
                self.env[UI_ENV] = value()
                with self.assertRaises(ValueError):
                    self.gates.analyze_intake({})

    def test_a_ui_question_needs_the_policy_key_and_a_protocol_question_ignores_it(self):
        self.gates.analyze_preflight({})
        self.assertEqual(self.gates.analyze_request({"message": "Read the channel table."})["kind"], "protocol")
        self.assertNotIn("ui", self.gates.roots())
        self.write(".archon/radio-cps-factory.json", json.dumps(base.whole_policy()))
        self.git("commit", "-qam", "no ui key")
        self.setUp_plain()
        with self.assertRaisesRegex(ValueError, "ui_workflow_not_admitted"):
            self.gates.analyze_request({"message": QUESTION})

    def setUp_plain(self):
        self.state = base.MemoryState()
        self.gates = self.make()
        self.assertTrue(self.gates.analyze_preflight({})["ready"])

    def test_a_changed_evidence_folder_fails_closed(self):
        self.started()
        (self.evidence / "manual" / "read.txt").write_text("changed\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.gates.check_data()


class UiOutboundTests(publish.PublishCase):
    """Nothing about the observations leaves the oracle repository: node outputs, notices, issue comments, the PR's
    title and body, the commit message and the owner's attention text hold none of the vendor's words, screen titles,
    field labels, evidence paths or raw data."""

    def test_nothing_about_the_observations_reaches_an_outbound_text(self):
        evidence = self.root / "ui-evidence"
        (evidence / "manual").mkdir(parents=True)
        (evidence / "screens").mkdir()
        (evidence / "manual" / "read.txt").write_text("Invented manual: " + SCREEN + "\n", encoding="utf-8")
        (evidence / EVIDENCE_PATH).write_bytes(b"\x89PNG invented")
        self.env[UI_ENV] = str(evidence)
        policy = base.whole_policy(publication="pull-request", max_hypotheses=10,
                                   ui_workflow={"evidence_env": UI_ENV, "result_path": RESULT})
        self.write(".archon/radio-cps-factory.json", json.dumps({**policy, "deny_list_env": ["RCF_TEST_DENY"]}))
        self.git("commit", "-qam", "ui policy")
        self.git("push", "-q", "origin", "HEAD:main")
        self.gates = self.make()
        outputs = []
        with patch.dict(os.environ, {"RCF_TEST_DENY": VENDOR}):
            with self.forge():
                outputs.append(self.gates.analyze_preflight({}))
            self.gates.analyze_denials({})
            outputs.append(self.gates.analyze_request({"message": QUESTION}))
            outputs.append(self.gates.analyze_intake({}))
            outputs.append(self.gates.analyze_loop_start({"decision": "", "survey": None}))
            outputs.append(self.gates.analyze_session_end({}))
            observations = lane(analyze.manifest_index(self.artifact("ui-manifest.json")), self.files())
            outputs.append(self.gates.analyze_verify({"ui": observations}))
            outputs.append(self.gates.analyze_plan_result({}))
            with self.forge():
                outputs.append(self.gates.analyze_settle({}))
            outputs.append(self.gates.analyze_review_end({}))
            outputs.append(self.gates.analyze_result_check({"decision": {"decision": "approve", "text": ""}}))
            self.assertEqual(outputs[-1]["status"], "COMMITTED", outputs[-1]["reason"])
            self.gates.analyze_finish({})
            outputs.append(self.publish())
            outputs.append(self.gates.analyze_result({}))
        self.assertEqual(outputs[-2]["status"], "PR_OPEN", outputs[-2]["reason"])
        final = outputs[-1]
        comments = [intake.comment_text("analyze", base.RUN_ID, event, final["ok"], status=final["status"],
                                        codes=final["codes"], count=final["open"], cwd=self.repo)
                    for event in intake.EVENTS]
        comments.append(intake.failed_text("analyze", base.RUN_ID, "result-check", "resume"))
        (op, created), = self.typed.writes()
        texts = [json.dumps(outputs), "\n".join(self.notices), "\n".join(comments), created["title"], created["body"],
                 self.git("log", "--format=%B", "-1"), outputs[8]["attention"]]
        planted = [VENDOR, SCREEN, FIELD, EVIDENCE_PATH, "manual/read.txt", "ab" * 30, "Whether a failed read",
                   "The operator opens a dialog."]
        for text in texts:
            for word in planted:
                self.assertNotIn(word, text)
        self.assertTrue(outputs[8]["attention"].endswith(" have a conflict. Their IDs, grades and conflicts are in the "
                                                         "full detail. Full detail: run artifact ui/report.md"),
                        outputs[8]["attention"])
        self.assertIn("observations are new", outputs[8]["attention"])
        self.assertIn("| New observations | 5 |", created["body"])
        self.assertIn("| UI-0001 | C | - | - |\n| UI-0002 | E | - | - |\n| UI-0003 | ? | capture | - |\n"
                      "| UI-0004 | C | - | - |\n| UI-0005 | E | - | UI-0004 |\n", created["body"])
        self.assertEqual(created["title"], ui.COMMIT_SUBJECT)
        self.assertIn(SCREEN, (self.repo / RESULT).read_text(encoding="utf-8"))  # the private file holds it


if __name__ == "__main__":
    unittest.main()
