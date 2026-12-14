"""The rule that marks a PR ready, and the gates that apply it (issue #203): publish leaves a draft, the ci gate waits
for the checks of the published commit, preflight and rcf_ready.py mark only green drafts ready. gh is faked."""
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import forgefake as F  # noqa: E402
import test_rcf as T  # noqa: E402

rcf = T.rcf
HEAD, URL = "a" * 40, "https://example.invalid/pull/5"
OK = {"name": "unit", "status": "COMPLETED", "conclusion": "SUCCESS"}


def view(**changes):
    """The JSON of `gh pr view` for a draft factory PR to main whose one check passed."""
    base = {"number": 5, "url": URL, "headRefName": "archon/task-rcf-deliver-5", "headRefOid": HEAD,
            "baseRefName": "main", "isDraft": True, "isCrossRepository": False, "mergeable": "MERGEABLE",
            "mergeStateStatus": "DRAFT", "statusCheckRollup": [OK], "labels": []}
    base.update(changes)
    return base


def check(name="unit", status="COMPLETED", conclusion="SUCCESS"):
    return {"name": name, "status": status, "conclusion": conclusion}


class RuleTests(unittest.TestCase):
    def rule(self, pr="default", expected=HEAD, **kwargs):
        return rcf.pr_ready(view() if pr == "default" else pr, "main", expected, **kwargs)

    def test_all_checks_green_is_ready(self):
        found = self.rule()
        self.assertEqual((found["ready"], found["state"], found["reasons"]), (True, "GREEN", []))

    def test_skipped_and_neutral_count_as_passed_and_a_skipped_only_set_is_enough(self):
        for rollup in ([check(conclusion="SKIPPED")], [check(conclusion="NEUTRAL"), OK],
                       [{"context": "ci/legacy", "state": "SUCCESS"}]):
            with self.subTest(rollup=rollup):
                self.assertTrue(self.rule(view(statusCheckRollup=rollup))["ready"])

    def test_unfinished_checks_wait_and_are_named(self):
        for status in ("IN_PROGRESS", "QUEUED", "PENDING", "WAITING"):
            with self.subTest(status=status):
                found = self.rule(view(statusCheckRollup=[OK, check("build", status, "")]))
                self.assertEqual((found["ready"], found["state"], found["reasons"], found["unfinished"]),
                                 (False, "PENDING", ["checks-pending"], ["build"]))
        found = self.rule(view(statusCheckRollup=[{"context": "ci/legacy", "state": "PENDING"}]))
        self.assertEqual((found["state"], found["unfinished"]), ("PENDING", ["ci/legacy"]))

    def test_a_failed_cancelled_or_timed_out_check_is_red_and_named(self):
        for conclusion in ("FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"):
            with self.subTest(conclusion=conclusion):
                found = self.rule(view(statusCheckRollup=[OK, check("build", conclusion=conclusion)]))
                self.assertEqual((found["ready"], found["state"], found["reasons"], found["failed"]),
                                 (False, "RED", ["checks-failed"], ["build"]))
        found = self.rule(view(statusCheckRollup=[{"context": "ci/legacy", "state": "ERROR"}]))
        self.assertEqual((found["state"], found["failed"]), ("RED", ["ci/legacy"]))

    def test_a_failed_check_wins_over_an_unfinished_one(self):
        found = self.rule(view(statusCheckRollup=[check("a", conclusion="FAILURE"), check("b", "IN_PROGRESS", "")]))
        self.assertEqual((found["state"], found["failed"], found["unfinished"]), ("RED", ["a"], ["b"]))

    def test_no_checks_yet_is_not_ready(self):
        found = self.rule(view(statusCheckRollup=[]))
        self.assertEqual((found["ready"], found["state"], found["reasons"]), (False, "PENDING", ["checks-none"]))

    def test_ci_checks_false_skips_the_checks_and_nothing_else(self):
        for rollup in ([], [check(conclusion="FAILURE")], [check("b", "IN_PROGRESS", "")]):
            with self.subTest(rollup=rollup):
                self.assertTrue(self.rule(view(statusCheckRollup=rollup), require_checks=False)["ready"])
        self.assertTrue(self.rule({k: v for k, v in view().items() if k != "statusCheckRollup"}, require_checks=False)["ready"])
        self.assertEqual(self.rule(view(mergeable="CONFLICTING"), require_checks=False)["state"], "RED")
        self.assertEqual(self.rule(view(baseRefName="dev"), require_checks=False)["state"], "SKIPPED")

    def test_a_conflict_is_red(self):
        for changes in ({"mergeable": "CONFLICTING"}, {"mergeStateStatus": "DIRTY"}):
            with self.subTest(changes=changes):
                found = self.rule(view(**changes))
                self.assertEqual((found["ready"], found["state"], found["reasons"]), (False, "RED", ["conflict"]))

    def test_an_unknown_mergeable_value_is_not_yet(self):
        for changes in ({"mergeable": "UNKNOWN"}, {"mergeStateStatus": "UNKNOWN"}):
            with self.subTest(changes=changes):
                found = self.rule(view(**changes))
                self.assertEqual((found["ready"], found["state"], found["reasons"]), (False, "PENDING", ["mergeable-unknown"]))
        for changes in ({"mergeable": ""}, {"mergeable": "MAYBE"}):
            with self.subTest(changes=changes):
                self.assertEqual(self.rule(view(**changes))["state"], "UNREADABLE")

    def test_a_blocked_or_behind_pr_without_conflict_still_counts(self):
        for state in ("BLOCKED", "BEHIND", "CLEAN", "UNSTABLE", "HAS_HOOKS"):
            with self.subTest(state=state):
                self.assertTrue(self.rule(view(mergeStateStatus=state))["ready"])

    def test_another_head_commit_is_not_the_one_the_caller_expects(self):
        found = self.rule(expected="b" * 40)
        self.assertEqual((found["ready"], found["state"], found["reasons"]), (False, "SKIPPED", ["head-changed"]))
        self.assertTrue(self.rule(expected=None)["ready"])  # the later paths read the head and the checks together
        self.assertEqual(self.rule(view(headRefOid=""), expected=None)["state"], "UNREADABLE")

    def test_a_fork_a_wrong_base_or_a_foreign_branch_is_not_the_packs_to_mark(self):
        for changes, reason in (({"isCrossRepository": True}, "fork"), ({"baseRefName": "archon/task-rcf-deliver-1"}, "wrong-base"),
                                ({"headRefName": "feature/x"}, "not-run-branch")):
            with self.subTest(reason=reason):
                found = self.rule(view(**changes))
                self.assertEqual((found["ready"], found["state"], found["reasons"]), (False, "SKIPPED", [reason]))
        self.assertEqual(self.rule(view(isCrossRepository=None))["state"], "UNREADABLE")

    def test_a_caller_can_admit_its_own_run_branches(self):
        """rcf-analyze passes its prefix (publication_ready); the default admits delivery branches only."""
        analysis = view(headRefName="archon/task-rcf-analyze-5")
        self.assertEqual(self.rule(analysis)["reasons"], ["not-run-branch"])
        self.assertTrue(self.rule(analysis, branch_prefix="archon/task-rcf-analyze-")["ready"])
        self.assertEqual(self.rule(branch_prefix="archon/task-rcf-analyze-")["reasons"], ["not-run-branch"])

    def test_ready_reasons_lists_every_code_the_rule_gives(self):
        """The outbound notices of rcf-analyze admit READY_REASONS only."""
        given = set()
        for value in (None, view(headRefOid=""), view(baseRefName="dev", headRefName="x", isCrossRepository=True),
                      view(headRefName=None), view(isCrossRepository=None), view(mergeable="CONFLICTING"),
                      view(mergeable="UNKNOWN"), view(mergeable=""), view(labels=None),
                      view(labels=[{"name": "factory:conflict"}]), view(statusCheckRollup=None),
                      view(statusCheckRollup=[check(conclusion="FAILURE"), check("b", "QUEUED", "")]),
                      view(statusCheckRollup=[])):
            given.update(rcf.pr_ready(value, "main", "b" * 40)["reasons"])
        self.assertEqual(given, set(rcf.READY_REASONS))

    def test_the_conflict_label_of_the_refresh_keeps_the_draft(self):
        """Issue #290: the head can be green while its merge with the target failed the checks."""
        found = self.rule(view(labels=[{"name": "bug"}, {"name": "factory:conflict"}]))
        self.assertEqual((found["ready"], found["state"], found["reasons"]), (False, "RED", ["conflict-label"]))
        self.assertTrue(self.rule(view(labels=[{"name": "bug"}]))["ready"])

    def test_anything_unreadable_keeps_the_draft(self):
        for value in (None, "not a PR", [], 7, {}, view(statusCheckRollup=None), view(statusCheckRollup="x"),
                      view(statusCheckRollup=["x"]), view(statusCheckRollup=[check(conclusion="WEIRD")]),
                      view(statusCheckRollup=[check(status="WEIRD", conclusion="")]),
                      view(statusCheckRollup=[check(status="COMPLETED", conclusion="")]), view(labels=None)):
            with self.subTest(value=value):
                found = self.rule(value)
                self.assertEqual((found["ready"], found["state"]), (False, "UNREADABLE"), found)

    def test_unreadable_json_from_gh_is_not_ready(self):
        pr, problem = None, ""
        with patch.object(rcf, "execute", lambda *a, **k: {"exit_code": 0, "stdout": "not json", "stderr": ""}):
            pr, problem = rcf.read_pr(Path("."), "5")
        self.assertIsNone(pr)
        self.assertFalse(rcf.pr_ready(pr, "main", HEAD)["ready"])


class FakeGh:
    """Answers `gh pr view` from a list (the last answer repeats), records every gh call, and moves a fake clock.
    self.forge answers the typed forge calls and passes the rest here."""
    def __init__(self, views, ready_exit=0):
        self.views, self.calls, self.now, self.naps = list(views), [], 0.0, []
        self.forge = F.Forge(self.execute, fail={"pr.ready", "pr.draft"} if ready_exit else ())

    def execute(self, argv, *args, **kwargs):
        self.calls.append(argv)
        if argv[1:3] == ["pr", "view"]:
            answer = self.views.pop(0) if len(self.views) > 1 else self.views[0]
            return {"exit_code": 0 if answer is not None else 1, "stdout": json.dumps(answer), "stderr": "no answer"}
        return {"exit_code": 0, "stdout": "", "stderr": ""}

    def sleep(self, seconds):
        self.naps.append(seconds)
        self.now += seconds

    def clock(self):
        return self.now

    def readied(self):
        """The PRs marked ready (number) or put back to draft (number, "draft")."""
        return [[r["ref"]["number"]] + (["draft"] if op == "pr.draft" else [])
                for op, r in self.forge.writes()]

    def views_read(self):
        return len([a for a in self.calls if a[1:3] == ["pr", "view"]])


class WaitTests(unittest.TestCase):
    def test_prs_settle_one_by_one_under_one_deadline(self):
        pending = view(statusCheckRollup=[check("build", "QUEUED", "")])
        answers = {"1": [view(number=1)], "2": [pending, pending, view(number=2)], "3": [pending]}
        reads, fake = [], FakeGh([None])

        def read(cwd, url):
            reads.append(url)
            return (answers[url].pop(0) if len(answers[url]) > 1 else answers[url][0]), ""
        with patch.object(rcf, "read_pr", read):
            found = rcf.wait_for_ready(Path("."), {"1": HEAD, "2": HEAD, "3": HEAD}, "main", True, 70, fake.clock,
                                       fake.sleep)
        self.assertEqual({url: verdict["state"] for url, (_, verdict) in found.items()},
                         {"1": "GREEN", "2": "GREEN", "3": "PENDING"})
        self.assertEqual(fake.naps, [30, 30, 10])  # one deadline for all, not 70 s each
        self.assertEqual(reads.count("1"), 1)  # a settled PR is not read again
        self.assertEqual(reads.count("3"), 4)


class CiGateTests(T.Repo):
    def prepare(self, views, ready_exit=0, saved=None, **overrides):
        self.fake = FakeGh(views, ready_exit)
        self.start(publication="pull-request", **overrides)
        self.gates = rcf.Gates(self.repo, self.root / "artifacts", "run1", self.gates.state, sleep=self.fake.sleep,
                               clock=self.fake.clock)
        published = {"status": "PR_OPEN", "branch": "archon/task-rcf-deliver-5", "base": "main", "commit": HEAD,
                     "pr_url": URL, "draft": True, "ci_due": True}
        published.update(saved or {})
        self.gates.save("publication.json", published)
        self.gates.update(stage="PUBLISHED", publication={k: published.get(k) for k in ("status", "branch", "base", "commit", "pr_url", "draft")})
        self.notices = []
        rcf.FORGE_MEMO.clear()
        return patch.object(rcf, "execute", self.fake.forge)

    def run_ci(self, *args, **kwargs):
        with self.prepare(*args, **kwargs), patch.object(self.gates, "notice", lambda key, text, **l: self.notices.append(text)):
            return self.gates.ci({})

    def saved(self):
        return json.loads((self.gates.artifacts / "publication.json").read_text())

    def test_green_marks_the_pr_ready_and_records_it(self):
        found = self.run_ci([view()])
        self.assertEqual((found["status"], found["draft"]), ("GREEN", False))
        self.assertEqual(self.fake.readied(), [[5]])
        self.assertEqual(self.saved()["ci"], {"status": "GREEN", "failed": [], "unfinished": [], "reasons": []})
        self.assertFalse(self.saved()["draft"])
        publication = self.gates.state.get()[1]["publication"]
        self.assertEqual((publication["draft"], publication["ci"]["status"]), (False, "GREEN"))
        self.assertEqual(T.conforms("ci", found), [])
        self.assertEqual(len(self.notices), 1)
        self.assertIn("PR marked ready", self.notices[0])

    def test_red_leaves_the_draft_names_the_check_and_still_passes(self):
        found = self.run_ci([view(statusCheckRollup=[OK, check("build", conclusion="FAILURE")])])
        self.assertEqual((found["status"], found["draft"], found["failed"]), ("RED", True, ["build"]))
        self.assertEqual(self.fake.readied(), [])
        self.assertEqual(self.fake.naps, [])  # a failed check ends the wait at once
        self.assertEqual(self.saved()["ci"]["status"], "RED")
        self.assertEqual(self.saved()["ci"]["failed"], ["build"])
        self.assertIn("Failed: build", self.notices[0])

    def test_a_check_that_never_finishes_times_out_and_stays_a_draft(self):
        found = self.run_ci([view(statusCheckRollup=[check("slow", "IN_PROGRESS", "")])], ci_wait_seconds=100)
        self.assertEqual((found["status"], found["draft"], found["unfinished"]), ("PENDING", True, ["slow"]))
        self.assertEqual(self.fake.readied(), [])
        self.assertEqual(sum(self.fake.naps), 100)
        self.assertEqual(self.fake.naps, [30, 30, 30, 10])
        self.assertEqual(self.fake.views_read(), 5)
        self.assertEqual(self.saved()["ci"]["unfinished"], ["slow"])
        self.assertIn("not finished after 100 s", self.notices[0])

    def test_zero_wait_reads_once_and_never_sleeps(self):
        found = self.run_ci([view(statusCheckRollup=[check("slow", "IN_PROGRESS", "")])], ci_wait_seconds=0)
        self.assertEqual((found["status"], self.fake.naps, self.fake.views_read()), ("PENDING", [], 1))
        self.assertEqual(self.run_ci([view()], ci_wait_seconds=0)["status"], "GREEN")

    def test_checks_that_appear_on_the_second_poll_are_waited_for(self):
        found = self.run_ci([view(statusCheckRollup=[]), view(statusCheckRollup=[check("build", "QUEUED", "")]), view()])
        self.assertEqual((found["status"], found["draft"], self.fake.naps, self.fake.views_read()), ("GREEN", False, [30, 30], 3))
        self.assertEqual(self.fake.readied(), [[5]])

    def test_no_checks_at_all_wait_the_full_time_then_report_pending(self):
        found = self.run_ci([view(statusCheckRollup=[])], ci_wait_seconds=60)
        self.assertEqual((found["status"], found["reasons"], found["draft"]), ("PENDING", ["checks-none"], True))
        self.assertEqual(self.fake.readied(), [])

    def test_ci_checks_false_marks_a_pr_ready_without_checks(self):
        self.assertEqual(self.run_ci([view(statusCheckRollup=[])], ci_checks=False)["status"], "GREEN")
        self.assertEqual(self.fake.readied(), [[5]])

    def test_a_conflict_is_red_at_once(self):
        found = self.run_ci([view(mergeable="CONFLICTING")])
        self.assertEqual((found["status"], self.fake.naps, self.fake.readied()), ("RED", [], []))
        self.assertIn("conflicts with main", self.notices[0])

    def test_a_conflict_label_alone_is_named_and_no_failed_check_is_claimed(self):
        found = self.run_ci([view(labels=[{"name": rcf.CONFLICT_LABEL}])])
        self.assertEqual((found["status"], found["reasons"], self.fake.naps), ("RED", ["conflict-label"], []))
        self.assertIn(rcf.CONFLICT_LABEL, self.notices[0])
        self.assertNotIn("Checks failed", self.notices[0])

    def test_an_unknown_mergeable_value_is_polled_again(self):
        found = self.run_ci([view(mergeable="UNKNOWN"), view()])
        self.assertEqual((found["status"], self.fake.naps), ("GREEN", [30]))

    def test_unreadable_answers_wait_and_end_unreadable(self):
        found = self.run_ci([None], ci_wait_seconds=45)
        self.assertEqual((found["status"], found["draft"], self.fake.naps), ("UNREADABLE", True, [30, 15]))
        self.assertEqual(self.fake.readied(), [])

    def test_another_head_is_skipped_and_never_marked(self):
        found = self.run_ci([view(headRefOid="b" * 40)])
        self.assertEqual((found["status"], found["reasons"], self.fake.readied()), ("SKIPPED", ["head-changed"], []))

    def test_a_ready_pr_with_a_red_check_goes_back_to_draft(self):
        found = self.run_ci([view(isDraft=False, statusCheckRollup=[check("build", conclusion="FAILURE")])])
        self.assertEqual((found["status"], found["draft"], self.fake.readied()), ("RED", True, [[5, "draft"]]))

    def test_a_refused_ready_is_recorded_and_the_node_still_passes(self):
        found = self.run_ci([view()], ready_exit=1)
        self.assertEqual((found["status"], found["draft"]), ("GREEN", True))
        self.assertIn("no permission", self.saved()["draft_error"])
        self.assertNotIn("PR marked ready", self.notices[0])

    def test_a_refused_draft_does_not_claim_that_the_pr_is_a_draft(self):
        found = self.run_ci([view(isDraft=False, statusCheckRollup=[check("build", conclusion="FAILURE")])], ready_exit=1)
        self.assertEqual((found["status"], found["draft"]), ("RED", False))
        self.assertNotIn("stays a draft", self.notices[0])

    def test_a_publication_without_a_due_check_is_skipped_and_calls_no_gh(self):
        found = self.run_ci([view()], saved={"ci_due": False})
        self.assertEqual((found["status"], self.fake.calls), ("SKIPPED", []))

    def test_check_names_are_cut_and_counted(self):
        rollup = [check("x" * 200 + "\x1b[31m%d" % n, conclusion="FAILURE") for n in range(15)]
        found = self.run_ci([view(statusCheckRollup=rollup)])
        self.assertEqual(len(found["failed"]), rcf.CI_NAMES_SHOWN)
        self.assertTrue(all(len(n) <= rcf.CI_NAME_LENGTH and n.isprintable() for n in found["failed"]))

    def test_the_node_timeout_covers_the_longest_wait(self):
        longest = rcf.NODE_TIMEOUT_SECONDS["ci"] - rcf.GATE_MARGIN_SECONDS
        self.assertEqual(longest, 6900)
        for value in (0, 1800, longest):
            rcf.validate_policy(T.policy(ci_wait_seconds=value))


class PolicyKeyTests(unittest.TestCase):
    def test_ci_checks_is_a_boolean(self):
        for value in (True, False):
            self.assertEqual(rcf.validate_policy(T.policy(ci_checks=value))["ci_checks"], value)
        for value in ("false", 0, 1, None, []):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "ci_checks must be true or false"):
                rcf.validate_policy(T.policy(ci_checks=value))

    def test_ci_wait_seconds_is_a_whole_number_of_0_to_6900(self):
        for value in (0, 1, 1800, 6900):
            self.assertEqual(rcf.validate_policy(T.policy(ci_wait_seconds=value))["ci_wait_seconds"], value)
        for value in (-1, 6901, 1.5, "30", True, None):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "ci_wait_seconds must be a whole number"):
                rcf.validate_policy(T.policy(ci_wait_seconds=value))

    def test_a_misspelled_key_is_still_refused(self):
        with self.assertRaises(ValueError):
            rcf.validate_policy(T.policy(ci_check=True))


class ReadyGreenPrTests(unittest.TestCase):
    """Preflight and rcf_ready.py use ready_green_prs: only a green draft to the target leaves draft state."""
    @staticmethod
    def listed(number, **changes):
        base = {"number": number, "url": "https://example.invalid/pull/%d" % number, "isDraft": True,
                "headRefName": "archon/task-rcf-deliver-%d" % number, "baseRefName": "main", "isCrossRepository": False}
        base.update(changes)
        return base

    def setUp(self):
        rcf.FORGE_MEMO.clear()
        F.isolate_forge(self)

    def sweep(self, prs, views=None, apply=True, ready_exit=0, listed_exit=0, **kwargs):
        self.calls = []
        views = views or {}

        def fake(argv, *args, **extra):
            if argv[0] == "git":
                return {"exit_code": 0, "stdout": "https://example.invalid/owner/project.git\n", "stderr": ""}
            self.calls.append(argv)
            if argv[1:3] == ["pr", "list"]:
                return {"exit_code": listed_exit, "stdout": json.dumps(prs), "stderr": "gh: no access" if listed_exit else ""}
            number = argv[3].rsplit("/", 1)[1]  # read by URL, which names the repository
            found = views.get(number, view(number=int(number), url=argv[3],
                                           headRefName="archon/task-rcf-deliver-" + number))
            return {"exit_code": 0, "stdout": json.dumps(found), "stderr": ""}
        self.forge = F.Forge(fake, fail={"pr.ready"} if ready_exit else ())
        with patch.object(rcf, "execute", self.forge):
            return rcf.ready_green_prs(Path("."), "origin", "main", apply=apply, **kwargs)

    def readied(self):
        return [F.pr_url(request["ref"]["number"]) for request in self.forge.of("pr.ready")]

    def test_only_a_green_factory_draft_to_the_target_is_marked_ready(self):
        prs = [self.listed(1), self.listed(2, isCrossRepository=True), self.listed(3, headRefName="feature/x"),
               self.listed(4, baseRefName="archon/task-rcf-deliver-1"), self.listed(5), self.listed(6, isDraft=False),
               self.listed(7), "not a PR"]
        views = {"5": view(number=5, statusCheckRollup=[check("build", "IN_PROGRESS", "")]),
                 "7": view(number=7, mergeable="CONFLICTING")}
        found = self.sweep(prs, views)
        self.assertEqual(self.readied(), ["https://example.invalid/pull/1"])
        self.assertEqual(found["ready"], ["https://example.invalid/pull/1"])
        self.assertEqual([(w["pr"][-1], w["state"], w["unfinished"]) for w in found["waiting"]],
                         [("5", "PENDING", ["build"]), ("7", "RED", [])])
        self.assertEqual(found["errors"], [])
        listed = self.calls[0]
        self.assertEqual(listed[listed.index("--repo") + 1], "example.invalid/owner/project")
        self.assertEqual(listed[listed.index("--base") + 1], "main")
        self.assertIn("--draft", listed)

    def test_a_dry_run_marks_nothing(self):
        found = self.sweep([self.listed(1)], apply=False)
        self.assertEqual((found["candidates"], found["ready"], self.readied()), (["https://example.invalid/pull/1"], [], []))

    def test_without_ci_checks_a_draft_without_checks_is_ready(self):
        views = {"1": view(number=1, statusCheckRollup=[])}
        self.assertEqual(self.sweep([self.listed(1)], views)["ready"], [])
        self.assertEqual(self.sweep([self.listed(1)], views, require_checks=False)["ready"], ["https://example.invalid/pull/1"])

    def test_an_unreadable_list_or_a_refused_ready_leaves_the_draft_and_says_why(self):
        found = self.sweep([self.listed(1)], listed_exit=1)
        self.assertIn("could not be listed: gh: no access", found["errors"][0])
        found = self.sweep([self.listed(1)], ready_exit=1)
        self.assertEqual(found["ready"], [])
        self.assertIn("PR #1 could not be marked ready: forge pr.ready not_applied: forbidden", found["errors"][0])

    def test_a_repository_that_cannot_be_decided_lists_nothing(self):
        """gh would pick one itself: the sweep must not read another repository than the typed calls write to."""
        with patch.object(rcf, "forge_repository", side_effect=ValueError("pushes to another")):
            found = self.sweep([self.listed(1)])
        self.assertEqual((self.calls, found["ready"]), ([], []))
        self.assertIn("pushes to another", found["errors"][0])

    def test_another_account_marks_nothing(self):
        def gh(argv, *args, **kwargs):
            if argv[0] == "git":
                return {"exit_code": 0, "stdout": "https://example.invalid/owner/project.git\n", "stderr": ""}
            out = F.LOGIN if argv[1] == "api" else json.dumps([self.listed(1)]) if argv[2] == "list" else json.dumps(
                view(number=1, headRefName="archon/task-rcf-deliver-1"))
            return {"exit_code": 0, "stdout": out, "stderr": ""}
        forge = F.Forge(gh, login="owner")
        with patch.dict(os.environ, {"FACTORY_GH_TOKEN": "tok-invented"}), patch.object(rcf, "execute", forge):
            found = rcf.ready_green_prs(Path("."), "origin", "main")
        self.assertEqual((found["ready"], forge.writes()), ([], []))
        self.assertIn("acts as owner", found["errors"][0])

    def test_a_pr_that_cannot_be_read_stays_a_draft(self):
        def fake(argv, *args, **extra):
            if argv[1:3] == ["pr", "list"]:
                return {"exit_code": 0, "stdout": json.dumps([self.listed(1)]), "stderr": ""}
            return {"exit_code": 1, "stdout": "", "stderr": "gh: gone"}
        with patch.object(rcf, "execute", fake), patch.object(rcf, "gh_repo", return_value=[]):
            found = rcf.ready_green_prs(Path("."), "origin", "main")
        self.assertEqual((found["ready"], found["candidates"]), ([], []))
        self.assertIn("PR #1 could not be read: gh: gone", found["errors"][0])


if __name__ == "__main__":
    unittest.main()
