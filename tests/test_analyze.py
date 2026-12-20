"""rcf-analyze (docs/analyze.md): the analyze policy, the hypothesis format, the manifest and the gates. The bench host
is tests/sshstub.py and podman is a stand-in: no network, no container, no real SSH. Names and values are invented."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import base64
import contextlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / ".shared"))
from sshstub import SshStub  # noqa: E402
import analyze  # noqa: E402
import analyze_gates  # noqa: E402
import bench_gates  # noqa: E402
import leakguard  # noqa: E402
import rcf  # noqa: E402

_contracts = importlib.util.spec_from_file_location("contracts_for_analyze", HERE / "test_rcf_contracts.py")
contracts = importlib.util.module_from_spec(_contracts)
_contracts.loader.exec_module(contracts)

PY = sys.executable
RUN_ID = "abcdef01-2345-6789-abcd-ef0123456789"
NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
IMAGE = "ghcr.io/example-owner/rea-container@sha256:" + "a" * 64
TOUCH = shutil.which("touch") or "/usr/bin/touch"
SECRET = "INVENTED-VENDOR-CONTENT"
DATA_ENV = "RCF_TEST_ANALYZE_DATA"


def isolated() -> bool:
    try:
        rcf.isolation_prefix(False)
        return True
    except ValueError:
        return False


ISOLATED = isolated()

CHECK = ("import os, pathlib, sys\n"
         "data = pathlib.Path(os.environ['" + DATA_ENV + "'])\n"
         "assert data.is_dir()\n"
         "bad = [p for p in pathlib.Path('docs').rglob('*') if p.is_file() and 'WRONG' in p.read_text()]\n"
         "sys.exit(1 if bad else 0)\n")
COVERAGE = ("import json, os, pathlib\n"
            "data = pathlib.Path(os.environ['" + DATA_ENV + "'])\n"
            "total = sum(1 for p in data.rglob('*') if p.is_file())\n"
            "documented = sum(1 for p in pathlib.Path('docs').rglob('*.md'))\n"
            "print(json.dumps({'covered': min(documented, total), 'total': total}))\n")

FAKE_PODMAN = """#!{python} -I
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "podman.log"), "a", encoding="utf-8") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
args = sys.argv[1:]
if args[:2] == ["image", "exists"]:
    sys.exit(0 if os.path.exists(os.path.join(here, "image-present")) else 1)
if args[:2] == ["volume", "exists"]:
    sys.exit(0 if os.path.exists(os.path.join(here, "volume-" + args[2])) else 1)
if args[:2] == ["volume", "rm"]:
    os.remove(os.path.join(here, "volume-" + args[-1]))
    sys.exit(0)
sys.exit(2)
"""


def analyze_policy(**overrides):
    base = {"data_env": DATA_ENV,
            "checks": [{"id": "decode", "argv": [PY, "check.py"], "timeout_seconds": 60}],
            "coverage": {"argv": [PY, "coverage.py"], "timeout_seconds": 60},
            "rea_image": IMAGE, "max_hypotheses": 5, "docs_paths": ["docs/**"], "test_paths": ["tests/**"],
            "notes_path": "docs/notes.md"}
    base.update(overrides)
    return base


def bench_policy(**overrides):
    base = {"host_env": "FACTORY_BENCH_HOST", "jobs_env": "FACTORY_BENCH_JOBS",
            "commands": [{"id": "mark", "argv": [TOUCH, "{name}"], "params": {"name": "^[a-z0-9-]{1,40}$"},
                          "timeout_seconds": 30}],
            "max_steps": 10, "wait_seconds": 3600, "poll_seconds": 60, "lock_wait_seconds": 0}
    base.update(overrides)
    return base


DELIVERY = {"schema_version": 1, "publication": "push", "checks": [{"id": "unit", "argv": [PY, "-V"]}],
            "qa_allowed_executables": [PY], "allow_device_access": False}


def whole_policy(**analyze_overrides):
    return {"analyze": analyze_policy(**analyze_overrides), "allow_device_access": not ISOLATED}


LOCATION = "HeaderReader.Read, offset 0"
GRADING = {"C": {"min_files": 2, "kinds": [["app/**"], ["captures/**", "logs/**"]]}}


def hypothesis(files, name="sample-a.bin", grade="C", subject="Header block", prop="length", value="16",
               location=LOCATION):
    item = {"subject": subject, "property": prop, "value": value, "grade": grade,
            "evidence": [{"file": name, "sha256": files[name]}] if name else []}
    if location is not None:
        item["location"] = location
    return item


def notes_line(subject="Header block", grade="C", files=("sample-a.bin",), location=LOCATION, value="16"):
    return ("- [" + grade + "] " + subject + " / length: " + value + ". Location: " + location + ". Evidence: "
            + ", ".join(files) + ".\n")


def record(decision="approve", text="", step="loops.approve"):
    return {"events": [{"event_order": 7, "event_type": "wait_answered", "step_name": step,
                        "data": {"via": "cli", "occurrence": "occ-2", "answer": {"decision": decision, "text": text}},
                        "created_at": "2026-01-02T03:00:00.000Z"}]}


class MemoryState:
    def __init__(self):
        self.revision, self.value = 0, {}

    def get(self):
        return self.revision, deepcopy(self.value)

    def put(self, revision, value):
        if revision != self.revision:
            raise ValueError("CAS conflict")
        self.revision += 1
        self.value = deepcopy(value)


def conforms(node_id, value):
    """Problems of a gate's return value against its node's output_format in rcf-analyze.yaml."""
    doc = contracts.load(HERE.parent / "rcf-analyze" / "rcf-analyze.yaml")
    node = next(n for n in contracts.nodes(doc["nodes"]) if n["id"] == node_id)
    schema = node["output_format"]
    kinds = {"boolean": bool, "integer": int, "string": str, "object": dict, "array": list}
    problems = ["missing " + k for k in schema.get("required", []) if k not in value]
    for key, prop in (schema.get("properties") or {}).items():
        kind = kinds.get(prop.get("type"))
        if key in value and kind and not (isinstance(value[key], kind) and not (kind is int and isinstance(value[key], bool))):
            problems.append(key + " is not " + prop["type"])
        if key in value and "enum" in prop and value[key] not in prop["enum"]:
            problems.append(key + " is not in its enum")
    if schema.get("additionalProperties") is False:
        problems += ["undeclared " + k for k in value if k not in (schema.get("properties") or {})]
    return problems


# ---------------------------------------------------------------- rules

class PolicyTests(unittest.TestCase):
    def check(self, policy):
        if isinstance(policy.get("analyze"), dict):
            policy = {**policy, "analyze": {k: v for k, v in policy["analyze"].items() if v is not None}}
        analyze.validate_analyze(policy, rcf.matches, rcf.validate_commands, rcf.safe_argv, rcf.plain_relative)

    def test_a_good_policy_passes_with_and_without_the_bench(self):
        self.check(whole_policy())
        self.check({**whole_policy(bench=True, max_loops=5), "bench": bench_policy()})
        self.check(whole_policy(grading=GRADING, commit_grades=["C", "E"], max_open_questions=0))
        self.check(whole_policy(grading={"E": {"kinds": [["captures/**"]]}}, commit_grades=["C"], max_open_questions=20))
        self.check(whole_policy(notes_path=None, notes_dir="docs/notes"))
        self.check(whole_policy(generated_paths=["docs/INDEX.md", "docs/**/index.md"], new_id="U-{issue}{suffix}"))
        self.check(whole_policy(generated_paths=[]))
        self.check(whole_policy(notes_path=None, notes_dir="docs/notes", generated_paths=["docs/INDEX.md"]))
        rcf.validate_policy({**DELIVERY, "analyze": analyze_policy()})  # a delivery policy may hold the key

    def test_every_rule_refuses(self):
        cases = {
            "no key": {},
            "not an object": {"analyze": []},
            "unknown key": whole_policy(extra=1),
            "no data_env": whole_policy(data_env=None),
            "lowercase data_env": whole_policy(data_env="data"),
            "reserved data_env": whole_policy(data_env="FACTORY_SIGNING_CONFIG"),
            "no checks": whole_policy(checks=[]),
            "shell check": whole_policy(checks=[{"id": "x", "argv": ["sh", "-c", "true"]}]),
            "no coverage": whole_policy(coverage=None),
            "coverage key": whole_policy(coverage={"argv": [PY], "other": 1}),
            "shell coverage": whole_policy(coverage={"argv": ["bash", "x"]}),
            "coverage timeout": whole_policy(coverage={"argv": [PY], "timeout_seconds": 0}),
            "{oracle} in a check": whole_policy(checks=[{"id": "x", "argv": [PY, "{oracle}/x.py"]}]),
            "{oracle_runner} in coverage": whole_policy(coverage={"argv": ["{oracle_runner}"]}),
            "image tag": whole_policy(rea_image="ghcr.io/example-owner/rea-container:latest"),
            "image elsewhere": whole_policy(rea_image="docker.io/example-owner/rea@sha256:" + "a" * 64),
            "image short digest": whole_policy(rea_image="ghcr.io/example-owner/rea@sha256:abc"),
            "both image keys": whole_policy(rea_image_env="RCF_TEST_IMAGE"),
            "no image key": whole_policy(rea_image=None),
            "lowercase image variable": whole_policy(rea_image=None, rea_image_env="image"),
            "image variable not text": whole_policy(rea_image=None, rea_image_env=["RCF_TEST_IMAGE"]),
            "max_hypotheses": whole_policy(max_hypotheses=0),
            "max_loops": whole_policy(max_loops=6),
            "max_loops type": whole_policy(max_loops="2"),
            "no docs_paths": whole_policy(docs_paths=[]),
            "generated_paths not a list": whole_policy(generated_paths="docs/INDEX.md"),
            "generated_paths empty text": whole_policy(generated_paths=""),
            "generated_paths absolute": whole_policy(generated_paths=["/docs/INDEX.md"]),
            "generated_paths leaves": whole_policy(generated_paths=["../INDEX.md"]),
            "generated_paths folder with a slash": whole_policy(generated_paths=["docs/index/"]),
            "generated_paths dot segment": whole_policy(generated_paths=["./docs/index/**"]),
            "generated_paths empty segment": whole_policy(generated_paths=["docs//index/all.md"]),
            "generated_paths covers the notes": whole_policy(generated_paths=["docs/*.md"]),
            "generated_paths covers the notes folder": whole_policy(notes_path=None, notes_dir="docs/notes",
                                                                    generated_paths=["docs/notes/*.md"]),
            "new_id without suffix": whole_policy(new_id="U-{issue}"),
            "new_id without issue": whole_policy(new_id="U-{suffix}"),
            "new_id without letters": whole_policy(new_id="{issue}{suffix}"),
            "new_id with a counter": whole_policy(new_id="U{n}"),
            "new_id two separators": whole_policy(new_id="U--{issue}{suffix}"),
            "new_id dot before the suffix": whole_policy(new_id="U-{issue}.{suffix}"),
            "new_id not a string": whole_policy(new_id=["U-{issue}{suffix}"]),
            "absolute docs path": whole_policy(docs_paths=["/docs/**"]),
            "up docs path": whole_policy(docs_paths=["../docs/**"]),
            "test path over the policy": whole_policy(test_paths=["**"]),
            "bench type": whole_policy(bench="yes"),
            "bench without bench key": whole_policy(bench=True),
            "bad bench key": {**whole_policy(bench=True), "bench": {"host_env": "x"}},
            "no notes_path": whole_policy(notes_path=None),
            "notes_path outside docs_paths": whole_policy(notes_path="notes.md"),
            "notes_path glob": whole_policy(notes_path="docs/*.md"),
            "notes_path up": whole_policy(notes_path="docs/../notes.md"),
            "notes_path folder": whole_policy(notes_path="docs/"),
            "notes_path and notes_dir": whole_policy(notes_dir="docs/notes"),
            "notes_dir outside docs_paths": whole_policy(notes_path=None, notes_dir="notes"),
            "notes_dir glob": whole_policy(notes_path=None, notes_dir="docs/n*"),
            "notes_dir trailing /": whole_policy(notes_path=None, notes_dir="docs/notes/"),
            "notes_dir up": whole_policy(notes_path=None, notes_dir="docs/../notes"),
            "notes_dir deeper than the glob": whole_policy(notes_path=None, notes_dir="docs/notes",
                                                           docs_paths=["docs/*.md"]),
            "notes_dir of the run's own files": whole_policy(notes_path=None, notes_dir=".rcf-analyze",
                                                             docs_paths=["docs/**", ".rcf-analyze/*.md"]),
            "grading empty": whole_policy(grading={}),
            "grading for ?": whole_policy(grading={"?": {"min_files": 1}}),
            "grading rule empty": whole_policy(grading={"C": {}}),
            "grading rule key": whole_policy(grading={"C": {"min_files": 2, "files": 1}}),
            "grading min_files 0": whole_policy(grading={"C": {"min_files": 0}}),
            "grading min_files 11": whole_policy(grading={"C": {"min_files": 11}}),
            "grading min_files type": whole_policy(grading={"C": {"min_files": "2"}}),
            "grading kinds not groups": whole_policy(grading={"C": {"kinds": ["app/**"]}}),
            "grading kinds empty group": whole_policy(grading={"C": {"kinds": [[]]}}),
            "grading kinds absolute": whole_policy(grading={"C": {"kinds": [["/app/**"]]}}),
            "grading too many kinds": whole_policy(grading={"C": {"kinds": [["a/**"]] * 6}}),
            "commit_grades E only": whole_policy(commit_grades=["E"]),
            "commit_grades ?": whole_policy(commit_grades=["C", "?"]),
            "commit_grades text": whole_policy(commit_grades="C"),
            "commit_grades empty": whole_policy(commit_grades=[]),
            "max_open_questions": whole_policy(max_open_questions=21),
            "max_open_questions negative": whole_policy(max_open_questions=-1),
        }
        for name, policy in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                self.check(policy)

    def test_the_image_may_come_from_a_variable_that_names_it_by_digest(self):
        policy = analyze_policy(rea_image=None, rea_image_env="RCF_TEST_IMAGE")
        self.check({"analyze": policy, "allow_device_access": not ISOLATED})
        with patch.dict(os.environ, {"RCF_TEST_IMAGE": IMAGE}):
            self.assertEqual(analyze.rea_image(policy), IMAGE)
        for value in (None, "ghcr.io/example-owner/rea:latest"):
            with patch.dict(os.environ, {"RCF_TEST_IMAGE": value or ""}):
                if value is None:
                    os.environ.pop("RCF_TEST_IMAGE")
                with self.assertRaisesRegex(ValueError, "Variable RCF_TEST_IMAGE") as caught:
                    analyze.rea_image(policy)
                self.assertNotIn("latest", str(caught.exception))

    def test_the_delivery_policy_validates_the_key_too(self):
        with self.assertRaises(ValueError):
            rcf.validate_policy({**DELIVERY, "analyze": analyze_policy(rea_image="ghcr.io/example-owner/rea:1")})
        rcf.validate_policy(DELIVERY)


class HypothesisTests(unittest.TestCase):
    FILES = {"sample-a.bin": "1" * 64, "sub/sample-b.bin": "2" * 64}

    def test_a_good_hypothesis_passes(self):
        self.assertEqual(analyze.hypothesis_problems(hypothesis(self.FILES), self.FILES), [])
        open_one = hypothesis(self.FILES, name=None, grade="?", value="")
        self.assertEqual(analyze.hypothesis_problems(open_one, self.FILES), [])

    def test_every_rule_refuses_and_names_no_value(self):
        good = hypothesis(self.FILES)
        cases = {
            "not an object": "text",
            "extra field": {**good, "note": "x"},
            "missing field": {k: v for k, v in good.items() if k != "value"},
            "long subject": {**good, "subject": "s" * 81},
            "empty subject": {**good, "subject": " "},
            "line break": {**good, "subject": "a\nb"},
            "property": {**good, "property": "colour"},
            "grade": {**good, "grade": "A"},
            "long value": {**good, "value": "v" * 201},
            "empty value for C": {**good, "value": ""},
            "C without evidence": {**good, "evidence": []},
            "E without evidence": {**good, "grade": "E", "evidence": []},
            "evidence not a list": {**good, "evidence": "sample-a.bin"},
            "too much evidence": {**good, "evidence": good["evidence"] * 11},
            "evidence shape": {**good, "evidence": [{"file": "sample-a.bin"}]},
            "unknown file": {**good, "evidence": [{"file": "other.bin", "sha256": "1" * 64}]},
            "wrong hash": {**good, "evidence": [{"file": "sample-a.bin", "sha256": "3" * 64}]},
            "file twice": {**good, "evidence": good["evidence"] * 2},
        }
        for name, item in cases.items():
            with self.subTest(name):
                problems = analyze.hypothesis_problems(item, self.FILES)
                self.assertTrue(problems)
                self.assertNotIn("sample-a.bin", " ".join(problems))

    def test_a_lane_keeps_the_valid_ones_up_to_the_limit(self):
        good = hypothesis(self.FILES)
        output = {"hypotheses": [good, {**good, "grade": "X"}, {**good, "subject": "Second"}, {**good, "subject": "Third"}]}
        valid, problems = analyze.lane_hypotheses(output, self.FILES, 2)
        self.assertEqual([h["subject"] for h in valid], ["Header block", "Second"])
        self.assertEqual([p.split(":")[0] for p in problems], ["hypothesis 2", "hypothesis 4"])
        for bad in (None, [], {"hypotheses": "x"}, "{}"):
            self.assertEqual(analyze.lane_hypotheses(bad, self.FILES, 2), ([], ["the output is not {hypotheses: [...]}"]))

    def test_merge_keeps_the_strongest_grade_and_opens_a_conflict(self):
        weak = {**hypothesis(self.FILES, grade="E"), "lane": "compare", "loop": 1}
        strong = {**hypothesis(self.FILES), "lane": "static", "loop": 1}
        merged = analyze.merge([weak, strong, {**weak, "subject": "header  BLOCK"}])
        self.assertEqual(len(merged), 1)
        self.assertEqual((merged[0]["grade"], merged[0]["status"], len(merged[0]["sources"])), ("C", "candidate", 3))
        conflict = analyze.merge([strong, {**strong, "value": "32", "loop": 2}])
        self.assertEqual((conflict[0]["status"], conflict[0]["conflict"]), ("open", True))
        questions = analyze.open_questions(conflict + analyze.merge([{**weak, "subject": "Tail"}]))
        self.assertEqual([q["subject"] for q in questions], ["Header block", "Tail"])
        self.assertEqual(set(questions[0]), {"subject", "property", "unknown", "kind", "observation"})
        self.assertNotIn("sample-a.bin", json.dumps(questions))

    def item(self, lane, value, grade="E", subject="Header block", loop=1):
        return {**hypothesis(self.FILES, grade=grade, subject=subject, value=value,
                             name=None if grade == "?" else "sample-a.bin"), "lane": lane, "loop": loop}

    def test_a_search_that_found_nothing_does_not_conflict_with_a_finding(self):
        merged = analyze.merge([self.item("static", "16"), self.item("compare", "", "?", "header  BLOCK")], ["C", "E"])
        self.assertEqual([(e["value"], e["grade"], e["status"], e["conflict"]) for e in merged],
                         [("16", "E", "candidate", False)])

    def test_values_that_differ_only_in_white_space_are_equal_and_case_counts(self):
        merged = analyze.merge([self.item("static", "little  endian "), self.item("compare", "little endian")], ["C", "E"])
        self.assertEqual((merged[0]["conflict"], merged[0]["status"]), (False, "candidate"))
        merged = analyze.merge([self.item("static", "byte R"), self.item("compare", "byte r")], ["C", "E"])
        self.assertEqual((merged[0]["conflict"], merged[0]["status"]), (True, "open"))

    def test_only_the_lanes_of_the_conflicting_grade_are_parties_also_when_it_is_one_lane(self):
        merged = analyze.merge([self.item("compare", "", "?"), self.item("static", "16"), self.item("static", "32")],
                               ["C", "E"])
        self.assertEqual(merged[0]["conflict_with"], [{"lane": "static", "loop": 1}])
        observation = analyze.open_questions(merged)[0]["observation"]
        self.assertIn("static lane (loop 1)", observation)
        self.assertNotIn("two lanes", observation)
        self.assertNotIn("compare", observation)

    def test_a_conflict_stays_a_review_when_a_lane_proposed_an_observation(self):
        proposed = {"observation": {"kind": "capture", "text": "Record one reply."}}
        merged = analyze.merge([{**self.item("static", "16"), **proposed}, {**self.item("compare", "32"), **proposed}],
                               ["C", "E"])
        question = analyze.open_questions(merged)[0]
        self.assertEqual(question["kind"], "review")
        self.assertNotIn("Record one reply", question["observation"])

    def test_a_conflict_names_the_lanes_and_survives_a_later_loop(self):
        first = analyze.merge([self.item("static", "16"), self.item("compare", "32")], ["C", "E"])
        stored = json.loads(json.dumps(first))
        later = analyze.merge(stored + [self.item("static", "", "?", loop=2)], ["C", "E"])
        for entries in (first, analyze.merge(stored, ["C", "E"]), later):
            self.assertEqual((entries[0]["status"], entries[0]["conflict"]), ("open", True))
            self.assertEqual(entries[0]["conflict_with"], [{"lane": "static", "loop": 1}, {"lane": "compare", "loop": 1}])
            question = analyze.open_questions(entries)[0]
            self.assertEqual(question["kind"], "review")
            for words in ("static lane (loop 1)", "compare lane (loop 1)"):
                self.assertIn(words, question["observation"])
        self.assertEqual([s.get("lane") for s in later[0]["sources"]], ["static", "compare", "static"])

    def test_a_malformed_observation_refuses_the_hypothesis_and_a_blank_one_counts_as_none(self):
        good = hypothesis(self.FILES, grade="E")
        proposed = {"kind": "capture", "text": "Record one reply."}
        self.assertEqual(analyze.hypothesis_problems({**good, "observation": proposed}, self.FILES), [])
        for name, bad in {"not an object": "Record one reply.", "kind": {**proposed, "kind": "guess"},
                          "two lines": {**proposed, "text": "a\nb"}, "too long": {**proposed, "text": "x" * 301},
                          "extra key": {**proposed, "who": "x"}, "no kind": {"text": "x"}}.items():
            with self.subTest(name):
                problems = analyze.hypothesis_problems({**good, "observation": bad}, self.FILES)
                self.assertTrue(problems)
                self.assertNotIn("Record one reply", " ".join(problems))
        valid, problems = analyze.lane_hypotheses({"hypotheses": [{**good, "observation": {**proposed, "text": " "}}]},
                                                  self.FILES, 5)
        self.assertEqual((len(valid), "observation" in valid[0], problems), (1, False, []))

    def test_search_notes_are_checked_and_capped(self):
        note = {"subject": "Reply reader", "text": "The class only formats text."}
        output = {"notes": [note, {**note, "extra": 1}, {**note, "text": "a\nb"}, {**note, "text": "x" * 201},
                            {**note, "subject": "SECRETNAME"}]}
        notes, dropped = analyze.lane_notes(output, lambda text: ["deny_term"] if "SECRETNAME" in text else [])
        self.assertEqual(notes, [note])
        self.assertEqual([d["note"] for d in dropped], [2, 3, 4, 5])
        self.assertEqual(dropped[-1]["codes"], ["deny_term"])
        self.assertNotIn("SECRETNAME", json.dumps(dropped))
        self.assertEqual(len(analyze.lane_notes({"notes": [note] * 51})[0]), 50)
        self.assertEqual(analyze.lane_notes({}), ([], []))
        self.assertEqual(analyze.lane_notes({"notes": "x"})[0], [])

    def test_canonical_subjects_keep_the_first_spelling_once_and_name_bad_entries_by_number(self):
        survey = {"subjects": ["Flag  field", "Tail", "bad\nname"],
                  "hypotheses": [{"subject": "flag field"}, {"subject": "Mode"}, {"subject": "s" * 81}]}
        subjects, problems = analyze.canonical_subjects(survey)
        self.assertEqual(subjects, ["Flag  field", "Tail", "Mode"])
        self.assertEqual([p.split(" must")[0] for p in problems], ["subject 3", "hypothesis 3 subject"])
        many = analyze.canonical_subjects({"subjects": ["Bit " + str(n) for n in range(101)]})
        self.assertEqual((len(many[0]), len(many[1])), (100, 1))

    def test_a_location_is_one_line_and_the_static_lane_needs_it_for_c_and_e(self):
        good = hypothesis(self.FILES)
        self.assertEqual(analyze.hypothesis_problems(good, self.FILES, need_location=True), [])
        no_location = hypothesis(self.FILES, location=None)
        self.assertEqual(analyze.hypothesis_problems(no_location, self.FILES), [])  # the compare lane
        for grade in ("C", "E"):
            for location in (None, "", "  "):
                with self.subTest(grade=grade, location=location):
                    item = hypothesis(self.FILES, grade=grade, location=location)
                    problems = analyze.hypothesis_problems(item, self.FILES, need_location=True)
                    self.assertEqual(problems, ["location is required for grade C and E from the static lane"])
        open_one = hypothesis(self.FILES, name=None, grade="?", value="", location="")
        self.assertEqual(analyze.hypothesis_problems(open_one, self.FILES, need_location=True), [])
        for bad in ("a\nb", "l" * 201, 7):
            with self.subTest(bad=bad):
                problems = analyze.hypothesis_problems({**good, "location": bad}, self.FILES)
                self.assertTrue(problems)
                self.assertNotIn("l" * 10, " ".join(problems))
        valid, problems = analyze.lane_hypotheses({"hypotheses": [good, no_location]}, self.FILES, 5, need_location=True)
        self.assertEqual(([h["location"] for h in valid], [p.split(":")[0] for p in problems]), ([LOCATION], ["hypothesis 2"]))

    def test_coverage_output(self):
        self.assertEqual(analyze.parse_coverage(' {"covered": 2, "total": 5}\n'), {"covered": 2, "total": 5})
        for text in ("", "2/5", '{"covered": 6, "total": 5}', '{"covered": -1, "total": 5}', '{"covered": 1}',
                     '{"covered": 1, "total": 5, "x": 1}', '{"covered": true, "total": 5}', '[1, 5]'):
            with self.subTest(text), self.assertRaises(ValueError):
                analyze.parse_coverage(text)


class GradingTests(unittest.TestCase):
    """analyze.grading: a C or E that misses its grade's rule goes one grade down; the record names rules, never
    values."""
    FILES = {"app/v2/main.bin": "1" * 64, "app/v1/main.bin": "2" * 64, "captures/read-1.bin": "3" * 64,
             "logs/run.txt": "4" * 64, "notes.txt": "5" * 64}

    def item(self, *names, grade="C"):
        return {**hypothesis(self.FILES, name=names[0], grade=grade),
                "evidence": [{"file": n, "sha256": self.FILES[n]} for n in names]}

    def test_a_c_that_meets_the_rule_stays(self):
        for names in (("app/v2/main.bin", "captures/read-1.bin"), ("app/v1/main.bin", "logs/run.txt", "notes.txt")):
            with self.subTest(names):
                graded, missed = analyze.apply_grading(self.item(*names), GRADING, rcf.matches)
                self.assertEqual((graded["grade"], missed), ("C", []))

    def test_a_c_that_misses_the_rule_becomes_e_and_names_the_rule(self):
        cases = {("app/v2/main.bin",): ["grading C min_files", "grading C kinds group 2"],
                 ("app/v2/main.bin", "app/v1/main.bin"): ["grading C kinds group 2"],
                 ("captures/read-1.bin", "logs/run.txt"): ["grading C kinds group 1"]}
        for names, rules in cases.items():
            with self.subTest(names):
                graded, missed = analyze.apply_grading(self.item(*names), GRADING, rcf.matches)
                self.assertEqual((graded["grade"], missed), ("E", rules))
                self.assertNotIn("main.bin", " ".join(missed))

    def test_an_e_that_misses_its_rule_becomes_open_and_a_c_can_go_down_twice(self):
        grading = {**GRADING, "E": {"kinds": [["captures/**"]]}}
        graded, missed = analyze.apply_grading(self.item("app/v2/main.bin", grade="E"), grading, rcf.matches)
        self.assertEqual((graded["grade"], missed), ("?", ["grading E kinds group 1"]))
        graded, missed = analyze.apply_grading(self.item("app/v2/main.bin"), grading, rcf.matches)
        self.assertEqual(graded["grade"], "?")
        self.assertEqual(missed, ["grading C min_files", "grading C kinds group 2", "grading E kinds group 1"])
        graded, _ = analyze.apply_grading(self.item("captures/read-1.bin", grade="E"), grading, rcf.matches)
        self.assertEqual(graded["grade"], "E")
        graded, missed = analyze.apply_grading(self.item("notes.txt", grade="?"), grading, rcf.matches)
        self.assertEqual((graded["grade"], missed), ("?", []))

    def test_app_code_and_a_capture_or_two_captures(self):
        """The example of docs/analyze.md: two files, one of them a capture, the other app code or a capture."""
        files = {**self.FILES, "captures/read-2.bin": "6" * 64}
        rule = {"C": {"min_files": 2, "kinds": [["app/**", "captures/**"], ["captures/**"]]}}
        for names, grade in ((("app/v2/main.bin", "captures/read-1.bin"), "C"),
                             (("captures/read-1.bin", "captures/read-2.bin"), "C"),
                             (("app/v2/main.bin", "app/v1/main.bin"), "E"), (("captures/read-1.bin",), "E")):
            with self.subTest(names):
                item = {**self.item("notes.txt"), "evidence": [{"file": n, "sha256": files[n]} for n in names]}
                self.assertEqual(analyze.apply_grading(item, rule, rcf.matches)[0]["grade"], grade)

    def test_without_the_key_nothing_changes(self):
        valid, problems, downgrades, _ = analyze.lane_results({"hypotheses": [self.item("notes.txt")]}, self.FILES, 5)
        self.assertEqual(([h["grade"] for h in valid], problems, downgrades), (["C"], [], []))

    def test_the_lane_records_each_downgrade_by_number(self):
        output = {"hypotheses": [self.item("app/v2/main.bin", "captures/read-1.bin"), {"bad": 1}, self.item("notes.txt")]}
        valid, problems, downgrades, _ = analyze.lane_results(output, self.FILES, 5, True, GRADING, rcf.matches)
        self.assertEqual([h["grade"] for h in valid], ["C", "E"])
        self.assertEqual({p.split(":")[0] for p in problems}, {"hypothesis 2"})
        self.assertEqual(downgrades, [{"hypothesis": 3, "from": "C", "to": "E",
                                       "rules": ["grading C min_files", "grading C kinds group 1", "grading C kinds group 2"]}])

    def test_the_rule_in_plain_words(self):
        text = analyze.grading_text({"grading": GRADING, "commit_grades": ["C", "E"]})
        self.assertIn("C needs at least 2 different evidence files", text)
        self.assertIn("(app/**); (captures/** or logs/**)", text)
        self.assertIn("E needs at least one evidence file.", text)
        self.assertIn("The result commits grade C and E.", text)
        self.assertIn("C needs at least one evidence file.", analyze.grading_text({}))
        self.assertIn("commits grade C.", analyze.grading_text({}))

    def test_e_is_a_candidate_only_when_the_policy_commits_e(self):
        weak = {**hypothesis(self.FILES, name="notes.txt", grade="E"), "lane": "static", "loop": 1}
        self.assertEqual(analyze.merge([weak])[0]["status"], "open")
        self.assertEqual(analyze.merge([weak], ["C", "E"])[0]["status"], "candidate")
        other = {**weak, "value": "32", "lane": "compare"}
        self.assertEqual(analyze.merge([weak, other])[0]["conflict"], False)  # E is not committed: no conflict
        merged = analyze.merge([weak, other], ["C", "E"])
        self.assertEqual((merged[0]["conflict"], merged[0]["status"]), (True, "open"))


class OpenQuestionTests(unittest.TestCase):
    FILES = {"sample-a.bin": "1" * 64}

    def entries(self, *specs):
        items = []
        for subject, prop, grade, lane in specs:
            value = "" if grade == "?" else "1"
            items.append({**hypothesis(self.FILES, subject=subject, prop=prop, grade=grade, value=value,
                                       name=None if grade == "?" else "sample-a.bin"), "lane": lane, "loop": 1})
        return analyze.merge(items)

    def test_at_most_n_ranked_by_survey_subjects_grade_and_lanes(self):
        merged = self.entries(("Tail", "length", "?", "static"), ("Mode", "offset", "?", "static"),
                              ("Mode", "offset", "?", "compare"), ("Power", "scale", "E", "static"),
                              ("Tone  code", "encoding", "?", "static"), ("Tail", "bit", "?", "static"))
        everything = analyze.open_questions(merged)
        self.assertEqual(len(everything), 5)
        ranked = analyze.open_questions(merged, 3, {"tone code"})
        self.assertEqual([(q["subject"], q["property"]) for q in ranked],
                         [("Tone  code", "encoding"), ("Power", "scale"), ("Mode", "offset")])
        self.assertEqual(analyze.open_questions(merged, 3, {"tone code"}), ranked)  # deterministic
        self.assertEqual(analyze.open_questions(merged, 0), [])

    def test_an_open_question_takes_the_lanes_observation_and_its_kind(self):
        def item(lane, grade, text=None):
            proposed = {"observation": {"kind": "static", "text": text}} if text else {}
            return {**hypothesis(self.FILES, grade=grade, value="1" if grade == "E" else ""), "lane": lane,
                    "loop": 1, **proposed}
        question = lambda *items: analyze.open_questions(analyze.merge(list(items)))[0]  # noqa: E731
        proposed = question(item("static", "?", "Read the caller of the reader."))
        self.assertEqual((proposed["kind"], proposed["observation"]), ("static", "Read the caller of the reader."))
        self.assertEqual(question(item("static", "E", "From the stronger."), item("compare", "?", "From the weaker."))
                         ["observation"], "From the stronger.")
        self.assertEqual(question(item("static", "E"), item("compare", "?", "From the weaker."))["observation"],
                         "From the weaker.")
        none = question(item("static", "?"))
        self.assertEqual(none["kind"], "review")
        self.assertNotIn("save the radio's data", none["observation"])

    def test_two_points_with_the_same_observation_stay_two_questions(self):
        shared = {"kind": "capture", "text": "Record one reply."}
        merged = [{**e, "observation": shared} for e in self.entries(("Tail", "length", "?", "static"),
                                                                     ("Tail", "bit", "?", "static"))]
        self.assertEqual(len(analyze.open_questions(merged)), 2)

    def test_the_kinds_ranked_first_are_not_cut_off_by_the_limit(self):
        merged = self.entries(("Tail", "length", "E", "static"), ("Mode", "bit", "?", "static"))
        merged[1]["observation"] = {"kind": "capture", "text": "Record one reply."}
        self.assertEqual([q["subject"] for q in analyze.open_questions(merged, 1, {"tail"})], ["Tail"])
        self.assertEqual([q["subject"] for q in analyze.open_questions(merged, 1, {"tail"}, analyze.BENCH_KINDS)],
                         ["Mode"])

    def test_a_withheld_observation_keeps_its_kind_against_the_weaker_lanes_text(self):
        def item(lane, grade, proposed):
            return {**hypothesis(self.FILES, grade=grade, value="1" if grade == "E" else ""), "lane": lane, "loop": 1,
                    "observation": proposed}
        lanes = [item("static", "?", {"kind": "review", "text": "Ask the author."}),
                 item("compare", "E", {"kind": "capture"})]
        for items in (lanes, lanes[::-1]):
            self.assertEqual(analyze.open_questions(analyze.merge(items))[0]["kind"], "capture")


class ScopeTests(unittest.TestCase):
    FILES = {"app/v1/main.bin": "1" * 64, "app/v2/main.bin": "2" * 64, "app/v2/lib.bin": "3" * 64,
             "captures/read-1.bin": "4" * 64}

    def test_files_and_folders_of_the_manifest(self):
        scope = analyze.scope_of({"scope": ["app/v2/", "captures/read-1.bin"], "scope_note": "The current build."},
                                 self.FILES)
        self.assertEqual((scope["all"], scope["entries"], scope["files"]), (False, ["app/v2/", "captures/read-1.bin"], 3))
        self.assertEqual(scope["note"], "The current build.")

    def test_an_empty_or_wrong_scope_means_every_file(self):
        cases = {"empty": {"scope": [], "scope_note": "Five builds; the question names none."},
                 "unknown file": {"scope": ["app/v3/main.bin"], "scope_note": ""},
                 "folder without the slash": {"scope": ["app/v2"], "scope_note": ""},
                 "empty folder": {"scope": ["other/"], "scope_note": ""},
                 "not a list": {"scope": "app/v2/", "scope_note": ""},
                 "not an object": "app/v2/"}
        for name, survey in cases.items():
            with self.subTest(name):
                scope = analyze.scope_of(survey, self.FILES)
                self.assertEqual((scope["all"], scope["entries"], scope["files"]), (True, [], 4))
                self.assertEqual(bool(scope["problems"]), name != "empty")
                self.assertNotIn("app/", json.dumps(scope["problems"]))


class ResultRuleTests(unittest.TestCase):
    """The result's docs carry grade markers, the notes hold locations and evidence files, and a test does not read
    the docs."""
    CANDIDATES = [{"subject": "Header block", "property": "length", "value": "16", "grade": "C", "location": LOCATION,
                   "evidence": [{"file": "app/v2/main.bin", "sha256": "1" * 64}]},
                  {"subject": "Tone code", "property": "encoding", "value": "BCD", "grade": "E",
                   "evidence": [{"file": "captures/read-1.bin", "sha256": "2" * 64},
                                {"file": "captures/read-2.bin", "sha256": "3" * 64}]}]
    NOTES = (notes_line(files=("app/v2/main.bin",))
             + "- [E] Tone code / encoding: BCD. Evidence: captures/read-1.bin, captures/read-2.bin.\n")

    def problems(self, docs, notes=None):
        blocks = {name: analyze.fact_blocks("", text) for name, text in docs.items()}
        return analyze.fact_problems(self.CANDIDATES, blocks, self.NOTES if notes is None else notes, "docs/notes.md")

    def test_marked_docs_and_complete_notes_pass(self):
        docs = {"docs/layout.md": "## Header block\n\nThe header block is 16 bytes long [C].\n\n"
                                  "| Tone code | BCD | [E] |\nAn unrelated line.\n",
                "docs/notes.md": self.NOTES}
        self.assertEqual(self.problems(docs), [])

    def test_a_fact_without_its_marker_is_refused(self):
        for line in ("The header block is 16 bytes long.\n", "The HEADER   block is 16 bytes long [E].\n",
                     "Tone code: BCD [c]\n"):
            with self.subTest(line):
                problems = self.problems({"docs/layout.md": line})
                self.assertEqual(problems, ["docs/layout.md: 1 added paragraphs name a finding without its grade marker"])
        self.assertEqual(self.problems({"docs/layout.md": "The header blocks [C]\nThe subheader block x\n"}), [])

    def test_an_open_point_marked_as_not_known_passes(self):
        # The first live run's result named a subject only to say it was not known yet, and was refused.
        self.assertEqual(self.problems({"docs/layout.md": "The header block's length is not known yet [?].\n"}), [])
        self.assertEqual(self.problems({"docs/layout.md": "The header block's length is 16 or not known yet [?].\n"}),
                         [])
        self.assertEqual(self.problems({"docs/layout.md": "The header block's length may be 16; open.\n"}),
                         ["docs/layout.md: 1 added paragraphs name a finding without its grade marker"])

    def test_a_mention_without_the_value_states_no_finding(self):
        # A live result was refused for a status line, a heading-like line and a lead-in sentence that named a
        # subject without stating its value (#251).
        for text in ("Status: covers the header block and the tone code.\n",
                     "**Header block and its checksum**\n",
                     "Two other blocks are not the header block.\n",
                     "The header block is 160 bytes in an older build.\n"):
            with self.subTest(text):
                self.assertEqual(self.problems({"docs/layout.md": text}), [])
        for text in ("The header block: 16.\n", "Tone code is bcd.\n", "The HEADER block\nis 16 bytes.\n"):
            with self.subTest(text):
                self.assertEqual(self.problems({"docs/layout.md": text}),
                                 ["docs/layout.md: 1 added paragraphs name a finding without its grade marker"])

    def test_a_wrapped_paragraph_carries_its_marker_on_any_line(self):
        # A live result wrapped its notes introduction at 100 characters and was refused (#251).
        wrapped = "The header block is 16 bytes long, as the\nreader shows [C].\n"
        self.assertEqual(self.problems({"docs/layout.md": wrapped}), [])
        self.assertEqual(self.problems({"docs/layout.md": "- The header block is 16\n  bytes long [C].\n"}), [])
        refused = ["docs/layout.md: 1 added paragraphs name a finding without its grade marker"]
        # A marker in another paragraph, list item or table row does not count.
        for text in ("The header block is 16 bytes long.\n\nOther text [C].\n",
                     "- The header block is 16 bytes long.\n- Other item [C].\n",
                     "| Header block | 16 |\n| Other | 2 | [C] |\n",
                     "The header block is 16 bytes long.\n# Other [C]\n"):
            with self.subTest(text):
                self.assertEqual(self.problems({"docs/layout.md": text}), refused)
        # [?] covers only the line that names the subject.
        self.assertEqual(self.problems({"docs/layout.md": "The header block is 16 bytes long.\nThe rest is not known [?].\n"}),
                         refused)
        self.assertEqual(self.problems({"docs/layout.md": "Open points:\nthe header block checksum is not known [?].\n"}),
                         [])

    def test_a_reference_to_a_section_or_link_is_not_a_fact(self):
        # The flagged line named the subject only in a section reference (#251).
        for text in ('Table in `FIELDS.md`, section "Header block: length", 16 rows. One\n',
                     "See the section \u201cHeader block\u201d for the 16 fields.\n",
                     "See [the header block](layout.md#header-block), 16 fields.\n",
                     "See \u00a7 \"Header block\" for 16 details.\n"):
            with self.subTest(text):
                self.assertEqual(self.problems({"docs/layout.md": text}), [])
        refused = ["docs/layout.md: 1 added paragraphs name a finding without its grade marker"]
        for text in ('The "header block" is 16 bytes long.\n',
                     'Section "Header block" says nothing; the header block is 16 bytes long.\n',
                     "[x](y) The header block is 16 bytes long.\n"):
            with self.subTest(text):
                self.assertEqual(self.problems({"docs/layout.md": text}), refused)

    def test_only_blocks_with_an_added_line_are_checked(self):
        old = "# Layout\n\nThe header block is old text.\n\nAn old paragraph\nthat ends here.\n"
        self.assertEqual(analyze.fact_blocks(old, old), [])
        new = old.replace("that ends here.", "that says the header block is 16 bytes.")
        self.assertEqual(analyze.fact_blocks(old, new), [["An old paragraph", "that says the header block is 16 bytes."]])
        self.assertEqual(analyze.fact_blocks("", "| a |\n| b |\n> q\n```\ncode\n"),
                         [["| a |"], ["| b |"], ["> q"], ["```"], ["code"]])
        blocks = {"docs/layout.md": analyze.fact_blocks(old, new)}
        self.assertEqual(analyze.fact_problems(self.CANDIDATES, blocks, self.NOTES, "docs/notes.md"),
                         ["docs/layout.md: 1 added paragraphs name a finding without its grade marker"])

    def test_the_notes_need_marker_subject_location_and_every_evidence_file(self):
        cases = {"no location": self.NOTES.replace("Location: " + LOCATION + ". ", ""),
                 "one evidence file missing": self.NOTES.replace(", captures/read-2.bin", ""),
                 "wrong marker": self.NOTES.replace("[E]", "[C]"),
                 "other subject": self.NOTES.replace("Header block", "Header"),
                 "split over lines": self.NOTES.replace(". Location", ".\nLocation")}
        for name, notes in cases.items():
            with self.subTest(name):
                problems = self.problems({}, notes)
                self.assertEqual(len(problems), 1, problems)
                self.assertRegex(problems[0], r"^candidate [12]: ")
                self.assertNotIn(LOCATION, problems[0])
        missing = analyze.fact_problems(self.CANDIDATES, {}, None, "docs/notes.md")
        self.assertEqual(len(missing), 1)
        self.assertIn("does not exist", missing[0])

    def test_a_test_that_names_the_docs_is_found(self):
        for source in ('open("docs/layout.md")', "Path(__file__).parents[1] / 'docs' / 'layout.txt'",
                       "ROOT.joinpath('docs/notes.md')", "for p in ROOT.rglob('*.md'): pass",
                       "text = read('README.MD')", "x = 'docs/notes.md'"):
            with self.subTest(source):
                self.assertTrue(analyze.reads_docs(source, ["docs/**"], "docs/notes.md"))
        for source in ("documents = 1", "decode(bytes(16))", "# reads nothing from mydocs/x",
                       "assert layout.offset == 4"):
            with self.subTest(source):
                self.assertFalse(analyze.reads_docs(source, ["docs/**"], "docs/notes.md"))
        self.assertEqual(analyze.docs_heads(["docs/**", "manual/re/*.txt", "**/*.md", "README.txt"]),
                         ["docs", "manual/re"])
        self.assertTrue(analyze.reads_docs("open('manual/re/x.txt')", ["manual/re/*.txt"], "manual/re/notes.txt"))
        self.assertTrue(analyze.reads_docs("Path('manual') / 're'", ["manual/re/*.txt"], "manual/re/notes.txt"))

    def test_a_test_that_names_the_notes_folder_is_found(self):
        # docs_paths without a fixed folder: only the notes_dir rule can find these.
        for source in ("open('records/found/x.txt')", 'ROOT / "records/found"', "glob(ROOT, 'records/found/*')"):
            with self.subTest(source):
                self.assertTrue(analyze.reads_docs(source, ["**"], notes_dir="records/found"))
        for source in ("notes = []", "release_notes/1", "decode(bytes(16))"):
            with self.subTest(source):
                self.assertFalse(analyze.reads_docs(source, ["**"], notes_dir="notes"))

    def test_the_question_key_is_the_issue_or_a_hash_of_the_message(self):
        self.assertEqual(analyze.question_key(287, "Read it"), "287")
        self.assertEqual(analyze.question_key(0, "abc"), "qba7816bf")  # SHA-256 of "abc" begins ba7816bf


class ItemIdTests(unittest.TestCase):
    def found(self, template, text):
        return analyze.item_ids(analyze.item_id_pattern(template), "docs/items.md", "## " + text + "\n")

    def test_the_key_is_the_issue_or_names_the_question(self):
        self.assertEqual(analyze.question_key(12, "Read the table."), "12")
        key = analyze.question_key(0, "Read the table.")
        self.assertRegex(key, r"\Aq[0-9a-f]{8}\Z")
        self.assertEqual(analyze.question_key(0, "Read the table.\n"), key)
        self.assertNotEqual(analyze.question_key(0, "Read the header."), key)

    def test_a_file_named_with_the_key_and_no_suffix_is_not_valid(self):
        for template in ("U-{issue}{suffix}", "U.{issue}{suffix}", "U{issue}-{suffix}", "U_{issue}_{suffix}"):
            with self.subTest(template):
                name = template.replace("{issue}", "12").split("{suffix}")[0].rstrip("-_") + ".md"
                found = analyze.item_ids(analyze.item_id_pattern(template), "docs/items/" + name, "")
                self.assertEqual(len(found), 1, name)
                self.assertFalse(analyze.valid_new_id(template, "12", found.pop()), name)

    def test_what_looks_like_an_item_id(self):
        for text, item_id in (("U7 Tone", "U7"), ("U-7: Tone", "U-7"), ("U12", "U12"), ("U-12a Tone", "U-12a"),
                              ("U-12abc Tone", "U-12abc"), ("U-q0123abcda Tone", "U-q0123abcda"), ("`U12` Tone", "U12"),
                              ("[U12] Tone", "U12"), ("U7-to-do", "U7")):
            with self.subTest(text):
                self.assertEqual(self.found("U-{issue}{suffix}", text), {item_id})
        for text in ("USB2 cable", "U-turn", "Tone U7", "U7X mode"):
            with self.subTest(text):
                self.assertEqual(self.found("U-{issue}{suffix}", text), set())
        # With a separator before the suffix, an ID written with or without it is still seen whole.
        self.assertEqual(self.found("U-{issue}-{suffix}", "U-12-a Tone"), {"U-12-a"})
        self.assertEqual(self.found("U-{issue}-{suffix}", "U-12a Tone"), {"U-12a"})
        pattern = analyze.item_id_pattern("U-{issue}{suffix}")
        self.assertEqual(analyze.item_ids(pattern, "docs/items/U8-tone.md", ""), {"U8"})

    def test_only_the_key_and_a_letter_suffix_are_valid(self):
        template = "U-{issue}{suffix}"
        for item_id in ("U-12a", "U-12ab"):
            self.assertTrue(analyze.valid_new_id(template, "12", item_id), item_id)
        for item_id in ("U-120", "U-12", "U-13a", "U12a", "U-12abc", "U8"):
            self.assertFalse(analyze.valid_new_id(template, "12", item_id), item_id)


class ManifestTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="rcf-manifest-test-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.data = self.root / "data"
        (self.data / "sub").mkdir(parents=True)
        (self.data / "a.bin").write_bytes(b"one")
        (self.data / "sub" / "b.bin").write_bytes(b"two")

    def test_every_file_is_hashed(self):
        manifest = analyze.build_manifest(self.data)
        self.assertEqual([(f["path"], f["bytes"]) for f in manifest["files"]], [("a.bin", 3), ("sub/b.bin", 3)])
        self.assertEqual(manifest["files"][0]["sha256"], hashlib.sha256(b"one").hexdigest())
        self.assertEqual(manifest["count"], 2)
        (self.data / "a.bin").write_bytes(b"ONE")
        self.assertNotEqual(analyze.build_manifest(self.data)["digest"], manifest["digest"])

    def test_a_link_inside_is_hashed_as_its_target(self):
        (self.data / "link.bin").symlink_to(self.data / "a.bin")
        (self.data / "sublink").symlink_to(self.data / "sub")
        manifest = analyze.build_manifest(self.data)
        self.assertEqual([f["path"] for f in manifest["files"]], ["a.bin", "link.bin", "sub/b.bin"])
        self.assertTrue(manifest["files"][1]["link"])

    def test_links_that_leave_the_folder_and_special_files_are_refused(self):
        outside = self.root / "outside.bin"
        outside.write_bytes(b"secret")
        cases = {"file link": lambda: (self.data / "out.bin").symlink_to(outside),
                 "folder link": lambda: (self.data / "out").symlink_to(self.root),
                 "broken link": lambda: (self.data / "gone.bin").symlink_to(self.data / "missing.bin"),
                 "pipe": lambda: os.mkfifo(self.data / "pipe")}
        for name, make in cases.items():
            with self.subTest(name):
                make()
                with self.assertRaises(ValueError) as caught:
                    analyze.build_manifest(self.data)
                self.assertNotIn("out", str(caught.exception).replace("outside", ""))
                for entry in ("out.bin", "out", "gone.bin", "pipe"):
                    if (self.data / entry).is_symlink() or (self.data / entry).exists():
                        (self.data / entry).unlink()
        with self.assertRaises(ValueError):
            analyze.build_manifest(self.data / "a.bin")


# ---------------------------------------------------------------- gates

class DataNameTests(unittest.TestCase):
    MANIFEST = {"files": [{"path": p} for p in ("sample-a.bin", "sub/sample-b.bin", "clone/.git/config",
                                                 "clone/.git/hooks/pre-commit.sample", "clone/src/parser.c",
                                                 "notes")]}

    def names(self, text):
        return analyze.names_data_file(text, *analyze.data_file_names(self.MANIFEST))

    def test_a_basename_with_an_extension_counts_as_a_whole_token(self):
        for text in ("open('sample-a.bin')", "x/sample-b.bin", "See sample-a.bin.", 'load("data/sample-b.bin")'):
            with self.subTest(text):
                self.assertTrue(self.names(text))

    def test_a_full_path_counts_anywhere(self):
        for text in ("p = root + 'clone/.git/config'", "xclone/src/parser.cy", "sub/sample-b.bin"):
            with self.subTest(text):
                self.assertTrue(self.names(text))

    def test_a_word_or_a_name_inside_an_identifier_is_no_data_name(self):
        # A git clone in the data folder lists .git/config; the word "config" in a test is not a data name (#260).
        for text in ('"""Reads the config of the parser."""', "def parse_config(): pass", "notes = []",
                     "my_sample-a.bin_reader = 1", "pre-commit.sample", "sample-a.binary"):
            with self.subTest(text):
                self.assertFalse(self.names(text))


class NoticeTests(unittest.TestCase):
    """The notices of rcf-analyze are built by the outbound allowlist (docs/analyze.md, Outbound allowlist)."""

    def setUp(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        (root / "repo").mkdir()
        subprocess.run(["git", "init", "-q", str(root / "repo")], check=True)
        self.sent = []
        self.gates = analyze_gates.AnalyzeGates(cwd=root / "repo", artifacts=root / "artifacts", run_id=RUN_ID,
                                                state=MemoryState(), archon=None)
        self.gates.send_notice = lambda key, text, labels: self.sent.append((key, text, labels))

    def test_every_notice_builds_from_every_value_its_slots_admit(self):
        for name, template in analyze_gates.NOTICES.items():
            choices = {k: (sorted(slot.allowed) if slot.kind == "code" and not slot.many else
                           [sorted(slot.allowed)] if slot.kind == "code" else [0, 3, leakguard.COUNT_MAX])
                       for k, slot in template.slots.items()}
            for field, values in choices.items() or [(None, [None])]:
                for value in values:
                    with self.subTest(name=name, field=field, value=value):
                        sample = {k: v[0] for k, v in choices.items()}
                        if field:
                            sample[field] = value
                        text = leakguard.build(template, sample)
                        self.assertEqual(leakguard.scan_text(text, [], leakguard.OUTBOUND_CODES), [])

    def test_a_value_outside_the_allowlist_sends_nothing(self):
        for name, stage, status, values in (
                ("result", "result", "committed", {"outcome": "Zentrolix Fetch"}),
                ("result", "result", "Zentrolix", {"outcome": "committed"}),
                ("result", "Zentrolix", "committed", {"outcome": "committed"}),
                ("preflight", "preflight", "refused", {"problems": "ui/screens/x.png"}),
                ("preflight", "preflight", "refused", {"problems": 3, "note": "Squelch Lvl"}),
                ("interrupted-first", "loop", "interrupted", {"loop": 1, "lanes": ["static", "Read Screen"]})):
            with self.subTest(name=name, status=status):
                self.gates.notice("k", name, stage, status, **values)
                self.assertEqual(self.sent, [])
        self.gates.notice("k", "interrupted-first", "loop", "interrupted", loop=2, lanes=["static", "compare"])
        self.assertEqual(self.sent, [("k", "Loop 2: these lanes failed: static, compare; resume the run to repeat the "
                                           "loop (it does not count toward max_loops)",
                                      {"stage": "loop", "status": "interrupted"})])


def bench_work(files):
    """An open hypothesis whose observation a bench session can make."""
    return {**hypothesis(files, grade="E"), "observation": {"kind": "capture", "text": "Record one reply."}}


class AnalyzeCase(unittest.TestCase):
    """A git checkout with the analyze policy and its checks, a data folder outside it, an automation identity, a
    podman stand-in and a state in memory. REWORK_USED: the run's one rework round is spent before the review, so
    result-check's first decision is final (the tests of each result rule; ReworkTests covers the rework)."""
    BENCH = False
    REWORK_USED = False

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="rcf-analyze-test-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Fixture owner")
        self.git("config", "user.email", "owner@localhost")
        self.git("config", "commit.gpgsign", "false")
        self.write(".gitignore", "__pycache__/\n")
        self.write("check.py", CHECK)
        self.write("coverage.py", COVERAGE)
        self.write("docs/index.md", "# Notes\n")
        self.write_policy()
        self.git("add", "-A")
        self.git("commit", "-qm", "init")
        self.data = self.root / "data"
        (self.data / "sub").mkdir(parents=True)
        (self.data / "sample-a.bin").write_bytes(b"header " + SECRET.encode())
        (self.data / "sub" / "sample-b.bin").write_bytes(b"other")
        keys = self.root / "keys"
        keys.mkdir()
        key = keys / "automation"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
        allowed = keys / "allowed_signers"
        allowed.write_text("auto@localhost " + key.with_suffix(".pub").read_text(), encoding="utf-8")
        identity = keys / "identity.json"
        identity.write_text(json.dumps({"name": "Automation", "email": "auto@localhost", "private_key": str(key),
                                        "public_key": str(key.with_suffix(".pub")), "allowed_signers": str(allowed)}),
                            encoding="utf-8")
        tools = self.root / "tools"
        tools.mkdir()
        self.podman = tools / "podman"
        self.podman.write_text(FAKE_PODMAN.format(python=PY), encoding="utf-8")
        self.podman.chmod(0o755)
        (tools / "image-present").write_text("", encoding="utf-8")
        job_key = keys / "job-key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(job_key)], check=True)
        self.env = {DATA_ENV: str(self.data), bench_gates.bench.JOB_KEY_ENV: str(job_key)}
        patched = patch.dict(os.environ, {"ARCHON_HOME": str(self.root / "archon-home"),
                                          "FACTORY_SIGNING_CONFIG": str(identity), DATA_ENV: str(self.data)})
        patched.start()
        self.addCleanup(patched.stop)
        os.environ.pop("NODE_OUTCOMES_FILE", None)
        self.state = MemoryState()
        self.benches: dict[int, MemoryState] = {}
        self.now = NOW
        self.slept: list[float] = []
        self.notices: list[str] = []
        self.gates = self.make()

    def make(self):
        def sleep(seconds):
            self.slept.append(seconds)
            self.now += timedelta(seconds=seconds)
        gates = analyze_gates.AnalyzeGates(cwd=self.repo, artifacts=self.root / "artifacts", run_id=RUN_ID,
                                           state=self.state, archon=None, clock=lambda: self.now, environ=self.env,
                                           live=lambda run: True, sleep=sleep,
                                           bench_state=lambda n: self.benches.setdefault(n, MemoryState()),
                                           podman=str(self.podman))
        gates.send_notice = lambda key, text, labels: self.notices.append(text)
        return gates

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True, text=True).stdout

    def outcomes(self, *failed, iteration=1, other=()):
        """Archon's node outcomes as plan-result sees them inside the loops group, in the shape Archon writes them: the
        listing is taken before plan-result starts, so it has no entry of its own; earlier iterations keep their
        entries. A failed entry per lane in failed and per node in other, in this iteration."""
        def node(node_id, state, number):
            return {"node_id": "loops." + node_id, "state": state,
                    "loop_group_path": [{"groupId": "loops", "iteration": number}]}
        nodes = [{"node_id": "loops", "state": "running"}]
        for number in range(1, iteration):
            nodes += [node(n, "completed", number) for n in ("session-end", "static", "compare", "verify", "plan-result")]
        nodes.append(node("session-end", "completed", iteration))
        nodes += [node(n, "failed", iteration) for n in (*failed, *other)]
        path = self.root / "outcomes.json"
        path.write_text(json.dumps({"run_id": RUN_ID, "nodes": nodes}), encoding="utf-8")
        return patch.dict(os.environ, {"NODE_OUTCOMES_FILE": str(path)})

    def write(self, name, text):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def write_policy(self, **overrides):
        policy = whole_policy(**overrides)
        self.write(".archon/radio-cps-factory.json", json.dumps(policy))

    def artifact(self, name):
        return json.loads((self.root / "artifacts" / name).read_text(encoding="utf-8"))

    def files(self):
        return analyze.manifest_index(self.artifact("manifest.json"))

    def started(self):
        result = self.gates.analyze_preflight({})
        self.assertTrue(result["ready"], result["problems"])
        self.gates.analyze_denials({})
        self.gates.analyze_intake({})
        return result

    def lanes(self, static=None, compare=None):
        files = self.files()
        return {"static": json.dumps(static if static is not None else {"hypotheses": [hypothesis(files)]}),
                "compare": compare if compare is not None else {"hypotheses": []}}

    def one_loop(self, survey=None, **lanes):
        start = self.gates.analyze_loop_start({"decision": "", "survey": survey})
        end = self.gates.analyze_session_end({})
        verified = self.gates.analyze_verify(self.lanes(**lanes)) if end["analyse"] else None
        planned = self.gates.analyze_plan_result({})
        return start, end, verified, planned

    def reviewed(self, findings=None, votes=(), resolved=None, route=""):
        """One round of the review on the checkout as it is: findings and resolved per lens, votes per verifier.
        Without them the review passes."""
        if self.REWORK_USED and "result_rework" not in self.state.value:
            self.gates.update(result_rework={"round": 0, "codes": [], "brief": "", "result": {}})
        self.gates.analyze_review_start({})
        self.gates.analyze_review_diff({})
        lenses = self.gates.analyze_review_lenses({"route": route})
        outputs = {lens: {"findings": (findings or {}).get(lens, []), "resolved": (resolved or {}).get(lens, [])}
                   for lens in analyze.LENSES if lenses[lens]}
        found = self.gates.analyze_review_findings(outputs)
        gate = self.gates.analyze_review_gate({"votes" + str(n): {"votes": v} for n, v in enumerate(votes, 1)})
        return lenses, found, gate


class PreflightTests(AnalyzeCase):
    def test_preflight_passes_and_records_the_context_without_machine_values(self):
        result = self.gates.analyze_preflight({})
        self.assertEqual(conforms("preflight", result), [])
        self.assertEqual((result["ready"], result["bench"], result["max_loops"], result["max_hypotheses"]), (True, False, 2, 5))
        self.assertEqual((result["covered"], result["total"]), (1, 2))
        context = self.state.value["context"]
        self.assertEqual(context["analyze"]["data_env"], DATA_ENV)
        self.assertEqual(context["identity_public"]["email"], "auto@localhost")
        self.assertNotIn(str(self.data), json.dumps(self.state.value))

    def test_an_analyze_check_runs_with_the_policy_limits(self):
        self.write(".archon/radio-cps-factory.json", json.dumps({**whole_policy(), "check_niceness": 5, "check_jobs": 2}))
        self.git("commit", "-qam", "limits")
        result = self.gates.analyze_preflight({})
        self.assertTrue(result["ready"], result["problems"])
        seen = []
        with patch.object(analyze_gates.rcf, "execute", lambda argv, cwd, *a, **kw: seen.append(kw) or
                          {"argv": argv, "exit_code": 0, "stdout": "", "stderr": "", "timed_out": False}):
            item = self.gates.policy()["checks"][0]
            seen.clear()
            self.gates.run_command(item, "unit", "limits")
        seen[:] = [kw for kw in seen if "nice" in kw]
        self.assertEqual(seen[0]["nice"], 5)
        self.assertEqual((seen[0]["env"]["RCF_GATE_CHECK"], seen[0]["env"]["RCF_CHECK_JOBS"], DATA_ENV in seen[0]["env"]),
                         ("1", "2", True))

    def test_an_invalid_check_limit_stops_the_run_before_any_agent(self):
        self.write(".archon/radio-cps-factory.json", json.dumps({**whole_policy(), "check_jobs": 0}))
        self.git("commit", "-qam", "limits")
        result = self.gates.analyze_preflight({})
        self.assertFalse(result["ready"])
        self.assertIn("check_jobs", " ".join(result["problems"]))

    def test_a_missing_image_stops_the_run_before_any_agent(self):
        (self.root / "tools" / "image-present").unlink()
        result = self.gates.analyze_preflight({})
        self.assertFalse(result["ready"])
        self.assertIn("rea_image", " ".join(result["problems"]))
        self.assertEqual(conforms("preflight", result), [])
        self.assertNotIn("context", self.state.value)
        final = self.gates.analyze_result({})
        self.assertEqual((final["ok"], final["status"]), (False, "PREFLIGHT"))

    def test_an_unset_data_variable_names_the_server_restart(self):
        self.assertEqual(self.gates.analyze_preflight({})["problems"], [])
        self.setUp()
        self.env.pop(DATA_ENV)
        problems = " ".join(self.gates.analyze_preflight({})["problems"])
        self.assertIn(DATA_ENV, problems)
        self.assertIn("~/.archon/.env", problems)
        self.assertIn("archon serve", problems)
        self.assertIn("wake", problems)

    def test_problems_are_named_without_values(self):
        cases = {"unset data": lambda: self.env.pop(DATA_ENV),
                 "data inside the checkout": lambda: self.env.update({DATA_ENV: str(self.repo / "docs")}),
                 "data path with a colon": lambda: self.env.update({DATA_ENV: str(self.data) + ":x"}),
                 "dirty checkout": lambda: self.write("docs/new.md", "x"),
                 "no podman": lambda: setattr(self.gates, "podman", str(self.root / "missing")),
                 "invalid policy": lambda: self.write_policy(rea_image="ghcr.io/example-owner/rea:latest"),
                 "coverage fails": lambda: self.write("coverage.py", "print('no')\n")}
        for name, make in cases.items():
            with self.subTest(name):
                self.setUp()
                make()
                if name in ("invalid policy", "coverage fails"):
                    self.git("commit", "-qam", "change")
                if name == "no podman":
                    self.gates.podman = None
                    with patch.object(analyze_gates.shutil, "which", return_value=None):
                        result = self.gates.analyze_preflight({})
                else:
                    result = self.gates.analyze_preflight({})
                self.assertFalse(result["ready"], name)
                self.assertNotIn(str(self.data), json.dumps(result))

    def test_a_bench_policy_is_checked_as_rcf_bench_does(self):
        with SshStub() as stub:
            jobs = Path(stub.path("jobs"))
            jobs.mkdir()
            self.write(".archon/radio-cps-factory.json", json.dumps({**whole_policy(bench=True), "bench": bench_policy()}))
            self.git("commit", "-qam", "bench")
            self.env.update({"FACTORY_BENCH_HOST": stub.alias, "FACTORY_BENCH_JOBS": str(jobs)})
            self.assertTrue(self.gates.analyze_preflight({})["bench"])
            self.setUp()
            self.write(".archon/radio-cps-factory.json", json.dumps({**whole_policy(bench=True), "bench": bench_policy()}))
            self.git("commit", "-qam", "bench")
            self.env.update({"FACTORY_BENCH_HOST": stub.alias, "FACTORY_BENCH_JOBS": str(jobs / "missing")})
            result = self.gates.analyze_preflight({})
            self.assertFalse(result["ready"])
            self.assertIn("FACTORY_BENCH_JOBS", " ".join(result["problems"]))
            self.setUp()
            self.write(".archon/radio-cps-factory.json", json.dumps({**whole_policy(bench=True), "bench": bench_policy()}))
            self.git("commit", "-qam", "bench")
            self.env.update({"FACTORY_BENCH_HOST": stub.alias, "FACTORY_BENCH_JOBS": str(jobs)})
            Path(self.env[bench_gates.bench.JOB_KEY_ENV]).chmod(0o644)
            result = self.gates.analyze_preflight({})
            self.assertFalse(result["ready"])
            self.assertIn(bench_gates.bench.JOB_KEY_ENV, " ".join(result["problems"]))


class DenialAndIntakeTests(AnalyzeCase):
    def test_denials_and_the_mcp_configuration_are_written_for_this_run_and_finish_removes_them(self):
        self.started()
        config = json.loads((self.repo / analyze_gates.MCP_FILE).read_text(encoding="utf-8"))
        server = config["mcpServers"]["rea"]
        self.assertEqual(server["command"], str(self.podman.resolve()))
        args = server["args"]
        for flag in ("--rm", "--pull=never", "--network=none", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                     "--read-only"):
            self.assertIn(flag, args)
        self.assertIn(str(self.data) + ":/samples:ro", args)
        self.assertIn("rcf-rea-" + RUN_ID + ":/out:U", args)
        self.assertEqual(args[-1], IMAGE)
        self.assertEqual(rcf.changed(self.repo), [])  # git sees neither the settings nor the MCP configuration
        settings = json.loads((self.repo / rcf.AGENT_SETTINGS).read_text(encoding="utf-8"))
        self.assertTrue(any("/.ssh" in rule for rule in settings["permissions"]["deny"]))
        self.assertTrue((self.repo / rcf.AGENT_SKILL_DIR / "SKILL.md").is_file())
        (self.root / "tools" / ("volume-rcf-rea-" + RUN_ID)).write_text("", encoding="utf-8")
        self.gates.analyze_finish({})
        self.assertFalse((self.repo / analyze_gates.MCP_DIR).exists())
        self.assertFalse((self.repo / rcf.AGENT_SETTINGS).exists())
        self.assertFalse((self.repo / rcf.AGENT_SKILL_DIR).exists())
        self.assertFalse((self.root / "tools" / ("volume-rcf-rea-" + RUN_ID)).exists())
        self.gates.analyze_finish({})  # a second finish finds nothing to do

    def test_a_tracked_mcp_folder_is_refused(self):
        self.write(analyze_gates.MCP_DIR + "/notes.txt", "x")
        self.git("add", "-A")
        self.git("commit", "-qm", "tracked")
        result = self.gates.analyze_preflight({})
        self.assertFalse(result["ready"])
        self.assertIn(analyze_gates.MCP_DIR, " ".join(result["problems"]))

    def test_intake_hashes_the_data_folder_and_a_change_fails_closed(self):
        self.gates.analyze_preflight({})
        result = self.gates.analyze_intake({})
        self.assertEqual(conforms("intake", result), [])
        self.assertEqual((result["files"], result["data_dir"]), (2, str(self.data)))
        self.assertEqual(sorted(self.files()), ["sample-a.bin", "sub/sample-b.bin"])
        self.assertNotIn(SECRET, json.dumps(self.state.value) + "".join(self.notices))
        (self.data / "sample-a.bin").write_bytes(b"changed")
        with self.assertRaises(ValueError):
            self.gates.analyze_intake({})
        with self.assertRaises(ValueError):
            self.gates.check_data()


class LoopTests(AnalyzeCase):
    def test_a_loop_without_the_bench_confirms_candidates_and_writes_open_questions(self):
        self.started()
        files = self.files()
        static = {"hypotheses": [hypothesis(files), hypothesis(files, subject="Tail", grade="E"),
                                 {**hypothesis(files), "evidence": [{"file": "missing.bin", "sha256": "0" * 64}]}]}
        start, end, verified, planned = self.one_loop(static=static)
        self.assertEqual(conforms("loop-start", start), [])
        self.assertEqual(conforms("session-end", end), [])
        self.assertEqual(conforms("verify", verified), [])
        self.assertEqual(conforms("plan-result", planned), [])
        self.assertEqual((start["loop"], start["session"], end["session"], end["analyse"]), (1, False, "NONE", True))
        self.assertEqual((verified["valid"], verified["refused"], verified["candidates"], verified["open"]), (2, 1, 1, 1))
        self.assertEqual((verified["checks_pass"], verified["plan"]), (True, False))
        self.assertEqual((planned["status"], planned["continue"]), ("NONE", False))
        self.assertIn("does not use the bench", planned["reason"])
        settled = self.gates.analyze_settle({})
        self.assertEqual(conforms("settle", settled), [])
        self.assertEqual((settled["write"], settled["candidates"], settled["open"]), (True, 1, 1))
        questions = self.artifact("open-questions.json")["questions"]
        self.assertEqual([q["subject"] for q in questions], ["Tail"])
        problems = self.artifact("loops/1/hypotheses.json")["problems"]
        self.assertEqual(len(problems), 1)
        self.assertNotIn("missing.bin", json.dumps(problems))
        outputs = json.dumps([start, end, verified, planned, settled]) + "".join(self.notices) + json.dumps(self.state.value)
        for content in (SECRET, "Header block", "sample-a.bin"):
            self.assertNotIn(content, outputs)

    def test_the_policys_grading_downgrades_and_names_the_rules(self):
        self.write_policy(grading=GRADING)
        self.git("commit", "-qam", "grading")
        self.started()
        files = self.files()
        two = {**hypothesis(files, subject="Tail"), "evidence": [{"file": n, "sha256": files[n]} for n in sorted(files)]}
        start, _, verified, _ = self.one_loop(static={"hypotheses": [hypothesis(files), two]})
        self.assertIn("C needs at least 2 different evidence files", start["grading"])
        self.assertEqual(conforms("verify", verified), [])
        self.assertEqual((verified["valid"], verified["downgraded"], verified["candidates"], verified["open"]), (2, 2, 0, 2))
        record = self.artifact("loops/1/hypotheses.json")["downgrades"]
        self.assertEqual(record[0], {"lane": "static", "hypothesis": 1, "from": "C", "to": "E",
                                     "rules": ["grading C min_files", "grading C kinds group 1", "grading C kinds group 2"]})
        self.assertEqual(record[1]["rules"], ["grading C kinds group 1", "grading C kinds group 2"])
        self.assertNotIn("sample", json.dumps(record))
        self.assertEqual([h["grade"] for h in self.artifact("hypotheses.json")], ["E", "E"])
        self.assertIn("2 downgraded", self.notices[-1])

    def test_without_grading_and_commit_grades_the_old_rules_hold(self):
        self.started()
        files = self.files()
        start, _, verified, _ = self.one_loop(static={"hypotheses": [hypothesis(files), hypothesis(files, subject="Tail", grade="E")]})
        self.assertIn("C needs at least one evidence file.", start["grading"])
        self.assertEqual((verified["downgraded"], verified["candidates"], verified["open"]), (0, 1, 1))

    def test_commit_grades_e_makes_e_a_candidate(self):
        self.write_policy(commit_grades=["C", "E"])
        self.git("commit", "-qam", "commit E")
        self.started()
        files = self.files()
        _, _, verified, _ = self.one_loop(static={"hypotheses": [hypothesis(files, grade="E")]})
        self.assertEqual((verified["candidates"], verified["open"]), (1, 0))
        settled = self.gates.analyze_settle({})
        self.assertEqual((settled["write"], settled["candidates"]), (True, 1))
        self.write("docs/header.md", "The header block is 16 bytes long [E].\n")
        self.write("docs/notes.md", notes_line(grade="E"))
        self.write("tests/test_header.py", TEST_SOURCE)
        self.reviewed()
        result = self.gates.analyze_result_check({})
        self.assertEqual((result["status"], result["confirmed"]), ("COMMITTED", 1), result["reason"])

    def test_the_static_lane_needs_a_location_for_c_and_e(self):
        self.started()
        files = self.files()
        static = {"hypotheses": [hypothesis(files, location=None), hypothesis(files, subject="Tail", grade="E", location=""),
                                 hypothesis(files, subject="Mode", grade="?", value="", name=None, location="")]}
        compare = {"hypotheses": [hypothesis(files, subject="Tone", location=None)]}
        _, _, verified, _ = self.one_loop(static=static, compare=compare)
        self.assertEqual((verified["valid"], verified["refused"], verified["candidates"]), (2, 2, 1))
        problems = self.artifact("loops/1/hypotheses.json")["problems"]
        self.assertEqual(problems, ["static hypothesis 1: location is required for grade C and E from the static lane",
                                    "static hypothesis 2: location is required for grade C and E from the static lane"])

    def test_the_survey_scope_is_checked_against_the_manifest(self):
        self.started()
        start = self.gates.analyze_loop_start({"decision": "", "survey": json.dumps(
            {"summary": "x", "hypotheses": [], "scope": ["sub/"], "scope_note": "The current build."})})
        self.assertEqual(conforms("loop-start", start), [])
        self.assertEqual((start["scope_files"], start["scope_all"]), (1, False))
        scope = json.loads(Path(start["scope"]).read_text(encoding="utf-8"))
        self.assertEqual(scope["entries"], ["sub/"])
        self.assertNotIn("sub/", json.dumps(start) + json.dumps(self.state.value))
        self.setUp()
        self.started()
        start = self.gates.analyze_loop_start({"decision": "", "survey": {"scope": ["missing/"], "scope_note": ""}})
        self.assertEqual((start["scope_files"], start["scope_all"]), (2, True))
        self.assertEqual(self.artifact("scope.json")["problems"], ["scope entry 1 names no file or folder of the manifest"])

    def test_open_questions_are_at_most_max_open_questions_and_the_surveys_subjects_come_first(self):
        self.write_policy(max_open_questions=2)
        self.git("commit", "-qam", "two questions")
        self.started()
        files = self.files()
        survey = {"summary": "x", "scope": [], "scope_note": "",
                  "hypotheses": [hypothesis(files, subject="Tail  4", grade="?", value="", name=None)]}
        static = {"hypotheses": [hypothesis(files, subject="Tail " + str(n), grade="E") for n in range(1, 6)]}
        _, _, verified, _ = self.one_loop(survey=survey, static=static)
        self.assertEqual(verified["open"], 2)
        self.assertEqual(len(self.artifact("loops/1/open-questions.json")["questions"]), 2)
        settled = self.gates.analyze_settle({})
        self.assertEqual(settled["open"], 2)
        questions = self.artifact("open-questions.json")["questions"]
        self.assertEqual([q["subject"] for q in questions], ["Tail 4", "Tail 1"])
        self.assertEqual(len(self.artifact("hypotheses.json")), 5)  # the rest stay in the hypotheses

    def test_search_notes_are_no_candidates_and_the_report_lists_them(self):
        self.write_policy(commit_grades=["C", "E"])
        self.git("commit", "-qam", "commit E")
        self.started()
        note = {"subject": "Reply reader", "text": "The class only formats text."}
        leaking = {"subject": "Reply reader", "text": "00 11 22 33 44 55 66 77 88 99 aa bb cc dd ee ff 00 11 22 33 44 55 66 77"}
        compare = {"hypotheses": [], "notes": [note, leaking]}
        _, _, verified, planned = self.one_loop(compare=compare)
        self.assertEqual((verified["valid"], verified["candidates"], verified["open"]), (1, 1, 0))
        stored = self.artifact("loops/1/hypotheses.json")
        self.assertEqual(stored["notes"], [{"lane": "compare", "loop": 1, **note}])
        self.assertEqual([(d["lane"], d["note"]) for d in stored["dropped"]], [("compare", 2)])
        settled = self.gates.analyze_settle({})
        final = self.gates.analyze_result({})
        report = (self.root / "artifacts" / "report.md").read_text(encoding="utf-8")
        self.assertIn("## Search notes", report)
        self.assertIn("Search notes left out: 1", report)
        self.assertIn(note["text"], report)
        self.assertNotIn(leaking["text"], report)
        self.assertNotIn(note["text"], json.dumps([verified, planned, settled, final]) + "".join(self.notices))

    def test_an_observation_the_leak_filter_finds_loses_its_text_and_keeps_its_kind(self):
        self.write(".archon/radio-cps-factory.json",
                   json.dumps({**whole_policy(), "deny_list_env": ["RCF_TEST_DENY"]}))
        self.git("commit", "-qam", "deny list")
        with patch.dict(os.environ, {"RCF_TEST_DENY": "inventedvendortool"}):
            self.started()
            files = self.files()
            def item(subject, text, kind="static"):
                return {**hypothesis(files, subject=subject, grade="E"), "observation": {"kind": kind, "text": text}}
            static = {"hypotheses": [item("Tail", "Open it in InventedVendorTool.", "capture"),
                                     item("Mode", "Read the caller of the reader.")]}
            _, _, verified, _ = self.one_loop(static=static)
        self.assertEqual((verified["valid"], verified["refused"], verified["open"]), (2, 0, 2))
        dropped = self.artifact("loops/1/hypotheses.json")["dropped"]
        self.assertEqual(dropped, [{"lane": "static", "hypothesis": 1, "item": "observation", "codes": ["deny_term"]}])
        questions = {q["subject"]: q for q in self.artifact("loops/1/open-questions.json")["questions"]}
        self.assertEqual(questions["Tail"]["kind"], "capture")
        self.assertNotIn("No lane proposed", questions["Tail"]["observation"])
        self.assertNotIn("InventedVendorTool", json.dumps([questions, self.artifact("hypotheses.json")]))
        self.assertEqual((questions["Mode"]["kind"], questions["Mode"]["observation"]),
                         ("static", "Read the caller of the reader."))

    def test_the_lanes_get_the_canonical_subjects_and_they_rank_the_open_questions(self):
        self.write_policy(max_open_questions=1)
        self.git("commit", "-qam", "one question")
        self.started()
        files = self.files()
        survey = {"summary": "x", "subjects": ["Flag bit"], "hypotheses": [], "scope": [], "scope_note": ""}
        static = {"hypotheses": [hypothesis(files, subject="Tail", grade="E"),
                                 hypothesis(files, subject="flag  bit", grade="?", value="", name=None)]}
        start, _, _, _ = self.one_loop(survey=json.dumps(survey), static=static)
        self.assertEqual(conforms("loop-start", start), [])
        listed = json.loads(Path(start["subjects"]).read_text(encoding="utf-8"))
        self.assertEqual((listed["subjects"], listed["problems"]), (["Flag bit"], []))
        self.assertEqual([q["subject"] for q in self.artifact("loops/1/open-questions.json")["questions"]], ["flag  bit"])
        self.assertNotIn("Flag bit", json.dumps(start) + json.dumps(self.state.value))

    def test_the_loop_limit_ends_the_loops(self):
        self.write_policy(bench=True, max_loops=1)
        self.write(".archon/radio-cps-factory.json", json.dumps({**whole_policy(bench=True, max_loops=1),
                                                                 "bench": bench_policy()}))
        self.git("commit", "-qam", "bench")
        with SshStub() as stub:
            Path(stub.path("jobs")).mkdir()
            self.env.update({"FACTORY_BENCH_HOST": stub.alias, "FACTORY_BENCH_JOBS": stub.path("jobs")})
            self.started()
            files = self.files()
            _, _, verified, planned = self.one_loop(static={"hypotheses": [bench_work(files)]})
        self.assertEqual((verified["open"], verified["plan"]), (1, False))
        self.assertIn("loop limit", planned["reason"])

    def bench_started(self, max_loops):
        """A started run whose policy uses the bench, with max_loops; the bench host is a stand-in."""
        self.write(".archon/radio-cps-factory.json", json.dumps({**whole_policy(bench=True, max_loops=max_loops),
                                                                 "bench": bench_policy()}))
        self.git("commit", "-qam", "bench")
        stub = SshStub()
        stub.__enter__()
        self.addCleanup(stub.__exit__, None, None, None)
        Path(stub.path("jobs")).mkdir()
        self.env.update({"FACTORY_BENCH_HOST": stub.alias, "FACTORY_BENCH_JOBS": stub.path("jobs")})
        self.started()

    def test_a_loop_whose_lane_failed_is_repeated_and_does_not_count(self):
        for failed in (("static",), ("compare",), ("static", "compare")):
            with self.subTest(failed=failed):
                self.setUp()
                self.bench_started(max_loops=2)
                self.gates.analyze_loop_start({"decision": ""})
                self.gates.analyze_session_end({})
                with self.outcomes(*failed):
                    planned = self.gates.analyze_plan_result({})
                self.assertEqual(conforms("plan-result", planned), [])
                self.assertEqual((planned["status"], planned["continue"]), ("NONE", False))
                self.assertEqual(self.state.value["loop_open"], 1)
                self.assertNotIn("ended", self.state.value)
                # The resume runs the iteration again: the same loop, and both lanes run.
                self.assertEqual(self.gates.analyze_loop_start({"decision": ""})["loop"], 1)
                self.assertTrue(self.gates.analyze_session_end({})["analyse"])
                verified = self.gates.analyze_verify(self.lanes(static={"hypotheses": [bench_work(self.files())]}))
                self.assertEqual((verified["loop"], verified["plan"]), (1, True))

    def test_a_second_failure_of_the_same_loop_ends_the_loops(self):
        self.bench_started(max_loops=2)
        for _ in range(2):
            self.gates.analyze_loop_start({"decision": ""})
            self.assertTrue(self.gates.analyze_session_end({})["analyse"])
            with self.outcomes("static"):
                planned = self.gates.analyze_plan_result({})
        self.assertIn("ended", self.state.value)
        self.assertEqual(self.state.value["loop_open"], 1)
        # The resume closes the loop without running the lanes.
        self.assertEqual(self.gates.analyze_loop_start({"decision": ""})["loop"], 1)
        self.assertFalse(self.gates.analyze_session_end({})["analyse"])
        planned = self.gates.analyze_plan_result({})
        self.assertEqual((planned["status"], planned["continue"]), ("NONE", False))
        self.assertIsNone(self.state.value["loop_open"])
        self.assertEqual(self.state.value["loop"], 1)
        # Nothing was analysed, so the run does not end as a successful OPEN.
        self.gates.analyze_settle({})
        final = self.gates.analyze_result({})
        self.assertEqual((final["ok"], final["status"], final["open"]), (False, "INCOMPLETE", 0))

    def test_a_loop_that_failed_otherwise_still_counts(self):
        cases = {"no outcomes": None, "another node": {"other": ("verify",)}}
        for name, outcomes in cases.items():
            with self.subTest(name):
                self.setUp()
                self.started()
                self.gates.analyze_loop_start({"decision": ""})
                self.gates.analyze_session_end({})
                if outcomes is None:
                    planned = self.gates.analyze_plan_result({})
                else:
                    failed = outcomes.pop("failed", ())
                    with self.outcomes(*failed, **outcomes):
                        planned = self.gates.analyze_plan_result({})
                self.assertEqual((planned["status"], planned["continue"]), ("NONE", False))
                self.assertIsNone(self.state.value["loop_open"])
                self.assertEqual(self.gates.analyze_loop_start({"decision": ""})["loop"], 2)

    def test_the_data_folder_must_not_change_during_the_run(self):
        self.started()
        self.gates.analyze_loop_start({})
        (self.data / "new.bin").write_bytes(b"x")
        with self.assertRaises(ValueError):
            self.gates.analyze_session_end({})

    def test_a_resumed_loop_node_returns_its_record(self):
        self.started()
        start = self.gates.analyze_loop_start({})
        self.assertEqual(self.gates.analyze_loop_start({}), start)
        end = self.gates.analyze_session_end({})
        self.assertEqual(self.gates.analyze_session_end({}), end)


TEST_SOURCE = ("HEADER_LENGTH = 16\n\n\ndef decode(data):\n    return data[:HEADER_LENGTH]\n\n\n"
               "def test_header():\n    assert len(decode(bytes(range(20)))) == HEADER_LENGTH\n")


class ResultTests(AnalyzeCase):
    REWORK_USED = True
    def ready_to_write(self):
        self.started()
        self.one_loop()
        self.gates.analyze_settle({})

    def write_result(self, docs="# Header\n\nThe header block is 16 bytes long [C].\n", notes=None, test=TEST_SOURCE):
        self.write("docs/header.md", docs)
        self.write("docs/notes.md", "# Notes\n\n" + (notes_line() if notes is None else notes))
        self.write("tests/test_header.py", test)

    def test_a_good_change_is_committed_signed_and_the_run_ends_ok(self):
        self.ready_to_write()
        self.write_result()
        self.reviewed()
        result = self.gates.analyze_result_check({"report": {"summary": "x", "files": []}})
        self.assertEqual(conforms("result-check", result), [])
        self.assertEqual((result["status"], result["confirmed"], result["files"]), ("COMMITTED", 1, 3), result["reason"])
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), result["commit"])
        self.assertEqual(self.git("log", "-1", "--format=%an <%ae>").strip(), "Automation <auto@localhost>")
        self.assertEqual(rcf.changed(self.repo), [])
        self.assertEqual((result["covered"], result["total"]), (2, 2))
        self.gates.analyze_finish({})
        final = self.gates.analyze_result({})
        self.assertEqual((final["ok"], final["status"]), (True, "COMMITTED"))
        self.assertIn("Coverage before: 1/2, after: 2/2", (self.root / "artifacts" / "report.md").read_text(encoding="utf-8"))

    def test_run_check_runs_a_policy_check_for_the_result_agent_and_keeps_its_files(self):
        self.write("check.py", CHECK.replace("sys.exit(", "print('checked'); open('report.txt', 'w').write('x'); sys.exit("))
        self.git("commit", "-qam", "a check that leaves a file")
        self.ready_to_write()
        self.write_result()
        result = self.gates.analyze_run_check({"id": "decode"})
        self.assertEqual((result["id"], result["exit_code"], result["timed_out"], result["test_rules"]),
                         ("decode", 0, False, []))
        self.assertIn("checked", result["tail"])
        self.assertEqual(Path(result["log"]).parent, self.root / "artifacts" / "result" / "agent-checks")
        self.assertEqual(rcf.changed(self.repo), ["docs/header.md", "docs/notes.md", "tests/test_header.py"])
        self.write("docs/header.md", "WRONG\n")
        self.assertEqual(self.gates.analyze_run_check({"id": "decode"})["exit_code"], 1)
        self.write_result()
        self.reviewed()
        self.assertEqual(self.gates.analyze_result_check({})["status"], "COMMITTED")
        with self.assertRaisesRegex(ValueError, "only while the result is written"):
            self.gates.analyze_run_check({"id": "decode"})

    def test_run_check_refuses_an_unknown_id_and_a_change_result_check_would_not_run(self):
        self.started()
        self.one_loop()
        with self.assertRaisesRegex(ValueError, "only while the result is written"):
            self.gates.analyze_run_check({"id": "decode"})
        self.gates.analyze_settle({})
        with self.assertRaisesRegex(ValueError, "decode"):
            self.gates.analyze_run_check({"id": "coverage"})
        for name, text, code in (("check.py", "open('ran', 'w')\n", "scope"),
                                 ("tests/test_header.py", "DATA = '" + DATA_ENV + "'\n", "data_name")):
            with self.subTest(code):
                self.write(name, text)
                with self.assertRaisesRegex(ValueError, code):
                    self.gates.analyze_run_check({"id": "decode"})
                self.assertFalse((self.root / "artifacts" / "result" / "agent-checks").exists())
                self.git("reset", "-q")
                self.git("checkout", "-q", "--", "check.py")
                (self.repo / "tests" / "test_header.py").unlink(missing_ok=True)

    def test_run_check_reports_the_test_rules_result_check_gives(self):
        reader = TEST_SOURCE + "TEXT = open('docs/header.md').read()\n"
        cases = {"none broken": ("", lambda: self.write_result(), []),
                 "new test reads the docs": ("", lambda: self.write_result(test=reader), ["test"]),
                 "edited test reads the docs": ("tests/test_layout.py", lambda: (
                     self.write_result(),
                     self.write("tests/test_layout.py", TEST_SOURCE + "COUNT = len(open('docs/index.md').read())\n")),
                     ["test"]),
                 "no test": ("", lambda: (self.write("docs/header.md", "# Header\n\nThe header block is 16 bytes long [C].\n"),
                                          self.write("docs/notes.md", "# Notes\n\n" + notes_line())), ["test"]),
                 "test names a data file": ("", lambda: self.write_result(test=TEST_SOURCE + "NAME = 'sample-a.bin'\n"),
                                            ["data_name"])}
        for name, (existing, change, expected) in cases.items():
            with self.subTest(name):
                self.setUp()
                if existing:
                    self.write(existing, TEST_SOURCE)
                    self.git("add", "-A")
                    self.git("commit", "-qm", "an existing test")
                self.ready_to_write()
                change()
                if "data_name" in expected:
                    with self.assertRaisesRegex(ValueError, "data_name") as refused:
                        self.gates.analyze_run_check({"id": "decode"})
                    returned = str(refused.exception)
                    self.assertEqual(returned.rsplit(": ", 1)[1].split(", "), expected)
                else:
                    result = self.gates.analyze_run_check({"id": "decode"})
                    self.assertEqual(result["test_rules"], expected)
                    returned = json.dumps(result["test_rules"])
                for text in ("docs path", "Markdown", "docs/", "sample-a.bin", "open("):
                    self.assertNotIn(text, returned)
                self.reviewed()
                self.gates.analyze_result_check({})
                codes = self.state.value["result_codes"]
                self.assertTrue(set(codes) <= set(analyze_gates.REFUSED_CODES))
                self.assertEqual([c for c in codes if c in analyze_gates.TEST_RULE_CODES], expected)

    def test_the_settled_result_names_the_notes_file(self):
        self.ready_to_write()
        settled = self.state.value["settled"]
        self.assertEqual((settled["notes_path"], settled["notes_new"]), ("docs/notes.md", False))
        self.assertEqual(self.artifact("candidates.json")["candidates"][0]["location"], LOCATION)

    def test_the_settle_metrics_count_the_candidates_by_grade_and_stay_out_of_the_state(self):
        self.started()
        self.one_loop()
        settled = self.gates.analyze_settle({})
        candidates = self.artifact("candidates.json")["candidates"]
        expected = {"rcf.analyze_candidates": len(candidates),
                    "rcf.analyze_candidates_confirmed": sum(c["grade"] == "C" for c in candidates),
                    "rcf.analyze_candidates_evidence": sum(c["grade"] == "E" for c in candidates),
                    "rcf.analyze_open": len(self.artifact("open-questions.json")["questions"])}
        self.assertEqual({m["name"]: m["value"] for m in settled["metrics"]}, expected)
        self.assertNotIn("metrics", self.state.value["settled"])
        self.assertEqual(self.gates.analyze_settle({}), settled)

    def test_a_wrapped_paragraph_with_its_marker_is_committed(self):
        # The gate reads the whole file: the marker on the paragraph's last line counts for the first (#251).
        self.ready_to_write()
        self.write_result(docs="# Header\n\nThe header block is 16 bytes long; the reader\nconfirms it [C].\n")
        self.reviewed()
        result = self.gates.analyze_result_check({})
        self.assertEqual(result["status"], "COMMITTED", result["reason"])

    def test_an_added_line_in_an_existing_paragraph_reads_the_whole_paragraph(self):
        # Only the paragraph's first line changes; its marker is on an unchanged line, so the added lines alone
        # would be refused.
        self.write("docs/header.md", "# Header\n\nThe header block\nis described below [C].\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "docs")
        self.ready_to_write()
        self.write_result(docs="# Header\n\nThe header block is 16 bytes long\nis described below [C].\n")
        self.reviewed()
        result = self.gates.analyze_result_check({})
        self.assertEqual(result["status"], "COMMITTED", result["reason"])

    def test_docs_without_markers_notes_without_the_location_and_a_test_of_the_docs_are_refused(self):
        cases = {"no marker": ({"docs": "The header block is 16 bytes long.\n"}, "without its grade marker", "facts"),
                 "no location": ({"notes": notes_line(location="somewhere")}, "candidate 1: no line of the notes", "facts"),
                 "no notes": ({"notes": ""}, "candidate 1: no line of the notes", "facts"),
                 "test reads the docs": ({"test": "def test_docs():\n    assert 'header' in open('docs/header.md').read()\n"},
                                         "tests name a docs path or a Markdown file", "test"),
                 "test globs markdown": ({"test": "import pathlib\nFILES = list(pathlib.Path('.').rglob('*.md'))\n"},
                                         "tests name a docs path or a Markdown file", "test")}
        for name, (parts, reason, code) in cases.items():
            with self.subTest(name):
                self.setUp()
                self.ready_to_write()
                self.write_result(**parts)
                self.reviewed()
                result = self.gates.analyze_result_check({})
                self.assertEqual((result["status"], result["commit"], result["confirmed"]), ("REFUSED", "", 0))
                self.assertIn(reason, result["reason"])
                self.assertNotIn(LOCATION, result["reason"])
                self.assertEqual(self.artifact("result-check.json")["codes"], [code])
                self.assertEqual(rcf.changed(self.repo), [])
                self.assertEqual(self.git("rev-list", "--count", "HEAD").strip(), "1")

    def test_a_change_outside_the_paths_or_without_a_test_is_refused_and_removed(self):
        for name, files, code in (("outside", {"docs/header.md": "x\n", "tests/test_x.py": "x = 1\n", "check.py": "x\n"}, ["facts", "scope"]),
                                  ("no test", {"docs/header.md": "x\n"}, ["facts", "test"]),
                                  ("nothing", {}, ["empty"])):
            with self.subTest(name):
                self.setUp()
                self.ready_to_write()
                for path, text in files.items():
                    self.write(path, text)
                self.reviewed()
                result = self.gates.analyze_result_check({})
                self.assertEqual((result["status"], result["commit"], result["confirmed"]), ("REFUSED", "", 0))
                self.assertEqual(self.artifact("result-check.json")["codes"], code)
                self.assertEqual(rcf.changed(self.repo), [])
                self.assertEqual(self.git("rev-list", "--count", "HEAD").strip(), "1")
                if files:
                    self.assertTrue((self.root / "artifacts" / "result" / "withheld" / "docs" / "header.md").is_file())

    def test_the_leak_filter_withholds_raw_data_and_data_names(self):
        dump = " ".join("%02x" % i for i in range(40))
        # Each file's docs have no notes, so the fact rule refuses them too.
        for name, files, code in (("hex dump", {"docs/header.md": "Bytes: " + dump + "\n", "tests/test_h.py": "x = 1\n"}, "hex_dump"),
                                  ("path", {"docs/header.md": "See /home/someone/data\n", "tests/test_h.py": "x = 1\n"}, "path"),
                                  ("data file in the test", {"docs/header.md": "ok\n",
                                                             "tests/test_h.py": "open('sample-a.bin')\n"}, "data_name"),
                                  ("data variable in the test", {"docs/header.md": "ok\n", "tests/test_h.py":
                                                                 "import os\nos.environ['" + DATA_ENV + "']\n"}, "data_name"),
                                  ("binary", {"docs/header.md": "ok\n", "tests/test_h.bin": "\0\1"}, "binary")):
            with self.subTest(name):
                self.setUp()
                self.ready_to_write()
                for path, text in files.items():
                    self.write(path, text)
                self.reviewed()
                result = self.gates.analyze_result_check({})
                self.assertEqual(result["status"], "REFUSED", name)
                self.assertIn("leak filter", result["reason"])
                self.assertEqual(rcf.changed(self.repo), [])
                saved = self.artifact("result-check.json")
                self.assertEqual(saved["codes"], sorted(["facts", code]))
                self.assertTrue(saved["leaks"])
                self.assertNotIn("someone", json.dumps(saved["leaks"]))

    def test_a_word_that_is_a_data_basename_is_no_data_name(self):
        # A clone in the data folder lists clone/.git/config. The word "config" in the test is fine; the path is not.
        cases = {"the word": ("# Reads the config of the header.\n", "COMMITTED"),
                 "the path": ("# See clone/.git/config.\n", "REFUSED")}
        for name, (line, status) in cases.items():
            with self.subTest(name):
                self.setUp()
                (self.data / "clone" / ".git").mkdir(parents=True)
                (self.data / "clone" / ".git" / "config").write_text("[core]\n", encoding="utf-8")
                self.ready_to_write()
                self.write_result(test=TEST_SOURCE + line)
                self.reviewed()
                result = self.gates.analyze_result_check({})
                self.assertEqual(result["status"], status, result["reason"])
                leaks = self.artifact("result-check.json").get("leaks", [])
                expected = [{"file": "tests/test_header.py", "reasons": ["data_name"]}] if status == "REFUSED" else []
                self.assertEqual(leaks, expected)

    def test_a_mixed_case_evidence_path_of_the_manifest_is_no_base64(self):
        # A decompiled source of a named package: a deep path with CamelCase names, 40+ characters of [A-Za-z0-9/].
        deep = "extracted/decompiled-1.2/sources/org/example/app/widgets/ChannelEditorFragment.java"
        blob = base64.b64encode(bytes(range(40))).decode()
        cases = {"in the manifest": (deep, "", "COMMITTED"),
                 "not in the manifest": (deep.replace("Channel", "Channels"), "", "REFUSED"),
                 "in the manifest, with base64 on the line": (deep, " Raw: " + blob, "REFUSED")}
        for name, (named, extra, status) in cases.items():
            with self.subTest(name):
                self.setUp()
                (self.data / deep).parent.mkdir(parents=True)
                (self.data / deep).write_text("class ChannelEditorFragment {}\n", encoding="utf-8")
                self.ready_to_write()
                self.write_result(notes=notes_line() + "- See also " + named + "." + extra + "\n")
                self.reviewed()
                result = self.gates.analyze_result_check({})
                self.assertEqual(result["status"], status, result["reason"])
                leaks = self.artifact("result-check.json").get("leaks", [])
                if status == "REFUSED":
                    self.assertEqual(leaks, [{"file": "docs/notes.md", "reasons": ["base64"]}])
                    self.gates.analyze_finish({})
                    final = self.gates.analyze_result({})
                    self.assertEqual((final["ok"], final["codes"]), (False, "base64"))
                    self.assertEqual(conforms("result", final), [])
                else:
                    self.assertEqual(leaks, [])

    def test_files_in_subfolders_of_docs_paths_get_the_marker_rule_and_the_leak_filter(self):
        finding = "The header block is 16 bytes long"
        cases = {"unmarked": ("docs/undecoded/u-1.md", finding + ".\n", "REFUSED", ["facts"]),
                 "marked": ("docs/undecoded/u-1.md", finding + " [C].\n", "COMMITTED", None),
                 "leak": ("docs/notes/n-1.md", "See /home/someone/data\n", "REFUSED", ["path"])}
        for name, (path, text, status, codes) in cases.items():
            with self.subTest(name):
                self.setUp()
                self.ready_to_write()
                self.write_result()
                self.write(path, text)
                self.reviewed()
                result = self.gates.analyze_result_check({})
                self.assertEqual(result["status"], status, result["reason"])
                saved = self.artifact("result-check.json")
                if codes:
                    self.assertEqual(saved["codes"], codes)
                if codes == ["path"]:
                    self.assertEqual(saved["leaks"], [{"file": path, "reasons": ["path"]}])

    def test_a_failing_check_leaves_everything_open(self):
        self.ready_to_write()
        self.write_result(docs="WRONG\n")
        self.reviewed()
        result = self.gates.analyze_result_check({})
        self.assertEqual((result["status"], result["failing"], result["commit"]), ("UNCONFIRMED", ["decode"], ""))
        self.assertEqual(rcf.changed(self.repo), [])
        self.assertEqual(self.git("rev-list", "--count", "HEAD").strip(), "1")
        self.gates.analyze_finish({})
        final = self.gates.analyze_result({})
        self.assertEqual((final["ok"], final["status"], final["codes"]), (True, "UNCONFIRMED", "decode"))

    def with_item_rules(self):
        """A checkout whose policy names a generated file and an ID scheme, with two counted items, for issue 12."""
        self.write_policy(generated_paths=["docs/index.md", "docs/lists/**"], new_id="U-{issue}{suffix}")
        self.write("docs/items.md", "# Items\n\n## U7 Tone\n")
        self.write("docs/items/U6-squelch.md", "Squelch\n")  # the ID is only in the file name
        self.git("add", "-A")
        self.git("commit", "-qm", "items")
        self.gates.save("request.json", {"request": "Read the header.", "issue": 12, "source": "issue"})
        self.ready_to_write()

    def test_the_writer_gets_the_generated_files_and_this_runs_id(self):
        self.with_item_rules()
        settled = self.gates.analyze_settle({})
        self.assertEqual(conforms("settle", settled), [])
        self.assertEqual((settled["generated_paths"], settled["new_id"]),
                         ('["docs/index.md", "docs/lists/**"]', "U-12{suffix}"))

    def test_generated_files_and_counted_ids_are_refused(self):
        cases = {"generated changed": ("docs/index.md", "# Notes\n\nOne item.\n", "generated"),
                 "generated deleted": ("docs/index.md", None, "generated"),
                 "generated added": ("docs/lists/open.md", "Open items\n", "generated"),
                 "counted heading": ("docs/items.md", "# Items\n\n## U7 Tone\n\n## U8 Header\n", "new_id"),
                 "counted file name": ("docs/items/U8-header.md", "Header\n", "new_id"),
                 "another issue's key": ("docs/items.md", "# Items\n\n## U7 Tone\n\n## U-13a Header\n", "new_id")}
        for name, (path, text, code) in cases.items():
            with self.subTest(name):
                self.setUp()
                self.with_item_rules()
                self.write_result()
                if text is None:
                    (self.repo / path).unlink()
                else:
                    self.write(path, text)
                self.reviewed()
                result = self.gates.analyze_result_check({})
                self.assertEqual((result["status"], result["commit"]), ("REFUSED", ""), result["reason"])
                self.assertEqual(self.artifact("result-check.json")["codes"], [code])
                self.assertEqual(rcf.changed(self.repo), [])
                self.assertEqual(self.git("rev-list", "--count", "HEAD").strip(), "2")
                self.assertIn(code, analyze_gates.end_codes("REFUSED", None))

    def test_new_items_with_this_runs_id_and_edits_of_old_items_are_committed(self):
        self.with_item_rules()
        self.write_result()
        self.write("docs/items.md", "# Items\n\n## U7 Tone, revised\n\n## U-12a Header\n")
        self.write("docs/items/U-12b-header.md", "## U-12b Header\n")
        self.write("docs/items/U6-squelch.md", "Squelch, revised\n")
        self.reviewed()
        result = self.gates.analyze_result_check({})
        self.assertEqual(result["status"], "COMMITTED", result["reason"])

    def test_a_heading_may_name_an_item_of_an_unchanged_file(self):
        self.with_item_rules()
        self.write_result(docs="## U7 and the header\n\nThe header block is 16 bytes long [C].\n")
        self.reviewed()
        result = self.gates.analyze_result_check({})
        self.assertEqual(result["status"], "COMMITTED", result["reason"])

    def test_a_message_run_gets_the_key_of_its_request_text(self):
        self.write_policy(new_id="U-{issue}{suffix}")
        self.git("commit", "-qam", "ids")
        self.gates.save("request.json", {"request": "Read the header.", "issue": 0, "source": "message"})
        self.ready_to_write()
        # SHA-256 of "Read the header." starts with 0e59b063.
        self.assertEqual(self.state.value["settled"]["new_id"], "U-q0e59b063{suffix}")

    def test_nothing_confirmed_ends_open_without_a_commit(self):
        self.started()
        self.one_loop(static={"hypotheses": []})
        settled = self.gates.analyze_settle({})
        self.assertFalse(settled["write"])
        self.gates.analyze_finish({})
        final = self.gates.analyze_result({})
        self.assertEqual((final["ok"], final["status"], final["codes"]), (True, "OPEN", ""))
        self.assertEqual(final["open"], settled["open"])
        self.assertEqual(self.git("rev-list", "--count", "HEAD").strip(), "1")

    def test_a_failed_node_fails_finish_and_result(self):
        self.started()
        with patch.object(rcf, "failed_nodes", return_value=[{"node_id": "loops", "error": "boom"}]):
            with self.assertRaises(ValueError) as caught:
                self.gates.analyze_finish({})
            self.assertIn("resume", str(caught.exception))
            with self.assertRaises(ValueError):
                self.gates.analyze_result({})
            with patch.dict(os.environ, {rcf.APP_ID_ENV: "123", rcf.APP_KEY_ENVS[0]: "invented-key"}), \
                    self.assertRaises(ValueError) as app:
                self.gates.analyze_result({})
            self.assertIn('`POST /api/run/resume` with the JSON body `{"run": "' + self.gates.run_id + '"}`', str(app.exception))
            self.assertNotIn("archon workflow resume", str(app.exception))
        self.assertFalse((self.repo / analyze_gates.MCP_DIR).exists())  # cleaned up before it failed


def finding(file="docs/header.md", line=3, kind="overclaim", hypothesis="H1", severity="blocking",
            text="The length is not confirmed."):
    return {"file": file, "line": line, "kind": kind, "hypothesis": hypothesis, "severity": severity, "text": text}


def votes(finding_id, *real):
    """One verifier's votes per value of real."""
    return [[{"id": finding_id, "real": value, "reason": "x"}] for value in real]


class ReviewRuleTests(unittest.TestCase):
    def test_hypothesis_ids_follow_the_merged_order_and_stay_when_a_later_loop_adds_an_entry(self):
        def entry(subject, grade, lane="static", loop=1):
            return {"subject": subject, "property": "length", "value": "4", "grade": grade, "evidence": [],
                    "lane": lane, "loop": loop}
        first = analyze.merge([entry("Head", "?"), entry("Tail", "C"), entry("Mode", "?")])
        later = analyze.merge(first + [entry("Extra", "C", loop=2), entry("Head", "C", loop=2)])
        questions = [{"subject": "mode", "property": "length", "unknown": "The length is not known."}]
        records = analyze.hypothesis_ids(later, questions)
        self.assertEqual([(r["id"], r["subject"], r["expected"]) for r in records],
                         [("H1", "Head", "fact"), ("H2", "Tail", "fact"), ("H3", "Mode", "open"), ("H4", "Extra", "fact")])
        self.assertEqual(records[2]["unknown"], "The length is not known.")
        self.assertEqual([r["expected"] for r in analyze.hypothesis_ids(first, [])], ["none", "fact", "none"])

    def test_a_finding_names_a_line_of_the_new_file_inside_a_hunk(self):
        old = "".join("line " + str(n) + "\n" for n in range(1, 21)).encode()
        changed = old.replace(b"line 10\n", b"new 10\n")
        self.assertEqual(analyze.diff_hunks("a.md", old, changed)[1], [[7, 13]])
        self.assertEqual(analyze.diff_hunks("a.md", b"", b"one\ntwo\n")[1], [[1, 2]])
        self.assertEqual(analyze.diff_hunks("a.md", old, b"")[1], [])

    def test_two_rejections_demote_and_a_missing_vote_upholds(self):
        found = [{"id": "R1", "severity": "blocking"}]
        cases = ((votes("R1", False, False, True), "demoted"), (votes("R1", False, True, True), "kept"),
                 (votes("R1", False) + [None, None], "kept"),
                 ([votes("R1", False)[0] * 2, None, None], "kept"))  # one voter counts once
        for voters, status in cases:
            with self.subTest(voters=voters):
                self.assertEqual(analyze.apply_votes(found, voters)[0]["status"], status)


class ReviewTests(AnalyzeCase):
    ready_to_write = ResultTests.ready_to_write
    write_result = ResultTests.write_result

    def written(self):
        self.ready_to_write()
        self.write_result()

    def check(self, decision=""):
        return self.gates.analyze_result_check({"decision": decision})

    def test_a_matching_result_passes_to_the_result_gate_and_keeps_its_notes(self):
        self.written()
        note = finding(severity="note", kind="unsupported", hypothesis="", text="The title could be shorter.")
        _, found, gate = self.reviewed({"evidence": [note]})
        self.assertEqual(conforms("review-findings", found), [])
        self.assertEqual(conforms("review-gate", gate), [])
        self.assertEqual((found["verify"], gate["rewrite"], gate["ask"], gate["notes"]), (False, False, False, 1))
        end = self.gates.analyze_review_end({})
        self.assertEqual((conforms("review-end", end), end["ask"]), ([], False))
        self.assertEqual(self.check()["status"], "COMMITTED")
        self.assertIn("The title could be shorter.",
                      (self.root / "artifacts" / "review" / "report.md").read_text(encoding="utf-8"))
        self.gates.analyze_result({})
        self.assertIn("The title could be shorter.", (self.root / "artifacts" / "report.md").read_text(encoding="utf-8"))

    def test_a_kept_overclaim_sends_the_result_back_with_the_finding_as_its_brief(self):
        self.written()
        _, found, gate = self.reviewed({"evidence": [finding()]}, votes("R1", True, True, False))
        self.assertEqual((found["verify"], gate["rewrite"], gate["ask"], gate["kept"]), (True, True, False, 1))
        start = self.gates.analyze_review_start({})
        self.assertEqual((conforms("review-start", start), start["round"]), ([], 2))
        brief = json.loads(Path(start["brief"]).read_text(encoding="utf-8"))["findings"]
        self.assertEqual([(f["id"], f["lens"], f["file"], f["line"], f["hypothesis"], f["text"]) for f in brief],
                         [("R1", "evidence", "docs/header.md", 3, "H1", "The length is not confirmed.")])
        self.assertEqual(self.gates.analyze_review_start({}), start)  # a resumed round
        with self.assertRaisesRegex(ValueError, "no result"):
            self.gates.analyze_review_end({})

    def test_a_blocking_finding_the_verifiers_reject_is_a_note_and_nothing_is_rewritten(self):
        self.written()
        _, _, gate = self.reviewed({"evidence": [finding()]}, votes("R1", False, False, True))
        self.assertEqual((gate["rewrite"], gate["ask"], gate["kept"], gate["demoted"]), (False, False, 0, 1))
        self.assertEqual(self.check()["status"], "COMMITTED")
        self.assertEqual([f["id"] for f in self.gates.review_findings_for_owner(self.state.value)[0]], ["R1"])

    def kept_after_the_rewrite(self):
        self.written()
        self.reviewed({"evidence": [finding()]})
        _, _, gate = self.reviewed()
        self.assertEqual((gate["rewrite"], gate["ask"], gate["kept"]), (False, True, 1))
        end = self.gates.analyze_review_end({})
        self.assertEqual((end["ask"], end["kept"]), (True, 1))
        self.assertNotIn("not confirmed", end["attention"])
        self.assertIn("keeps 1 blocking findings after its last round.", end["attention"])
        self.assertTrue(end["attention"].endswith(" Full detail: run artifact review/report.md"), end["attention"])
        self.assertNotIn(str(self.gates.artifacts), end["attention"])
        self.assertEqual(self.git("rev-list", "--count", "HEAD").strip(), "1")

    def test_a_rejection_after_the_second_review_withholds_the_change(self):
        self.kept_after_the_rewrite()
        with self.assertRaisesRegex(ValueError, "no answer"):
            self.check("")
        self.assertNotIn("decision", self.state.value["review"])
        self.assertTrue(self.gates.analyze_review_end({})["ask"])  # the resumed iteration asks again
        self.assertNotEqual(rcf.changed(self.repo), [])
        result = self.check(json.dumps({"decision": "reject", "text": "The length is wrong."}))
        self.assertEqual((result["status"], result["commit"]), ("REFUSED", ""))
        self.assertEqual(self.artifact("result-check.json")["codes"], ["review"])
        self.assertTrue((self.root / "artifacts" / "result" / "withheld" / "docs" / "header.md").is_file())
        self.assertEqual(rcf.changed(self.repo), [])
        self.assertEqual(self.gates.analyze_result({})["codes"], "review")
        self.assertIn("The length is wrong.", (self.root / "artifacts" / "report.md").read_text(encoding="utf-8"))

    def test_an_approval_after_the_second_review_runs_the_result_gate_with_all_its_rules(self):
        self.kept_after_the_rewrite()
        self.assertEqual(self.check({"decision": "approve", "text": ""})["status"], "COMMITTED")
        self.assertEqual(self.state.value["review"]["decision"], "approve")
        self.setUp()
        self.ready_to_write()
        self.write_result(docs="# Header\n\nThe header block is 16 bytes long.\n")  # no grade marker
        self.reviewed({"evidence": [finding()]})
        self.reviewed()
        self.assertEqual(self.check({"decision": "approve"})["status"], "REWORK")  # fixable: ReworkTests
        self.assertEqual(self.artifact("result/rework/refusal.json")["codes"], ["facts"])

    def test_a_mode_change_after_the_owner_was_asked_is_not_committed(self):
        self.kept_after_the_rewrite()
        (self.repo / "tests" / "test_header.py").chmod(0o755)
        self.assertEqual(self.check({"decision": "approve"})["status"], "REFUSED")
        self.assertEqual(self.artifact("result-check.json")["codes"], ["review"])

    def test_the_second_review_answers_each_earlier_finding_or_it_stays_kept(self):
        two = [finding(), finding(kind="unsupported", hypothesis="")]
        self.written()
        self.reviewed({"evidence": two})
        _, _, gate = self.reviewed(resolved={"evidence": [{"id": "R1", "reason": "Removed."}],
                                             "completeness": [{"id": "R2", "reason": "Not its finding."}]})
        self.assertEqual((gate["resolved"], gate["carried"], gate["kept"], gate["ask"]), (1, 1, 1, True))
        self.assertEqual([f["id"] for f in self.state.value["review"]["kept"]], ["R2"])

    def test_a_note_in_the_second_review_closes_no_kept_finding(self):
        self.written()
        self.reviewed({"evidence": [finding()]})
        _, _, gate = self.reviewed({"evidence": [finding(severity="note", text="The length is still not confirmed.")]})
        self.assertEqual((gate["kept"], gate["ask"]), (1, True))

    def test_a_lens_that_kept_a_finding_runs_again(self):
        self.written()
        self.reviewed({"consistency": [finding(kind="contradiction", hypothesis="")]},
                      route={"consistency": True, "reason": "A link changed."})
        lenses, _, _ = self.reviewed(route={"consistency": False, "reason": "Nothing to compare."})
        self.assertTrue(lenses["consistency"])

    def test_the_route_decides_consistency_only(self):
        def lenses(route):
            self.gates.analyze_review_start({})
            diff = self.gates.analyze_review_diff({})
            self.assertEqual(conforms("review-diff", diff), [])
            result = self.gates.analyze_review_lenses({"route": route})
            self.assertEqual(conforms("review-lenses", result), [])
            return tuple(result[lens] for lens in analyze.LENSES)
        self.ready_to_write()
        self.write("docs/header.md", "# Header\n")
        without = {"consistency": False, "evidence": False, "completeness": False, "code": True, "reason": "x"}
        self.assertEqual(lenses(without), (True, True, False, False))  # no code changed
        self.assertEqual(lenses({**without, "consistency": True}), (True, True, True, False))
        self.write("tests/test_header.py", TEST_SOURCE)
        self.assertEqual(lenses({**without, "code": False}), (True, True, False, True))

    def test_a_finding_outside_the_diff_or_with_an_unknown_id_is_refused_and_not_verified(self):
        self.written()
        wrong = [finding(file="check.py", line=1), finding(line=99), finding(hypothesis="H99"),
                 finding(hypothesis=""), finding(kind="missing"), finding(text="a\nb"),
                 finding(line=True)]
        _, found, gate = self.reviewed({"evidence": wrong})
        self.assertEqual((found["verify"], found["blocking"], found["refused"], gate["kept"]), (False, 0, 7, 0))
        refused = self.artifact("review/1/findings.json")["refused"]
        self.assertEqual([r["codes"] for r in refused], [["anchor"], ["anchor"], ["hypothesis"], ["needs_hypothesis"],
                                                         ["kind"], ["text"], ["anchor"]])
        self.assertNotIn("confirmed", json.dumps(refused))

    def test_a_missing_lens_answer_or_a_failed_node_leaves_the_round_open(self):
        self.written()
        self.gates.analyze_review_start({})
        self.gates.analyze_review_diff({})
        self.gates.analyze_review_lenses({"route": ""})
        with self.assertRaisesRegex(ValueError, "evidence lens"):
            self.gates.analyze_review_findings({"evidence": ""})
        with self.assertRaisesRegex(ValueError, "has no"):
            self.gates.analyze_review_gate({})
        self.gates.analyze_review_findings({lens: {"findings": [], "resolved": []} for lens in analyze.LENSES})
        with patch.object(rcf, "node_outcomes", return_value=[{"node_id": "review.review-verify-1", "state": "failed"}]):
            with self.assertRaisesRegex(ValueError, "resume"):
                self.gates.analyze_review_gate({})
        self.gates.analyze_review_start({})  # the resume repeats the round, and its steps count again
        with self.assertRaisesRegex(ValueError, "has no"):
            self.gates.analyze_review_gate({})

    def test_a_resumed_round_ignores_the_gates_own_earlier_failure(self):
        self.written()
        self.gates.analyze_review_start({})
        self.gates.analyze_review_diff({})
        self.gates.analyze_review_lenses({"route": ""})
        self.gates.analyze_review_findings({lens: {"findings": [], "resolved": []} for lens in analyze.LENSES})
        own = {"node_id": "review.review-gate", "state": "failed"}
        with patch.object(rcf, "node_outcomes", return_value=[own, {"node_id": "review.review-evidence",
                                                                     "state": "failed"}]):
            with self.assertRaisesRegex(ValueError, r"review\.review-evidence") as refused:
                self.gates.analyze_review_gate({})
        self.assertNotIn("review.review-gate", str(refused.exception))
        with patch.object(rcf, "node_outcomes", return_value=[own, {"node_id": "review.review-evidence",
                                                                     "state": "completed"}]):
            result = self.gates.analyze_review_gate({})
        self.assertEqual((result["rewrite"], result["ask"], result["kept"]), (False, False, 0))
        self.assertEqual(self.state.value["review"]["outcome"], "PASSED")

    def test_the_result_gate_commits_only_the_reviewed_change(self):
        for case in ("changed", "unreviewed"):
            with self.subTest(case):
                self.setUp()
                self.written()
                if case == "changed":
                    self.reviewed()
                    self.write("docs/header.md", "# Header\n\nThe header block is 16 bytes long [C]. More.\n")
                self.assertEqual(self.check()["status"], "REFUSED")
                self.assertEqual(self.artifact("result-check.json")["codes"], ["review"])
                self.assertEqual(rcf.changed(self.repo), [])


class ReworkTests(AnalyzeCase):
    """One rework round after a first refusal of the result gate whose codes are all fixable (FIXABLE_CODES)."""
    ready_to_write = ResultTests.ready_to_write
    write_result = ResultTests.write_result
    WRITTEN = ["docs/header.md", "docs/notes.md", "tests/test_header.py"]
    PLANTED = "INVENTED-PLANTED-TERM"
    READER = TEST_SOURCE + "# " + PLANTED + "\nTEXT = open('docs/header.md').read()\n"

    def check(self, decision=""):
        return self.gates.analyze_result_check({"decision": decision})

    def to_check(self):
        """review-end of a passed review: the result gate runs in this iteration."""
        end = self.gates.analyze_review_end({})
        self.assertEqual((conforms("review-end", end), end["ask"], end["check"]), ([], False, True))

    def refused_once(self, test=None):
        self.ready_to_write()
        self.write_result(test=test or self.READER)
        self.reviewed()
        self.to_check()
        return self.check()

    def rework_started(self):
        start = self.gates.analyze_review_start({})
        self.assertEqual(conforms("review-start", start), [])
        self.assertEqual((start["round"], start["write"], start["done"]), (2, True, False))
        return start, json.loads(Path(start["rework"]).read_text(encoding="utf-8"))

    def assertFinal(self, result, codes):
        self.assertEqual((result["status"], self.state.value["result_check"]), ("REFUSED", result))
        self.assertEqual(self.state.value["result_codes"], codes)
        self.assertEqual(rcf.changed(self.repo), [])
        self.assertTrue(self.gates.analyze_review_start({})["done"])

    def test_a_fixable_refusal_gets_one_rework_round_and_the_new_review_binds_the_commit(self):
        first = self.refused_once()
        self.assertEqual(conforms("result-check", first), [])
        self.assertEqual((first["status"], first["commit"], first["files"]), ("REWORK", "", 3))
        state = self.state.value
        self.assertNotIn("result_check", state)
        self.assertNotIn("result_codes", state)
        self.assertEqual((state["result_rework"]["round"], state["result_rework"]["codes"]), (1, ["test"]))
        self.assertEqual(rcf.changed(self.repo), self.WRITTEN)
        self.assertTrue((self.root / "artifacts" / "result" / "rework" / "withheld" / "tests" / "test_header.py").is_file())
        self.assertIn("Analysis result sent back once: test", self.notices)
        self.assertEqual(self.check(), first)  # recorded: the same answer, and the checkout stays as it is
        self.assertEqual(rcf.changed(self.repo), self.WRITTEN)
        start, brief = self.rework_started()
        self.assertEqual((brief["codes"], brief["in_checkout"], brief["left_out"]), (["test"], self.WRITTEN, []))
        self.assertEqual((self.repo / "tests" / "test_header.py").read_text(encoding="utf-8"), self.READER)
        self.assertEqual(self.gates.analyze_review_start({}), start)  # a resumed round starts the same
        self.write("tests/test_header.py", TEST_SOURCE)
        _, _, gate = self.reviewed()
        self.assertEqual((gate["rewrite"], gate["ask"]), (False, False))
        self.to_check()
        result = self.check()
        self.assertEqual(result["status"], "COMMITTED", result["reason"])
        self.assertEqual(self.state.value["review"]["round"], 2)
        self.assertEqual(self.git("show", "HEAD:tests/test_header.py"), TEST_SOURCE)
        self.assertTrue(self.gates.analyze_review_start({})["done"])
        self.gates.analyze_finish({})
        self.assertEqual(self.gates.analyze_result({})["status"], "COMMITTED")
        self.assertIn("- Rework: round 2 after the result gate refused test",
                      (self.root / "artifacts" / "report.md").read_text(encoding="utf-8"))

    def test_review_start_leaves_the_checkout_alone(self):
        """review-start declares mutates_checkout: false, so Archon fails the run when it changes a file (issue #458)."""
        self.refused_once()
        before = self.gates.gates().snapshot()
        self.rework_started()
        self.assertEqual(self.gates.gates().snapshot(), before)
        self.assertEqual(list(before), self.state.value["review"]["snapshot"])  # what the review read

    def test_a_second_refusal_ends_the_run(self):
        self.refused_once()
        self.rework_started()
        self.reviewed()
        self.to_check()
        self.assertFinal(self.check(), ["test"])
        self.assertEqual(self.gates.analyze_result({})["codes"], "test")

    def test_a_reworked_change_the_new_review_did_not_read_is_refused(self):
        self.refused_once()
        self.rework_started()
        self.write("tests/test_header.py", TEST_SOURCE)
        self.reviewed()
        self.write("docs/header.md", "# Header\n\nThe header block is 16 bytes long [C]. More.\n")
        self.to_check()
        self.assertFinal(self.check(), ["review"])

    def test_a_scope_refusal_leaves_the_outside_file_out_of_the_rework(self):
        self.ready_to_write()
        self.write_result()
        self.write("check.py", "open('ran', 'w')\n")
        self.reviewed()
        self.to_check()
        self.assertEqual(self.check()["status"], "REWORK")
        self.assertEqual(rcf.changed(self.repo), self.WRITTEN)
        _, brief = self.rework_started()
        self.assertEqual((brief["codes"], brief["in_checkout"], brief["left_out"]), (["scope"], self.WRITTEN, ["check.py"]))

    def test_the_rework_input_holds_codes_problem_lines_and_paths_only(self):
        self.refused_once(test=TEST_SOURCE + "# " + self.PLANTED + "\nNAME = 'sample-a.bin'\n")
        _, brief = self.rework_started()
        self.assertEqual((brief["codes"], brief["leaks"]), (["data_name"], [{"file": "tests/test_header.py",
                                                                             "reasons": ["data_name"]}]))
        for name in ("brief.json", "refusal.json"):
            text = (self.root / "artifacts" / "result" / "rework" / name).read_text(encoding="utf-8")
            for matched in (self.PLANTED, "sample-a.bin", "open(", SECRET):
                self.assertNotIn(matched, text, name)
        self.assertNotIn(self.PLANTED, json.dumps(self.state.value["result_rework"]))

    def test_a_refusal_with_a_code_outside_the_fixable_set_ends_the_run_at_once(self):
        def unreviewed():
            self.write_result()
        def rejected():
            self.write_result(test=self.READER)
            self.reviewed({"evidence": [finding()]})
            self.reviewed()
            return {"decision": "reject", "text": ""}
        def binary_and_test():
            self.write_result(test=self.READER)
            (self.repo / "docs" / "blob.bin").write_bytes(b"\0\1")
            self.reviewed()
        def leak_and_test():
            self.write_result(test=self.READER + "# See /home/someone/data\n")
            self.reviewed()
        def empty():
            self.reviewed()
        def found(codes):
            def change():
                self.write_result()
                self.reviewed()
                names, _, _, _ = self.gates.result_changes(self.gates.gates(), "docs/notes.md")
                self.found = (names, ["A problem line"], set(codes), [])
            return change
        cases = {"review": (unreviewed, ["review"]), "owner reject": (rejected, ["review"]),
                 "binary with test": (binary_and_test, ["binary", "test"]),
                 "leak with test": (leak_and_test, ["path", "test"]), "empty": (empty, ["empty"]),
                 "notes": (found({"notes"}), ["notes"]), "generated": (found({"generated", "facts"}), ["facts", "generated"]),
                 "unknown code with test": (found({"test", "invented"}), ["test"])}
        for name, (change, codes) in cases.items():
            with self.subTest(name):
                self.setUp()
                self.found = None
                self.ready_to_write()
                decision = change() or ""
                with patch.object(self.gates, "result_changes", side_effect=lambda *a: self.found) if self.found \
                        else contextlib.nullcontext():
                    self.assertFinal(self.check(decision), codes)
                self.assertNotIn("result_rework", self.state.value)

    def test_the_rework_round_sends_kept_findings_to_the_owner_and_a_resume_grants_no_second_round(self):
        self.ready_to_write()
        self.write_result(test=self.READER)
        self.reviewed({"evidence": [finding()]})
        self.reviewed()
        asked = self.gates.analyze_review_end({})
        self.assertEqual((asked["ask"], asked["check"]), (True, False))
        idle = self.gates.analyze_review_start({})  # the iteration after the owner's wait writes nothing
        self.assertEqual(conforms("review-start", idle), [])
        self.assertEqual((idle["write"], idle["done"], idle["round"]), (False, False, 2))
        self.to_check()
        self.assertEqual(self.check({"decision": "approve", "text": ""})["status"], "REWORK")
        start = self.gates.analyze_review_start({})
        self.assertEqual((start["round"], start["write"], start["consistency"], start["code"]), (3, True, False, False))
        _, _, gate = self.reviewed()  # the earlier finding stays kept: the last round asks the owner
        self.assertEqual((gate["rewrite"], gate["ask"]), (False, True))
        self.assertTrue(self.gates.analyze_review_end({})["ask"])
        self.assertFalse(self.gates.analyze_review_start({})["write"])
        self.to_check()
        self.assertFinal(self.check({"decision": "approve", "text": ""}), ["test"])  # still fixable, but the second
        self.assertEqual(self.gates.analyze_result_check({"decision": ""}), self.state.value["result_check"])

    def test_the_review_gate_ignores_a_failed_step_after_it(self):
        self.ready_to_write()
        self.write_result()
        self.gates.analyze_review_start({})
        self.gates.analyze_review_diff({})
        self.gates.analyze_review_lenses({"route": ""})
        self.gates.analyze_review_findings({lens: {"findings": [], "resolved": []} for lens in analyze.LENSES})
        tail = [{"node_id": node, "state": "failed"} for node in analyze_gates.REVIEW_TAIL]
        with patch.object(rcf, "node_outcomes", return_value=tail):
            self.assertEqual(self.gates.analyze_review_gate({})["rewrite"], False)

    def test_review_end_routes_each_review_outcome(self):
        self.ready_to_write()
        self.write_result()
        self.gates.analyze_review_start({})
        with self.assertRaisesRegex(ValueError, "no result"):
            self.gates.analyze_review_end({})
        self.reviewed({"evidence": [finding()]})
        end = self.gates.analyze_review_end({})
        self.assertEqual((conforms("review-end", end), end["ask"], end["check"]), ([], False, False))  # REWRITE


class NotesDirResultTests(AnalyzeCase):
    REWORK_USED = True
    """analyze.notes_dir: each result adds one new notes file and touches no other file of that folder."""
    EARLIER = "docs/notes/earlier.md"

    def setUp(self):
        super().setUp()
        self.write_policy(notes_path=None, notes_dir="docs/notes")
        self.write(self.EARLIER, "- [C] An earlier finding.\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "notes folder")

    def write_policy(self, **overrides):
        policy = whole_policy(**overrides)
        policy["analyze"] = {k: v for k, v in policy["analyze"].items() if v is not None}
        self.write(".archon/radio-cps-factory.json", json.dumps(policy))

    def settled(self, issue=0):
        self.started()
        self.gates.save("request.json", {"schema_version": 1, "request": "abc", "issue": issue,
                                         "source": "issue" if issue else "message"})
        self.one_loop()
        return self.gates.analyze_settle({})

    def write_result(self, notes_file, notes=None):
        self.write("docs/header.md", "# Header\n\nThe header block is 16 bytes long [C].\n")
        self.write("tests/test_header.py", TEST_SOURCE)
        self.write(notes_file, notes_line() if notes is None else notes)

    def test_the_run_gets_its_own_notes_file_and_commits_it(self):
        for issue, name in ((0, "docs/notes/qba7816bf-abcdef01.md"), (287, "docs/notes/287-abcdef01.md")):
            with self.subTest(issue=issue):
                self.setUp()
                settled = self.settled(issue)
                self.assertEqual(conforms("settle", settled), [])
                self.assertEqual((settled["notes_path"], settled["notes_new"]), (name, True))
                self.write_result(name)
                self.reviewed()
                result = self.gates.analyze_result_check({})
                self.assertEqual(result["status"], "COMMITTED", result["reason"])
                self.assertIn(name, self.git("show", "--name-only", "--format=", "HEAD").splitlines())

    def test_a_result_test_that_names_the_notes_folder_is_refused(self):
        # docs_paths without a fixed folder, and no .md string in the test: only the notes_dir rule can find it.
        self.write_policy(notes_path=None, notes_dir="docs/notes", docs_paths=["**/*.md"])
        self.git("commit", "-qam", "docs anywhere")
        self.write_result(self.settled()["notes_path"])
        self.write("tests/test_header.py", TEST_SOURCE + "\nFOLDER = 'docs/notes'\n")
        self.reviewed()
        result = self.gates.analyze_result_check({})
        self.assertEqual((result["status"], result["commit"]), ("REFUSED", ""))
        self.assertEqual(self.artifact("result-check.json")["codes"], ["test"])

    def test_a_change_to_the_notes_folder_other_than_the_new_file_is_refused(self):
        earlier = self.EARLIER
        cases = {
            "an earlier file edited": (lambda own: self.write(earlier, "- [C] Changed.\n"), ["notes"]),
            "an earlier file deleted": (lambda own: (self.repo / earlier).unlink(), ["notes"]),
            "an earlier file moved out": (lambda own: (self.repo / earlier).rename(self.repo / "docs/moved.md"), ["notes"]),
            "an earlier file moved out, staged": (lambda own: self.git("mv", earlier, "docs/moved.md"), ["notes"]),
            "the new file ignored by git": (lambda own: self.write(".git/info/exclude", own + "\n"), ["notes"]),
            "a second notes file": (lambda own: self.write("docs/notes/second.md", "More.\n"), ["notes"]),
            "a nested file": (lambda own: self.write("docs/notes/sub/x.md", "More.\n"), ["notes"]),
            "no candidate line": (lambda own: self.write(own, "Nothing.\n"), ["facts"]),
            "the line in an earlier file": (lambda own: (self.repo / own).rename(self.repo / earlier), ["facts", "notes"]),
        }
        for name, (change, codes) in cases.items():
            with self.subTest(name):
                self.setUp()
                own = self.settled()["notes_path"]
                self.write_result(own)
                change(own)
                self.reviewed()
                result = self.gates.analyze_result_check({})
                self.assertEqual((result["status"], result["commit"]), ("REFUSED", ""))
                self.assertEqual(self.artifact("result-check.json")["codes"], codes)
                self.assertNotIn(LOCATION, result["reason"])
                self.assertEqual(rcf.changed(self.repo), [])
                self.assertEqual((self.repo / earlier).read_text(encoding="utf-8"), "- [C] An earlier finding.\n")


class SessionTests(AnalyzeCase):
    """Loop 1 leaves a question open and plans a batch; the owner answers; loop 2 runs the session with rcf-bench's
    gates and takes the outputs into the data folder."""
    inputs: list[str] = []
    first_steps: list[dict] = []  # command steps before the batch of planned()

    def setUp(self):
        super().setUp()
        self.stub = SshStub()
        self.stub.__enter__()
        self.addCleanup(self.stub.__exit__, None, None, None)
        self.jobs = Path(self.stub.path("jobs"))
        self.jobs.mkdir(exist_ok=True)
        self.env.update({"FACTORY_BENCH_HOST": self.stub.alias, "FACTORY_BENCH_JOBS": str(self.jobs)})
        self.write(".archon/radio-cps-factory.json", json.dumps({**whole_policy(bench=True), "bench": bench_policy()}))
        self.git("commit", "-qam", "bench")
        self.gates = self.make()

    def planned(self, status="PASS"):
        self.started()
        files = self.files()
        self.gates.analyze_loop_start({"decision": ""})
        self.gates.analyze_session_end({})
        verified = self.gates.analyze_verify(self.lanes(static={"hypotheses": [bench_work(files)]}))
        self.assertEqual((verified["open"], verified["plan"]), (1, True))
        started = self.gates.analyze_plan_start({})
        self.assertEqual(conforms("plan-start", started), [])
        self.assertTrue(started["plan"])
        self.assertEqual(json.loads(started["commands"])[0]["id"], "mark")
        plan = {"summary": "Read the radio.", "steps": [
            *self.first_steps,
            {"kind": "command", "id": "mark", "params": {"name": "before-1"}, "phase": "before"},
            {"kind": "vm", "program": "none", "text": "Read the radio and save the image.", "outputs": ["read-1.img"],
             "inputs": self.inputs},
            {"kind": "command", "id": "mark", "params": {"name": "after-1"}, "phase": "after"}]}
        checked = self.gates.analyze_plan_check({"report": json.dumps(plan)})
        self.assertEqual(checked["status"], "PASS", checked["problems"])
        result = self.gates.analyze_plan_result({})
        self.assertEqual((result["status"], result["continue"]), (status, status == "PASS"))
        if status == "PASS":
            batch = (self.gates.artifacts / "loops" / "1" / "bench" / "batch.txt").read_text(encoding="utf-8")
            self.assertIn("argv: " + TOUCH + " before-1", batch)
            # The ask names the batch by its path in the run's artifacts, and says what a rejection does here.
            self.assertTrue(result["ask"].endswith(" Full detail: run artifact loops/1/bench/batch.txt"), result["ask"])
            self.assertIn("Reject to end the loops; the run goes to its result with what is confirmed.", result["ask"])
            self.assertNotIn("Reject to stop the run", result["ask"])
        return result

    def test_a_session_takes_a_data_file_of_the_manifest_as_an_input(self):
        self.inputs = ["sub/sample-b.bin"]
        self.planned()
        self.next_loop()
        self.assertEqual((self.job_dir() / "in" / "sample-b.bin").read_bytes(), b"other")

    def test_a_session_runs_its_checkout_at_the_sessions_commit(self):
        command = {"id": "notes", "argv": ["git", "-C", "{checkout}", "rev-parse", "HEAD"], "timeout_seconds": 30}
        self.write(".archon/radio-cps-factory.json", json.dumps({
            **whole_policy(bench=True), "target_remote": "upstream",
            "bench": bench_policy(commands=bench_policy()["commands"] + [command], checkouts_env="FACTORY_BENCH_CHECKOUTS")}))
        self.git("commit", "-qam", "checkout")
        self.git("remote", "add", "upstream", "https://example.invalid/group/notes.git")
        checkouts = Path(self.stub.path("checkouts"))
        self.env["FACTORY_BENCH_CHECKOUTS"] = str(checkouts)
        self.first_steps = [{"kind": "command", "id": "notes", "params": {}, "phase": "before"}]
        self.planned()
        self.assertEqual(self.next_loop()["steps_run"], 2)
        # The same clone as a radio check of rcf-deliver with this policy.
        self.assertEqual([p.name for p in checkouts.iterdir()],
                         [rcf.bench_checkout_name(self.repo, {"target_remote": "upstream"})])
        log = self.gates.artifacts / "loops" / "1" / "bench" / "commands" / "1-notes.log"
        self.assertIn(rcf.git(self.repo, "rev-parse", "HEAD"), log.read_text(encoding="utf-8"))

    def next_loop(self, decision="approve"):
        answer = {"decision": decision, "text": ""}
        with patch.object(bench_gates.BenchGates, "run_record", return_value=record(decision)):
            start = self.gates.analyze_loop_start({"decision": json.dumps(answer)})
            self.assertEqual((start["loop"], start["session"], start["vm_start"]), (2, True, False))
            return self.gates.analyze_dispatch({"decision": answer})

    def job_dir(self):
        return self.jobs / (RUN_ID[:8] + "-1")

    def vm_agent_done(self):
        folder = self.job_dir()
        content = b"image " + SECRET.encode()
        (folder / "out").mkdir()
        (folder / "out" / "read-1.img").write_bytes(content)
        (folder / "CLAIMED").write_text("vm-agent\n", encoding="utf-8")
        (folder / "RESULT.json").write_text(json.dumps({"schema_version": 1, "job_id": RUN_ID[:8] + "-1", "notes": "",
            "files": [{"name": "read-1.img", "sha256": hashlib.sha256(content).hexdigest(), "bytes": len(content)}]}),
            encoding="utf-8")
        (folder / "RESULTS.md").write_text("Read.\nDONE\n", encoding="utf-8")

    def test_bench_work_is_selected_within_the_question_limit_and_plans_a_session(self):
        self.write(".archon/radio-cps-factory.json",
                   json.dumps({**whole_policy(bench=True, max_open_questions=1), "bench": bench_policy()}))
        self.git("commit", "-qam", "one question")
        self.started()
        files = self.files()
        change = {**hypothesis(files, subject="Mode", grade="?", value=""),
                  "observation": {"kind": "bench_change", "text": "Change the mode and read again."}}
        _, _, verified, _ = self.one_loop(static={"hypotheses": [hypothesis(files, subject="Tail", grade="E"), change]})
        self.assertTrue(verified["plan"])
        self.assertEqual([q["subject"] for q in self.artifact("loops/1/open-questions.json")["questions"]], ["Mode"])

    def test_without_bench_work_no_session_is_planned_and_the_reason_says_so(self):
        self.started()
        files = self.files()
        _, _, verified, planned = self.one_loop(static={"hypotheses": [hypothesis(files, grade="E")]})
        self.assertEqual((verified["open"], verified["plan"]), (1, False))
        self.assertEqual((planned["status"], planned["continue"]), ("NONE", False))
        self.assertIn("bench work", planned["reason"])

    def test_a_vm_plan_without_the_job_key_ends_the_loops_with_the_keys_reason(self):
        del self.env[bench_gates.bench.JOB_KEY_ENV]
        planned = self.planned("STOPPED")
        self.assertIn(bench_gates.bench.JOB_KEY_ENV, planned["reason"])
        self.assertIn(bench_gates.bench.JOB_KEY_ENV, self.gates.analyze_settle({})["reason"])

    def test_an_approved_session_runs_with_the_bench_gates_and_feeds_the_next_loop(self):
        self.planned()
        dispatched = self.next_loop()
        self.assertEqual(conforms("dispatch", dispatched), [])
        self.assertEqual((dispatched["approved"], dispatched["job_id"]), (True, RUN_ID[:8] + "-1"))
        owner = json.loads((self.jobs / ".lock" / "owner.json").read_text(encoding="utf-8"))
        self.assertEqual((owner["run_id"], owner["purpose"]), (RUN_ID, "batch"))
        first = self.gates.analyze_vm_check({})
        self.assertEqual((first["state"], first["waiting"]), ("waiting", True))
        self.assertEqual(self.slept, [])  # the first check does not wait
        self.vm_agent_done()
        second = self.gates.analyze_vm_check({})
        self.assertEqual(conforms("vm-check", second), [])
        self.assertEqual((second["state"], second["waiting"]), ("done", False))
        self.assertEqual(self.slept, [60.0])  # it waited until the next check was due
        collected = self.gates.analyze_collect({})
        self.assertEqual((collected["status"], collected["outputs"]), ("DONE", 1))
        end = self.gates.analyze_session_end({})
        self.assertEqual((end["session"], end["analyse"], end["outputs"], end["files"]), ("DONE", True, 1, 3))
        taken = self.data / ("bench-" + RUN_ID[:8] + "-1") / "read-1.img"
        self.assertTrue(taken.is_file())
        self.assertIn("bench-" + RUN_ID[:8] + "-1/read-1.img", self.files())
        self.assertFalse(self.job_dir().exists())
        self.assertFalse((self.jobs / ".lock").exists())
        self.assertTrue(Path(self.stub.path("after-1")).exists())
        self.assertTrue((self.repo / rcf.AGENT_SETTINGS).exists())  # the run owns its denials
        files = self.files()
        verified = self.gates.analyze_verify(self.lanes(compare={"hypotheses": [
            hypothesis(files, name="bench-" + RUN_ID[:8] + "-1/read-1.img")]}))
        self.assertEqual((verified["loop"], verified["candidates"], verified["open"]), (2, 1, 0))
        self.assertEqual(self.gates.analyze_plan_result({})["continue"], False)
        outputs = json.dumps([dispatched, first, second, collected, end, verified]) + "".join(self.notices)
        self.assertNotIn(SECRET, outputs)

    def test_a_rejected_session_ends_the_loops_and_keeps_the_denials(self):
        self.planned()
        before = len(self.stub.calls())
        dispatched = self.next_loop("reject")
        self.assertFalse(dispatched["approved"])
        self.assertEqual(len(self.stub.calls()), before)
        self.assertTrue((self.repo / rcf.AGENT_SETTINGS).exists())
        end = self.gates.analyze_session_end({})
        self.assertEqual((end["session"], end["analyse"]), ("REJECTED", False))
        planned = self.gates.analyze_plan_result({})
        self.assertEqual((planned["status"], planned["continue"]), ("NONE", False))
        self.assertIn("rejected", planned["reason"])
        self.assertIn("rejected", self.gates.analyze_settle({})["reason"])
        # Loop 1 was analysed, so the run ends OPEN although loop 2 was not.
        final = self.gates.analyze_result({})
        self.assertEqual((final["ok"], final["status"]), (True, "OPEN"))

    def test_a_failed_session_ends_the_loops(self):
        self.planned()
        self.next_loop()
        (self.job_dir() / "FAILED").write_text("The software did not start.\n", encoding="utf-8")
        self.assertEqual(self.gates.analyze_vm_check({})["state"], "failed")
        self.assertEqual(self.gates.analyze_collect({})["status"], "FAILED")
        end = self.gates.analyze_session_end({})
        self.assertEqual((end["session"], end["analyse"], end["outputs"]), ("FAILED", False, 0))
        self.assertFalse((self.jobs / ".lock").exists())
        self.assertFalse((self.data / ("bench-" + RUN_ID[:8] + "-1")).exists())

    def test_a_repeated_loop_does_not_run_its_session_again(self):
        self.planned()
        self.next_loop()
        self.vm_agent_done()
        self.gates.analyze_vm_check({})
        self.gates.analyze_collect({})
        end = self.gates.analyze_session_end({})
        self.assertEqual(end["outputs"], 1)
        with self.outcomes("static", iteration=2):
            self.assertEqual(self.gates.analyze_plan_result({})["continue"], False)
        calls = len(self.stub.calls())
        start = self.gates.analyze_loop_start({"decision": ""})
        self.assertEqual(conforms("loop-start", start), [])
        self.assertEqual((start["loop"], start["session"], start["vm_start"]), (2, False, False))
        self.assertEqual(self.gates.analyze_session_end({}), end)
        self.assertEqual(len(self.stub.calls()), calls)
        files = self.files()
        verified = self.gates.analyze_verify(self.lanes(compare={"hypotheses": [
            hypothesis(files, name="bench-" + RUN_ID[:8] + "-1/read-1.img")]}))
        self.assertEqual((verified["loop"], verified["candidates"]), (2, 1))

    def test_the_answer_must_match_archons_record_of_the_loops_approve_node(self):
        self.planned()
        answer = {"decision": "approve", "text": ""}
        self.gates.analyze_loop_start({"decision": answer})
        for found in (record("reject"), record(step="approve"), {"events": []}):
            with self.subTest(found=found), patch.object(bench_gates.BenchGates, "run_record", return_value=found):
                with self.assertRaises(ValueError):
                    self.gates.analyze_dispatch({"decision": answer})
        self.assertFalse((self.jobs / ".lock").exists())

    def test_finish_ends_an_open_session_and_releases_the_lock(self):
        self.planned()
        self.next_loop()
        self.assertTrue((self.jobs / ".lock").exists())
        self.gates.analyze_finish({})
        self.assertFalse((self.jobs / ".lock").exists())
        self.assertFalse(self.job_dir().exists())
        self.assertTrue(Path(self.stub.path("after-1")).exists())

    def test_finish_and_result_name_the_job_folder_of_a_session_that_was_not_copied(self):
        self.planned()
        self.next_loop()
        self.vm_agent_done()
        (self.job_dir() / "out" / "link").symlink_to("read-1.img")  # the copy refuses links
        with self.assertRaises(ValueError) as finish:
            self.gates.analyze_finish({})
        with patch.object(rcf, "failed_nodes", return_value=[{"node_id": "loops", "error": "boom"}]), \
                self.assertRaises(ValueError) as result:
            self.gates.analyze_result({})
        for caught in (finish, result):
            self.assertIn("Job folder " + RUN_ID[:8] + "-1 on the bench host was kept", str(caught.exception))
            self.assertNotIn(str(self.jobs), str(caught.exception))
            self.assertNotIn("read-1.img", str(caught.exception))
        self.assertTrue((self.job_dir() / "out" / "read-1.img").is_file())


_bench_tests = importlib.util.spec_from_file_location("bench_tests_for_analyze", HERE / "test_bench_gates.py")
bench_tests = importlib.util.module_from_spec(_bench_tests)
_bench_tests.loader.exec_module(bench_tests)


class SessionVmStartTests(AnalyzeCase):
    """A session whose policy has a command agent and a GUI agent and a stopped VM (a fake virsh and guest agent):
    the embedded vm-start starts the VM and only the task of the agent the plan names, its real result passes the
    node's output_format, and the session runs to the collected file. A host-only batch starts no VM."""
    job_dir = SessionTests.job_dir
    vm_agent_done = SessionTests.vm_agent_done

    def setUp(self):
        super().setUp()
        self.stub = SshStub()
        self.stub.__enter__()
        self.addCleanup(self.stub.__exit__, None, None, None)
        self.jobs = Path(self.stub.path("jobs"))
        self.jobs.mkdir(exist_ok=True)
        self.env.update({"FACTORY_BENCH_HOST": self.stub.alias, "FACTORY_BENCH_JOBS": str(self.jobs)})
        self.write(".archon/radio-cps-factory.json", json.dumps({**whole_policy(bench=True), "bench": bench_policy(
            vm_env="FACTORY_BENCH_VM", agent_start_seconds=60,
            agents=[{"id": "cli", "task": "Task CLI"}, {"id": "gui", "task": "Task GUI"}])}))
        self.git("commit", "-qam", "two agents")
        self.env["FACTORY_BENCH_VM"] = "bench-vm"
        tools = self.root / "virsh-bin"
        tools.mkdir()
        (tools / "virsh").write_text(bench_tests.FAKE_VIRSH.format(python=sys.executable), encoding="utf-8")
        (tools / "virsh").chmod(0o755)
        self.scenario = self.root / "scenario.json"
        self.scenario.write_text(json.dumps({"domain": "shut off", "task": dict(bench_tests.TASK_OK),
                                             "starts_task": True}), encoding="utf-8")
        patcher = patch.dict(os.environ, {"PATH": str(tools) + os.pathsep + os.environ["PATH"],
                                          "VIRSH_SCENARIO": str(self.scenario)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.gates = self.make()

    def plan_batch(self, steps):
        self.started()
        files = self.files()
        self.gates.analyze_loop_start({"decision": ""})
        self.gates.analyze_session_end({})
        verified = self.gates.analyze_verify(self.lanes(static={"hypotheses": [bench_work(files)]}))
        self.assertEqual((verified["open"], verified["plan"]), (1, True))
        self.gates.analyze_plan_start({})
        checked = self.gates.analyze_plan_check({"report": json.dumps({"summary": "Read the radio.", "steps": steps})})
        self.assertEqual(checked["status"], "PASS", checked["problems"])
        self.assertEqual(self.gates.analyze_plan_result({})["continue"], True)

    def virsh_calls(self):
        log = Path(str(self.scenario) + ".log")
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []

    def task_names(self):
        names = []
        for call in self.virsh_calls():
            if call["args"][0] == "qemu-agent-command":
                command = json.loads(call["args"][2])
                if command["execute"] == "guest-exec":
                    script = command["arguments"]["arg"][-1]
                    names += [n for n in ("Task CLI", "Task GUI") if "'" + n + "'" in script]
        return names

    def test_vm_start_starts_only_the_gui_agent_and_its_result_fits_the_node(self):
        self.plan_batch([{"kind": "vm", "program": "none", "text": "Read the radio and save the image.", "outputs": ["read-1.img"],
                          "agent": "gui"}])
        answer = {"decision": "approve", "text": ""}
        with patch.object(bench_gates.BenchGates, "run_record", return_value=record()):
            start = self.gates.analyze_loop_start({"decision": json.dumps(answer)})
            self.assertEqual((start["loop"], start["session"], start["vm_start"]), (2, True, True))
            started = self.gates.analyze_vm_start({"decision": answer})
            self.assertEqual(conforms("vm-start", started), [])
            self.assertEqual((started["agent"], started["vm_started"], started["agent_started"]), ("gui", True, True))
            self.assertEqual(set(self.task_names()), {"Task GUI"})
            self.assertEqual(json.loads(self.scenario.read_text(encoding="utf-8"))["domain"], "running")
            dispatched = self.gates.analyze_dispatch({"decision": answer})
        self.assertEqual(conforms("dispatch", dispatched), [])
        self.assertEqual((dispatched["approved"], dispatched["job_id"]), (True, RUN_ID[:8] + "-1"))
        job = json.loads((self.job_dir() / "JOB.json").read_text(encoding="utf-8"))
        self.assertEqual(job["agent"], "gui")
        self.vm_agent_done()
        self.assertEqual(self.gates.analyze_vm_check({})["state"], "done")
        collected = self.gates.analyze_collect({})
        self.assertEqual((collected["status"], collected["outputs"]), ("DONE", 1))
        self.gates.analyze_session_end({})
        taken = self.data / ("bench-" + RUN_ID[:8] + "-1") / "read-1.img"
        self.assertEqual(hashlib.sha256(taken.read_bytes()).hexdigest(),
                         hashlib.sha256(b"image " + SECRET.encode()).hexdigest())

    def test_a_host_only_batch_starts_no_vm(self):
        self.plan_batch([{"kind": "command", "id": "mark", "params": {"name": "host-1"}, "phase": "before"}])
        answer = {"decision": "approve", "text": ""}
        with patch.object(bench_gates.BenchGates, "run_record", return_value=record()):
            start = self.gates.analyze_loop_start({"decision": json.dumps(answer)})
            self.assertEqual((start["session"], start["vm_start"]), (True, False))
            dispatched = self.gates.analyze_dispatch({"decision": answer})
        self.assertTrue(dispatched["approved"])
        self.assertTrue(Path(self.stub.path("host-1")).exists())
        kinds = [c["args"][0] for c in self.virsh_calls()]
        self.assertNotIn("start", kinds)  # the VM stays as it was
        self.assertNotIn("qemu-agent-command", kinds)  # no agent task read or started
        self.assertEqual(json.loads(self.scenario.read_text(encoding="utf-8"))["domain"], "shut off")


class EmbeddedBenchTests(unittest.TestCase):
    """The parameters that let rcf-analyze run rcf-bench's gates; their defaults keep rcf-bench as it is."""
    def test_parameters_are_checked(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            make = lambda **kw: bench_gates.BenchGates(cwd=repo, artifacts=Path(temp) / "a", run_id=RUN_ID,  # noqa: E731
                                                       state=MemoryState(), **kw)
            default = make()
            self.assertEqual((default.approve_node, default.job_number, default.embedded), ("approve", 1, False))
            self.assertEqual(make(approve_node="loops.approve", job_number=3).job_number, 3)
            for bad in ({"approve_node": "Loops approve"}, {"approve_node": ""}, {"job_number": 0}, {"job_number": "2"}):
                with self.subTest(bad), self.assertRaises(ValueError):
                    make(**bad)


if __name__ == "__main__":
    unittest.main()
