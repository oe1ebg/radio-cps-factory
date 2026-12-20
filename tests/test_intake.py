"""Intake gate (issue #232, docs/intake.md): the request from the run's message or from one labelled issue.
gh is a fake script on PATH; titles and bodies are invented."""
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
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / ".shared"))
import intake  # noqa: E402
import rcf  # noqa: E402

# App settings that turn on App mode (invented values); the test bases pop the machine's own.
APP_MODE = {rcf.APP_ID_ENV: "123", rcf.APP_KEY_ENVS[0]: "invented-key"}
import test_rcf_contracts as contracts  # noqa: E402  (the module: discovery would run its classes again)
import test_rcf as contracts_rcf  # noqa: E402  (the module: its Repo fixture)

FAKE_GH = """#!{python} -I
import json, os, sys
with open(os.environ["GH_LOG"], "a", encoding="utf-8") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:3] == ["issue", "comment"]:
    # The body comes on standard input; the log of bodies also records the folder gh ran in.
    with open(os.environ["GH_BODIES"], "a", encoding="utf-8") as f:
        f.write(json.dumps({{"cwd": os.getcwd(), "body": sys.stdin.read()}}) + "\\n")
if os.environ.get("GH_FAIL"):
    sys.stderr.write("gh: not found\\n")
    sys.exit(1)
if sys.argv[1] == "api":
    sys.stdout.write(os.environ["GH_PERMISSION"] if sys.argv[2].startswith("repos/") else os.environ["GH_GRAPHQL"])
else:
    sys.stdout.write(os.environ["GH_ANSWER"])
"""


def issue(number=7, title="Capture the channel table", body="Read the table and report the offsets.", state="OPEN",
          labels=("factory:bench",)):
    return {"number": number, "title": title, "body": body, "state": state, "url": "https://example.invalid/i/" + str(number),
            "labels": [{"name": n} for n in labels]}


def history(label="factory:bench", labeled="2026-01-02T00:00:00Z", edited=None, actor="some-owner", number=7, extra=()):
    """The GraphQL answer: the issue's last body edit and its label and rename events."""
    events = [{"__typename": "LabeledEvent", "createdAt": labeled, "label": {"name": label}, "actor": {"login": actor}}] if labeled else []
    return {"data": {"repository": {"issue": {"number": number, "lastEditedAt": edited,
                                              "timelineItems": {"nodes": [*events, *extra]}}}}}


class IntakeCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="rcf-intake-test-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        (self.root / "bin").mkdir()
        gh = self.root / "bin" / "gh"
        gh.write_text(FAKE_GH.format(python=sys.executable), encoding="utf-8")
        gh.chmod(0o755)
        self.log = self.root / "gh.log"
        self.bodies = self.root / "bodies.log"
        env = patch.dict(os.environ, {"PATH": str(self.root / "bin") + os.pathsep + os.environ["PATH"],
                                      "GH_LOG": str(self.log), "GH_BODIES": str(self.bodies), "GH_ANSWER": "", "GH_GRAPHQL": json.dumps(history()), "GH_PERMISSION": json.dumps({"permission": "write"}),
                                      "FACTORY_GH_TOKEN": ""})
        env.start()
        self.addCleanup(env.stop)
        for name in ("GH_FAIL", rcf.APP_ID_ENV, *rcf.APP_KEY_ENVS):
            os.environ.pop(name, None)

    def answer(self, value, raw=False):
        os.environ["GH_ANSWER"] = value if raw else json.dumps(value)

    def graphql(self, value, raw=False):
        os.environ["GH_GRAPHQL"] = value if raw else json.dumps(value)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def posted(self):
        return [json.loads(line) for line in self.bodies.read_text().splitlines()] if self.bodies.exists() else []

    def get(self, data, workflow="bench"):
        return intake.request(data, workflow, self.root)

    def refused(self, code, data, workflow="bench"):
        with self.assertRaisesRegex(ValueError, r"Intake refused \(" + code + r"\)") as caught:
            self.get(data, workflow)
        return str(caught.exception)


class GateTests(IntakeCase):
    def test_an_open_issue_with_the_label_becomes_the_request(self):
        self.answer(issue())
        got = self.get({"issue": 7, "message": "ignored"})
        self.assertEqual(got, {"request": "# Capture the channel table\n\nRead the table and report the offsets.",
                               "issue": 7, "source": "issue",
                               "label_actor": "some-owner", "labeled_at": "2026-01-02T00:00:00Z"})
        calls = self.calls()
        self.assertEqual(calls[0], ["issue", "view", "7", "--json", intake.FIELDS])
        self.assertEqual((len(calls), calls[1][:2], "owner={owner}" in calls[1], "repo={repo}" in calls[1]), (3, ["api", "graphql"], True, True))
        self.assertEqual(calls[2], ["api", "repos/{owner}/{repo}/collaborators/some-owner/permission"])

    def test_the_issue_input_may_be_text_and_each_workflow_has_its_own_label(self):
        self.answer(issue(labels=("factory:analyze",)))
        self.graphql(history(label="factory:analyze"))
        self.assertEqual(self.get({"issue": "7"}, "analyze")["issue"], 7)
        self.refused("label_missing", {"issue": "7"}, "bench")  # the analyze label does not start a bench run

    def test_without_an_issue_the_message_is_the_request_and_gh_is_not_called(self):
        for data in ({"message": "Read the table."}, {"message": "Read the table.", "issue": ""}, {"message": "Read the table.", "issue": None}):
            self.assertEqual(self.get(data), {"request": "Read the table.", "issue": 0, "source": "message", "label_actor": "", "labeled_at": ""})
        self.assertEqual(self.get({}), {"request": "", "issue": 0, "source": "message", "label_actor": "", "labeled_at": ""})
        self.assertEqual(self.calls(), [])

    def test_a_bad_issue_number_is_refused_before_gh_runs(self):
        for value in ("abc", "0", "-3", "007", "1.5", "7 ", "7;ls", 0, -1, 1.5, True, [7], {"n": 7}, "1e3", 10 ** 12):
            self.refused("issue_invalid", {"issue": value})
        self.assertEqual(self.calls(), [])

    def test_gh_failure_or_an_invalid_answer_fails_closed(self):
        os.environ["GH_FAIL"] = "1"
        self.refused("issue_unreadable", {"issue": 7})
        os.environ.pop("GH_FAIL")
        for raw in ("", "not json", "[]", "null"):
            self.answer(raw, raw=True)
            self.refused("issue_unreadable", {"issue": 7})
        for broken in (issue(number=8), {**issue(), "state": None}, {**issue(), "title": 5}, {**issue(), "body": None},
                       {**issue(), "labels": "factory:bench"}, {**issue(), "labels": [{"id": 1}]}):
            self.answer(broken)
            self.refused("issue_unreadable", {"issue": 7})  # also an answer for another issue number

    def test_a_closed_issue_is_refused(self):
        self.answer(issue(state="CLOSED"))
        self.refused("issue_not_open", {"issue": 7})

    def test_an_issue_without_the_label_is_refused(self):
        for labels in ((), ("factory:bench-ish",), ("Factory:Bench",), ("bug",)):
            self.answer(issue(labels=labels))
            self.refused("label_missing", {"issue": 7})

    def test_an_empty_title_or_body_is_refused(self):
        for changes in ({"title": ""}, {"title": "  \n"}, {"body": ""}, {"body": " \n\t "}):
            self.answer({**issue(), **changes})
            self.refused("issue_empty", {"issue": 7})

    def test_the_body_limit_is_exact(self):
        self.answer(issue(body="x" * intake.BODY_LIMIT))
        self.assertEqual(len(self.get({"issue": 7})["request"]), len("# Capture the channel table\n\n") + intake.BODY_LIMIT)
        self.answer(issue(body="x" * (intake.BODY_LIMIT + 1)))
        self.refused("issue_too_long", {"issue": 7})
        self.answer(issue(title="t" * (intake.TITLE_LIMIT + 1)))
        self.refused("issue_too_long", {"issue": 7})

    def test_a_refusal_never_holds_the_issue_text(self):
        secret = "INVENTED-ISSUE-TEXT"
        for changes in ({"state": "CLOSED"}, {"labels": []}, {"body": secret * 3000}):
            self.answer(issue(title=secret, **{"body": secret, **changes}))
            self.assertNotIn(secret, self.refused({"state": "issue_not_open", "labels": "label_missing", "body": "issue_too_long"}[next(iter(changes))], {"issue": 7}))


RENAME = {"__typename": "RenamedTitleEvent", "createdAt": "2026-01-01T12:00:00Z"}


class ApprovalTests(IntakeCase):
    """The label approves the text as it was when the owner added it (docs/intake.md)."""
    def setUp(self):
        super().setUp()
        self.answer(issue())

    def test_only_an_account_with_write_access_orders(self):
        for permission in ("admin", "write"):
            os.environ["GH_PERMISSION"] = json.dumps({"permission": permission})
            self.assertEqual(self.get({"issue": 7})["issue"], 7)
        for permission in ("read", "triage", "none"):
            os.environ["GH_PERMISSION"] = json.dumps({"permission": permission})
            self.refused("label_actor_not_writer", {"issue": 7})

    def test_an_unreadable_permission_or_a_strange_login_refuses(self):
        for raw in ("not json", json.dumps({"other": 1}), json.dumps([])):
            os.environ["GH_PERMISSION"] = raw
            self.refused("issue_unreadable", {"issue": 7})
        os.environ["GH_PERMISSION"] = json.dumps({"permission": "write"})
        self.graphql(history(actor="bad/login"))
        self.refused("issue_unreadable", {"issue": 7})
        self.assertFalse([c for c in self.calls() if "bad/login" in " ".join(c)])
        self.graphql(history(actor="some-app[bot]"))
        self.refused("label_actor_not_writer", {"issue": 7})
        self.assertFalse([c for c in self.calls() if "some-app[bot]" in " ".join(c)])

    def test_edits_and_renames_before_the_label_pass_and_the_newest_label_event_counts(self):
        self.graphql(history(edited="2026-01-01T23:59:59Z", extra=[RENAME]))
        self.assertEqual(self.get({"issue": 7})["labeled_at"], "2026-01-02T00:00:00Z")
        older = {"__typename": "LabeledEvent", "createdAt": "2025-12-01T00:00:00Z", "label": {"name": "factory:bench"}, "actor": {"login": "other"}}
        other = {"__typename": "LabeledEvent", "createdAt": "2026-03-01T00:00:00Z", "label": {"name": "factory:analyze"}, "actor": {"login": "third"}}
        self.graphql(history(extra=[older, other]))
        got = self.get({"issue": 7})
        self.assertEqual((got["label_actor"], got["labeled_at"]), ("some-owner", "2026-01-02T00:00:00Z"))
        # The label was removed and added again later by someone else: the later add approves, and an edit between refuses.
        later = {"__typename": "LabeledEvent", "createdAt": "2026-01-05T00:00:00Z", "label": {"name": "factory:bench"}, "actor": {"login": "second"}}
        self.graphql(history(extra=[later], edited="2026-01-03T00:00:00Z"))
        self.assertEqual(self.get({"issue": 7})["label_actor"], "second")

    def test_a_body_edit_after_the_label_is_refused(self):
        for edited in ("2026-01-02T00:00:01Z", "2026-01-02T00:00:00Z"):  # a tie is a doubt: refused
            self.graphql(history(edited=edited))
            self.refused("issue_edited_after_label", {"issue": 7})

    def test_a_rename_after_the_label_is_refused(self):
        for at in ("2026-01-02T00:00:01Z", "2026-01-02T00:00:00Z"):
            self.graphql(history(extra=[{**RENAME, "createdAt": at}]))
            self.refused("issue_renamed_after_label", {"issue": 7})

    def test_no_event_for_the_workflows_label_is_refused(self):
        self.graphql(history(labeled=None))
        self.refused("label_event_missing", {"issue": 7})
        self.graphql(history(label="factory:analyze"))  # another label's event does not approve this workflow
        self.refused("label_event_missing", {"issue": 7})

    def test_any_malformed_answer_fails_closed(self):
        os.environ["GH_FAIL"] = "1"
        self.refused("issue_unreadable", {"issue": 7})
        os.environ.pop("GH_FAIL")
        for raw in ("", "not json", "[]", "null", "{}", '{"data": null}', '{"data": {"repository": null}}',
                    '{"errors": [{"message": "x"}]}'):
            self.graphql(raw, raw=True)
            self.refused("issue_unreadable", {"issue": 7})
        good = history()
        node = good["data"]["repository"]["issue"]
        broken = [
            history(number=8),
            history(edited="yesterday"), history(edited=5), history(edited="2026-01-02"), history(labeled="2026-13-45T00:00:00Z"),
            history(labeled="not a time"), history(labeled=5), history(actor=None), history(actor=""),
            history(extra=[{"__typename": "Surprise", "createdAt": "2026-01-01T00:00:00Z"}]),
            history(extra=["text"]), history(extra=[{**RENAME, "createdAt": None}]),
            history(extra=[{"__typename": "LabeledEvent", "createdAt": "2026-01-01T00:00:00Z", "label": None, "actor": {"login": "x"}}]),
            {"data": {"repository": {"issue": {k: v for k, v in node.items() if k != "lastEditedAt"}}}},
            {"data": {"repository": {"issue": {**node, "timelineItems": {"nodes": "x"}}}}},
        ]
        for value in broken:
            self.graphql(value)
            self.refused("issue_unreadable", {"issue": 7})

    def test_the_history_is_not_read_when_an_earlier_check_refuses(self):
        self.answer(issue(state="CLOSED"))
        self.refused("issue_not_open", {"issue": 7})
        self.assertEqual([c[:1] for c in self.calls()], [["issue"]])


class RoutingTests(unittest.TestCase):
    """The request reaches every agent through the request node's output, never through $ARGUMENTS."""
    PACKS = {"bench": ("rcf-bench", "bench_request", "factory:bench"), "analyze": ("rcf-analyze", "analyze_request", "factory:analyze")}

    def doc(self, name):
        return contracts.load(ROOT / name / (name + ".yaml"))

    def test_the_labels_are_the_documented_constants(self):
        self.assertEqual(intake.LABELS, {"deliver": "factory:deliver", "bench": "factory:bench", "analyze": "factory:analyze"})

    def test_each_workflow_declares_the_optional_input_and_a_request_node_before_the_agents(self):
        for key, (name, action, label) in self.PACKS.items():
            doc = self.doc(name)
            self.assertEqual(doc["inputs"]["issue"]["default"], "")
            self.assertIn(label, doc["inputs"]["issue"]["description"])
            top = {n["id"]: n for n in doc["nodes"]}
            request = top["request"]
            self.assertEqual((request["script"], request["depends_on"]), ("request", ["denials"]))
            self.assertNotIn("with", request)  # the input arrives as INPUTS_ISSUE, the message as ARGUMENTS
            self.assertIn("request", request["output_format"]["properties"])
            first = top["planning" if key == "bench" else "survey"]
            self.assertIn("request", first["depends_on"])
            script = (ROOT / name / "scripts" / "request.ts").read_text(encoding="utf-8")
            self.assertIn('run("' + action + '", { message: process.env.ARGUMENTS ?? "" })', script)
            self.assertIn(action, ACTIONS[key]())

    def test_prompts_read_the_request_node_and_not_the_message(self):
        for name in ("rcf-deliver", "rcf-bench", "rcf-analyze"):
            for command in (ROOT / name / "commands").glob("*.md"):
                text = command.read_text(encoding="utf-8")
                self.assertNotIn("$ARGUMENTS", text, command.name)
                self.assertIn("$request.output.request", text) if "word for word" in text else None

    def test_the_pack_declares_one_label_binding_per_workflow(self):
        text = (ROOT / ".pack" / "pack.yaml").read_text(encoding="utf-8")
        manifest = json.loads((ROOT / "archon-plugin.json").read_text(encoding="utf-8"))["entrypoints"]
        labelled = (("rcf-deliver", "factory:deliver"), ("rcf-bench", "factory:bench"), ("rcf-analyze", "factory:analyze"),
                    ("rcf-triage", "factory:triage"))
        for name, label in labelled:
            self.assertIn("workflow: " + name + "\n", text)
            self.assertIn(name, manifest)  # pack bindings refuse a workflow that no entrypoint names
            self.assertIn('{ field: label.name, equals: "' + label + '" }', text)
        # One label binding per workflow, and the three run-ended bindings of rcf-triage (tests/test_triage.py), and
        # the item title's two label bindings (test_the_item_title_bindings_...).
        self.assertEqual(text.count("kind: label.changed"), 6)
        self.assertEqual(text.count("actions: [added]"), 6)
        self.assertEqual(text.count("{ field: subject.kind, equals: issue }"), 5)
        self.assertEqual(text.count("item: { field: subject.number, prefix: issue- }"), 5)
        self.assertEqual(text.count("issue: { event: subject.number }"), 4)
        self.assertEqual(text.count("overlap: queue"), 10)
        self.assertEqual(text.count("workflow: rcf-item-title\n"), 3)
        self.assertNotIn("rcf-refresh", text + " ".join(manifest))  # a binding names only its own pack's workflows
        refresh = (ROOT / "packs" / "radio-cps-refresh" / ".pack" / "pack.yaml").read_text(encoding="utf-8")
        self.assertEqual(refresh.count("workflow: rcf-refresh\n"), 2)
        self.assertEqual(refresh.count("workflow: "), 2)
        self.assertIn("kind: pr.lifecycle", refresh)
        self.assertIn("schedule:", refresh)
        self.assertNotIn("label.actor", text)  # who may order is checked by the intake gate (write access)

    def bindings(self):
        # Parsed as YAML (Bun's parser; tools/ci.sh needs bun), not counted by line: the bindings use flow mappings.
        self.assertTrue(shutil.which("bun"), "bun is needed to parse .pack/pack.yaml")
        script = "console.log(JSON.stringify(Bun.YAML.parse(require('fs').readFileSync(process.argv[1], 'utf8'))))"
        done = subprocess.run(["bun", "-e", script, str(ROOT / ".pack" / "pack.yaml")], capture_output=True, text=True,
                              encoding="utf-8")
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)["bindings"].values()

    def test_the_item_title_bindings_take_the_software_factorys_labels_and_items(self):
        titles = [b for b in self.bindings() if b.get("workflow") == "rcf-item-title"]
        member = [b for b in titles if b["event"]["kind"] == "issue.lifecycle"]
        self.assertEqual(len(member), 1)
        self.assertEqual(member[0]["event"]["actions"], ["opened"])
        self.assertNotIn("item", member[0])  # the run names the member's item itself
        self.assertEqual(member[0]["inputs"]["action"], {"event": "event.action"})
        self.assertEqual({(b["resource"], b["capacity"], b["overlap"]) for b in member}, {("item-title", 1, "queue")})
        titles = [b for b in titles if b not in member]
        self.assertEqual(sorted((b["event"]["kind"], b["event"]["actions"],
                                 sorted((p["field"], p["equals"]) for p in b["event"]["predicates"]), b["item"]) for b in titles),
                         [("label.changed", ["added"], [("label.name", "factory"), ("subject.kind", "issue")],
                           {"field": "subject.number", "prefix": "issue-"}),
                          ("label.changed", ["added"], [("label.name", "factory-review"), ("subject.kind", "pr")],
                           {"field": "subject.number", "prefix": "pr-"})])
        self.assertEqual({(b["resource"], b["capacity"], b["overlap"]) for b in titles}, {("item-title", 1, "queue")})
        for binding in titles:
            self.assertEqual(binding["inputs"], {"repo": {"event": "repository.path"}, "number": {"event": "subject.number"},
                                                 "subject": {"event": "subject.kind"}})

    def test_no_pack_binding_starts_the_land_queue(self):
        # tools/factory_bindings.py writes its run-ended trigger: a pack binding cannot name the Software Factory's
        # land workflow, and a polling source delivers no PR event.
        bindings = self.bindings()
        self.assertTrue(bindings)
        self.assertFalse([b for b in bindings if b.get("workflow") == "rcf-land-queue"])

    def test_the_request_node_is_on_a_card(self):
        for name in ("rcf-deliver", "rcf-bench", "rcf-analyze"):
            covers = [c for p in self.doc(name)["display"]["phases"] for card in p["cards"] for c in card["covers"]]
            self.assertEqual(covers.count("request"), 1)


def bench_actions():
    import bench_gates
    return bench_gates.ACTIONS


def analyze_actions():
    import analyze_gates
    return analyze_gates.ACTIONS


ACTIONS = {"bench": bench_actions, "analyze": analyze_actions}


class RecordedState:
    def __init__(self):
        self.value = {"context": {"run_id": "x"}}

    def get(self):
        return 0, dict(self.value)

    def put(self, revision, value):
        self.value = value


class GateActionTests(IntakeCase):
    """The gate actions use the checkout of the run for gh and the workflow's own label."""
    def gates(self, cls, module):
        gates = cls.__new__(cls)
        gates.cwd = self.root
        if cls.__name__ == "AnalyzeGates":  # it records the request in the run's artifacts and state
            folder = tempfile.TemporaryDirectory(prefix="rcf-intake-artifacts-")
            self.addCleanup(folder.cleanup)
            gates.artifacts = Path(folder.name)
            gates.state = RecordedState()
        return gates

    def test_both_gate_classes_route_to_the_intake_module(self):
        import analyze_gates
        import bench_gates
        self.answer(issue(labels=("factory:bench",)))
        bench = self.gates(bench_gates.BenchGates, bench_gates)
        self.assertEqual(bench.bench_request({"issue": 7})["source"], "issue")
        self.assertEqual(bench.bench_request({"message": "m"}), {"request": "m", "issue": 0, "source": "message", "label_actor": "", "labeled_at": ""})
        analyze = self.gates(analyze_gates.AnalyzeGates, analyze_gates)
        with self.assertRaisesRegex(ValueError, "label_missing"):
            analyze.analyze_request({"issue": 7})
        self.answer(issue(labels=("factory:analyze",)))
        self.graphql(history(label="factory:analyze"))
        self.assertEqual(analyze.analyze_request({"issue": 7})["issue"], 7)
        self.assertEqual(analyze.state.value["request"], {"issue": 7, "source": "issue"})  # publish reads the number


class BaselineLineTests(unittest.TestCase):
    KNOWN = {"unit", "audit"}

    def test_a_body_without_the_line_names_nothing(self):
        for text in ("", "# T\n\nBody", "An issue line (for example `Baseline failing: <id>, <id>`) in a sentence."):
            self.assertEqual(intake.baseline_line(text, self.KNOWN), [], text)

    def test_the_line_gives_the_ids(self):
        for text, ids in (("Baseline failing: audit", ["audit"]), ("# T\r\n\r\n  baseline FAILING:unit ,  `audit`\r\n", ["audit", "unit"])):
            self.assertEqual(intake.baseline_line(text, self.KNOWN), ids, text)

    def test_a_line_that_cannot_be_read_is_refused(self):
        for text in ("Baseline failing:", "Baseline failing: unit,,audit", "Baseline failing: unit, unit",
                     "Baseline failing: unit\nBaseline failing: audit"):
            with self.assertRaisesRegex(ValueError, "baseline_line_invalid", msg=text):
                intake.baseline_line(text, self.KNOWN)

    def test_an_unknown_id_is_refused_without_repeating_the_issue(self):
        for text in ("Baseline failing: zzz-secret", "Baseline failing: Unit", "Baseline failing: unit and zzz-secret"):
            with self.assertRaisesRegex(ValueError, "baseline_check_unknown", msg=text) as caught:
                intake.baseline_line(text, self.KNOWN)
            self.assertNotIn("zzz-secret", str(caught.exception))


class SeedLineTests(unittest.TestCase):
    def test_a_body_without_the_lines_names_no_seed(self):
        for text in ("", "# T\n\nBody", "Name a seed (for example `Seed: <project>@<commit>`) in a sentence."):
            self.assertIsNone(intake.seed_lines(text), text)

    def test_the_lines_give_the_seed_and_its_paths(self):
        text = "# T\r\n\r\n  seed: `example/src@" + "a" * 40 + "`\r\nSEED PATHS:  `docs/*.md` , src/** \r\n"
        self.assertEqual(intake.seed_lines(text), ("example/src@" + "a" * 40, "docs/*.md,src/**"))

    def test_lines_that_cannot_be_read_are_refused(self):
        seed, paths = "Seed: example/src@" + "a" * 40, "Seed paths: src/**"
        for text in (seed, paths, "Seed:\n" + paths, seed + "\nSeed paths:", seed + "\nSeed paths: src/**,,docs/**",
                     seed + "\n" + seed + "\n" + paths, seed + "\n" + paths + "\n" + paths):
            with self.assertRaisesRegex(ValueError, "seed_line_invalid", msg=text):
                intake.seed_lines(text)


class DeliverRoutingTests(unittest.TestCase):
    """rcf-deliver takes the same optional input and request node as the other workflows (issue #232)."""
    def doc(self):
        return contracts.load(ROOT / "rcf-deliver" / "rcf-deliver.yaml")

    def test_the_input_and_the_request_node_come_before_the_first_agent(self):
        doc = self.doc()
        self.assertEqual(doc["inputs"]["issue"]["default"], "")
        self.assertIn("factory:deliver", doc["inputs"]["issue"]["description"])
        top = {n["id"]: n for n in doc["nodes"]}
        self.assertEqual((top["request"]["script"], top["request"]["depends_on"]), ("request", ["denials"]))
        self.assertNotIn("with", top["request"])
        self.assertEqual(top["request"]["output_format"]["properties"]["source"]["enum"], ["message", "issue"])
        self.assertIn("request", top["oracle-questions"]["depends_on"])  # the first agent, and so the ancestor of every other
        script = (ROOT / "rcf-deliver" / "scripts" / "request.ts").read_text(encoding="utf-8")
        self.assertIn('run("request", { message: process.env.ARGUMENTS ?? "" })', script)

    def test_no_prompt_reads_the_message(self):
        for command in (ROOT / "rcf-deliver" / "commands").glob("*.md"):
            self.assertNotIn("$ARGUMENTS", command.read_text(encoding="utf-8"), command.name)
        for name in ("specification", "oracle-questions"):
            self.assertIn("$request.output.request", (ROOT / "rcf-deliver" / "commands" / (name + ".md")).read_text(encoding="utf-8"))
        self.assertNotIn("ARGUMENTS", (ROOT / "rcf-deliver" / "rcf-deliver.yaml").read_text(encoding="utf-8"))


import rcf  # noqa: E402


class DeliverGateTests(contracts_rcf.Repo):
    """The request gate of rcf-deliver records the issue; the PR body carries `Fixes #<n>` from that record only."""
    def issue_request(self, number):
        return {"request": "# T\n\nB", "issue": number, "source": "issue", "label_actor": "o", "labeled_at": "2026-01-01T00:00:00Z"}

    def body(self, **spec):
        self.start()
        self.gates.save("rounds/1/qa.json", {"coverage": {}, "tests": []})
        self.gates.save("rounds/1/checkpoint.json", {"checks": [], "fixtures_unchanged": True})
        self.gates.save("approved-spec.json", {"summary": "s", "requirements": [], "decisions": []})
        return self.gates.pr_body({"summary": "The summary names issue 99.", "requirements": [], **spec}, {"commit": "c" * 40, "round": 1}, "main")

    def test_a_run_from_an_issue_records_it_and_the_pr_body_closes_it(self):
        self.start()
        with patch.object(intake, "request", return_value=self.issue_request(7)) as called:
            got = self.gates.request({"issue": 7, "message": "m"})
        self.assertEqual((got["source"], got["issue"]), ("issue", 7))
        self.assertEqual(called.call_args.args[1], "deliver")
        self.assertEqual(self.gates.state.get()[1]["intake"], {"issue": 7})
        body = self.body()
        self.assertEqual(body.count("Fixes #7"), 1)
        self.assertIn("\nFixes #7\n", body)

    def test_a_run_without_an_issue_has_no_fixes_line(self):
        self.start()
        got = self.gates.request({"message": "Add a field."})
        self.assertEqual(got, {"request": "Add a field.", "issue": 0, "source": "message", "label_actor": "", "labeled_at": ""})
        self.assertNotIn("intake", self.gates.state.get()[1])
        self.assertNotIn("Fixes", self.body())

    def test_the_line_never_comes_from_agent_text_or_a_bad_record(self):
        self.start()
        for record in ({"issue": 0}, {"issue": -3}, {"issue": "7"}, {"issue": True}, {"issue": None}, {}):
            self.gates.update(intake=record)
            self.assertNotIn("Fixes", self.body(), record)

    def with_line(self, line, source="issue"):
        got = {**self.issue_request(7), "request": "# T\n\nB\n\n" + line, "source": source}
        with patch.object(intake, "request", return_value=got):
            return self.gates.request({"issue": 7})

    def test_the_issue_line_records_the_named_project_and_oracle_checks(self):
        self.start()
        self.with_line("Baseline failing: unit, conformance")
        self.assertEqual(self.gates.state.get()[1]["intake"], {"issue": 7, "baseline_allowed": ["conformance", "unit"]})

    def test_an_unknown_check_in_the_issue_line_stops_the_run_and_records_nothing(self):
        self.start()
        with self.assertRaisesRegex(ValueError, "baseline_check_unknown"):
            self.with_line("Baseline failing: unit, audit")
        self.assertNotIn("intake", self.gates.state.get()[1])

    def test_a_typed_message_names_no_checks(self):
        self.start()
        self.with_line("Baseline failing: unit", source="message")
        self.assertNotIn("intake", self.gates.state.get()[1])

    def test_a_refused_issue_fails_the_gate_and_records_nothing(self):
        self.start()
        with patch.object(intake, "request", side_effect=ValueError("Intake refused (label_missing)")):
            with self.assertRaisesRegex(ValueError, "label_missing"):
                self.gates.request({"issue": 7})
        self.assertNotIn("intake", self.gates.state.get()[1])


class CommentTests(IntakeCase):
    """The comments back on the issue: a fixed template per event, only for a run that started from an issue."""
    RUN = "abcd1234efgh"

    def post(self, data, workflow="bench", run=RUN):
        return intake.comment(data, workflow, run, self.root)

    def test_each_event_posts_its_fixed_template_through_stdin_in_the_checkout(self):
        base = {"issue": 7, "source": "issue"}
        want = {
            "started": "rcf-bench run abcd1234efgh started for this issue.",
            "waiting": "rcf-bench run abcd1234efgh waits for an owner decision.\n\n"
                       "Approve: `archon workflow answer --ref <ref> --choose approve`\n"
                       "Reject with text: `archon workflow answer --ref <ref> --choose reject --text \"what to change\"`\n"
                       "Reject without text: `archon workflow answer --ref <ref> --choose reject`\n\n"
                       "At an rcf-deliver specification review, a reject with text reworks the specification and a reject "
                       "without text stops the run. `archon workflow attention abcd1234efgh` lists the wait's ref "
                       "(`<ref>` above) and what approve and reject do at it.",
            "ended": "rcf-bench run abcd1234efgh ended: completed.",
        }
        for event, text in want.items():
            self.assertEqual(self.post({**base, "event": event, "ok": True}), {"posted": True, "reason": ""})
            self.assertEqual(self.posted()[-1], {"cwd": str(self.root), "body": text})
        self.assertEqual(self.calls(), [["issue", "comment", "7", "--body-file", "-"]] * 3)

    def test_in_app_mode_the_wait_comment_names_archon_serve_not_the_cli(self):
        with patch.dict(os.environ, APP_MODE):
            text = intake.comment_text("bench", self.RUN, "waiting")
        self.assertIn("Approve: the Console of archon serve, or `POST /api/attention/answer` with the JSON body "
                      "`{\"ref\": \"<ref>\", \"choose\": [\"approve\"]}` on that server", text)
        self.assertIn("Reject with text: the Console of archon serve, or `POST /api/attention/answer` with the JSON body "
                      "`{\"ref\": \"<ref>\", \"choose\": [\"reject\"], \"text\": \"what to change\"}` on that server", text)
        self.assertIn("Reject without text: the Console of archon serve, or `POST /api/attention/answer` with the JSON body "
                      "`{\"ref\": \"<ref>\", \"choose\": [\"reject\"]}` on that server", text)
        self.assertIn("`archon workflow attention abcd1234efgh` lists the wait's ref", text)
        self.assertIn("a reject with text reworks the specification and a reject without text stops the run", text)
        self.assertNotIn("archon workflow answer", text)

    def test_the_end_status_is_one_of_two_fixed_words(self):
        base = {"issue": 7, "source": "issue", "event": "ended"}
        for ok, word in ((True, "completed"), (False, "stopped"), (None, "stopped"), ("true", "stopped"), (1, "stopped"), ("MARK-STATUS", "stopped")):
            self.post({**base, "ok": ok})
            self.assertEqual(self.posted()[-1]["body"], "rcf-bench run abcd1234efgh ended: " + word + ".")

    def ended(self, workflow, ok, **fields):
        self.post({"issue": 7, "source": "issue", "event": "ended", "ok": ok, **fields}, workflow)
        return self.posted()[-1]["body"]

    def test_a_refused_analyze_run_posts_result_and_reason_codes(self):
        self.assertEqual(self.ended("analyze", False, status="REFUSED", codes="base64"),
                         "rcf-analyze run abcd1234efgh ended: stopped, result REFUSED, reason base64.")
        self.assertEqual(self.ended("analyze", False, status="REFUSED", codes=["hex_run", "base64", "hex_run"]),
                         "rcf-analyze run abcd1234efgh ended: stopped, result REFUSED, reason base64, hex_run.")

    def test_a_locked_analyze_run_posts_result_locked(self):
        self.assertEqual(self.ended("analyze", False, status="LOCKED", codes=""),
                         "rcf-analyze run abcd1234efgh ended: stopped, result LOCKED.")

    def test_an_open_run_posts_result_open_and_its_count(self):
        self.assertEqual(self.ended("analyze", True, status="OPEN", codes="", open=2),
                         "rcf-analyze run abcd1234efgh ended: completed, result OPEN, open questions 2.")
        self.assertEqual(self.ended("analyze", True, status="OPEN", open="3"),
                         "rcf-analyze run abcd1234efgh ended: completed, result OPEN, open questions 3.")
        for count in (True, -1, "x", "1e3", 10 ** 9, 2.5, None):
            self.assertEqual(self.ended("analyze", True, status="OPEN", open=count),
                             "rcf-analyze run abcd1234efgh ended: completed, result OPEN.", count)
        self.assertNotIn("open questions", self.ended("analyze", False, status="REFUSED", open=2))

    def test_an_unknown_status_or_code_is_dropped(self):
        mark = "base64,MARK-CODE,/srv/x,secret word, base64"
        bodies = [self.ended("analyze", False, status="REFUSED", codes=mark),
                  self.ended("analyze", False, status="MARK-STATUS", codes=mark, open=2),
                  self.ended("analyze", True, status="OPEN", codes="base64,scope"),
                  self.ended("analyze", False, status=["REFUSED"], codes="base64"),
                  self.ended("analyze", False, status="REFUSED", codes={"base64": 1}),
                  self.ended("bench", True, status="DONE", codes="base64"),
                  self.ended("deliver", False, status="ESCALATED", codes="scope")]
        self.assertEqual(bodies, [
            "rcf-analyze run abcd1234efgh ended: stopped, result REFUSED, reason base64.",
            "rcf-analyze run abcd1234efgh ended: stopped.",
            "rcf-analyze run abcd1234efgh ended: completed, result OPEN.",
            "rcf-analyze run abcd1234efgh ended: stopped.",
            "rcf-analyze run abcd1234efgh ended: stopped, result REFUSED.",
            "rcf-bench run abcd1234efgh ended: completed, result DONE.",
            "rcf-deliver run abcd1234efgh ended: stopped, result ESCALATED."])
        for body in bodies:
            self.assertNotIn("MARK", body)
            self.assertNotIn("/", body)

    def test_unconfirmed_posts_only_check_ids_of_the_policy(self):
        repo = self.root / "repo"
        (repo / ".archon").mkdir(parents=True)
        policy = {"analyze": {  # an analyze-only policy: the deliver keys are absent
            "data_env": "RCF_TEST_DATA", "rea_image": "ghcr.io/example-owner/rea@sha256:" + "a" * 64, "max_hypotheses": 5,
            "docs_paths": ["docs/**"], "test_paths": ["tests/**"], "notes_path": "docs/notes.md",
            "checks": [{"id": "decode", "argv": [sys.executable, "check.py"], "timeout_seconds": 60}],
            "coverage": {"argv": [sys.executable, "coverage.py"], "timeout_seconds": 60}}}
        (repo / ".archon" / "radio-cps-factory.json").write_text(json.dumps(policy), encoding="utf-8")
        data = {"issue": 7, "source": "issue", "event": "ended", "ok": True, "status": "UNCONFIRMED", "codes": "decode,coverage,other"}
        intake.comment(data, "analyze", self.RUN, repo)
        self.assertEqual(self.posted()[-1]["body"], "rcf-analyze run abcd1234efgh ended: completed, result UNCONFIRMED, reason coverage, decode.")
        (repo / ".archon" / "radio-cps-factory.json").write_text("{", encoding="utf-8")
        intake.comment(data, "analyze", self.RUN, repo)
        self.assertEqual(self.posted()[-1]["body"], "rcf-analyze run abcd1234efgh ended: completed, result UNCONFIRMED, reason coverage.")

    def test_bench_and_deliver_post_their_status_words(self):
        self.assertEqual(self.ended("bench", False, status="EXPIRED"), "rcf-bench run abcd1234efgh ended: stopped, result EXPIRED.")
        for word in ("READY", "ESCALATED", "STOPPED", "REJECTED"):
            self.assertEqual(self.ended("deliver", word == "READY", status=word),
                             "rcf-deliver run abcd1234efgh ended: " + ("completed" if word == "READY" else "stopped")
                             + ", result " + word + ".")
        self.assertEqual(self.ended("deliver", False, status="PASSWORD"), "rcf-deliver run abcd1234efgh ended: stopped.")
        self.assertEqual(self.ended("bench", False, status="REFUSED"), "rcf-bench run abcd1234efgh ended: stopped.")

    def test_every_workflow_names_itself_and_only_a_known_workflow_posts(self):
        for name in ("deliver", "bench", "analyze"):
            self.post({"issue": 7, "source": "issue", "event": "started"}, name)
            self.assertTrue(self.posted()[-1]["body"].startswith("rcf-" + name + " run "))
        before = len(self.posted())
        self.assertEqual(self.post({"issue": 7, "source": "issue", "event": "started"}, "oracle"), {"posted": False, "reason": "issue_comment_failed"})
        self.assertEqual(len(self.posted()), before)

    def test_the_body_holds_nothing_but_the_template(self):
        mark = "AGENT-MARKER-TEXT /srv/work/secret.bin plan-step"
        for event in intake.EVENTS:
            self.post({"issue": 7, "source": "issue", "event": event, "ok": True, "request": mark, "text": mark, "reason": mark,
                       "batch": mark, "plan": mark, "status": mark, "label_actor": mark, "report": mark})
            body = self.posted()[-1]["body"]
            self.assertNotIn("AGENT-MARKER", body)
            rest = body
            for command in (rcf.continue_command("approve", self.RUN), rcf.continue_command("reject", self.RUN, intake.REJECT_PLACEHOLDER),
                            rcf.continue_command("reject", self.RUN)):
                rest = rest.replace(command, "")
            self.assertNotIn("/", rest)
            self.assertEqual(body, intake.comment_text("bench", self.RUN, event, True))

    def test_a_run_that_did_not_start_from_an_issue_posts_nothing(self):
        for data in ({"event": "started", "issue": 0, "source": "message"}, {"event": "started", "issue": 7, "source": "message"},
                     {"event": "started", "issue": 7}, {"event": "started"}, {}):
            self.assertEqual(self.post(data), {"posted": False, "reason": "not_from_issue"})
        self.assertEqual(self.calls(), [])

    def test_a_run_that_stops_at_preflight_comments_on_its_input_issue(self):
        data = {"event": "ended", "issue": 0, "source": "skipped", "input_issue": "7", "ok": False, "status": "PREFLIGHT"}
        self.assertEqual(self.post(data, "analyze"), {"posted": True, "reason": ""})
        self.assertEqual(self.posted()[-1]["body"], "rcf-analyze run abcd1234efgh ended: stopped, result PREFLIGHT.")
        for other in ({**data, "status": "REFUSED"}, {**data, "input_issue": ""}, {**data, "input_issue": None}, {**data, "source": "message"}):
            self.assertEqual(self.post(other), {"posted": False, "reason": "not_from_issue"})
        self.assertEqual(self.post({**data, "input_issue": "x"}), {"posted": False, "reason": "issue_comment_failed"})

    def test_a_failing_gh_is_a_reason_code_and_never_an_error(self):
        os.environ["GH_FAIL"] = "1"
        self.assertEqual(self.post({"issue": 7, "source": "issue", "event": "started"}), {"posted": False, "reason": "issue_comment_failed"})
        os.environ.pop("GH_FAIL")

    def test_bad_input_is_a_reason_code_and_gh_is_not_called(self):
        good = {"issue": 7, "source": "issue", "event": "started"}
        for data in ({**good, "issue": 0}, {**good, "issue": "x"}, {**good, "issue": -1}, {**good, "issue": True}, {**good, "event": "done"},
                     {**good, "event": None}, {**good, "issue": None}):
            self.assertEqual(self.post(data), {"posted": False, "reason": "issue_comment_failed"}, data)
        for run in ("", "-x", "a b", "a/../b", "x" * 101):
            self.assertEqual(self.post(good, run=run), {"posted": False, "reason": "issue_comment_failed"}, run)
        self.assertEqual(self.calls(), [])

    def test_the_action_exits_zero_for_a_failed_comment_and_for_no_issue(self):
        import subprocess
        repo = self.root / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        for fail, issue_number, source, want in ((True, 7, "issue", {"posted": False, "reason": "issue_comment_failed"}),
                                                 (False, 7, "issue", {"posted": True, "reason": ""}),
                                                 (True, 0, "message", {"posted": False, "reason": "not_from_issue"})):
            env = {**os.environ, "WORKFLOW_ID": self.RUN, "PYTHONDONTWRITEBYTECODE": "1",
                   "INPUTS_DATA": json.dumps({"workflow": "bench", "event": "started", "issue": issue_number, "source": source})}
            env.pop("GH_FAIL", None)
            if fail:
                env["GH_FAIL"] = "1"
            done = subprocess.run([sys.executable, "-I", str(ROOT / ".shared" / "rcf.py"), "issue_comment"], cwd=repo, env=env,
                                  capture_output=True, text=True)
            self.assertEqual((done.returncode, json.loads(done.stdout)), (0, want), done.stderr)

    def test_the_comment_goes_through_the_forge_command(self):
        # The default executor is rcf.forge_execute: gh gets the automation account's token and the body on stdin.
        seen = []

        def fake(argv, cwd, timeout=None, host=None, stdin=None):
            seen.append((argv, cwd, stdin))
            return {"exit_code": 0, "stdout": "", "stderr": ""}
        with patch.object(rcf, "forge_execute", fake):
            intake.comment({"issue": 7, "source": "issue", "event": "started"}, "analyze", self.RUN, self.root)
        self.assertEqual(seen, [(["gh", "issue", "comment", "7", "--body-file", "-"], self.root, "rcf-analyze run abcd1234efgh started for this issue.")])


class FailedTextTests(unittest.TestCase):
    RUN = "run1"
    COMMIT = "a" * 40

    def setUp(self):
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for name in (rcf.APP_ID_ENV, *rcf.APP_KEY_ENVS):
            os.environ.pop(name, None)

    def test_the_failed_comment_is_fixed_words_and_validated_ids(self):
        text = intake.failed_text("deliver", self.RUN, "baseline", "baseline", ("unit", "radio-check"), self.COMMIT)
        self.assertTrue(text.startswith("rcf-deliver run run1 ended: failed, node baseline, failing checks unit, radio-check, "
                                        "base commit " + self.COMMIT + ".\n\n"), text)
        self.assertIn("`Baseline failing:`", text)
        self.assertIn("`archon workflow resume --run run1`", intake.failed_text("deliver", self.RUN, "rounds", "resume"))
        with patch.dict(os.environ, APP_MODE):
            app = intake.failed_text("deliver", self.RUN, "rounds", "resume")
        self.assertIn("resume the run: the Console of archon serve, or `POST /api/run/resume` with the JSON body "
                      "`{\"run\": \"run1\"}`", app)
        self.assertNotIn("archon workflow resume", app)
        self.assertIn("`archon workflow abandon --run run1`", app)
        self.assertIn("cannot be resumed", intake.failed_text("deliver", self.RUN, "rounds", "restart"))
        self.assertIn("withheld", intake.failed_text("deliver", self.RUN, "baseline", "baseline", omitted="withheld"))
        self.assertIn("too long", intake.failed_text("deliver", self.RUN, "baseline", "baseline", commit=self.COMMIT, omitted="unlisted"))

    def test_anything_else_is_refused(self):
        for args in (("deliver", "run1", "Bad Node", "resume"), ("deliver", "run1", "rounds", "unknown"),
                     ("deliver", "run1", "baseline", "baseline", ("a/b",)), ("deliver", "run1", "baseline", "baseline", ("a b",)),
                     ("deliver", "run1", "baseline", "baseline", ("unit",), "ABC"),
                     ("deliver", "run1", "baseline", "baseline", ("unit",), "a" * 40 + "\n"),
                     ("deliver", "run1", "rounds", "resume", ("unit",)), ("deliver", "run1", "rounds", "resume", (), self.COMMIT),
                     ("deliver", "run1", "baseline", "baseline", (), "", "other"),
                     ("other", "run1", "rounds", "resume"), ("deliver", "run 1", "rounds", "resume")):
            with self.subTest(args=args), self.assertRaises(ValueError):
                intake.failed_text(*args)


class CommentWiringTests(unittest.TestCase):
    """Where the comments post: after the request gate, before every owner approval, and before the run's end."""
    NAMES = {"rcf-deliver": "deliver", "rcf-bench": "bench", "rcf-analyze": "analyze"}

    def by_id(self, name):
        doc = contracts.load(ROOT / name / (name + ".yaml"))
        return {n["id"]: n for n in contracts.nodes(doc["nodes"])}

    def comments(self, name):
        return {i: n for i, n in self.by_id(name).items() if n.get("script") == "issue-comment"}

    def test_every_comment_node_has_the_fixed_shape(self):
        for name, short in self.NAMES.items():
            script = (ROOT / name / "scripts" / "issue-comment.ts").read_text(encoding="utf-8")
            self.assertIn('run("issue_comment", { workflow: "' + short + '" })', script)
            self.assertEqual(sorted(p.stem for p in (ROOT / name / "scripts").glob("issue-comment.ts")), ["issue-comment"])
            for ident, node in self.comments(name).items():
                self.assertIn(node["with"]["event"], intake.EVENTS, ident)
                self.assertFalse(node.get("mutates_checkout", False), ident)
                self.assertEqual(sorted(node["output_format"]["properties"]), ["posted", "reason"], ident)
                for key in ("issue", "source"):
                    value = node["with"][key]
                    self.assertIn("$request.output." + key, value if isinstance(value, str) else value["from"], ident)
                self.assertTrue(node["display"]["label"] and node["display"]["text"], ident)
                self.assertNotIn("command", node)  # no agent
                self.assertEqual(set(node["with"]) - {"event", "issue", "source", "ok", "status", "codes", "open", "input_issue"}, set(), ident)  # nothing else reaches the gate

    def test_the_failed_comment_runs_after_result_also_when_it_failed_and_binds_nothing(self):
        for name in self.NAMES:
            nodes = self.by_id(name)
            node = nodes["issue-failed"]
            self.assertEqual((node["depends_on"], node["trigger_rule"], node["script"]), (["result"], "all_done", "issue-failed"), name)
            self.assertEqual(node["with"], {"issue": "$INPUTS.issue"}, name)  # Archon fails a node that binds the output of a failed producer
            self.assertFalse(node.get("mutates_checkout", False), name)
            self.assertEqual(sorted(node["output_format"]["properties"]), ["posted", "reason"], name)
            self.assertTrue(all("issue-failed" not in n.get("depends_on", []) for n in nodes.values()), name)
            self.assertEqual(nodes["issue-end"]["depends_on"], ["result"], name)
            self.assertNotIn("trigger_rule", nodes["issue-end"], name)

    def test_the_three_workflows_build_the_failed_comment_with_the_same_gate_action(self):
        for name in self.NAMES:
            script = (ROOT / name / "scripts" / "issue-failed.ts").read_text(encoding="utf-8")
            self.assertIn('run("issue_failed", { workflow: "' + name.removeprefix("rcf-") + '" })', script, name)

    def test_the_start_comment_follows_the_request_gate(self):
        for name in self.NAMES:
            node = self.by_id(name)["issue-start"]
            after = ["request", "baseline"] if name == "rcf-deliver" else ["request"]  # a failed baseline posts nothing
            self.assertEqual((node["depends_on"], node["with"]["event"]), (after, "started"), name)

    def test_every_owner_approval_has_a_waiting_comment_before_it(self):
        waits = {"rcf-deliver": {"spec-review", "path-review", "radio-session"}, "rcf-bench": {"approve"}, "rcf-analyze": {"approve", "review-owner"}}
        for name, expected in waits.items():
            nodes = self.by_id(name)
            found = {i for i, n in nodes.items() if (n.get("wait") or {}).get("form") in ("approval", "select")}
            self.assertEqual(found, expected, name)
            for ident in found:
                before = [nodes[d] for d in nodes[ident]["depends_on"] if nodes.get(d, {}).get("script") == "issue-comment"]
                self.assertEqual([b["with"]["event"] for b in before], ["waiting"], (name, ident))
                self.assertEqual(before[0].get("when"), nodes[ident].get("when"), (name, ident))  # the same condition: no comment without a wait
            asks = {i for i, n in self.comments(name).items() if n["with"]["event"] == "waiting"}
            self.assertEqual(len(asks), len(expected), name)

    def test_the_end_comment_follows_the_result_and_comes_before_every_stop(self):
        ok = {"rcf-deliver": "$result.output.ready", "rcf-bench": "$result.output.ok", "rcf-analyze": "$result.output.ok"}
        status = {"rcf-deliver": "$result.output.status", "rcf-bench": "$result.output.status", "rcf-analyze": "$result.output.status"}
        for name in self.NAMES:
            nodes = self.by_id(name)
            end = nodes["issue-end"]
            self.assertEqual((end["depends_on"], end["with"]["event"]), (["result"], "ended"))
            self.assertEqual(end["with"]["ok"]["from"], ok[name])
            self.assertEqual(end["with"]["status"]["from"], status[name])
            # A skipped producer (a run that stopped before the request) reads as no issue, not as a failed node.
            self.assertEqual(end["with"]["source"]["if_skipped"], "skipped" if name == "rcf-analyze" else "message")
            if name == "rcf-analyze":
                self.assertEqual(end["with"]["input_issue"], "$INPUTS.issue")
            self.assertEqual(end["with"]["issue"]["if_skipped"], 0)
            # A comment never gates publishing: publish waits for the result only.
            if name == "rcf-analyze":
                self.assertEqual((end["with"]["codes"]["from"], end["with"]["open"]["from"]), ("$result.output.codes", "$result.output.open"))
            if "publish" in nodes:
                self.assertNotIn("issue-end", nodes["publish"]["depends_on"])
            later = [i for i, n in nodes.items() if "cancel" in n]
            for ident in later:
                if ident == "spec-stopped":
                    self.assertIn("issue-spec-stopped", nodes[ident]["depends_on"])
                else:
                    self.assertIn("issue-end", nodes[ident]["depends_on"], (name, ident))

    def test_the_deliver_specification_stop_comments_before_it_cancels(self):
        nodes = self.by_id("rcf-deliver")
        node = nodes["issue-spec-stopped"]
        self.assertEqual((node["depends_on"], node["when"], node["with"]["event"]), (["spec-result"], nodes["spec-stopped"]["when"], "ended"))
        self.assertNotIn("ok", node["with"])  # no verdict: the status word is `stopped`
        self.assertEqual(node["with"]["status"], "$spec-result.output.status")

    def test_the_comment_nodes_are_on_cards(self):
        for name in self.NAMES:
            covered = [c.split(".")[-1] for p in contracts.load(ROOT / name / (name + ".yaml"))["display"]["phases"]
                       for card in p["cards"] for c in card["covers"]]
            for ident in self.comments(name):
                self.assertEqual(covered.count(ident), 1, (name, ident))


if __name__ == "__main__":
    unittest.main()


TITLE_POLICY = {"schema_version": 1, "profile": "product", "checks": [{"id": "unit", "argv": ["tools/ci.sh"], "timeout_seconds": 60}],
                "qa_allowed_executables": ["python3"], "deny_list_env": ["RCF_TEST_TITLE_DENY"]}


class TitleRuleTests(unittest.TestCase):
    """The item title (docs/profiles.md, "Item titles"): `<project>-<n>-<kind>-<words>`. Names are invented."""
    def test_a_conventional_commit_prefix_is_left_out(self):
        for text in ("feat: Frame dump check", "fix(parser): frame dump check", "feat!: frame dump check",
                     "  Docs(x)!:   Frame Dump Check"):
            self.assertEqual(intake.title_words(text), ["frame", "dump", "check"], text)
        self.assertEqual(intake.title_words("Plan: the frame"), ["frame"])  # one prefix only, any word before a colon
        self.assertEqual(intake.title_words("no prefix here"), ["prefix", "here"])

    def test_stop_words_go_and_three_words_stay(self):
        self.assertEqual(intake.title_words("Give every item of the list a descriptive title"), ["give", "item", "list"])
        self.assertEqual(intake.title_words("The one and only"), ["only"])

    def test_punctuation_and_other_letters_split_words(self):
        self.assertEqual(intake.title_words("Read `channel_table`, then: café 2.5"), ["read", "channel", "table"])
        self.assertEqual(intake.title_words("Ünïcode — ok"), ["uenicode", "ok"])

    def test_german_letters_are_spelled_out(self):
        self.assertEqual(intake.title_words("Über Größe Straße"), ["ueber", "groesse", "strasse"])
        self.assertEqual(intake.title_words("ÄÖÜ ẞ"), ["aeoeue", "ss"])
        self.assertEqual(intake.title_words("u\u0308ber"), ["ueber"])  # decomposed input

    def test_accents_are_removed(self):
        self.assertEqual(intake.title_words("Café señor naïve"), ["cafe", "senor", "naive"])

    def test_a_word_without_an_ascii_form_goes_whole(self):
        self.assertEqual(intake.title_words("Łódź frame dump"), ["frame", "dump"])
        self.assertEqual(intake.title_words("frame 東京 dump"), ["frame", "dump"])

    def test_the_title_keeps_three_words(self):
        self.assertEqual(intake.title_words("Über alpha beta gamma delta"), ["ueber", "alpha", "beta"])
        self.assertEqual(intake.title_words("the Über of alpha beta gamma"), ["ueber", "alpha", "beta"])
        title = intake.item_title("acme", 7, "build", "Größe der Kanäle prüfen")
        self.assertEqual(title, "acme-7-build-groesse-der-kanaele")
        self.assertTrue(intake.TITLE_TEXT.fullmatch(title))

    def test_the_title_and_its_fallback(self):
        self.assertEqual(intake.item_title("acme", 46, "analyze", "feat: Frame dump check, part two"),
                         "acme-46-analyze-frame-dump-check")
        for empty in ("", "fix: the", "!!!", "of a to"):
            self.assertEqual(intake.item_title("acme", 46, "build", empty), "acme-46-build", empty)
        for kind, number, project in (("land", 1, "acme"), ("build", 0, "acme"), ("build", True, "acme"),
                                      ("build", "4", "acme"), ("build", 4, "Acme"), ("build", 4, "")):
            with self.assertRaises(ValueError):
                intake.item_title(project, number, kind)

    def test_the_project_name(self):
        self.assertEqual(intake.project_name("short", "org/acme-radio"), "short")
        for repo, name in (("org/acme-radio", "acme"), ("org/Acme_radio-x", "acme"), ("org/acme", "acme"),
                           ("org/Ac.Me", "acme"), ("org/-lead", "lead"), ("org/_x_y", "x-y")):
            self.assertEqual(intake.project_name(None, repo), name, repo)


# The item `archon workflow runs --item-of <run> --json` names (Archon 0.20).
ITEM_OF = {"id": "0f8c", "projectKey": "org/acme-radio", "key": "issue-46", "title": None}


class SetTitleTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"WORKFLOW_ID": "run-1", "ARCHON_CLI_COMMAND": json.dumps(["archon"])})
        env.start()
        self.addCleanup(env.stop)
        self.calls = []

    def execute(self, code=0, item=ITEM_OF):
        def run(argv, cwd, timeout=None):
            self.calls.append(argv)
            if argv[1:4] == ["workflow", "runs", "--item-of"]:
                return {"exit_code": 0, "stdout": json.dumps({"item": item}), "stderr": ""}
            return {"exit_code": code, "stdout": "", "stderr": "an error"}
        return run

    def set(self, text, scan=None, code=0, **kw):
        return intake.set_title("acme", 46, "deliver", text, scan, ROOT, self.execute(code), **kw)

    def test_the_title_is_set_on_the_runs_item(self):
        """Archon 0.20: the run's item comes from `workflow runs --item-of`, the title goes through `item title-set`."""
        self.assertEqual(self.set("Frame dump check"), "titled")
        self.assertEqual(self.calls, [["archon", "workflow", "runs", "--item-of", "run-1", "--json"],
                                      ["archon", "item", "title-set", "--project", "org/acme-radio", "--item", "issue-46",
                                       "--title", "acme-46-deliver-frame-dump-check"]])

    def test_a_named_item_is_set_in_the_named_project_without_a_lookup(self):
        self.assertEqual(self.set("Frame dump", item="issue-4-x", repo="org/web"), "titled")
        self.assertEqual(self.calls, [["archon", "item", "title-set", "--project", "org/web", "--item", "issue-4-x",
                                       "--title", "acme-46-deliver-frame-dump"]])
        self.calls.clear()
        self.assertEqual(self.set("Frame dump", item="issue-4-x"), "titled")  # no project: the run's item names it
        self.assertEqual(self.calls[-1][3:7], ["--project", "org/acme-radio", "--item", "issue-4-x"])

    def test_a_run_without_an_item_sets_nothing(self):
        for item in (None, {"key": "issue-46"}, {"projectKey": "org/acme-radio", "key": ""}):
            self.calls.clear()
            with patch("sys.stderr", new_callable=__import__("io").StringIO):
                got = intake.set_title("acme", 46, "deliver", "x", None, ROOT, self.execute(item=item))
            self.assertEqual(got, "title_failed", item)
            self.assertEqual([c[1] for c in self.calls], ["workflow"], item)

    def test_a_refused_title_falls_back_to_the_one_without_words(self):
        scan = (["inventedtool"], [], [])
        self.assertEqual(self.set("Inventedtool frame dump", scan), "title_fallback")
        self.assertEqual(self.calls[-1][-1], "acme-46-deliver")
        self.assertEqual(self.set("Frame dump", scan), "titled")

    def test_a_refused_fallback_sets_nothing(self):
        with patch("sys.stderr", new_callable=__import__("io").StringIO) as err:
            self.assertEqual(self.set("Frame dump", (["acme"], [], [])), "title_withheld")
        self.assertEqual(self.calls, [])
        self.assertEqual(err.getvalue(), "item title: title_withheld\n")  # the code, never the title

    def test_a_failed_call_never_raises(self):
        with patch("sys.stderr", new_callable=__import__("io").StringIO) as err:
            self.assertEqual(self.set("Frame dump", code=1), "title_failed")
            self.assertEqual(intake.set_title("acme", 46, "deliver", "x", None, ROOT,
                                              lambda *a, **k: (_ for _ in ()).throw(OSError("no archon"))), "title_failed")
        self.assertNotIn("an error", err.getvalue())
        with patch.dict(os.environ, {"WORKFLOW_ID": ""}):
            self.assertEqual(self.set("Frame dump"), "title_no_run")


class TitleRequestTests(IntakeCase):
    """The request gate of every rcf workflow sets the title with its own kind once it accepted the issue."""
    def setUp(self):
        super().setUp()
        env = patch.dict(os.environ, {"WORKFLOW_ID": "run-1", "ARCHON_CLI_COMMAND": json.dumps(["archon"]),
                                      "RCF_TEST_TITLE_DENY": "inventedtool"})
        env.start()
        self.addCleanup(env.stop)
        (self.root / ".archon").mkdir()
        self.descriptor(TITLE_POLICY)
        repo = patch.object(rcf, "forge_repository", return_value={"host": "github.com", "path": "org/acme-radio"})
        repo.start()
        self.addCleanup(repo.stop)
        self.titles = []
        real = rcf.execute
        title = patch.object(rcf, "execute", side_effect=lambda argv, cwd, **kw: self.titles.append(argv[-1]) or
                             {"exit_code": 0, "stdout": "", "stderr": ""} if argv[1:3] == ["item", "title-set"] else
                             {"exit_code": 0, "stdout": json.dumps({"item": ITEM_OF}), "stderr": ""}
                             if argv[1:3] == ["workflow", "runs"] else real(argv, cwd, **kw))
        title.start()
        self.addCleanup(title.stop)

    def descriptor(self, value):
        (self.root / ".archon" / "factory.json").write_text(json.dumps(value), encoding="utf-8")

    def test_each_workflow_sets_its_own_kind(self):
        for kind, label in (("triage", "factory:triage"), ("analyze", "factory:analyze"), ("deliver", "factory:deliver"),
                            ("bench", "factory:bench")):
            self.answer(issue(title="feat: Capture the channel table", labels=(label,)))
            self.graphql(history(label=label))
            self.assertEqual(self.get({"issue": 7}, kind)["issue"], 7)
        self.assertEqual(self.titles, ["acme-7-" + k + "-capture-channel-table" for k in ("triage", "analyze", "deliver", "bench")])

    def test_the_short_name_and_the_leak_filter_come_from_the_policy(self):
        self.descriptor({**TITLE_POLICY, "short_name": "radio"})
        self.answer(issue(title="Capture the inventedtool table"))
        self.get({"issue": 7})
        self.assertEqual(self.titles, ["radio-7-bench"])

    def test_without_a_readable_policy_the_title_has_no_words(self):
        self.descriptor({**TITLE_POLICY, "short_name": "Not-Valid"})
        self.answer(issue())
        self.get({"issue": 7})
        self.assertEqual(self.titles, ["acme-7-bench"])

    def test_a_failed_title_leaves_the_request_as_it_is(self):
        self.answer(issue())
        with patch.object(rcf, "forge_repository", side_effect=ValueError("There is no remote origin")):
            got = self.get({"issue": 7})
        self.assertEqual(got["request"], "# Capture the channel table\n\nRead the table and report the offsets.")
        self.assertEqual(self.titles, [])
        self.assertEqual(self.get({"message": "m"})["source"], "message")  # a message run has no title
        self.assertEqual(self.titles, [])


class ItemTitleActionTests(unittest.TestCase):
    """rcf-item-title on a Software Factory repository: issue is kind build, pr kind review."""
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="rcf-item-title-test-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / ".archon").mkdir()
        cwd = patch.object(Path, "cwd", return_value=self.root)
        cwd.start()
        self.addCleanup(cwd.stop)
        env = patch.dict(os.environ, {"WORKFLOW_ID": "run-1", "ARCHON_CLI_COMMAND": json.dumps(["archon"])})
        env.start()
        self.addCleanup(env.stop)
        self.calls, self.answer = [], {"exit_code": 0, "stdout": json.dumps({"title": "fix(ui): Show the frame list"})}

    def execute(self, argv, cwd, timeout=None):
        self.calls.append(argv)
        if argv[1:3] == ["workflow", "runs"]:
            return {"exit_code": 0, "stdout": json.dumps({"item": ITEM_OF}), "stderr": ""}
        return self.answer if argv[0] == "gh" else {"exit_code": 0, "stdout": "", "stderr": ""}

    def run_action(self, **data):
        return intake.run_item_title({"repo": "org/web_site", "number": 12, "subject": "issue", **data}, self.execute)

    def test_an_issue_is_a_build_and_a_pr_a_review(self):
        self.assertEqual(self.run_action(), {"reason": "titled"})
        self.assertEqual(self.calls[0], ["gh", "issue", "view", "12", "--repo", "org/web_site", "--json", "title"])
        self.assertEqual(self.calls[1][1:], ["workflow", "runs", "--item-of", "run-1", "--json"])
        self.assertEqual(self.calls[2][-1], "web-12-build-show-frame-list")
        self.assertEqual(self.run_action(subject="pr", number="3"), {"reason": "titled"})
        self.assertEqual(self.calls[3][:3], ["gh", "pr", "view"])
        self.assertEqual(self.calls[5][-1], "web-3-review-show-frame-list")

    def test_the_short_name_comes_from_the_descriptor(self):
        (self.root / ".archon" / "factory.json").write_text(json.dumps({"schema_version": 1, "profile": "site",
                                                                         "short_name": "shop"}))
        self.run_action()
        self.assertEqual(self.calls[-1][-1], "shop-12-build-show-frame-list")

    def test_an_invalid_descriptor_or_an_unreadable_subject_falls_back(self):
        (self.root / ".archon" / "factory.json").write_text(json.dumps({"schema_version": 1, "profile": "site",
                                                                         "short_name": "Shop!"}))
        self.answer = {"exit_code": 1, "stdout": "", "stderr": "gh: not found"}
        self.assertEqual(self.run_action(), {"reason": "titled"})
        self.assertEqual(self.calls[-1][-1], "web-12-build")

    def test_a_new_member_issue_titles_the_members_item_with_its_own_number(self):
        self.answer = {"exit_code": 0, "stdout": json.dumps({"title": "Add the frame list view",
                                                             "body": "<!-- software-factory:member issue-4-frame-list -->\n\nBrief."})}
        self.assertEqual(self.run_action(number=15, action="opened"), {"reason": "titled"})
        self.assertEqual(self.calls[0], ["gh", "issue", "view", "15", "--repo", "org/web_site", "--json", "title,body"])
        self.assertEqual(self.calls[1][1:], ["item", "title-set", "--project", "org/web_site", "--item", "issue-4-frame-list",
                                             "--title", "web-15-build-add-frame-list"])

    def test_a_new_issue_without_the_marker_sets_nothing(self):
        for body in ("Brief.\n<!-- software-factory:member issue-4-x -->", "<!-- software-factory:member  -->", ""):
            self.answer = {"exit_code": 0, "stdout": json.dumps({"title": "T", "body": body})}
            self.assertEqual(self.run_action(action="opened"), {"reason": "title_not_member"}, body)
        self.assertEqual([c[0] for c in self.calls], ["gh"] * 3)
        self.answer = {"exit_code": 1, "stdout": "", "stderr": "gh: not found"}
        with patch("sys.stderr", new_callable=__import__("io").StringIO):
            self.assertEqual(self.run_action(action="opened"), {"reason": "title_failed"})
        self.assertEqual([c[0] for c in self.calls], ["gh"] * 4)

    def test_an_unknown_subject_or_number_sets_nothing_and_never_fails(self):
        with patch("sys.stderr", new_callable=__import__("io").StringIO):
            for data in ({"subject": "discussion"}, {"number": 0}, {"number": "x"}, {"repo": "not a repo"}):
                self.assertEqual(self.run_action(**data), {"reason": "title_failed"}, data)
        self.assertEqual(self.calls, [])

    def test_the_gate_action_is_wired(self):
        source = (ROOT / ".shared" / "rcf.py").read_text(encoding="utf-8")
        self.assertIn('elif action == "item_title":\n            result = intake.run_item_title(data)', source)
        script = (ROOT / "rcf-item-title" / "scripts" / "title.ts").read_text(encoding="utf-8")
        self.assertIn('run("item_title")', script)
