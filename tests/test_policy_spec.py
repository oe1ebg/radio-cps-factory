"""Policy validation, a stack parent that is gone or squash-merged, the outbound scan at the specification gate, and qa_setup."""
import contextlib
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import forgefake as F  # noqa: E402
import test_rcf as T
from analyze import ANALYZE_KEYS  # test_rcf puts .shared on sys.path
from bench import BENCH_KEYS

rcf, policy, PY = T.rcf, T.policy, T.PY
ROOT = Path(__file__).resolve().parents[1]


def documented_keys(heading):
    """The names in the first column of the table of one section of docs/policy.md."""
    text = (ROOT / "docs" / "policy.md").read_text(encoding="utf-8")
    documented = set()
    for line in text.split("\n" + heading, 1)[1].split("\n## ", 1)[0].splitlines():
        if line.startswith("| `"):
            documented |= {name.strip("` ") for name in line.split("|")[1].split(",")}
    return documented


class PolicyTypeTests(unittest.TestCase):
    def refused(self, pattern, **overrides):
        with self.assertRaisesRegex(ValueError, pattern):
            rcf.validate_policy(policy(**overrides))

    def test_booleans_must_be_booleans(self):
        for key in ("allow_device_access", "approve_safety_changes", "stack"):
            for value in ("false", "no", 0, 1, None, []):
                self.refused("Policy " + key + " must be true or false", **{key: value})

    def test_integers_must_be_integers(self):
        for key, values in (("min_free_gb", ("lots", "20", -1, 1.5, True, None)),
                            ("max_worktrees", ("many", -1, 2.0, True)),
                            ("max_rounds", ("4", True, 2.0)), ("max_qa_retries", ("2", True, False)),
                            ("max_review_rounds", ("2", True, -1, 5)),
                            ("check_niceness", ("10", True, -1, 20, 1.5)),
                            ("check_jobs", ("4", True, 0, -1, 1.5, 1025))):
            for value in values:
                self.refused(key, **{key: value})

    def test_strings_must_be_strings(self):
        for key in ("spec_file", "requirement_pattern", "target_remote", "target_branch", "publication"):
            for value in (5, "", ["x"], None, True):
                self.refused("Policy " + key + " must be a non-empty string", **{key: value})

    def test_spec_file_stays_inside_the_repository(self):
        for value in ("../SPEC.md", "/SPEC.md", "docs/../../SPEC.md"):
            self.refused("spec_file must be a path inside the repository", spec_file=value)
        rcf.validate_policy(policy(spec_file="docs/SPEC.md"))

    def test_spec_files_are_globs_inside_the_repository(self):
        for value in ("x", [], [5], [""], ["/a/*.md"], ["../x/*.md"], ["a/../b.md"], ["a\\b.md"], ["./a.md"],
                      ["a/*.md"] * (rcf.SPEC_FILES_MAX + 1)):
            self.refused("Policy spec_files must be a list of 1 to 20 globs inside the repository", spec_files=value)
        rcf.validate_policy(policy(spec_files=["openspec/specs/*/spec.md"]))

    def test_no_profile_sets_spec_files(self):
        """A policy without spec_files keeps its digest: no profile gives it a default."""
        for kind in rcf.RCF_PROFILES:
            _, profile = rcf.read_descriptor(json.dumps({"schema_version": 1, "profile": kind}), "rcf")
            self.assertNotIn("spec_files", profile, kind)

    def test_required_tools_is_a_list_of_strings(self):
        for value in ("cargo", [5], [""], {"cargo": True}, None):
            self.refused("Policy required_tools must be a list of strings", required_tools=value)
        rcf.validate_policy(policy(required_tools=["cargo"]))

    def test_a_radio_of_another_shape_is_not_left_out(self):
        self.refused("Policy radio must be an object", radio="default")
        self.refused("Each radio in policy radios must be an object with an id", radios=["default"])
        self.refused("Each radio in policy radios must be an object with an id", radios=[{"port_env": "RCF_PORT"}])

    def test_command_ids_and_timeouts_have_their_type(self):
        self.refused("checks entries need an id", checks=[{"id": 5, "argv": [PY]}])
        self.refused("timeout_seconds", checks=[{"id": "unit", "argv": [PY], "timeout_seconds": True}])

    def test_an_unknown_key_is_refused_by_name(self):
        self.refused("Unknown policy key: protected_path\\.", protected_path=["src/gate.py"])
        self.refused("Unknown policy keys: allow_devices, protected_path\\.", protected_path=[], allow_devices=True)

    def test_every_documented_key_is_known(self):
        """The policy table in docs/policy.md and the gate's list of keys name the same keys."""
        self.assertEqual(documented_keys("## Project policy"), set(rcf.POLICY_KEYS))

    def test_every_documented_bench_key_is_known(self):
        self.assertEqual(documented_keys("## Bench key"), set(BENCH_KEYS))

    def test_every_documented_analyze_key_is_known(self):
        self.assertEqual(documented_keys("## Analyze key"), set(ANALYZE_KEYS))

    def test_the_architecture_page_leads_to_the_policy_table(self):
        """The gate's unknown-key message sends the reader to docs/architecture.md."""
        text = (ROOT / "docs" / "architecture.md").read_text(encoding="utf-8")
        section = text.split("\n## Project policy", 1)[1].split("\n## ", 1)[0]
        self.assertIn("](policy.md#project-policy-archonradio-cps-factoryjson)", section)

    def test_every_key_the_gates_read_is_known(self):
        source = (ROOT / ".shared" / "rcf.py").read_text(encoding="utf-8")
        read = set(rcf.re.findall(r"\bpolicy(?:\(\))?(?:\.get\(|\[)\"([a-z_]+)\"", source))
        self.assertGreater(len(read), 20)
        self.assertEqual(read - set(rcf.POLICY_KEYS), set())

    def test_leak_allow_takes_callsign_shaped_tokens_only(self):
        rcf.validate_policy(policy(leak_allow=["T3ST", "dl0abc", "T3ST/P"]))
        for value in ("T3ST", [5], ["hello"], ["T3ST "], ["T3ST", "x" * 17], ["A1B"] * 51, [""], [None], {"a": 1}):
            self.refused("leak_allow", leak_allow=value)

    def test_leak_allow_literals_need_a_slash_and_no_spaces(self):
        rcf.validate_policy(policy(leak_allow_literals=["git.example.org/team/kit", "https://example.org/a/b.git"]))
        for value in ("git.example.org/team/kit", ["SecretVendor"], ["a/b"], ["git.example.org/team kit"],
                      ["x/" + "y" * 199], ["git.example.org/t\teamkit"], ["git.example.org/a/b"] * 21, [None], [5]):
            self.refused("leak_allow_literals", leak_allow_literals=value)

    def test_requirement_pattern_with_a_capture_group_is_refused(self):
        self.refused("requirement_pattern must not have capture groups", requirement_pattern=r"(R|S)\d+")
        self.refused("requirement_pattern must not have capture groups", requirement_pattern=r"(?P<kind>R)\d+")
        rcf.validate_policy(policy(requirement_pattern=r"(?:R|S)\d+[a-z]?"))

    def test_a_value_of_an_unforeseen_shape_is_a_policy_problem(self):
        """No TypeError, KeyError or AttributeError leaves the validation: preflight catches ValueError only."""
        for overrides in ({"oracles": [{"id": "a", "checks": [5]}]}, {"radios": [{"id": "a", "checks": "x"}]},
                          {"generate": [{"id": "lock", "argv": [PY], "outputs": 5}]}, {"checks": [None]},
                          {"qa_setup": {"id": "x"}}, {"oracle": {"enabled": True, "source_env": 5}},
                          {"radios": [{"id": 5, "port_env": "RCF_PORT", "setup": "s", "checks": []}]},
                          {"checks": [{"id": 5, "argv": [PY]}, {"id": 5, "argv": [PY]}]}, {"oracle": {"enabled": 1}},
                          {"seed_sources": 5}, {"publication": ["push"]}, {"requirement_pattern": 5}):
            base = {k: v for k, v in policy().items() if not (k.startswith("oracle") and "oracles" in overrides)}
            with self.assertRaises(ValueError, msg=str(overrides)):
                rcf.validate_policy({**base, **overrides})


class PolicyPreflightTests(T.Repo):
    preflight, problems = T.PreflightTests.preflight, T.PreflightTests.problems

    def test_preflight_reports_a_wrong_type_and_an_unknown_key(self):
        # The first problem is the policy; a nearly full disk may add its own.
        self.assertEqual(self.problems(allow_device_access="false")[0],
                         "Project policy: Policy allow_device_access must be true or false")
        found = self.problems(allow_device_access=not T.ISOLATED, protected_path=["src/gate.py"])
        self.assertTrue(found[0].startswith("Project policy: Unknown policy key: protected_path."), found)
        found = self.problems(min_free_gb="lots", required_tools="cargo")
        self.assertEqual(found[0], "Project policy: Policy min_free_gb must be a whole number, at least 0")

    def test_preflight_reports_a_requirement_pattern_with_a_capture_group(self):
        found = self.problems(requirement_pattern=r"(R)\d+")
        self.assertEqual(found[0], "Project policy: requirement_pattern must not have capture groups; "
                         "write a group as (?:...)")


class ParentGoneTests(T.Repo):
    """Issue #75: the branch a run builds on is deleted on the remote. Merged: the run continues on the target
    branch. Not merged: the run stops and names the branch."""
    implement, qa_report, round = T.RoundTests.implement, T.RoundTests.qa_report, T.RoundTests.round
    start_on, publish_with_fake_forge = T.RoundTests.start_on, T.RoundTests.publish_with_fake_forge
    PARENT = "archon/task-earlier"

    def on_origin(self, *args):
        return subprocess.run(["git", *args], cwd=self.root / "origin.git", check=True, capture_output=True,
                              text=True).stdout

    def begin(self, ref):
        context = self.start_on(ref, publish_earlier=True)
        self.assertEqual(context["pr_base"], {"branch": self.PARENT, "carried": None})
        self.gates.approve({"check": self.spec()})

    def merge_parent(self):
        self.git("push", "-q", "origin", self.PARENT + ":main")  # the parent PR is merged: its commits are in main

    def test_deleted_unmerged_parent_stops_the_round(self):
        self.begin("refs/remotes/origin/" + self.PARENT)
        self.on_origin("branch", "-D", self.PARENT)
        with self.assertRaisesRegex(ValueError, "The branch archon/task-earlier that this run builds on is no longer "
                                    "on origin, and its commits are not in main.*Restore the branch.*target_ref"):
            self.gates.round_start({})

    def test_deleted_unmerged_parent_stops_publish_before_any_push(self):
        self.begin("refs/remotes/origin/" + self.PARENT)
        self.assertTrue(self.round()[2]["ready"])
        self.on_origin("branch", "-D", self.PARENT)
        before = self.on_origin("for-each-ref")
        with self.assertRaisesRegex(ValueError, "archon/task-earlier that this run builds on is no longer on origin"):
            self.publish_with_fake_forge()
        self.assertEqual(self.on_origin("for-each-ref"), before)
        self.assertEqual(self.forge.of("pr.create"), [])

    def test_a_pruned_local_ref_does_not_hide_an_unmerged_parent(self):
        self.begin("refs/remotes/origin/" + self.PARENT)
        self.on_origin("branch", "-D", self.PARENT)
        self.git("update-ref", "-d", "refs/remotes/origin/" + self.PARENT)
        with self.assertRaisesRegex(ValueError, "its commits are not in main"):
            self.gates.target()

    def test_merged_and_deleted_parent_continues_on_the_target_branch(self):
        self.begin("refs/remotes/origin/" + self.PARENT)
        self.merge_parent()
        self.on_origin("branch", "-D", self.PARENT)
        self.assertEqual(self.gates.target()[0], "refs/remotes/origin/main")
        self.assertTrue(self.round()[2]["ready"])
        published, base, body = self.publish_with_fake_forge()
        self.assertEqual((published["status"], base), ("PR_OPEN", "main"))
        self.assertNotIn("Stacked on", body)
        self.assertEqual(self.git("log", "--format=%s", published["target_sha"] + "..HEAD").splitlines(),
                         ["feat(channels): widen the field"])

    def test_merged_parent_that_is_kept_continues_on_the_target_branch(self):
        """Issue #103: a repository that keeps merged branches. The PR goes to main, not to the merged parent."""
        self.begin("refs/remotes/origin/" + self.PARENT)
        self.merge_parent()
        self.assertEqual(self.gates.target()[0], "refs/remotes/origin/main")
        self.assertTrue(self.round()[2]["ready"])
        published, base, body = self.publish_with_fake_forge()
        self.assertEqual((published["status"], base), ("PR_OPEN", "main"))
        self.assertNotIn("Stacked on", body)

    def test_merged_local_target_ref_that_is_kept_publishes_to_the_target_branch(self):
        self.begin("refs/heads/" + self.PARENT)
        self.assertTrue(self.round()[2]["ready"])
        self.merge_parent()
        published, base, _ = self.publish_with_fake_forge()
        self.assertEqual((published["status"], base), ("PR_OPEN", "main"))

    def test_an_open_parent_with_its_own_commits_stays_the_base(self):
        self.begin("refs/remotes/origin/" + self.PARENT)
        self.assertEqual(self.gates.target()[0], "refs/remotes/origin/" + self.PARENT)

    def test_deleted_unmerged_local_target_ref_stops_publish(self):
        """The same branch named as refs/heads/<branch>: publish must not retarget its commits to the target branch."""
        self.begin("refs/heads/" + self.PARENT)
        self.assertTrue(self.round()[2]["ready"])
        self.on_origin("branch", "-D", self.PARENT)
        before = self.on_origin("for-each-ref")
        with self.assertRaisesRegex(ValueError, "archon/task-earlier that this run builds on is no longer on origin"):
            self.publish_with_fake_forge()
        self.assertEqual(self.on_origin("for-each-ref"), before)

    def test_merged_and_deleted_local_target_ref_publishes_to_the_target_branch(self):
        self.begin("refs/heads/" + self.PARENT)
        self.assertTrue(self.round()[2]["ready"])
        self.merge_parent()
        self.on_origin("branch", "-D", self.PARENT)
        published, base, _ = self.publish_with_fake_forge()
        self.assertEqual((published["status"], base), ("PR_OPEN", "main"))


class StackParentMergedTests(T.Repo):
    """Issue #281: a stacked run's parent PR merged by squash or rebase puts new commits on main. The forge's record of
    the parent PR decides; an unknown or unmatched answer falls back to the commit check and never counts as merged."""
    implement, qa_report, round = T.RoundTests.implement, T.RoundTests.qa_report, T.RoundTests.round
    PARENT, RUN, MAIN = "archon/task-rcf-deliver-1700000000001", "archon/task-rcf-deliver-1700000000009", "refs/remotes/origin/main"
    on_origin = ParentGoneTests.on_origin

    def begin(self):
        pol = policy(publication="pull-request", stack=True)
        self.write(".archon/radio-cps-factory.json", json.dumps(pol))
        self.git("commit", "-q", "--allow-empty", "-am", "policy")
        self.git("push", "-q", "origin", "HEAD:main")
        self.git("switch", "-q", "-c", self.PARENT)
        self.write("src/earlier.py", "X = 1\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "feat: parent one")
        self.git("push", "-q", "origin", self.PARENT)
        self.git("switch", "-q", "-c", self.RUN, "main")
        pre = {"ready": True, "policy": rcf.validate_policy(pol), "policy_digest": "d", "pack_digest": "p",
               "identity_public": self.gates.identity()}
        with self.forge(None, listed=[T.StackTests.pr(7, self.PARENT)]):
            context = self.gates.init({"preflight": pre})
        self.assertEqual(context["stack_parent"]["status"], "STACKED")
        self.gates.approve({"check": self.spec()})

    @contextlib.contextmanager
    def forge(self, view, listed=()):
        """A fake gh: pr view answers view (a dict as JSON, a string as it is, None as a failed call)."""
        self.gh_calls, real = [], rcf.execute

        def fake(argv, *args, **kwargs):
            if argv[0] != "gh":
                return real(argv, *args, **kwargs)
            self.gh_calls.append(argv)
            out, code = "", 0
            if argv[1:3] == ["pr", "list"]:
                out = json.dumps(list(listed))
            elif argv[1:3] == ["pr", "view"]:
                out, code = (json.dumps(view), 0) if isinstance(view, dict) else (view, 0) if view else ("", 1)
            return {"argv": argv, "exit_code": code, "stdout": out, "stderr": "" if code == 0 else "no pull requests found",
                    "timed_out": False}
        rcf.FORGE_MEMO.clear()
        with patch.object(rcf, "execute", F.Forge(fake)):
            yield

    def viewed(self):
        return [c for c in self.gh_calls if c[1:3] == ["pr", "view"]]

    def merged(self, head, merge_commit, **over):
        return {"number": 7, "state": "MERGED", "baseRefName": "main", "headRefName": self.PARENT, "headRefOid": head,
                "mergeCommit": {"oid": merge_commit}, **over}

    def add_parent_commit(self):
        """The parent gets a commit (unsigned) after the run started; the run merges it in a sync round."""
        self.git("switch", "-q", self.PARENT)
        self.write("src/later.py", "Y = 2\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "feat: parent two")
        self.git("push", "-q", "origin", self.PARENT)
        self.git("switch", "-q", self.RUN)
        return self.git("rev-parse", self.PARENT)

    def land(self, method, delete):
        """Merge the parent PR on the remote by squash or rebase: new commits on main, none of the parent's."""
        self.git("fetch", "-q", "origin")
        main, commits = self.git("rev-parse", "origin/main"), self.git("rev-list", "--reverse", "origin/main.." + self.PARENT).split()
        if method == "squash":
            tree = self.git("merge-tree", "--write-tree", main, self.PARENT)
            main = self.git("commit-tree", tree, "-p", main, "-m", "parent (squash)")
        else:
            for commit in commits:
                tree = self.git("merge-tree", "--write-tree", "--merge-base=" + commit + "^", main, commit)
                main = self.git("commit-tree", tree, "-p", main, "-m", "rebased " + commit[:7])
        self.git("push", "-q", "origin", main + ":refs/heads/main")
        self.assertFalse(set(commits) & set(self.git("rev-list", main).split()))
        if delete:
            self.on_origin("branch", "-D", self.PARENT)
        return main

    def continues_after(self, method, delete):
        self.begin()
        with self.forge(None):
            self.assertEqual(self.gates.target()[0], "refs/remotes/origin/" + self.PARENT)
        head = self.add_parent_commit()
        with self.forge(None):
            self.round()
        merge_commit = self.land(method, delete)
        with self.forge(self.merged(head, merge_commit)):
            self.assertEqual(self.gates.target(), (self.MAIN, merge_commit))
            self.assertTrue(self.round()[2]["ready"])
            target = self.gates.target()[1]
            self.assertEqual(self.git("diff", "--name-only", target + "...HEAD").splitlines(), ["src/channels.py"])
            self.assertEqual(self.gates.own_files(target), ["src/channels.py"])
            self.assertEqual(self.gates.unverified(target), [])  # "parent two" is unsigned and not the run's
            self.assertEqual(self.gates.ahead(target), 1)
            published = self.gates.publish({})
        self.assertEqual((published["status"], published["base"]), ("PR_OPEN", "main"))
        self.assertNotIn("Stacked on", (self.gates.artifacts / "pr-body.md").read_text())
        # The maintainer's ruling: no replay, so the PR still lists the parent's original commits.
        self.assertEqual(sorted(self.git("log", "--no-merges", "--format=%s", target + "..HEAD").splitlines()),
                         ["feat(channels): widen the field", "feat: parent one", "feat: parent two"])

    def test_squash_merged_parent_that_is_kept_continues_on_the_target_branch(self):
        self.continues_after("squash", delete=False)

    def test_squash_merged_and_deleted_parent_continues_on_the_target_branch(self):
        self.continues_after("squash", delete=True)

    def test_rebase_merged_and_deleted_parent_continues_on_the_target_branch(self):
        self.continues_after("rebase", delete=True)

    def test_merge_commit_parent_continues_without_asking_the_forge(self):
        self.begin()
        self.git("push", "-q", "origin", self.PARENT + ":main")
        with self.forge(None):
            self.assertEqual(self.gates.target()[0], self.MAIN)
            self.on_origin("branch", "-D", self.PARENT)
            self.assertEqual(self.gates.target()[0], self.MAIN)
            self.assertTrue(self.round()[2]["ready"])
        self.assertEqual(self.viewed(), [])

    def test_open_or_closed_parent_stops_as_today(self):
        self.begin()
        head = self.git("rev-parse", self.PARENT)
        merge_commit = self.land("squash", delete=False)
        for state in ("OPEN", "CLOSED"):
            with self.subTest(state), self.forge(self.merged(head, merge_commit, state=state, mergeCommit=None)):
                self.assertEqual(self.gates.target()[0], "refs/remotes/origin/" + self.PARENT)
                self.assertEqual(len(self.viewed()), 1)
                self.assertEqual(self.viewed()[0][3], "https://example.invalid/pull/7")  # a number names no repository
        self.on_origin("branch", "-D", self.PARENT)
        with self.forge(self.merged(head, merge_commit, state="CLOSED", mergeCommit=None)):
            with self.assertRaisesRegex(ValueError, "its commits are not in main"):
                self.gates.round_start({})
        self.assertIsNone(self.gates.parent_head)

    def test_an_unreadable_or_unmatched_forge_answer_falls_back_to_the_commit_check(self):
        self.begin()
        head, before = self.git("rev-parse", self.PARENT), self.git("rev-parse", "origin/main")
        merge_commit = self.land("squash", delete=True)
        cases = {"failed call": None, "not JSON": "not json", "not an object": "[]",
                 "another PR": self.merged(head, merge_commit, number=8),
                 "another base": self.merged(head, merge_commit, baseRefName="release"),
                 "another head branch": self.merged(head, merge_commit, headRefName="archon/task-other"),
                 "a head without the run's base": self.merged(before, merge_commit),
                 "a head that is not a commit id": self.merged("HEAD", merge_commit),
                 "a merge commit not in main": self.merged(head, head),
                 "no merge commit": self.merged(head, merge_commit, mergeCommit=None)}
        for name, view in cases.items():
            with self.subTest(name), self.forge(view):
                with self.assertRaisesRegex(ValueError, "its commits are not in main"):
                    self.gates.target()
                self.assertIsNone(self.gates.parent_head)
        with self.forge(self.merged(head, merge_commit)):  # the same repository, with a matching answer
            self.assertEqual(self.gates.target()[0], self.MAIN)

    def next_action(self):
        """The next gate action is a new process: only the run state and the artifacts carry over."""
        self.gates = T.ReviewedGates(self.repo, self.gates.artifacts, "run1", self.gates.state)

    def a_confirmed_merge_outlasts_a_failed_read(self, delete):
        self.begin()
        head = self.add_parent_commit()
        with self.forge(None):
            self.round()
        merge_commit = self.land("squash", delete)
        self.next_action()
        with self.forge(self.merged(head, merge_commit)):
            start = self.gates.round_start({})  # the forge answers once, here; the target is merged in
        self.implement()
        self.next_action()
        with self.forge(None):
            point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        if point["qa"]:
            for action in (lambda: self.gates.qa_prepare({}), lambda: self.gates.qa({"report": self.qa_report()})):
                self.next_action()
                with self.forge(None):
                    action()
        self.next_action()
        with self.forge(None):
            verdict = self.gates.verdict({"start": start})
        self.assertTrue(verdict["ready"], verdict)
        self.next_action()
        with self.forge(None):
            published = self.gates.publish({})
        self.assertEqual((published["status"], published["base"]), ("PR_OPEN", "main"))

    def test_a_confirmed_merge_of_a_kept_parent_outlasts_a_failed_forge_read(self):
        self.a_confirmed_merge_outlasts_a_failed_read(delete=False)

    def test_a_confirmed_merge_of_a_deleted_parent_outlasts_a_failed_forge_read(self):
        self.a_confirmed_merge_outlasts_a_failed_read(delete=True)

    def test_a_kept_parent_with_a_commit_after_the_merged_head_stays_the_base(self):
        self.begin()
        head = self.git("rev-parse", self.PARENT)
        merge_commit = self.land("squash", delete=False)
        self.add_parent_commit()  # pushed to the kept branch after the PR was merged at head
        with self.forge(self.merged(head, merge_commit)):
            self.assertEqual(self.gates.target()[0], "refs/remotes/origin/" + self.PARENT)
        self.assertIsNone(self.gates.parent_head)

    def test_own_files_leave_out_a_merged_parent_before_the_target_is_merged_in(self):
        self.begin()
        head = self.add_parent_commit()
        with self.forge(None):
            self.round()
        merge_commit = self.land("squash", delete=True)
        with self.forge(self.merged(head, merge_commit)):
            target = self.gates.target()[1]
            self.assertNotIn(target, self.git("rev-list", "HEAD").split())
            self.assertEqual(self.gates.own_files(target), ["src/channels.py"])

    SHARED = "def width():\n    return %d\n" + "".join("A%d = %d\n" % (i, i) for i in range(12)) + "PARENT = %d\n"

    def parent_writes(self, value):
        """The parent PR changes a file of its own and a line of src/channels.py, which the run changes too."""
        self.git("switch", "-q", self.PARENT)
        self.write("src/earlier.py", "X = %d\n" % value)
        self.write("src/channels.py", self.SHARED % (4, value))
        self.git("commit", "-q", "-am", "feat: parent %d" % value)
        self.git("push", "-q", "origin", self.PARENT)
        self.git("switch", "-q", self.RUN)
        return self.git("rev-parse", self.PARENT)

    def stacked_round(self, text):
        """A round up to the QA gate, in a run stacked on a parent that changed src/channels.py."""
        start = self.gates.round_start({})
        for name, content in text.items():
            self.write(name, content)
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_report()})
        return start

    def begin_shared(self):
        self.begin()
        self.parent_writes(1)
        self.git("reset", "-q", "--hard", self.PARENT)
        context = {**self.gates.context(), "base_sha": self.git("rev-parse", "HEAD")}  # init resets to the parent
        revision, state = self.gates.state.get()
        self.gates.state.put(revision, {**state, "context": context})
        self.gates.save("context.json", context)
        self.gates = rcf.Gates(self.repo, self.gates.artifacts, "run1", self.gates.state)  # no automatic review

    def test_the_review_leaves_out_a_squash_merged_parent(self):
        self.begin_shared()
        with self.forge(None):
            self.stacked_round({"src/channels.py": self.SHARED % (8, 1)})
            T.run_review(self.gates)
        head = self.parent_writes(2)  # the parent changes its lines again, then its PR is squash-merged
        merge_commit = self.land("squash", delete=True)
        with self.forge(self.merged(head, merge_commit)):
            self.stacked_round({"src/channels.py": self.SHARED % (8, 2) + "# done\n", "src/earlier.py": "X = 2\n"})
            reviewed = self.gates.review_start({})
        for patch_file in (reviewed["diff"], reviewed["delta"]):
            text = Path(patch_file).read_text(encoding="utf-8")
            self.assertIn("+# done", text)
            self.assertNotIn("src/earlier.py", text)
            self.assertNotIn("PARENT = 1", text)
            self.assertNotIn("<<<<<<<", text)

    def assert_only_the_runs_lines(self, reviewed, *patches):
        for name in patches:
            lines = Path(reviewed[name]).read_text(encoding="utf-8").splitlines()
            changed = [x for x in lines if x[:1] in "+-" and not x.startswith(("+++", "---"))]
            self.assertEqual(changed, self.EXPECTED[name], name)

    def test_the_review_leaves_out_a_merged_parent_before_the_target_is_merged_in(self):
        self.begin_shared()
        with self.forge(None):
            self.stacked_round({"src/channels.py": self.SHARED % (8, 1)})
            T.run_review(self.gates)
            head = self.parent_writes(2)
            self.stacked_round({})  # merges the parent branch
            self.stacked_round({"src/channels.py": self.SHARED % (8, 2) + "# done\n"})
        merge_commit = self.land("squash", delete=True)
        with self.forge(self.merged(head, merge_commit)):
            reviewed = self.gates.review_start({})
        self.EXPECTED = {"diff": ["-    return 4", "+    return 8", "+# done"], "delta": ["+# done"]}
        self.assert_only_the_runs_lines(reviewed, "diff", "delta")

    def test_a_review_after_the_landed_parent_was_merged_ignores_later_target_changes(self):
        self.begin_shared()
        with self.forge(None):
            self.stacked_round({"src/channels.py": self.SHARED % (8, 1)})
        head = self.parent_writes(2)  # a change the run never merged from the parent branch
        merge_commit = self.land("squash", delete=True)
        with self.forge(self.merged(head, merge_commit)):
            # The round merges the target with the landed parent; the implementer resolves the conflict.
            self.stacked_round({"src/channels.py": self.SHARED % (8, 2), "src/earlier.py": "X = 2\n"})
            T.run_review(self.gates)
            self.git("switch", "-q", "main")
            self.git("pull", "-q", "origin", "main")
            self.write("src/channels.py", self.SHARED % (4, 3))
            self.git("commit", "-q", "-am", "target changes the parent's line")
            self.git("push", "-q", "origin", "main")
            self.git("switch", "-q", self.RUN)
            self.stacked_round({"src/channels.py": self.SHARED % (8, 3) + "# done\n"})
            reviewed = self.gates.review_start({})
        self.EXPECTED = {"diff": ["-    return 4", "+    return 8", "+# done"], "delta": ["+# done"]}
        self.assert_only_the_runs_lines(reviewed, "diff", "delta")

    def test_a_target_ref_run_never_asks_the_forge(self):
        T.RoundTests.start_on(self, "refs/remotes/origin/archon/task-earlier", publish_earlier=True)
        self.gates.approve({"check": self.spec()})
        tree = self.git("rev-parse", "archon/task-earlier^{tree}")
        squash = self.git("commit-tree", tree, "-p", self.git("rev-parse", "origin/main"), "-m", "squash")
        self.git("push", "-q", "origin", squash + ":refs/heads/main")
        self.on_origin("branch", "-D", "archon/task-earlier")
        with self.forge(self.merged(self.git("rev-parse", "archon/task-earlier"), squash)):
            with self.assertRaisesRegex(ValueError, "its commits are not in main"):
                self.gates.target()
        self.assertEqual(self.viewed(), [])


class SpecificationOutboundTests(T.Repo):
    """Issue #76: the specification gate runs the scan that publish runs, on the text that publish sends."""
    def problems_for(self, **overrides):
        self.start()
        check = self.spec(**overrides)
        self.assertEqual((check["status"], check["approval_required"], check["owner"]), ("STOP", False, False), check)
        return check["problems"]

    def test_clean_specification_is_ready(self):
        self.start()
        self.assertEqual(self.spec()["problems"], [])

    def test_deny_term_in_the_commit_message_is_a_rework_problem(self):
        problems = self.problems_for(commit_message="feat(codec): read SecretVendorTool images")
        self.assertEqual(len(problems), 1, problems)
        self.assertTrue(problems[0].startswith("commit_message fails the outbound leak filter (deny_term)"), problems)
        self.assertNotIn("SecretVendorTool", json.dumps(problems))

    def test_data_file_name_in_the_summary_is_a_rework_problem(self):
        problems = self.problems_for(summary="Decode the layout seen in image0.bin.")
        self.assertEqual(len(problems), 1, problems)
        self.assertTrue(problems[0].startswith("summary fails the outbound leak filter (data_file)"), problems)
        self.assertNotIn("image0", json.dumps(problems))

    def test_title_is_scanned(self):
        problems = self.problems_for(title="Read the image of AB1CDE")
        self.assertTrue(problems[0].startswith("title fails the outbound leak filter (callsign)"), problems)
        self.assertNotIn("AB1CDE", json.dumps(problems))

    def test_requirement_table_is_scanned(self):
        req = {"id": "REQ-1", "spec_refs": ["new", "SecretVendorTool"], "statement": "s", "acceptance": ["a"],
               "verification": "test"}
        problems = [p for p in self.problems_for(requirements=[req]) if "leak filter" in p]
        self.assertEqual(len(problems), 1, problems)
        self.assertTrue(problems[0].startswith("requirements (id, spec_refs, verification) fails the outbound leak "
                                               "filter (deny_term)"), problems)

    def test_the_gate_and_publish_agree(self):
        """Text the gate accepts passes the scan publish runs, and text it refuses fails that scan."""
        terms = rcf.leakguard.deny_terms(["RCF_TEST_DENY"])
        self.start()
        for message, ok in (("feat(channels): widen the field", True), ("fix(codec): parse dump.csv rows", False)):
            found = rcf.leakguard.scan_outbound({"title": message}, terms)
            self.assertEqual(not found, ok, message)
            self.assertEqual(not [p for p in self.spec(commit_message=message)["problems"] if "leak filter" in p], ok)

    def test_a_rejected_commit_type_names_the_allowed_types(self):
        problems = self.problems_for(commit_message="style(ui): align the columns")
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("The type is one of " + ", ".join(rcf.COMMIT_TYPES), problems[0])
        for kind in rcf.COMMIT_TYPES:
            self.assertTrue(rcf.COMMIT_MESSAGE.fullmatch(kind + "(ui): align the columns"), kind)

    def test_the_specification_prompt_lists_the_allowed_types(self):
        prompt = (ROOT / "rcf-deliver" / "commands" / "specification.md").read_text(encoding="utf-8")
        line = next(x for x in prompt.splitlines() if x.startswith("- `title`"))
        listed = set(rcf.re.findall(r"`([a-z]+)`", line.split("The type is one of", 1)[1].split(".", 1)[0]))
        self.assertEqual(listed, set(rcf.COMMIT_TYPES))


class QaSetupTests(T.Repo):
    """Issue #77: qa_setup is binding. A setup command that failed, or did not run at the commit, fails QA."""
    implement, qa_report = T.RoundTests.implement, T.RoundTests.qa_report

    def round(self, setup, prepare=True):
        self.start(qa_setup=[{"id": "build", "argv": [PY, "-c", setup]}])
        self.gates.approve({"check": self.spec()})
        start = self.gates.round_start({})
        self.implement()
        self.assertTrue(self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})["qa"])
        prepared = self.gates.qa_prepare({}) if prepare else None
        qa = self.gates.qa({"report": self.qa_report()})
        return prepared, qa, self.gates.verdict({"start": start})

    def test_setup_that_passes_leaves_qa_as_it_was(self):
        prepared, qa, verdict = self.round("pass")
        self.assertEqual((prepared["setup_failed"], qa["status"], verdict["ready"]), ([], "PASS", True))

    def test_failed_setup_command_fails_qa_and_names_the_command(self):
        prepared, qa, verdict = self.round("import sys; print('no compiler'); sys.exit(3)")
        self.assertEqual(prepared["setup_failed"], ["build"])
        self.assertEqual(qa["status"], "FAIL")
        self.assertEqual((verdict["ready"], verdict["stop"]), (False, False))
        self.assertEqual(verdict["reason"], "QA did not pass: qa_setup failed at this commit (build)")
        saved = json.loads((self.gates.artifacts / "rounds/1/qa.json").read_text())
        self.assertEqual(saved["setup_failed"], ["build"])
        self.assertTrue(saved["defects"][0].startswith("qa_setup command build failed at this commit; log: "))
        self.assertIn("no compiler", Path(saved["defects"][0].split("log: ")[1]).read_text())
        # The next round's brief carries it to the implementer as a defect of the candidate.
        brief = json.loads(self.gates.round_start({})["brief"])
        self.assertIn("qa_setup command build failed", brief["previous"]["qa_defects"][0])

    def test_blocked_qa_after_a_failed_setup_is_a_repair_round(self):
        self.start(qa_setup=[{"id": "build", "argv": [PY, "-c", "raise SystemExit(1)"]}])
        self.gates.approve({"check": self.spec()})
        start = self.gates.round_start({})
        self.implement()
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.gates.qa_prepare({})
        qa = self.gates.qa({"report": {"status": "BLOCKED", "tests": [], "defects": [], "blocked_reason": "no build"}})
        self.assertEqual(qa["status"], "FAIL")
        self.assertFalse(self.gates.verdict({"start": start})["ready"])

    def test_setup_without_a_record_at_the_commit_fails_qa(self):
        _, qa, verdict = self.round("pass", prepare=False)
        self.assertEqual(qa["status"], "FAIL")
        self.assertFalse(verdict["ready"])
        self.assertEqual(verdict["reason"], "QA did not pass: qa_setup failed at this commit (build)")
        saved = json.loads((self.gates.artifacts / "rounds/1/qa.json").read_text())
        self.assertEqual(saved["defects"], ["qa_setup command build did not run at this commit"])


if __name__ == "__main__":
    unittest.main()
