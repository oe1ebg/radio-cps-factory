"""Intake gate (issue #232, docs/intake.md): the request from the run's message or from one labelled issue.
gh is a fake script on PATH; titles and bodies are invented."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / ".shared"))
import intake  # noqa: E402
import test_rcf_contracts as contracts  # noqa: E402  (the module: discovery would run its classes again)

FAKE_GH = """#!{python} -I
import json, os, sys
with open(os.environ["GH_LOG"], "a", encoding="utf-8") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
if os.environ.get("GH_FAIL"):
    sys.stderr.write("gh: not found\\n")
    sys.exit(1)
sys.stdout.write(os.environ["GH_GRAPHQL"] if sys.argv[1] == "api" else os.environ["GH_ANSWER"])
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
        env = patch.dict(os.environ, {"PATH": str(self.root / "bin") + os.pathsep + os.environ["PATH"],
                                      "GH_LOG": str(self.log), "GH_ANSWER": "", "GH_GRAPHQL": json.dumps(history()),
                                      "FACTORY_GH_TOKEN": ""})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("GH_FAIL", None)

    def answer(self, value, raw=False):
        os.environ["GH_ANSWER"] = value if raw else json.dumps(value)

    def graphql(self, value, raw=False):
        os.environ["GH_GRAPHQL"] = value if raw else json.dumps(value)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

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
        self.assertEqual((len(calls), calls[1][:2], "owner={owner}" in calls[1], "repo={repo}" in calls[1]), (2, ["api", "graphql"], True, True))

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
        self.assertEqual(intake.LABELS, {"bench": "factory:bench", "analyze": "factory:analyze"})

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
        for name in ("rcf-bench", "rcf-analyze"):
            for command in (ROOT / name / "commands").glob("*.md"):
                text = command.read_text(encoding="utf-8")
                self.assertNotIn("$ARGUMENTS", text, command.name)
                self.assertIn("$request.output.request", text) if "word for word" in text else None

    def test_the_pack_declares_one_label_binding_per_workflow(self):
        text = (ROOT / ".pack" / "pack.yaml").read_text(encoding="utf-8")
        manifest = json.loads((ROOT / "archon-plugin.json").read_text(encoding="utf-8"))["entrypoints"]
        for name, label in (("rcf-bench", "factory:bench"), ("rcf-analyze", "factory:analyze")):
            self.assertIn("workflow: " + name + "\n", text)
            self.assertIn(name, manifest)  # pack bindings refuse a workflow that no entrypoint names
            self.assertIn('{ field: label.name, equals: "' + label + '" }', text)
        self.assertEqual(text.count("kind: label.changed"), 2)
        self.assertEqual(text.count("actions: [added]"), 2)
        self.assertEqual(text.count("{ field: subject.kind, equals: issue }"), 2)
        self.assertEqual(text.count("item: { field: subject.number, prefix: issue- }"), 2)
        self.assertEqual(text.count("issue: { event: subject.number }"), 2)
        self.assertEqual(text.count("overlap: queue"), 2)
        self.assertNotIn("label.actor", text)  # the operator adds the logins with --labellers

    def test_the_request_node_is_on_a_card(self):
        for name in ("rcf-bench", "rcf-analyze"):
            covers = [c for p in self.doc(name)["display"]["phases"] for card in p["cards"] for c in card["covers"]]
            self.assertEqual(covers.count("request"), 1)


def bench_actions():
    import bench_gates
    return bench_gates.ACTIONS


def analyze_actions():
    import analyze_gates
    return analyze_gates.ACTIONS


ACTIONS = {"bench": bench_actions, "analyze": analyze_actions}


class GateActionTests(IntakeCase):
    """The gate actions use the checkout of the run for gh and the workflow's own label."""
    def gates(self, cls, module):
        gates = cls.__new__(cls)
        gates.cwd = self.root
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


if __name__ == "__main__":
    unittest.main()
