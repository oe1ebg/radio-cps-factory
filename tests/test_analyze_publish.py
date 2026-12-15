"""rcf-analyze publication (docs/analyze.md, Publication): the policy key, the fresh base before the result, one
analysis at a time per repository, and the publish gate. The remote is a bare repository in a temporary folder; gh is
a stand-in. Names and values are invented."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / ".shared"))
import forgefake as F  # noqa: E402
import test_analyze as base  # noqa: E402  (the module: discovery would run its classes again)
import analyze  # noqa: E402
import analyze_gates  # noqa: E402
import rcf  # noqa: E402

BRANCH = analyze_gates.RUN_BRANCH_PREFIX + "abcdef01"
PR_URL = F.pr_url(1)
OTHER_RUN = "0f0f0f0f-0000-4000-8000-000000000000"


class PublicationPolicyTests(unittest.TestCase):
    def check(self, policy):
        analyze.validate_analyze(policy, rcf.matches, rcf.validate_commands, rcf.safe_argv, rcf.plain_relative)

    def test_publication_ready_is_off_by_default_and_needs_a_pull_request(self):
        self.assertFalse(analyze.publication_ready(base.analyze_policy()))
        self.check(base.whole_policy(publication="pull-request", publication_ready=True))
        self.check(base.whole_policy(publication_ready=False))
        for name, policy in {"string": base.whole_policy(publication="pull-request", publication_ready="true"),
                             "number": base.whole_policy(publication="pull-request", publication_ready=1),
                             "local": base.whole_policy(publication="local", publication_ready=True),
                             "default local": base.whole_policy(publication_ready=True)}.items():
            with self.subTest(name), self.assertRaises(ValueError):
                self.check(policy)

    def test_local_and_pull_request_pass_and_local_is_the_default(self):
        for value in ("local", "pull-request"):
            self.check(base.whole_policy(publication=value))
        self.check({**base.whole_policy(), "target_remote": "upstream", "target_branch": "release/2"})
        self.assertEqual(analyze.publication(base.analyze_policy()), "local")

    def test_any_other_value_is_a_policy_error(self):
        cases = {"push": base.whole_policy(publication="push"), "none": base.whole_policy(publication="none"),
                 "empty": base.whole_policy(publication=""), "list": base.whole_policy(publication=["local"]),
                 "bool": base.whole_policy(publication=True),
                 "branch option": {**base.whole_policy(), "target_branch": "-x"},
                 "branch up": {**base.whole_policy(), "target_branch": "a/../b"},
                 "remote type": {**base.whole_policy(), "target_remote": 1}}
        for name, policy in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                self.check(policy)
        with self.assertRaises(ValueError):
            rcf.validate_policy({**base.DELIVERY, "analyze": base.analyze_policy(publication="push")})


class TopicPolicyTests(unittest.TestCase):
    def policy(self, without=(), **overrides):
        policy = base.whole_policy(**{"publication": "pull-request", "notes_dir": "docs/notes",
                                      "new_id": "U-{issue}{suffix}", "lock": "topic", **overrides})
        for key in ("notes_path", *without):
            del policy["analyze"][key]
        return policy

    def check(self, policy):
        analyze.validate_analyze(policy, rcf.matches, rcf.validate_commands, rcf.safe_argv, rcf.plain_relative)

    def test_repository_is_the_default_and_topic_needs_what_keeps_results_apart(self):
        self.assertEqual(analyze.lock_mode(base.analyze_policy()), "repository")
        self.check(base.whole_policy(lock="repository"))
        self.check(self.policy())
        with_notes_path = self.policy()
        del with_notes_path["analyze"]["notes_dir"]
        with_notes_path["analyze"]["notes_path"] = "docs/notes.md"
        cases = {"other value": self.policy(lock="run"), "local": self.policy(publication="local"),
                 "no publication": self.policy(without=("publication",)), "no new_id": self.policy(without=("new_id",)),
                 "notes_path": with_notes_path}
        for name, policy in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                self.check(policy)

    def test_scopes_overlap_by_equal_entries_and_folders(self):
        for a, b, overlap in (("a/x", "a/x", True), ("a/", "a/b/x", True), ("a/b/", "a/", True), ("a/x", "a/y", False),
                              ("a/v5/", "a/v50/x", False), ("a/v5", "a/v5/", False)):
            with self.subTest((a, b)):
                self.assertEqual(analyze.scopes_overlap([a], [b]), overlap)
                self.assertEqual(analyze.scopes_overlap([b], ["z", a]), overlap)


class PublishCase(base.AnalyzeCase):
    """The checkout of AnalyzeCase with a bare remote that holds main, the run's branch cut from it, the repository's
    lock in memory and a gh stand-in."""
    PUBLICATION = "pull-request"

    def setUp(self):
        super().setUp()
        F.isolate_forge(self)
        self.origin = self.root / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        self.git("remote", "add", "origin", str(self.origin))
        self.write_policy(publication=self.PUBLICATION)
        self.git("commit", "-qam", "policy")
        self.git("push", "-q", "origin", "main")
        self.git("switch", "-q", "-c", BRANCH)
        self.lock = base.MemoryState()
        self.topics = base.MemoryState()
        self.pr_records: dict[str, base.MemoryState] = {}
        self.alive = {OTHER_RUN: True}
        self.listed, self.listed_exit = "[]", 0
        self.gh_calls: list[list[str]] = []
        self.views: list[dict] = []  # answers of `gh pr view`; the last one repeats
        self.typed = F.Forge()
        rcf.FORGE_MEMO.clear()
        self.gates = self.make()

    def make(self):
        gates = super().make()
        if hasattr(self, "lock"):
            gates._lock_state, gates._topic_state = self.lock, self.topics
            gates.pr_scope_state = lambda name: self.pr_records.setdefault(name, base.MemoryState())
        gates.live = lambda run: self.alive.get(run, False)
        return gates

    @contextmanager
    def forge(self):
        real = rcf.execute

        def fake(argv, *args, **kwargs):
            if argv[0] == "gh":
                self.gh_calls.append(list(argv))
                if argv[1:3] == ["pr", "list"]:
                    return {"argv": argv, "exit_code": self.listed_exit, "stdout": self.listed, "stderr": "",
                            "timed_out": False}
                if argv[1:3] == ["pr", "view"] and self.views:
                    answer = self.views.pop(0) if len(self.views) > 1 else self.views[0]
                    return {"argv": argv, "exit_code": 0, "stdout": json.dumps(answer), "stderr": "", "timed_out": False}
                raise AssertionError("unexpected gh call " + " ".join(argv[:3]))
            return real(argv, *args, **kwargs)
        self.typed.other = fake
        with patch.object(rcf, "execute", self.typed):
            yield

    def advance_target(self, name="docs/other.md"):
        """Another change lands on the remote's main."""
        self.git("switch", "-q", "-c", "elsewhere", "main")
        self.write(name, "# Other\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "docs: other")
        self.git("push", "-q", "origin", "elsewhere:main")
        self.git("switch", "-q", BRANCH)
        self.git("branch", "-q", "-D", "elsewhere")
        return self.remote_main()

    def remote_main(self):
        return subprocess.run(["git", "rev-parse", "main"], cwd=self.origin, check=True, capture_output=True,
                              text=True).stdout.strip()

    def remote_has_branch(self):
        return bool(subprocess.run(["git", "branch", "--list", BRANCH], cwd=self.origin, check=True,
                                   capture_output=True, text=True).stdout.strip())

    def head(self):
        return self.git("rev-parse", "HEAD").strip()

    def started(self):
        with self.forge():
            return super().started()

    def settled(self, before_settle=None):
        self.started()
        self.one_loop()
        if before_settle:
            before_settle()
        with self.forge():
            return self.gates.analyze_settle({})

    def committed(self, before_settle=None):
        self.settled(before_settle)
        self.write("docs/header.md", "# Header\n\nThe header block is 16 bytes long [C].\n")
        self.write("docs/notes.md", "# Notes\n\n" + base.notes_line())
        self.write("tests/test_header.py", base.TEST_SOURCE)
        self.reviewed()
        checked = self.gates.analyze_result_check({})
        self.assertEqual(checked["status"], "COMMITTED", checked["reason"])
        self.gates.analyze_finish({})
        return checked

    def publish(self):
        with self.forge():
            published = self.gates.analyze_publish({})
        self.assertEqual(base.conforms("publish", published), [])
        return published


class FreshBaseTests(PublishCase):
    def test_settle_fast_forwards_a_branch_without_own_commits_and_counts_the_coverage_again(self):
        target = []
        self.settled(lambda: target.append(self.advance_target()))
        fresh = self.state.value["fresh_base"]
        self.assertEqual((fresh["fresh"], fresh["moved"], fresh["target_sha"]), (True, True, target[0]))
        self.assertEqual(self.head(), target[0])
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "HEAD").strip(), BRANCH)
        self.assertEqual(fresh["coverage_before"], {"covered": 2, "total": 2})  # preflight counted 1/2
        self.assertEqual(self.state.value["context"]["coverage_before"], {"covered": 1, "total": 2})
        self.assertEqual(self.artifact("fresh-base.json")["target_sha"], target[0])

    def test_an_unmoved_target_is_fresh_and_keeps_the_coverage_of_preflight(self):
        self.settled()
        fresh = self.state.value["fresh_base"]
        self.assertEqual((fresh["fresh"], fresh["moved"], fresh["coverage_before"]), (True, False, None))
        self.assertEqual(self.gates.coverage_before(self.state.value), {"covered": 1, "total": 2})

    def test_a_branch_with_a_commit_of_its_own_keeps_its_base(self):
        def own_commit():
            self.advance_target()
            self.write("docs/own.md", "# Own\n")
            self.git("add", "-A")
            self.git("commit", "-qm", "docs: own")
        self.settled(own_commit)
        head = self.head()
        fresh = self.state.value["fresh_base"]
        self.assertEqual((fresh["fresh"], fresh["moved"]), (False, False))
        self.assertIn("commits of its own", fresh["reason"])
        self.assertEqual(self.head(), head)

    def test_a_tracked_change_keeps_the_base(self):
        self.settled(lambda: (self.advance_target(), self.write("docs/index.md", "# Changed\n")))
        fresh = self.state.value["fresh_base"]
        self.assertFalse(fresh["fresh"])
        self.assertIn("tracked changes", fresh["reason"])

    def test_a_failed_fetch_keeps_the_base_and_records_not_fresh(self):
        head = []
        self.settled(lambda: (self.git("remote", "remove", "origin"), head.append(self.head())))
        fresh = self.state.value["fresh_base"]
        self.assertEqual((fresh["fresh"], fresh["target_sha"]), (False, ""))
        self.assertIn("Fetching main from origin failed", fresh["reason"])
        self.assertEqual(self.head(), head[0])

    def test_without_candidates_settle_leaves_the_branch_alone(self):
        self.started()
        self.one_loop(static={"hypotheses": []})
        self.advance_target()
        head = self.head()
        with self.forge():
            self.assertFalse(self.gates.analyze_settle({})["write"])
        self.assertNotIn("fresh_base", self.state.value)
        self.assertEqual(self.head(), head)


class OneAnalysisTests(PublishCase):
    def test_an_open_result_pr_stops_preflight(self):
        self.listed = json.dumps([{"number": 3, "headRefName": "feature/x"},
                                  {"number": 12, "headRefName": analyze_gates.RUN_BRANCH_PREFIX + "0123"}])
        with self.forge():
            result = self.gates.analyze_preflight({})
        self.assertFalse(result["ready"])
        self.assertIn(analyze_gates.OPEN_PR.format(12), result["problems"])
        self.assertEqual(self.lock.value, {})  # not taken
        listed = self.gh_calls[0]
        self.assertEqual(listed[:4], ["gh", "pr", "list", "--state"])
        self.assertEqual(listed[listed.index("--repo") + 1], "example.invalid/owner/project")

    def test_other_open_prs_do_not_stop_it(self):
        self.listed = json.dumps([{"number": 3, "headRefName": "feature/x"}])
        result = self.started()
        self.assertTrue(result["ready"])

    def test_gh_that_fails_stops_preflight(self):
        for listed, code in (("", 1), ("not json", 0), ('{"number": 1}', 0)):
            with self.subTest(listed):
                self.listed, self.listed_exit = listed, code
                with self.forge():
                    result = self.gates.analyze_preflight({})
                self.assertFalse(result["ready"])
                self.assertIn(analyze_gates.PR_LIST_FAILED, result["problems"])

    def test_local_mode_asks_gh_nothing_and_takes_no_lock(self):
        self.write_policy(publication="local")
        self.git("commit", "-qam", "local")
        self.started()
        self.assertEqual((self.gh_calls, self.lock.value), ([], {}))
        self.assertNotIn("lock", self.state.value)

    def test_preflight_takes_the_lock_and_publish_releases_it_after_finish(self):
        # finish keeps the lock: between finish and the PR, a new run must not pass preflight.
        self.started()
        self.assertEqual(self.lock.value["run_id"], base.RUN_ID)
        self.gates.analyze_finish({})
        self.assertEqual(self.lock.value["run_id"], base.RUN_ID)
        self.assertNotIn("lock", self.artifact("finish.json"))
        self.gates.analyze_publish({})
        self.assertEqual(self.lock.value, {})
        self.assertEqual(self.artifact("publication.json")["lock"], "released")

    def test_a_live_holder_stops_preflight(self):
        self.lock.value = {"run_id": OTHER_RUN, "taken_at": "2026-01-01T00:00:00Z"}
        with self.forge():
            result = self.gates.analyze_preflight({})
        self.assertFalse(result["ready"])
        self.assertIn(analyze_gates.LOCK_HELD, result["problems"])
        self.assertEqual(self.lock.value["run_id"], OTHER_RUN)

    def test_a_holder_that_ended_is_taken_over(self):
        self.lock.value = {"run_id": OTHER_RUN, "taken_at": "2026-01-01T00:00:00Z"}
        self.alive[OTHER_RUN] = False
        self.started()
        self.assertEqual((self.lock.value["run_id"], self.lock.value["took_over"]), (base.RUN_ID, OTHER_RUN))

    def test_a_lost_compare_and_set_stops_preflight(self):
        def conflict(revision, value):
            raise ValueError("CAS conflict")
        self.lock.put = conflict
        with self.forge():
            result = self.gates.analyze_preflight({})
        self.assertFalse(result["ready"])
        self.assertTrue(any(p.startswith(analyze_gates.LOCK_HELD) for p in result["problems"]))

    def test_publish_releases_only_its_own_lock(self):
        self.started()
        self.lock.value = {"run_id": OTHER_RUN, "taken_at": "2026-01-01T00:00:00Z"}
        self.gates.analyze_finish({})
        self.gates.analyze_publish({})
        self.assertEqual(self.lock.value["run_id"], OTHER_RUN)
        self.assertEqual(self.artifact("publication.json")["lock"], "not held")

    def test_a_doubt_keeps_the_lock(self):
        self.started()

        def broken():
            raise ValueError("State read failed")
        self.lock.get = broken
        self.gates.analyze_finish({})
        self.gates.analyze_publish({})
        self.assertTrue(self.artifact("publication.json")["lock"].startswith("kept"))
        self.assertEqual(self.lock.value["run_id"], base.RUN_ID)


class PublishTests(PublishCase):
    def test_a_committed_result_is_pushed_and_opened_as_a_draft_pr(self):
        self.committed()
        commit = self.head()
        published = self.publish()
        self.assertEqual((published["status"], published["pr_url"]), ("PR_OPEN", PR_URL), published["reason"])
        self.assertFalse(published["ready_due"])  # publication_ready is off: the ready node does not run
        with self.forge():
            self.assertEqual(self.gates.analyze_ready({})["status"], "SKIPPED")
        self.assertIn("This PR stays a draft", (self.root / "artifacts" / "pr-body.md").read_text(encoding="utf-8"))
        self.assertTrue(self.remote_has_branch())
        pushed = subprocess.run(["git", "rev-parse", BRANCH], cwd=self.origin, check=True, capture_output=True,
                                text=True).stdout.strip()
        self.assertEqual(pushed, commit)
        (op, created), = self.typed.writes()  # one write: nothing is marked ready, nothing is merged
        self.assertEqual((op, created["draft"], created["base"], created["head"], created["headRevision"]),
                         ("pr.create", True, "main", BRANCH, commit))
        self.assertEqual((created["repo"], created["headRepo"]), (F.REPO, F.REPO))
        self.assertEqual(created["body"], (self.root / "artifacts" / "pr-body.md").read_text(encoding="utf-8"))
        self.assertEqual(self.state.value["publication"], {"status": "PR_OPEN", "branch": BRANCH, "pr_url": PR_URL})
        self.assertEqual(self.artifact("publication.json")["status"], "PR_OPEN")
        final = self.gates.analyze_result({})
        self.assertEqual((final["ok"], final["status"]), (True, "COMMITTED"))
        self.assertEqual(([m["name"] for m in final["metrics"]], final["metric_dimensions"]),
                         (["rcf.runs"], [{"workflow": "rcf-analyze", "outcome": "rcf-analyze/committed"}]))
        self.assertIn(PR_URL, (self.root / "artifacts" / "report.md").read_text(encoding="utf-8"))

    def listed_in_publish(self):
        return [c for c in self.gh_calls if c[1:3] == ["pr", "list"]]

    def test_a_result_while_a_live_run_holds_the_lock_is_not_published(self):
        self.committed()
        self.lock.value = {"run_id": OTHER_RUN, "taken_at": "2026-01-01T00:00:00Z"}
        self.gh_calls.clear()
        published = self.publish()
        self.assertEqual(published["status"], "NOT_PUBLISHED")
        self.assertIn(analyze_gates.LOCK_HELD, published["reason"])
        self.assertFalse(self.remote_has_branch())
        self.assertEqual(self.lock.value["run_id"], OTHER_RUN)
        self.assertEqual(self.gh_calls, [])

    def test_a_resumed_publish_takes_the_released_lock_and_opens_the_pr(self):
        for holder in ({}, {"run_id": OTHER_RUN, "taken_at": "2026-01-01T00:00:00Z"}):
            with self.subTest(holder=holder):
                self.setUp()
                self.alive[OTHER_RUN] = False
                self.committed()
                self.lock.value = dict(holder)  # an earlier publish pass released it, or a later run ended with it
                self.gh_calls.clear()
                published = self.publish()
                self.assertEqual(published["status"], "PR_OPEN", published["reason"])
                self.assertTrue(self.remote_has_branch())
                self.assertEqual([c[1:3] for c in self.gh_calls], [["pr", "list"]])
                self.assertEqual(len(self.typed.of("pr.create")), 1)
                self.assertEqual(self.lock.value, {})
                self.assertEqual(self.artifact("publication.json")["lock"], "released")

    def test_a_held_lock_publishes_without_listing_prs(self):
        self.committed()
        self.gh_calls.clear()
        self.assertEqual(self.publish()["status"], "PR_OPEN")
        self.assertEqual(self.listed_in_publish(), [])

    def test_a_retaken_lock_is_not_published_while_a_result_pr_may_be_open(self):
        cases = {"open PR": ("[" + json.dumps({"number": 7, "headRefName": analyze_gates.RUN_BRANCH_PREFIX + "0123"})
                             + "]", 0, analyze_gates.OPEN_PR.format(7)),
                 "gh fails": ("", 1, analyze_gates.PR_LIST_FAILED)}
        for name, (listed, exit_code, reason) in cases.items():
            with self.subTest(name):
                self.setUp()
                self.committed()
                self.lock.value = {}
                self.listed, self.listed_exit = listed, exit_code
                published = self.publish()
                self.assertEqual(published["status"], "NOT_PUBLISHED")
                self.assertIn(reason, published["reason"])
                self.assertFalse(self.remote_has_branch())
                self.assertEqual(self.lock.value, {})

    def test_a_lost_compare_and_set_in_publish_is_not_published(self):
        self.committed()
        self.lock.value = {}

        def conflict(revision, value):
            raise ValueError("CAS conflict")
        self.lock.put = conflict
        published = self.publish()
        self.assertEqual(published["status"], "NOT_PUBLISHED")
        self.assertIn(analyze_gates.LOCK_HELD, published["reason"])
        self.assertFalse(self.remote_has_branch())

    def test_the_body_holds_fixed_fields_and_counts_only(self):
        self.started()
        self.gates.analyze_request({"message": "How long is the header block?"})
        self.one_loop()
        with self.forge():
            self.gates.analyze_settle({})
        self.write("docs/header.md", "# Header\n\nThe header block is 16 bytes long [C].\n")
        self.write("docs/notes.md", "# Notes\n\n" + base.notes_line())
        self.write("tests/test_header.py", base.TEST_SOURCE)
        self.reviewed()
        self.gates.analyze_result_check({})
        self.gates.analyze_finish({})
        self.assertEqual(self.publish()["status"], "PR_OPEN")
        body = (self.root / "artifacts" / "pr-body.md").read_text(encoding="utf-8")
        for words in ("| Status | COMMITTED |", "| Confirmed findings | 1 |", "| Coverage before | 1/2 |",
                      "| Coverage after | 2/2 |", "| Open questions | 0 |", "| Test files | 1 |"):
            self.assertIn(words, body)
        for words in (base.LOCATION, "header block?", "test_header.py"):  # no finding text, question or test name
            self.assertNotIn(words, body)
        self.assertNotIn("#", body.splitlines()[-1])  # no issue: no closing line

    def reviewed_result(self, *rounds):
        self.settled()
        self.write("docs/header.md", "# Header\n\nThe header block is 16 bytes long [C].\n")
        self.write("docs/notes.md", "# Notes\n\n" + base.notes_line())
        self.write("tests/test_header.py", base.TEST_SOURCE)
        for findings in rounds:
            self.reviewed({"evidence": findings})
        checked = self.gates.analyze_result_check({"decision": {"decision": "approve", "text": ""}})
        self.assertEqual(checked["status"], "COMMITTED", checked["reason"])
        self.gates.analyze_finish({})
        self.assertEqual(self.publish()["status"], "PR_OPEN")
        return (self.root / "artifacts" / "pr-body.md").read_text(encoding="utf-8")

    def test_the_body_holds_the_review_counts_and_no_review_text(self):
        notes = [base.finding(severity="note", text="The title could be shorter."),
                 base.finding(severity="note", text="Compare /home/someone/x.")]
        body = self.reviewed_result([base.finding(), *notes, base.finding(line=99)], [])
        self.assertIn("| Review | rounds: 2, kept: 1, notes: 2, refused: 1 |", body)
        for text in (body, json.dumps(self.artifact("publication.json"))):
            for words in ("shorter", "someone", "docs/header.md", "R1 (round 1)"):
                self.assertNotIn(words, text)

    def test_a_body_the_allowlist_withholds_pushes_nothing(self):
        self.committed()
        state = self.state.value
        state["result_check"]["confirmed"] = "16 bytes from the Zentrolix tool"
        published = self.refused("The outbound allowlist withheld the PR (allow_value)")
        record = self.artifact("publication.json")
        self.assertEqual(record["leaks"], [{"field": "body", "reasons": ["allow_value"]}])
        self.assertNotIn("Zentrolix", json.dumps([record, published]))

    def test_fixes_only_for_a_complete_result_from_an_issue(self):
        self.committed()
        cases = (({"issue": 7, "source": "issue"}, 0, "Fixes #7"), ({"issue": 7, "source": "issue"}, 1, "Refs #7"),
                 ({"issue": 0, "source": "message"}, 0, None))
        for request, open_count, last in cases:
            with self.subTest(last):
                state = json.loads(json.dumps(self.state.value))
                state["request"] = request
                state["settled"]["open"] = open_count
                _, body = self.gates.pr_text(state)
                tail = body.rstrip("\n").splitlines()[-1]
                if last:
                    self.assertEqual(tail, last)
                else:
                    self.assertNotIn("#", tail)
        state = json.loads(json.dumps(self.state.value))
        state.update(request={"issue": 7, "source": "issue"})
        state["result_check"]["status"] = "UNCONFIRMED"
        self.assertTrue(self.gates.pr_text(state)[1].rstrip("\n").endswith("Refs #7"))

    def refused(self, reason):
        published = self.publish()
        self.assertEqual(published["status"], "NOT_PUBLISHED")
        self.assertIn(reason, published["reason"])
        self.assertFalse(self.remote_has_branch())
        self.assertEqual(self.typed.writes(), [])
        final = self.gates.analyze_result({})
        self.assertEqual((final["ok"], final["status"]), (False, "NOT_PUBLISHED"))
        self.assertIn(reason, final["reason"])
        return published

    def test_a_base_that_is_not_fresh_is_not_published(self):
        self.committed(lambda: self.git("remote", "set-url", "origin", str(self.root / "missing.git")))
        self.git("remote", "set-url", "origin", str(self.origin))
        self.refused("not built on a fresh base")

    def test_a_target_that_moved_keeps_the_result_local(self):
        self.committed()
        self.advance_target("docs/later.md")
        self.refused(analyze_gates.TARGET_MOVED)

    def test_an_unsigned_commit_is_not_published(self):
        self.committed()
        self.write("docs/extra.md", "# Extra\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "docs: extra")
        revision, value = self.state.get()
        value["result_check"]["commit"] = self.head()
        self.state.put(revision, value)
        self.refused("lack the automation signature")

    def test_the_deny_list_scan_withholds_the_built_pr_with_reason_codes_only(self):
        self.started()
        self.gates.analyze_request({"message": "Why does /home/someone/data hold it?"})
        self.one_loop()
        with self.forge():
            self.gates.analyze_settle({})
        self.write("docs/header.md", "# Header\n\nThe header block is 16 bytes long [C].\n")
        self.write("docs/notes.md", "# Notes\n\n" + base.notes_line())
        self.write("tests/test_header.py", base.TEST_SOURCE)
        self.reviewed()
        self.gates.analyze_result_check({})
        self.gates.analyze_finish({})
        with patch.object(rcf.Gates, "terms", lambda gates: ["graded find"]):  # a deny term in the built title
            published = self.refused("The outbound allowlist withheld the PR (deny_term)")
        self.assertEqual(self.typed.writes(), [])
        record = self.artifact("publication.json")
        self.assertEqual(record["leaks"], [{"field": "body", "reasons": ["deny_term"]}])
        self.assertNotIn("graded find", json.dumps([record, published]))

    def test_a_tracked_change_is_not_published(self):
        self.committed()
        self.write("docs/index.md", "# Changed\n")
        self.refused("tracked changes")

    def test_a_commit_that_is_not_head_is_not_published(self):
        self.committed()
        revision, value = self.state.get()
        value["result_check"]["commit"] = "0" * 40
        self.state.put(revision, value)
        self.refused("not HEAD")

    def test_the_target_branch_is_never_the_head(self):
        self.committed()
        self.git("switch", "-q", "-C", "main")
        self.refused("not on the run's result branch")

    def test_a_failed_pr_create_is_not_published_and_names_the_pushed_branch(self):
        self.committed()
        self.typed.fail = {"pr.create"}
        published = self.publish()
        self.assertEqual(published["status"], "NOT_PUBLISHED")
        self.assertIn("pushed", published["reason"])
        self.assertTrue(self.remote_has_branch())

    def test_another_repository_than_the_remotes_is_not_published(self):
        self.committed()
        rcf.FORGE_MEMO.clear()  # publish is its own gate process
        other = {"repo": {"host": "example.invalid", "path": "someone/else"}}
        with patch.dict(os.environ, {"ARCHON_RUN_REPOSITORY": json.dumps(other)}):
            self.refused("run's repository is example.invalid/someone/else")

    def test_another_account_is_not_published(self):
        self.committed()
        self.typed.login = "owner"
        with patch.dict(os.environ, {"FACTORY_GH_TOKEN": "tok-invented"}), \
                patch.object(rcf, "token_login", return_value=F.LOGIN):
            self.refused("acts as owner")

    def test_without_a_committed_result_nothing_is_pushed(self):
        self.started()
        self.one_loop(static={"hypotheses": []})
        with self.forge():
            self.gates.analyze_settle({})
        self.gates.analyze_finish({})
        published = self.publish()
        self.assertEqual((published["status"], self.gh_calls[1:]), ("SKIPPED", []))
        self.assertEqual(self.gates.analyze_result({})["status"], "OPEN")


class ApiStartTests(PublishCase):
    """Issue #446: Archon cuts archon/task-web-worker-<n> for a run started through the serve API. Preflight puts the
    checkout on the run's result branch (BRANCH), or refuses before any agent runs."""
    API = "archon/task-web-worker-1"

    def setUp(self):
        super().setUp()
        self.git("switch", "-q", "-c", self.API, "main")
        self.git("branch", "-q", "-D", BRANCH)

    def branch(self):
        return self.git("rev-parse", "--abbrev-ref", "HEAD").strip()

    def test_preflight_moves_to_the_result_branch_at_head_once(self):
        start = self.head()
        for _ in range(2):  # a gate that runs again finds the branch and changes nothing
            self.started()
            self.assertEqual((self.branch(), self.head()), (BRANCH, start))
            self.assertEqual(self.git("rev-parse", self.API).strip(), start)

    def test_a_taken_name_is_refused_before_the_coverage_and_the_lock(self):
        self.git("branch", BRANCH, "main")
        with self.forge(), patch.object(self.gates, "coverage") as coverage:
            result = self.gates.analyze_preflight({})
        self.assertFalse(result["ready"])
        problem, = result["problems"]
        self.assertIn("branch " + BRANCH + " could not be created", problem)
        self.assertEqual((self.branch(), self.lock.value, self.gh_calls), (self.API, {}, []))
        coverage.assert_not_called()

    def test_local_publication_keeps_the_branch(self):
        self.write_policy(publication="local")
        self.git("commit", "-qam", "local")
        self.started()
        self.assertEqual(self.branch(), self.API)

    def test_lock_topic_moves_too(self):
        policy = base.whole_policy(publication="pull-request", **TopicLockTests.TOPIC)
        del policy["analyze"]["notes_path"]
        self.write(".archon/radio-cps-factory.json", json.dumps(policy))
        self.git("commit", "-qam", "topic")
        self.started()
        self.assertEqual(self.branch(), BRANCH)

    def test_the_result_is_published_from_the_result_branch(self):
        self.committed()
        published = self.publish()
        self.assertEqual(published["status"], "PR_OPEN", published["reason"])
        self.assertEqual(self.artifact("publication.json")["branch"], BRANCH)
        self.assertTrue(self.remote_has_branch())
        (_, created), = self.typed.writes()
        self.assertEqual(created["head"], BRANCH)


class TopicLockTests(PublishCase):
    """analyze.lock "topic": this run and others share the lock documents and the PR records."""
    TOPIC = {"lock": "topic", "notes_dir": "docs/notes", "new_id": "U-{issue}{suffix}"}
    SCOPE = "sample-a.bin"

    def setUp(self):
        super().setUp()
        policy = base.whole_policy(publication="pull-request", **self.TOPIC)
        del policy["analyze"]["notes_path"]
        self.write(".archon/radio-cps-factory.json", json.dumps(policy))
        self.git("commit", "-qam", "topic")
        self.git("push", "-q", "origin", "HEAD:main")

    def holder(self, *entries, question="99", run=OTHER_RUN):
        self.topics.value = {"holders": {run: {"entries": list(entries), "question": question, "taken_at": "-"}}}

    def lock_gate(self, *scope):
        with self.forge():
            result = self.gates.analyze_lock({"survey": {"scope": list(scope), "scope_note": "", "subjects": [],
                                                         "hypotheses": []}})
        self.assertEqual(base.conforms("lock", result), [])
        return result

    def locked(self, *scope):
        self.started()
        return self.lock_gate(*scope)

    def holders(self):
        return sorted(self.topics.value.get("holders", {}))

    def result_pr(self, number=7, **record):
        branch = analyze_gates.RUN_BRANCH_PREFIX + "0123"
        self.listed = json.dumps([{"number": number, "headRefName": branch}])
        if record:
            store = self.pr_records["0123"] = base.MemoryState()
            store.value = {"schema_version": 1, "branch": branch, "run_id": OTHER_RUN, "question": "99", **record}

    def test_preflight_leaves_the_lock_and_the_open_prs_to_the_lock_gate(self):
        self.result_pr()
        self.holder("sample-a.bin")
        self.started()
        self.assertEqual((self.gh_calls, self.lock.value, self.holders()), ([], {}, [OTHER_RUN]))

    def test_disjoint_scopes_both_take_their_locks(self):
        self.holder("sub/")
        result = self.locked(self.SCOPE)
        self.assertEqual((result["ready"], result["mode"], result["entries"]), (True, "topic", 1))
        self.assertEqual(self.holders(), sorted([OTHER_RUN, base.RUN_ID]))
        self.assertEqual(self.lock.value, {})

    def test_an_overlapping_scope_or_the_same_question_stops_the_second_run(self):
        self.started()
        question = self.gates.question_key()
        cases = {"file in folder": (["sub/"], "99", ["sub/sample-b.bin"]),
                 "reversed order": (["sub/", "sample-a.bin"], "99", ["sample-a.bin", "sub/"]),
                 "same question": (["sub/"], question, ["sample-a.bin"])}
        for name, (held, asked, scope) in cases.items():
            with self.subTest(name):
                (self.root / "artifacts" / "scope.json").unlink(missing_ok=True)
                self.holder(*held, question=asked)
                result = self.lock_gate(*scope)
                self.assertEqual((result["ready"], result["problems"]), (False, [analyze_gates.TOPIC_HELD]))
                self.assertEqual(self.holders(), [OTHER_RUN])
        self.gates.analyze_finish({})
        self.assertEqual(self.publish()["status"], "SKIPPED")
        final = self.gates.analyze_result({})
        self.assertEqual((final["ok"], final["status"], final["codes"]), (False, "LOCKED", ""))
        self.assertIn(analyze_gates.TOPIC_HELD, final["reason"])
        self.assertEqual(self.holders(), [OTHER_RUN])

    def test_a_holder_that_ended_is_taken_over(self):
        self.holder(self.SCOPE)
        self.alive[OTHER_RUN] = False
        self.lock.value = {"run_id": OTHER_RUN, "taken_at": "-"}
        self.assertTrue(self.locked(self.SCOPE)["ready"])
        # Its resume finds it holds neither, so it must take and check again.
        self.assertEqual((self.holders(), self.lock.value), ([base.RUN_ID], {}))

    def test_a_live_repository_holder_stops_a_topic_run(self):
        self.lock.value = {"run_id": OTHER_RUN, "taken_at": "-"}
        result = self.locked(self.SCOPE)
        self.assertEqual((result["ready"], result["problems"]), (False, [analyze_gates.LOCK_HELD]))
        self.assertEqual((self.holders(), self.lock.value["run_id"]), ([], OTHER_RUN))

    def test_a_repository_lock_that_cannot_be_read_stops_a_topic_run(self):
        def unreadable():
            raise ValueError("State read failed")
        self.started()
        self.lock.get = unreadable
        self.assertFalse(self.lock_gate(self.SCOPE)["ready"])
        self.assertEqual(self.holders(), [])

    def test_a_repository_lock_taken_while_a_topic_run_takes_its_topic_is_seen(self):
        real = self.topics.put

        def put(revision, value):
            real(revision, value)
            if base.RUN_ID in value.get("holders", {}):
                self.lock.value = {"run_id": OTHER_RUN, "taken_at": "-"}
        self.topics.put = put
        self.assertEqual(self.locked(self.SCOPE)["problems"], [analyze_gates.LOCK_HELD])
        self.assertEqual(self.holders(), [])

    def test_a_run_without_a_result_releases_its_topic(self):
        self.assertTrue(self.locked(self.SCOPE)["ready"])
        self.gates.analyze_finish({})
        self.assertEqual(self.publish()["status"], "SKIPPED")
        self.assertEqual(self.holders(), [])

    def test_a_record_or_release_that_times_out_does_not_stop_publish(self):
        self.commit_result()
        real = self.topics.put

        def timeout(*_):
            raise subprocess.TimeoutExpired("archon", 30)

        def put(revision, value):  # the take before the push succeeds, the release does not
            if base.RUN_ID not in value.get("holders", {}):
                timeout()
            real(revision, value)
        self.topics.put = put
        record = base.MemoryState()
        record.put = timeout
        self.pr_records[BRANCH.removeprefix(analyze_gates.RUN_BRANCH_PREFIX)] = record
        published = self.publish()
        self.assertEqual((published["status"], published["pr_url"]), ("PR_OPEN", PR_URL), published["reason"])
        saved = self.artifact("publication.json")
        self.assertTrue(saved["scope_record"].startswith("failed:"), saved)
        self.assertTrue(saved["topic_lock"].startswith("kept:"), saved)

    def test_an_empty_scope_takes_the_repository_lock_unless_a_topic_is_held(self):
        self.holder("sub/")
        result = self.locked()
        self.assertEqual((result["ready"], result["mode"], result["problems"]),
                         (False, "repository", [analyze_gates.LOCK_HELD]))
        self.assertEqual((self.lock.value, self.holders()), ({}, [OTHER_RUN]))
        self.alive[OTHER_RUN] = False
        self.assertTrue(self.lock_gate()["ready"])
        self.assertEqual(self.lock.value["run_id"], base.RUN_ID)
        self.gates.analyze_publish({})
        self.assertEqual(self.lock.value, {})

    def test_an_empty_scope_is_stopped_by_any_open_result_pr(self):
        self.result_pr(entries=["sub/"])
        result = self.locked()
        self.assertEqual(result["problems"], [analyze_gates.OPEN_PR.format(7)])
        self.assertEqual(self.lock.value, {})

    def test_a_scope_too_long_to_record_takes_the_repository_lock(self):
        with patch.object(analyze_gates, "TOPIC_RECORD_MAX", 10):
            result = self.locked(self.SCOPE)
        self.assertEqual((result["ready"], result["mode"], self.lock.value["run_id"]), (True, "repository", base.RUN_ID))

    def test_a_lost_compare_and_set_is_tried_again_a_bounded_number_of_times(self):
        real, lost = self.topics.put, []

        def conflict(times):
            def put(revision, value):
                if len(lost) < times:
                    lost.append(1)
                    raise ValueError("CAS conflict")
                real(revision, value)
            return put
        self.topics.put = conflict(1)
        self.assertTrue(self.locked(self.SCOPE)["ready"])
        self.gates.release_topic()
        lost.clear()
        self.topics.put = conflict(analyze_gates.LOCK_TRIES)
        result = self.lock_gate(self.SCOPE)
        self.assertFalse(result["ready"])
        self.assertTrue(result["problems"][0].startswith(analyze_gates.TOPIC_HELD))
        self.assertEqual(len(lost), analyze_gates.LOCK_TRIES)

    def test_a_document_of_another_shape_stops_the_run_and_stays(self):
        self.topics.value = {"holders": ["?"]}
        self.assertFalse(self.locked(self.SCOPE)["ready"])
        self.assertEqual(self.topics.value, {"holders": ["?"]})

    def test_open_result_prs_block_by_their_recorded_scope(self):
        self.started()
        question = self.gates.question_key()
        open_pr = analyze_gates.OPEN_TOPIC_PR.format(7)
        cases = {"disjoint": ({"entries": ["sub/"]}, []),
                 "overlap": ({"entries": [self.SCOPE]}, [open_pr]),
                 "same question": ({"entries": ["sub/"], "question": question}, [open_pr]),
                 "no record": ({}, [open_pr]),
                 "other branch": ({"entries": ["sub/"], "branch": "x"}, [open_pr]),
                 "other shape": ({"entries": "sub/"}, [open_pr])}
        for name, (record, problems) in cases.items():
            with self.subTest(name):
                self.pr_records.clear()
                self.result_pr(**record)
                result = self.lock_gate(self.SCOPE)
                self.assertEqual(result["problems"], problems)
                self.assertEqual(self.holders(), [] if problems else [base.RUN_ID])
                self.gates.release_topic()
        self.listed_exit = 1
        self.assertEqual(self.lock_gate(self.SCOPE)["problems"], [analyze_gates.PR_LIST_FAILED])

    def commit_result(self):
        self.assertTrue(self.locked(self.SCOPE)["ready"])
        self.one_loop()
        with self.forge():
            notes = self.gates.analyze_settle({})["notes_path"]
        self.write("docs/header.md", "# Header\n\nThe header block is 16 bytes long [C].\n")
        self.write(notes, "# Notes\n\n" + base.notes_line())
        self.write("tests/test_header.py", base.TEST_SOURCE)
        self.reviewed()
        checked = self.gates.analyze_result_check({})
        self.assertEqual(checked["status"], "COMMITTED", checked["reason"])
        self.gates.analyze_finish({})

    def test_publish_records_the_scope_before_the_pr_and_releases_the_topic(self):
        self.commit_result()
        seen = []
        real = rcf.forge_call

        def watch(cwd, repo, op, request):
            if op == "pr.create":
                seen.append(self.gates.pr_scope(BRANCH))
            return real(cwd, repo, op, request)
        with patch.object(rcf, "forge_call", watch):
            published = self.publish()
        self.assertEqual(published["status"], "PR_OPEN", published["reason"])
        self.assertEqual((seen[0]["entries"], seen[0]["question"]), ([self.SCOPE], self.gates.question_key()))
        self.assertEqual(self.holders(), [])
        record = self.artifact("publication.json")
        self.assertEqual((record["topic_lock"], record["scope_record"]), ("released", "written"))

    def test_a_resumed_publish_retakes_the_same_scope_and_checks_again(self):
        cases = {"free": (None, None, "PR_OPEN"),
                 "disjoint holder": ("sub/", None, "PR_OPEN"),
                 "overlapping holder": (self.SCOPE, None, analyze_gates.TOPIC_HELD),
                 "overlapping PR": (None, [self.SCOPE], analyze_gates.OPEN_TOPIC_PR.format(7))}
        for name, (held, pr, expected) in cases.items():
            with self.subTest(name):
                self.setUp()
                self.commit_result()
                self.topics.value = {}  # an earlier publish pass released it
                if held:
                    self.holder(held)
                if pr:
                    self.result_pr(entries=pr)
                published = self.publish()
                if expected == "PR_OPEN":
                    self.assertEqual(published["status"], expected, published["reason"])
                else:
                    self.assertIn(expected, published["reason"])
                    self.assertFalse(self.remote_has_branch())
                self.assertEqual(self.holders(), [OTHER_RUN] if held else [])

    def test_a_publish_that_still_holds_its_topic_checks_again(self):
        def repository_run():
            self.lock.value = {"run_id": OTHER_RUN, "taken_at": "-"}
        cases = {"repository holder": (repository_run, analyze_gates.LOCK_HELD),
                 "PR without a record": (self.result_pr, analyze_gates.OPEN_TOPIC_PR.format(7))}
        for name, (appear, expected) in cases.items():
            with self.subTest(name):
                self.setUp()
                self.commit_result()
                self.assertEqual(self.holders(), [base.RUN_ID])
                appear()
                published = self.publish()
                self.assertEqual(published["status"], "NOT_PUBLISHED", published["reason"])
                self.assertIn(expected, published["reason"])
                self.assertFalse(self.remote_has_branch())


class TopicBesideRepositoryTests(PublishCase):
    """A run with lock "repository" (the default) while other runs use lock "topic"."""

    def test_the_lock_gate_passes_and_touches_nothing(self):
        self.started()
        self.gh_calls.clear()
        before = dict(self.lock.value)
        self.assertEqual(self.gates.analyze_lock({}),
                         {"ready": True, "problems": [], "mode": "repository", "entries": 0})
        self.assertEqual((self.gh_calls, self.lock.value, self.topics.revision), ([], before, 0))
        self.assertNotIn("lock_step", self.state.value)

    def test_a_live_topic_holder_stops_preflight(self):
        self.topics.value = {"holders": {OTHER_RUN: {"entries": ["sub/"], "question": "99", "taken_at": "-"}}}
        with self.forge():
            result = self.gates.analyze_preflight({})
        self.assertEqual((result["ready"], result["problems"]), (False, [analyze_gates.LOCK_HELD]))
        self.assertEqual(self.lock.value, {})
        self.alive[OTHER_RUN] = False
        self.started()
        self.assertEqual(self.lock.value["run_id"], base.RUN_ID)

    def preflight_refused(self):
        with self.forge():
            result = self.gates.analyze_preflight({})
        self.assertFalse(result["ready"])
        self.assertEqual(self.lock.value, {})
        return result["problems"]

    def test_topic_holders_that_cannot_be_read_stop_preflight(self):
        self.topics.value = {"holders": ["?"]}
        self.assertTrue(self.preflight_refused()[0].startswith(analyze_gates.LOCK_HELD))

    def test_a_topic_taken_while_preflight_takes_the_lock_is_seen(self):
        real = self.lock.put

        def put(revision, value):
            real(revision, value)
            if value:
                self.topics.value = {"holders": {OTHER_RUN: {"entries": ["sub/"], "question": "99", "taken_at": "-"}}}
        self.lock.put = put
        self.assertEqual(self.preflight_refused(), [analyze_gates.LOCK_HELD])

    def test_a_resumed_publish_beside_a_live_topic_holder_is_not_published(self):
        self.committed()
        self.lock.value = {}  # an earlier publish pass released it
        self.topics.value = {"holders": {OTHER_RUN: {"entries": ["sub/"], "question": "99", "taken_at": "-"}}}
        published = self.publish()
        self.assertEqual(published["status"], "NOT_PUBLISHED")
        self.assertIn(analyze_gates.LOCK_HELD, published["reason"])
        self.assertFalse(self.remote_has_branch())
        self.assertEqual(self.lock.value, {})


def pr_view(head, **changes):
    """The JSON of `gh pr view` for the run's result PR: a draft to main whose one check passed."""
    found = {"number": 1, "url": PR_URL, "headRefName": BRANCH, "headRefOid": head, "baseRefName": "main",
             "isDraft": True, "isCrossRepository": False, "mergeable": "MERGEABLE", "mergeStateStatus": "DRAFT",
             "statusCheckRollup": [{"name": "unit", "status": "COMPLETED", "conclusion": "SUCCESS"}], "labels": []}
    found.update(changes)
    return found


class ReadyCase(PublishCase):
    """publication_ready (docs/analyze.md, Publication): the ready node applies rcf-deliver's ready rule to the result
    PR. TOP holds the top-level policy keys of the case."""
    TOP: dict = {}

    def write_policy(self, **overrides):
        policy = base.whole_policy(**{"publication_ready": True, **overrides})
        self.write(".archon/radio-cps-factory.json", json.dumps({**policy, **self.TOP}))

    def ready(self, *views):
        self.committed()
        head = self.head()
        published = self.publish()
        self.assertEqual((published["status"], published["ready_due"]), ("PR_OPEN", True), published["reason"])
        self.views = [pr_view(head, **v) for v in views]
        self.notices.clear()
        with self.forge():
            found = self.gates.analyze_ready({})
        self.assertEqual(base.conforms("ready", found), [])
        return found

    def ready_ops(self):
        return [op for op, _ in self.typed.writes() if op in ("pr.ready", "pr.draft")]


class ReadyTests(ReadyCase):

    def test_a_green_pr_is_marked_ready_and_the_run_records_it(self):
        found = self.ready({})
        self.assertEqual(found, {"status": "GREEN", "draft": False, "reasons": []})
        self.assertEqual(self.ready_ops(), ["pr.ready"])
        self.assertEqual([op for op, _ in self.typed.writes()], ["pr.create", "pr.ready"])  # never a merge
        saved = self.artifact("publication.json")["ready"]
        self.assertEqual((saved["status"], saved["draft"], saved["reasons"]), ("GREEN", False, []))
        self.assertEqual(self.state.value["publication"]["ready"], {"status": "GREEN", "reasons": [], "draft": False})
        self.assertEqual(self.notices, ["Analysis result: the PR is marked ready"])
        self.assertIn("marks this PR ready when the ready rule allows it",
                      (self.root / "artifacts" / "pr-body.md").read_text(encoding="utf-8"))
        final = self.gates.analyze_result({})
        self.assertEqual((final["ok"], final["status"]), (True, "COMMITTED"))
        self.assertIn("- Ready: GREEN, draft: false", (self.root / "artifacts" / "report.md").read_text(encoding="utf-8"))

    def test_each_refusal_keeps_the_draft_records_its_reason_and_passes(self):
        failed = [{"name": "unit", "status": "COMPLETED", "conclusion": "FAILURE"}]
        running = [{"name": "unit", "status": "IN_PROGRESS", "conclusion": ""}]
        cases = {"conflict": ({"mergeable": "CONFLICTING"}, "RED"),
                 "checks-failed": ({"statusCheckRollup": failed}, "RED"),
                 "checks-pending": ({"statusCheckRollup": running}, "PENDING"),
                 "head-changed": ({"headRefOid": "b" * 40}, "SKIPPED"),
                 "conflict-label": ({"labels": [{"name": rcf.CONFLICT_LABEL}]}, "RED"),
                 "mergeable-unknown": ({"mergeable": "UNKNOWN"}, "PENDING")}
        for reason, (changes, status) in cases.items():
            with self.subTest(reason):
                self.setUp()
                found = self.ready(changes)
                self.assertEqual(found, {"status": status, "draft": True, "reasons": [reason]})
                self.assertEqual(self.ready_ops(), [])
                saved = self.artifact("publication.json")["ready"]
                self.assertEqual((saved["status"], saved["draft"], saved["reasons"]), (status, True, [reason]))
                self.assertEqual(self.notices, ["Analysis result: the PR stays a draft (" + reason + ")"])
                self.assertEqual(self.gates.analyze_result({})["status"], "COMMITTED")

    def test_unfinished_checks_are_waited_for_up_to_ci_wait_seconds(self):
        running = {"statusCheckRollup": [{"name": "unit", "status": "IN_PROGRESS", "conclusion": ""}]}
        self.assertEqual(self.ready(running, running, {})["status"], "GREEN")
        self.assertEqual(self.slept, [rcf.CI_POLL_SECONDS] * 2)
        self.assertEqual(self.ready_ops(), ["pr.ready"])

    def test_a_refused_ready_stays_a_draft_and_is_recorded(self):
        self.typed.fail.add("pr.ready")
        found = self.ready({})
        self.assertEqual(found, {"status": "GREEN", "draft": True, "reasons": []})
        self.assertIn("draft_error", self.artifact("publication.json")["ready"])
        self.assertEqual(self.notices, ["Analysis result: the PR stays a draft (not-marked)"])


class ReadyWaitTests(ReadyCase):
    TOP = {"ci_wait_seconds": 60}

    def test_the_wait_ends_at_ci_wait_seconds(self):
        running = {"statusCheckRollup": [{"name": "unit", "status": "IN_PROGRESS", "conclusion": ""}]}
        self.assertEqual(self.ready(running)["status"], "PENDING")
        self.assertEqual(sum(self.slept), 60)
        self.assertEqual(self.ready_ops(), [])


class ReadyWithoutChecksTests(ReadyCase):
    TOP = {"ci_checks": False}

    def test_ci_checks_false_skips_only_the_checks(self):
        failed = [{"name": "unit", "status": "COMPLETED", "conclusion": "FAILURE"}]
        self.assertEqual(self.ready({"statusCheckRollup": failed})["status"], "GREEN")
        self.assertEqual(self.ready_ops(), ["pr.ready"])
        self.setUp()
        self.assertEqual(self.ready({"statusCheckRollup": [], "mergeable": "CONFLICTING"})["reasons"], ["conflict"])
        self.assertEqual(self.ready_ops(), [])


class LocalPublishTests(PublishCase):
    PUBLICATION = "local"

    def test_local_mode_keeps_the_result_and_pushes_nothing(self):
        self.committed()
        published = self.publish()
        self.assertEqual((published["status"], published["pr_url"]), ("KEPT_LOCAL", ""))
        self.assertEqual((self.gh_calls, self.typed.calls), ([], []))
        self.assertFalse(self.remote_has_branch())
        final = self.gates.analyze_result({})
        self.assertEqual((final["ok"], final["status"]), (True, "COMMITTED"))
        self.assertIn("nothing was pushed", (self.root / "artifacts" / "report.md").read_text(encoding="utf-8"))

    def test_a_run_that_did_not_start_is_skipped(self):
        (self.root / "tools" / "image-present").unlink()
        with self.forge():
            self.assertFalse(self.gates.analyze_preflight({})["ready"])
        self.assertEqual(self.publish()["status"], "SKIPPED")
        self.assertFalse((self.root / "artifacts" / "publication.json").exists())


if __name__ == "__main__":
    unittest.main()
