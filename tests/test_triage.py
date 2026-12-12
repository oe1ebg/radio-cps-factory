"""rcf-triage (issues #250 and #268, docs/intake.md): the intake with factory:triage, the route gate against the policy
and its protected paths, the classifier-failure check, the reason table, the triaged comment, the rcf-* intake with
factory:triage, and the wiring. gh is a fake script on PATH; titles and
bodies are invented."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / ".shared"))
import intake  # noqa: E402
import triage  # noqa: E402
import test_intake as base  # noqa: E402  (the module: discovery would run its classes again)
import test_analyze as analyze_tests  # noqa: E402  (the module: its policy builders)
import test_rcf_contracts as contracts  # noqa: E402  (the module: its YAML loader)

TRIAGE = "factory:triage"
ROUTE_ENUM = ["deliver", "bench", "analyze", "owner"]
ALL = ["deliver", "bench", "analyze"]


def plain(routed):
    """A route result without its metric records, which the tests of the route compare apart."""
    return {k: v for k, v in routed.items() if k not in ("metrics", "metric_dimensions")}


def answer(route, reason, paths=()):
    return {"route": route, "reason": reason, "affected_paths": list(paths)}


def delivery(**extra):
    return {**analyze_tests.DELIVERY, **extra}


def policy_shapes():
    """Each policy shape and the routes it allows."""
    bench = analyze_tests.bench_policy()
    analysis = analyze_tests.analyze_policy()
    return [
        ("missing", None, []),
        ("not an object", ["checks"], []),
        ("empty object", {}, []),
        ("delivery only", delivery(), ["deliver"]),
        ("bench only", {"bench": bench}, ["bench"]),
        ("analyze only", {"analyze": analysis}, ["analyze"]),
        ("bench and analyze", {"bench": bench, "analyze": analysis}, ["bench", "analyze"]),
        ("delivery and bench", delivery(bench=bench), ["deliver", "bench"]),
        ("delivery and analyze", delivery(analyze=analysis), ["deliver", "analyze"]),
        ("all three", delivery(bench=bench, analyze=analysis), ["deliver", "bench", "analyze"]),
        ("delivery keys incomplete", {"schema_version": 1, "checks": [{"id": "unit", "argv": ["python3", "t.py"]}]}, []),
        ("invalid bench", {"bench": {"commands": []}}, []),
        ("invalid analyze", {"analyze": {"data_env": "x"}}, []),
        ("delivery with an invalid bench", delivery(bench={"commands": []}), []),
    ]


class IntakeTests(base.IntakeCase):
    """The intake gate with factory:triage: rcf-triage takes only that label; the rcf-* workflows take it in place of
    their own, with the same history checks against the add event of the label that is present."""

    def test_triage_takes_an_issue_with_archon_triage(self):
        self.answer(base.issue(labels=(TRIAGE,)))
        self.graphql(base.history(label=TRIAGE))
        got = self.get({"issue": 7}, "triage")
        self.assertEqual((got["source"], got["issue"], got["label_actor"]), ("issue", 7, "some-owner"))

    def test_triage_refuses_a_factory_label_alone_and_edits_after_the_label(self):
        self.answer(base.issue(labels=("factory:deliver",)))
        self.refused("label_missing", {"issue": 7}, "triage")
        self.answer(base.issue(labels=(TRIAGE,)))
        self.graphql(base.history(label=TRIAGE, edited="2026-01-02T00:00:01Z"))
        self.refused("issue_edited_after_label", {"issue": 7}, "triage")
        self.graphql(base.history(label="factory:deliver"))  # an add event of another label approves nothing
        self.refused("label_event_missing", {"issue": 7}, "triage")

    def test_the_triage_gate_needs_an_issue(self):
        gates = triage.TriageGates(self.root)
        for data in ({"message": "Route this."}, {"issue": ""}, {}):
            with self.assertRaisesRegex(ValueError, r"Intake refused \(issue_invalid\)"):
                gates.triage_request(data)
        self.assertEqual(self.calls(), [])
        self.answer(base.issue(labels=(TRIAGE,)))
        self.graphql(base.history(label=TRIAGE))
        self.assertEqual(gates.triage_request({"issue": "7"})["issue"], 7)

    def test_each_rcf_workflow_accepts_archon_triage(self):
        for workflow in ("deliver", "bench", "analyze"):
            self.answer(base.issue(labels=(TRIAGE,)))
            self.graphql(base.history(label=TRIAGE))
            self.assertEqual(self.get({"issue": 7}, workflow)["labeled_at"], "2026-01-02T00:00:00Z", workflow)
            # The same history checks, against the factory:triage add event.
            self.graphql(base.history(label=TRIAGE, edited="2026-01-02T00:00:00Z"))
            self.refused("issue_edited_after_label", {"issue": 7}, workflow)
            self.graphql(base.history(label=TRIAGE, extra=[{**base.RENAME, "createdAt": "2026-01-03T00:00:00Z"}]))
            self.refused("issue_renamed_after_label", {"issue": 7}, workflow)
            self.graphql(base.history(label="factory:" + workflow))  # the label present is factory:triage: its event counts
            self.refused("label_event_missing", {"issue": 7}, workflow)

    def test_with_both_labels_the_workflows_own_label_counts(self):
        self.answer(base.issue(labels=(TRIAGE, "factory:bench")))
        own = {"__typename": "LabeledEvent", "createdAt": "2026-01-05T00:00:00Z", "label": {"name": "factory:bench"},
               "actor": {"login": "second"}}
        self.graphql(base.history(label=TRIAGE, extra=[own], edited="2026-01-03T00:00:00Z"))
        got = self.get({"issue": 7}, "bench")
        self.assertEqual((got["label_actor"], got["labeled_at"]), ("second", "2026-01-05T00:00:00Z"))
        # Only the factory:triage event exists: the own label is on the issue, so its missing event refuses.
        self.graphql(base.history(label=TRIAGE))
        self.refused("label_event_missing", {"issue": 7}, "bench")

    def test_with_neither_label_the_rcf_workflows_refuse(self):
        for workflow in ("deliver", "bench", "analyze"):
            for labels in ((), ("bug",), ("factory:triage-ish",), ("Factory:Triage",), ("archon-triage",)):
                self.answer(base.issue(labels=labels))
                self.refused("label_missing", {"issue": 7}, workflow)

    def test_the_old_label_does_not_start_triage(self):
        # Issue #334: the old label archon-triage no longer starts rcf-triage; only factory:triage does.
        self.answer(base.issue(labels=("archon-triage",)))
        self.refused("label_missing", {"issue": 7}, "triage")

    def test_the_label_is_one_constant(self):
        self.assertEqual(intake.TRIAGE_LABEL, TRIAGE)
        self.assertEqual(intake.labels_of("triage"), (TRIAGE,))
        for workflow, label in intake.LABELS.items():
            self.assertEqual(intake.labels_of(workflow), (label, TRIAGE))
        self.assertIn(intake.TRIAGE_LABEL, triage.OWNER_STEP)


class PolicyRouteTests(unittest.TestCase):
    """Which routes each policy shape allows, and the gate's decision for every route against every shape."""

    def test_each_policy_shape_allows_its_routes(self):
        for name, policy, allowed in policy_shapes():
            self.assertEqual(triage.allowed_routes(policy), allowed, name)

    def test_every_route_against_every_policy_shape(self):
        for name, policy, allowed in policy_shapes():
            for reason, route in triage.AGENT_REASONS.items():
                got = triage.decide(answer(route, reason), triage.allowed_routes(policy), triage.protected_paths(policy) or [])
                if route == "owner" or route in allowed:
                    self.assertEqual(got, {"route": route, "reason": reason, "allowed": allowed}, (name, route))
                else:
                    self.assertEqual(got, {"route": "owner", "reason": "no_policy_for_route", "allowed": allowed}, (name, route))

    def test_an_answer_that_does_not_parse_goes_to_the_owner_as_unclear(self):
        allowed = ALL
        for value in (None, "", "not json", "[]", "null", 7, [], {}, {"route": "deliver"}, {"reason": "clear_change"},
                      {"route": "deliver", "reason": "clear_change"},  # no affected_paths
                      answer("deliver", "needs_capture"),  # a reason of another route
                      answer("ship", "clear_change"), answer("deliver", "no_policy_for_route"),
                      *(answer("owner", code) for code in triage.GATE_REASONS),  # the gate's own codes, never the agent's
                      answer("Deliver", "clear_change"), {**answer("deliver", "clear_change"), "route": ["deliver"]},
                      {**answer("deliver", "clear_change"), "note": "extra text"},
                      '{"route": "bench", "reason": "needs_analysis", "affected_paths": []}'):
            self.assertEqual(triage.decide(value, allowed, []), {"route": "owner", "reason": "unclear", "allowed": allowed}, value)

    def test_a_valid_answer_as_json_text_parses(self):
        got = triage.decide('{"route": "bench", "reason": "needs_capture", "affected_paths": []}', ["bench"], [])
        self.assertEqual(got["route"], "bench")

    def test_a_path_that_overlaps_a_protected_path_goes_to_the_owner(self):
        protected = ["docs/rulings.md", "spec/**"]
        for paths in (["docs/rulings.md"], ["src/a.py", "spec/codec/fields.md"], ["spec/**"], ["docs/*.md"], ["**"]):
            for route, reason in (("deliver", "clear_change"), ("bench", "needs_capture"), ("analyze", "needs_analysis")):
                self.assertEqual(triage.decide(answer(route, reason, paths), ALL, protected),
                                 {"route": "owner", "reason": "protected_path", "allowed": ALL}, (paths, route))

    def test_paths_that_miss_the_protected_paths_keep_the_route(self):
        protected = ["docs/rulings.md", "spec/**"]
        for paths in ([], ["src/a.py"], ["docs/other.md", "tests/**"], ["specs/a.md"]):
            self.assertEqual(triage.decide(answer("deliver", "clear_change", paths), ALL, protected),
                             {"route": "deliver", "reason": "clear_change", "allowed": ALL}, paths)
        self.assertEqual(triage.decide(answer("bench", "needs_capture", ["spec/a.md"]), ALL, []),
                         {"route": "bench", "reason": "needs_capture", "allowed": ALL})  # no protected paths

    def test_paths_that_cannot_be_read_go_to_the_owner(self):
        protected = ["spec/**"]
        for paths in (None, "src/a.py", 7, {"src/a.py": True}, [7], [None], [""], ["/spec/a.md"], ["./spec/a.md"],
                      ["src/../spec/a.md"], ["spec//a.md"], ["spec/"], ["spec\\a.md"], ["src/a.py", "./b.py"]):
            got = triage.decide({**answer("deliver", "clear_change"), "affected_paths": paths}, ALL, protected)
            self.assertEqual(got, {"route": "owner", "reason": "paths_unreadable", "allowed": ALL}, paths)
        # The policy's protected paths cannot be read.
        for policy in ({"protected_paths": "spec/**"}, {"protected_paths": [7]}, {"protected_paths": [""]}, None, []):
            got = triage.decide(answer("bench", "needs_capture", ["src/a.py"]), ALL, triage.protected_paths(policy))
            self.assertEqual(got, {"route": "owner", "reason": "paths_unreadable", "allowed": ALL}, policy)
        self.assertEqual(triage.protected_paths({}), [])
        self.assertEqual(triage.protected_paths({"protected_paths": ["spec/**"]}), ["spec/**"])

    def test_an_owner_answer_stays_whatever_its_paths(self):
        for paths in ([], ["spec/a.md"], ["/abs"], None):
            got = triage.decide({**answer("owner", "several_workflows"), "affected_paths": paths}, ALL, None)
            self.assertEqual(got, {"route": "owner", "reason": "several_workflows", "allowed": ALL}, paths)

    def test_a_route_the_policy_does_not_allow_keeps_its_reason_before_the_paths(self):
        got = triage.decide(answer("analyze", "needs_analysis", ["spec/a.md"]), ["deliver"], ["spec/**"])
        self.assertEqual(got, {"route": "owner", "reason": "no_policy_for_route", "allowed": ["deliver"]})

    def repos(self, temp):
        """A bare origin, the registered checkout and a second clone that publishes to the origin."""
        root = Path(temp)
        def git(cwd, *args):
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
                            *args], cwd=cwd, check=True, capture_output=True)
        git(root, "init", "-q", "--bare", "-b", "main", "origin.git")
        git(root, "clone", "-q", "origin.git", "other")
        other = root / "other"
        (other / ".archon").mkdir()
        (other / "README").write_text("x", encoding="utf-8")
        git(other, "add", "-A")
        git(other, "commit", "-q", "-m", "init")
        git(other, "push", "-q", "origin", "HEAD:main")
        git(root, "clone", "-q", "origin.git", "checkout")

        def publish(files):
            for name, content in files.items():
                path = other / ".archon" / name
                if content is None:
                    path.unlink(missing_ok=True)
                else:
                    path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
            git(other, "add", "-A")
            git(other, "commit", "-q", "--allow-empty", "-m", "policy")
            git(other, "push", "-q", "origin", "HEAD:main")
        return root / "checkout", publish, lambda *args: git(root / "checkout", *args)

    def test_the_gate_reads_the_policy_of_the_target_branch(self):
        with tempfile.TemporaryDirectory(prefix="rcf-triage-test-") as temp:
            checkout, publish, git = self.repos(temp)
            gates = triage.TriageGates(checkout)
            given = {"classification": {"route": "bench", "reason": "needs_capture", "affected_paths": ["captures/a.bin"]}}
            self.assertEqual(gates.triage_routes({}), {"routes": "none", "count": 0})
            self.assertEqual(gates.triage_route(given)["reason"], "policy_missing")
            publish({"radio-cps-factory.json": "{not json"})
            self.assertEqual(gates.triage_route(given)["reason"], "descriptor_invalid")
            publish({"radio-cps-factory.json": delivery(bench=analyze_tests.bench_policy())})
            self.assertEqual(gates.triage_routes({}), {"routes": "deliver, bench", "count": 2})
            routed = gates.triage_route(given)
            self.assertEqual({k: routed[k] for k in ("route", "reason", "allowed")},
                             {"route": "bench", "reason": "needs_capture", "allowed": ["deliver", "bench"]})
            self.assertEqual({m["name"]: m["value"] for m in routed["metrics"]},
                             {"rcf.triage_routed": 1, "rcf.triage_to_deliver": 0, "rcf.triage_to_bench": 1,
                              "rcf.triage_to_analyze": 0, "rcf.triage_to_owner": 0, "rcf.runs": 1})
            self.assertEqual(dict(zip((m["name"] for m in routed["metrics"]), routed["metric_dimensions"]))["rcf.runs"],
                             {"workflow": "rcf-triage", "outcome": "rcf-triage/bench"})
            publish({"radio-cps-factory.json": delivery(bench=analyze_tests.bench_policy(), protected_paths=["captures/**"])})
            owned = gates.triage_route(given)
            self.assertEqual({k: owned[k] for k in ("route", "reason", "allowed")},
                             {"route": "owner", "reason": "protected_path", "allowed": ["deliver", "bench"]})
            self.assertEqual({m["name"]: m["value"] for m in owned["metrics"]}["rcf.triage_to_owner"], 1)
            given = {"classification": {"route": "analyze", "reason": "needs_analysis", "affected_paths": []}}
            self.assertEqual(gates.triage_route(given)["route"], "owner")

    def test_a_checkout_behind_the_target_branch_reads_the_target(self):
        with tempfile.TemporaryDirectory(prefix="rcf-triage-test-") as temp:
            checkout, publish, git = self.repos(temp)
            gates = triage.TriageGates(checkout)
            clear = {"classification": answer("deliver", "clear_change")}
            publish({"factory.json": {"schema_version": 1, "profile": "product", "checks": [{"id": "unit", "argv": ["python3", "-V"]}],
                                      "qa_allowed_executables": ["python3"]}, "radio-cps-factory.json": delivery()})
            git("pull", "-q", "origin", "main")
            publish({"radio-cps-factory.json": None})  # the move to the descriptor, merged after the checkout was updated
            self.assertTrue((checkout / ".archon" / "radio-cps-factory.json").exists())
            self.assertEqual(gates.triage_routes({}), {"routes": "deliver", "count": 1})
            self.assertEqual(plain(gates.triage_route(clear)), {"route": "deliver", "reason": "clear_change", "allowed": ["deliver"]})

    def test_a_policy_the_target_removed_is_missing_whatever_the_checkout_has(self):
        with tempfile.TemporaryDirectory(prefix="rcf-triage-test-") as temp:
            checkout, publish, git = self.repos(temp)
            publish({"radio-cps-factory.json": delivery()})
            git("pull", "-q", "origin", "main")
            publish({"radio-cps-factory.json": None})
            self.assertEqual(plain(triage.TriageGates(checkout).triage_route({"classification": answer("deliver", "clear_change")})),
                             {"route": "owner", "reason": "policy_missing", "allowed": []})

    def test_a_refused_policy_reports_its_code(self):
        with tempfile.TemporaryDirectory(prefix="rcf-triage-test-") as temp:
            checkout, publish, git = self.repos(temp)
            gates = triage.TriageGates(checkout)
            descriptor = {"schema_version": 1, "profile": "product", "checks": [{"id": "unit", "argv": ["python3", "-V"]}],
                          "qa_allowed_executables": ["python3"]}
            publish({"factory.json": descriptor, "radio-cps-factory.json": delivery()})
            self.assertEqual(gates.triage_routes({}), {"routes": "none", "count": 0})
            refused = {"route": "owner", "reason": "policy_two_sources", "allowed": []}
            for given in (answer("deliver", "clear_change"), answer("owner", "not_factory_work"), "not json"):
                self.assertEqual(plain(gates.triage_route({"classification": given})), refused, given)
            publish({"factory.json": {**descriptor, "profile": "no-such-kind"}, "radio-cps-factory.json": None})
            self.assertEqual(gates.triage_route({"classification": answer("deliver", "clear_change")})["reason"], "profile_unknown")

    def test_an_unreadable_target_goes_to_the_owner(self):
        with tempfile.TemporaryDirectory(prefix="rcf-triage-test-") as temp:
            checkout, publish, git = self.repos(temp)
            publish({"radio-cps-factory.json": delivery()})
            clear = {"classification": answer("deliver", "clear_change")}
            gates = triage.TriageGates(checkout)
            git("remote", "set-url", "origin", str(Path(temp) / "missing.git"))
            self.assertEqual(plain(gates.triage_route(clear)), {"route": "owner", "reason": "policy_unreadable", "allowed": []})
            git("remote", "set-url", "origin", str(Path(temp) / "origin.git"))
            git("pull", "-q", "origin", "main")
            git("remote", "remove", "origin")
            self.assertEqual(gates.triage_route(clear)["route"], "deliver")  # without the remote, the local target counts
            git("checkout", "-q", "--detach")
            git("branch", "-D", "main")
            self.assertEqual(gates.triage_route(clear)["reason"], "policy_unreadable")

    def test_a_refused_policy_wins_over_the_answer(self):
        for code in (triage.UNREADABLE_REASON, *triage.POLICY_REFUSED):
            for reason, route in triage.AGENT_REASONS.items():
                self.assertEqual(triage.decide(answer(route, reason), ALL, [], code), {"route": "owner", "reason": code, "allowed": []})
        self.assertEqual(triage.decide(answer("deliver", "clear_change"), ALL, [], None)["route"], "deliver")

    def test_every_policy_refusal_code_has_a_text(self):
        for code in triage.POLICY_REFUSED:
            self.assertIn(code, triage.REASON_TEXT)

    def test_the_action_runs_through_rcf_main(self):
        with tempfile.TemporaryDirectory(prefix="rcf-triage-test-") as temp:
            root = Path(temp)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1",
                   "INPUTS_DATA": json.dumps({"classification": answer("deliver", "clear_change")})}
            done = subprocess.run([sys.executable, "-I", str(ROOT / ".shared" / "rcf.py"), "triage_route"], cwd=root, env=env,
                                  capture_output=True, text=True)
            self.assertEqual((done.returncode, plain(json.loads(done.stdout))),
                             (0, {"route": "owner", "reason": "policy_unreadable", "allowed": []}), done.stderr)
            self.assertEqual({m["name"]: m["value"] for m in json.loads(done.stdout)["metrics"]}["rcf.triage_to_owner"], 1)


class ClassifierFailedTests(unittest.TestCase):
    """The classify-failed gate reads the classifier's state from Archon's node outcomes."""

    def failed(self, nodes):
        with tempfile.TemporaryDirectory(prefix="rcf-triage-test-") as temp:
            path = Path(temp) / "outcomes.json"
            if nodes is not None:
                path.write_text(json.dumps({"nodes": nodes}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"NODE_OUTCOMES_FILE": str(path)}):
                return triage.TriageGates(Path(temp)).triage_classify_failed({})

    def test_a_failed_classifier_reads_as_failed(self):
        nodes = [{"node_id": "request", "state": "completed"}, {"node_id": "routes", "state": "completed"},
                 {"node_id": "classify", "state": "failed", "error": "schema_unmet"}]
        self.assertEqual(self.failed(nodes), {"failed": True})

    def test_a_classifier_that_completed_does_not(self):
        for nodes in ([{"node_id": "classify", "state": "completed"}, {"node_id": "routes", "state": "completed"}],
                      [{"node_id": "routes", "state": "failed"}], [], None):
            self.assertEqual(self.failed(nodes), {"failed": False}, nodes)


class ReasonTableTests(unittest.TestCase):
    """One table of reason texts, complete for the enums of the workflow."""

    def by_id(self):
        doc = contracts.load(ROOT / "rcf-triage" / "rcf-triage.yaml")
        return {n["id"]: n for n in contracts.nodes(doc["nodes"])}

    def test_the_table_covers_every_code_of_both_enums(self):
        nodes = self.by_id()
        agent = nodes["classify"]["output_format"]["properties"]
        gate = nodes["route"]["output_format"]["properties"]
        self.assertEqual(agent["reason"]["enum"], list(triage.AGENT_REASONS))
        self.assertEqual(agent["affected_paths"], {"type": "array", "maxItems": 50, "items": {"type": "string"}})
        self.assertEqual(set(nodes["classify"]["output_format"]["required"]), triage.ANSWER_KEYS)
        self.assertEqual(gate["reason"]["enum"], list(triage.REASONS))
        self.assertEqual(list(triage.REASONS), list(triage.AGENT_REASONS) + ["no_policy_for_route", "protected_path",
                                                                             "paths_unreadable", "policy_unreadable"]
                         + list(triage.POLICY_REFUSED))
        self.assertEqual(list(triage.REASON_TEXT), list(triage.REASONS) + ["classifier_failed"])
        self.assertEqual(nodes["issue-unclassified"]["with"]["reason"], triage.CLASSIFIER_REASON)
        self.assertEqual(agent["route"]["enum"], ROUTE_ENUM)
        self.assertEqual(gate["route"]["enum"], ROUTE_ENUM)
        self.assertEqual(list(triage.ROUTES), ROUTE_ENUM)
        self.assertEqual(set(triage.AGENT_REASONS.values()), set(ROUTE_ENUM))  # every route has a reason
        for code, text in triage.REASON_TEXT.items():
            self.assertTrue(text.endswith(".") and len(text) < 200 and "\n" not in text, code)

    def test_the_prompt_names_every_route_and_agent_reason(self):
        prompt = (ROOT / "rcf-triage" / "commands" / "classify.md").read_text(encoding="utf-8")
        for value in [*ROUTE_ENUM, *triage.AGENT_REASONS, *triage.ANSWER_KEYS]:
            self.assertIn("`" + value + "`", prompt)
        for code in triage.GATE_REASONS:
            self.assertNotIn(code, prompt)  # the gate's codes only


class CommentTests(base.IntakeCase):
    """The triaged comment: the route and the fixed reason text, the next step for owner, never agent text."""
    RUN = "abcd1234efgh"

    def post(self, data, workflow="triage"):
        return intake.comment(data, workflow, self.RUN, self.root)

    def test_each_route_posts_its_fixed_text(self):
        base_data = {"issue": 7, "source": "issue", "event": "triaged"}
        for route, reason in (("deliver", "clear_change"), ("bench", "needs_capture"), ("analyze", "needs_analysis")):
            self.assertEqual(self.post({**base_data, "route": route, "reason": reason}), {"posted": True, "reason": ""})
            self.assertEqual(self.posted()[-1]["body"], "rcf-triage run abcd1234efgh routed this issue to rcf-" + route
                             + ".\n\nReason: " + triage.REASON_TEXT[reason] + "\n\nrcf-" + route + " starts next.")
        for reason in ("unclear", "several_workflows", "not_factory_work", "no_policy_for_route", "protected_path",
                       "paths_unreadable", "classifier_failed", "policy_unreadable", *triage.POLICY_REFUSED):
            self.post({**base_data, "route": "owner", "reason": reason})
            self.assertEqual(self.posted()[-1]["body"], "rcf-triage run abcd1234efgh needs an owner decision for this issue."
                             "\n\nReason: " + triage.REASON_TEXT[reason] + "\n\nNext step: add factory:deliver, factory:bench"
                             " or factory:analyze, or edit the issue, then remove and add factory:triage.")

    def test_the_comment_holds_no_agent_text(self):
        mark = "AGENT-MARKER-TEXT /srv/work/secret.bin"
        for route, reason in (("deliver", "clear_change"), ("owner", "unclear")):
            self.post({"issue": 7, "source": "issue", "event": "triaged", "route": route, "reason": reason, "request": mark,
                       "text": mark, "summary": mark, "classification": mark, "label_actor": mark, "ok": mark})
            body = self.posted()[-1]["body"]
            self.assertNotIn("AGENT-MARKER", body)
            self.assertNotIn("/", body)
            self.assertEqual(body, intake.comment_text("triage", self.RUN, "triaged", route=route, reason=reason))

    def test_a_route_or_reason_the_gate_cannot_return_posts_nothing(self):
        good = {"issue": 7, "source": "issue", "event": "triaged", "route": "owner", "reason": "unclear"}
        for changes in ({"route": "AGENT-MARKER"}, {"reason": "AGENT-MARKER"}, {"route": None}, {"reason": None},
                        {"route": "deliver", "reason": "needs_capture"}, {"route": "bench", "reason": "no_policy_for_route"},
                        {"route": "deliver", "reason": "protected_path"}, {"route": "analyze", "reason": "paths_unreadable"},
                        {"route": "deliver", "reason": "policy_two_sources"}, {"route": "bench", "reason": "policy_unreadable"},
                        {"route": "deliver", "reason": "classifier_failed"},
                        {"event": "started"}, {"event": "ended"}):
            self.assertEqual(self.post({**good, **changes}), {"posted": False, "reason": "issue_comment_failed"}, changes)
        for workflow in ("bench", "deliver", "oracle"):  # triaged belongs to rcf-triage only
            self.assertEqual(self.post(good, workflow), {"posted": False, "reason": "issue_comment_failed"}, workflow)
        self.assertEqual(self.calls(), [])

    def test_a_failed_comment_never_fails_the_run(self):
        os.environ["GH_FAIL"] = "1"
        for route, reason in (("bench", "needs_capture"), ("owner", "classifier_failed")):
            self.assertEqual(self.post({"issue": 7, "source": "issue", "event": "triaged", "route": route, "reason": reason}),
                             {"posted": False, "reason": "issue_comment_failed"}, reason)


class WiringTests(unittest.TestCase):
    """The workflow's shape: the intake first, a read-only classifier, the gate's output as the outcome, the comment
    from gate output only, and the pack's bindings."""

    def doc(self):
        return contracts.load(ROOT / "rcf-triage" / "rcf-triage.yaml")

    def test_the_nodes_and_the_outcome(self):
        doc = self.doc()
        top = {n["id"]: n for n in doc["nodes"]}
        self.assertEqual(list(top), ["request", "routes", "classify", "route", "issue-triaged", "classify-failed",
                                     "issue-unclassified"])
        self.assertEqual(doc["returns"], {"node": "route", "outcome": "route", "summary": "reason"})
        self.assertIs(doc["inputs"]["issue"]["required"], True)
        self.assertIn(TRIAGE, doc["inputs"]["issue"]["description"])
        self.assertIs(doc["mutates_checkout"], False)
        self.assertEqual(top["routes"]["depends_on"], ["request"])
        self.assertEqual(top["classify"]["depends_on"], ["routes"])
        self.assertEqual(top["route"]["depends_on"], ["classify"])
        self.assertEqual(top["route"]["with"], {"classification": "$classify.output"})
        for ident in ("request", "routes", "route", "classify-failed"):
            self.assertNotIn("command", top[ident])
        scripts = {p.stem for p in (ROOT / "rcf-triage" / "scripts").glob("*.ts")}
        self.assertEqual(scripts, {"request", "routes", "route", "classify-failed", "issue-comment"})
        for stem in ("request", "routes", "route", "classify-failed"):
            action = "triage_" + stem.replace("-", "_")
            self.assertIn('run("' + action + '")', (ROOT / "rcf-triage" / "scripts" / (stem + ".ts")).read_text(encoding="utf-8"))
        self.assertEqual(sorted(triage.ACTIONS), sorted("triage_" + s for s in ("request", "routes", "route", "classify_failed")))

    def test_a_failed_classifier_reaches_the_owner_comment(self):
        top = {n["id"]: n for n in self.doc()["nodes"]}
        # one_success: after a failed classify (routes completed), never after a refused intake (both skipped).
        self.assertEqual((top["classify-failed"]["depends_on"], top["classify-failed"]["trigger_rule"]),
                         (["routes", "classify"], "one_success"))
        self.assertNotIn("with", top["classify-failed"])  # a failed node's output is never read
        node = top["issue-unclassified"]
        self.assertEqual((node["depends_on"], node["when"]), (["request", "classify-failed"], "$classify-failed.output.failed == true"))
        self.assertEqual(node["with"], {"event": "triaged", "issue": "$request.output.issue", "source": "$request.output.source",
                                        "route": "owner", "reason": "classifier_failed"})
        self.assertEqual(node["script"], "issue-comment")

    def test_the_classifier_is_read_only_with_project_settings_and_no_network(self):
        doc = self.doc()
        agents = [n for n in contracts.nodes(doc["nodes"]) if "command" in n or "prompt" in n]
        self.assertEqual([n["id"] for n in agents], ["classify"])
        node = agents[0]
        self.assertEqual((node["allowed_tools"], node["settingSources"]), (["Read", "Grep", "Glob"], ["project"]))
        self.assertEqual(doc["sandbox"]["network"]["allowedDomains"], [])
        self.assertFalse(doc["sandbox"]["allowUnsandboxedCommands"])
        for path in ("/dev/cu.*", "/dev/tty.*", "~/.archon/factory/signing", "~/.ssh"):
            self.assertIn(path, doc["sandbox"]["filesystem"]["denyRead"])

    def test_the_comment_reads_gate_output_only(self):
        node = {n["id"]: n for n in self.doc()["nodes"]}["issue-triaged"]
        self.assertEqual(node["with"], {"event": "triaged", "issue": "$request.output.issue", "source": "$request.output.source",
                                        "route": "$route.output.route", "reason": "$route.output.reason"})
        self.assertEqual(sorted(node["output_format"]["properties"]), ["posted", "reason"])
        script = (ROOT / "rcf-triage" / "scripts" / "issue-comment.ts").read_text(encoding="utf-8")
        self.assertIn('run("issue_comment", { workflow: "triage" })', script)

    def test_the_manifest_names_the_entrypoint(self):
        manifest = json.loads((ROOT / "archon-plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["entrypoints"]["rcf-triage"], "rcf-triage/rcf-triage.yaml")

    def test_the_pack_binds_the_label_and_one_run_ended_binding_per_route(self):
        text = (ROOT / ".pack" / "pack.yaml").read_text(encoding="utf-8")
        self.assertIn('{ field: label.name, equals: "' + TRIAGE + '" }', text)
        self.assertIn("  triage-from-label:\n    workflow: rcf-triage\n", text)
        for route in ("deliver", "bench", "analyze"):
            block = ("  " + route + "-after-triage:\n    workflow: rcf-" + route + "\n    resource: " + route
                     + "\n    overlap: queue\n    run_ended:\n      workflow: rcf-triage\n      outcome: " + route
                     + "\n    inputs:\n      issue: { input: issue }\n")
            self.assertIn(block, text)
        self.assertEqual(text.count("run_ended:"), 3)
        self.assertEqual(text.count("issue: { input: issue }"), 3)
        self.assertNotIn("outcome: owner", text)  # owner starts nothing


if __name__ == "__main__":
    unittest.main()
