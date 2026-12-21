"""The agents' read denials (issue #200): an ignored .claude/settings.json in the checkout with Read deny rules, agent
nodes that load project settings only, and Archon's environment files hidden from gate commands too."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_rcf as T  # noqa: E402

rcf = T.rcf
ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / "rcf-deliver" / "rcf-deliver.yaml"


class Denials(T.Repo):
    def setUp(self):
        super().setUp()
        self.home = self.root / "archon-home"
        self.home.mkdir()
        (self.home / ".env").write_text("INVENTED_TOKEN=invented\n", encoding="utf-8")
        (self.home / ".env.bak-1").write_text("INVENTED_TOKEN=older\n", encoding="utf-8")
        self.oracle = self.root / "oracle-source"
        self.oracle.mkdir()
        env = patch.dict(os.environ, {"ARCHON_HOME": str(self.home), "RCF_TEST_ORACLE": str(self.oracle)})
        env.start()
        self.addCleanup(env.stop)

    def start_oracle(self, **overrides):
        return self.start(oracle={"enabled": True, "source_env": "RCF_TEST_ORACLE"}, **overrides)

    def rules(self):
        return json.loads((self.repo / rcf.AGENT_SETTINGS).read_text(encoding="utf-8"))["permissions"]["deny"]


class SettingsTests(Denials):
    def test_the_rules_deny_every_secret_path_and_protect_the_file(self):
        self.start_oracle()
        rules = rcf.agent_settings(self.gates.policy(), self.repo)["permissions"]["deny"]
        for path in (self.home / "radio-cps-factory" / "oracles", self.oracle, self.keys):
            self.assertIn("Read(/" + str(path) + ")", rules)
            self.assertIn("Read(/" + str(path) + "/**)", rules)
        for path in (self.keys / "identity.json", self.keys / "automation", self.root / "deny.txt",
                     self.home / ".env", self.home / ".env.bak-1", self.repo / ".archon" / ".env"):
            self.assertIn("Read(/" + str(path) + ")", rules)
        for name in (rcf.AGENT_SETTINGS, rcf.AGENT_IGNORE):
            self.assertIn("Edit(/" + str(self.repo / name) + ")", rules)
        self.assertFalse([r for r in rules if not r.startswith(("Read(//", "Edit(//"))])
        self.assertNotIn("Read(/" + str(self.repo) + "/**)", rules)  # the checkout stays readable

    def test_a_link_is_denied_under_its_real_name_too(self):
        link = self.root / "oracle-link"
        link.symlink_to(self.oracle)
        with patch.dict(os.environ, {"RCF_TEST_ORACLE": str(link)}):
            self.start_oracle()
            rules = rcf.agent_settings(self.gates.policy(), self.repo)["permissions"]["deny"]
        self.assertIn("Read(/" + str(link) + "/**)", rules)
        self.assertIn("Read(/" + str(self.oracle) + "/**)", rules)

    def test_the_main_checkout_env_file_of_a_worktree_is_denied(self):
        worktree = self.root / "worktree"
        self.git("worktree", "add", "-q", str(worktree), "-b", "other")
        self.assertIn(str(self.repo / ".archon" / ".env"), rcf.archon_env_files(worktree))
        self.assertIn(str(worktree / ".archon" / ".env"), rcf.archon_env_files(worktree))

    def test_a_path_a_rule_cannot_hold_fails_closed(self):
        for name in ("oracle with space", "oracle[1]", "oracle(1)", "oracle*"):
            with self.subTest(name=name):
                odd = self.root / name
                odd.mkdir()
                with patch.dict(os.environ, {"RCF_TEST_ORACLE": str(odd)}):
                    self.start_oracle()
                    with self.assertRaisesRegex(ValueError, "cannot be written as a permission rule"):
                        rcf.agent_settings(self.gates.policy(), self.repo)

    def test_an_unreadable_oracle_source_fails_closed(self):
        self.start_oracle()
        with patch.dict(os.environ, {"RCF_TEST_ORACLE": str(self.root / "missing")}):
            with self.assertRaisesRegex(ValueError, "not a directory"):
                rcf.agent_settings(self.gates.policy(), self.repo)

    def test_an_unreadable_identity_fails_closed(self):
        self.start_oracle()
        (self.keys / "identity.json").write_text("not json", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "cannot be read"):
            rcf.agent_settings(self.gates.policy(), self.repo)


class NodeTests(Denials):
    def test_the_node_writes_an_ignored_file_and_says_the_same_each_time(self):
        self.start_oracle()
        first = self.gates.denials({})
        self.assertEqual(first, {"written": True})
        self.assertEqual(T.conforms("denials", first), [])
        self.assertEqual(self.rules(), rcf.agent_settings(self.gates.policy(), self.repo)["permissions"]["deny"])
        self.assertEqual(rcf.changed(self.repo), [])  # no change for git, the round or a read-only node
        self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all"), "")
        self.assertEqual(self.gates.denials({}), first)  # a resume writes it again with the same output

    def test_the_rules_reach_no_artifact_and_no_state(self):
        self.start_oracle()
        self.gates.denials({})
        found = [p for p in self.gates.artifacts.rglob("*") if p.is_file()
                 and str(self.oracle) in p.read_text(encoding="utf-8", errors="replace")]
        self.assertEqual(found, [])
        self.assertNotIn(str(self.oracle), json.dumps(self.gates.state.value))

    def test_a_tracked_settings_file_is_refused(self):
        self.write(rcf.AGENT_SETTINGS, "{}\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "project settings")
        self.start_oracle()
        with self.assertRaisesRegex(ValueError, "The project tracks .claude/settings.json"):
            self.gates.denials({})
        self.assertEqual((self.repo / rcf.AGENT_SETTINGS).read_text(encoding="utf-8"), "{}\n")

    def test_an_untracked_settings_file_of_someone_else_is_refused(self):
        self.start_oracle()
        self.write(rcf.AGENT_SETTINGS, "{}\n")
        with self.assertRaisesRegex(ValueError, "An untracked .claude/settings.json"):
            self.gates.denials({})
        self.assertEqual((self.repo / rcf.AGENT_SETTINGS).read_text(encoding="utf-8"), "{}\n")

    def test_a_linked_claude_folder_is_refused(self):
        self.start_oracle()
        (self.root / "elsewhere").mkdir()
        (self.repo / ".claude").symlink_to(self.root / "elsewhere")
        with self.assertRaisesRegex(ValueError, "symbolic link"):
            self.gates.denials({})
        self.assertEqual(list((self.root / "elsewhere").iterdir()), [])

    def test_a_file_git_would_see_is_removed_and_fails_the_node(self):
        self.start_oracle()
        with patch.object(rcf, "AGENT_IGNORE_TEXT", "# hides nothing\n"):
            with self.assertRaisesRegex(ValueError, "git does not ignore"):
                self.gates.denials({})
        self.assertFalse((self.repo / rcf.AGENT_SETTINGS).exists())
        self.assertFalse((self.repo / rcf.AGENT_SKILL_DIR).exists())

    def test_finish_removes_the_files_and_keeps_other_claude_files(self):
        self.start_oracle()
        self.gates.denials({})
        result = self.gates.finish({})
        self.assertEqual(sorted(result["removed"]), sorted([rcf.AGENT_SETTINGS, rcf.AGENT_IGNORE, rcf.AGENT_SKILL_DIR]))
        self.assertFalse((self.repo / ".claude").exists())
        self.gates.denials({})
        self.write(".claude/commands/own.md", "a project file\n")
        self.gates.finish({})
        self.assertFalse((self.repo / rcf.AGENT_SETTINGS).exists())
        self.assertTrue((self.repo / ".claude/commands/own.md").is_file())

    def test_a_stopped_specification_removes_the_files(self):
        self.start_oracle()
        self.gates.denials({})
        self.assertEqual(self.gates.spec_result({})["status"], "STOPPED")
        self.assertFalse((self.repo / rcf.AGENT_SETTINGS).exists())

    def test_finish_leaves_a_file_the_gate_did_not_write(self):
        self.start_oracle()
        self.write(rcf.AGENT_SETTINGS, "{}\n")
        self.gates.finish({})
        self.assertTrue((self.repo / rcf.AGENT_SETTINGS).is_file())

    def test_a_staged_settings_file_never_reaches_a_commit(self):
        self.start_oracle()
        self.gates.denials({})
        self.write("src/channels.py", "def width():\n    return 8\n")
        self.git("add", "-f", rcf.AGENT_SETTINGS, rcf.AGENT_IGNORE)  # what an agent's shell can do
        self.git("add", "-A")
        self.gates.signed_commit("feat(channels): widen the field")
        self.assertEqual(self.git("show", "--name-only", "--format=", "HEAD"), "src/channels.py")
        self.assertTrue((self.repo / rcf.AGENT_SETTINGS).is_file())
        self.assertEqual(rcf.changed(self.repo), [])

    def test_a_staged_settings_file_is_no_change_after_an_agent(self):
        self.start_oracle()
        self.gates.denials({})
        self.git("add", "-f", rcf.AGENT_SETTINGS)
        self.assertEqual(rcf.changed(self.repo), [rcf.AGENT_SETTINGS])
        self.gates.clear_sandbox_leftovers()  # the checkpoint and the QA gate start with it
        self.assertEqual(rcf.changed(self.repo), [])
        self.assertTrue((self.repo / rcf.AGENT_SETTINGS).is_file())


class SkillTests(Denials):
    """The denials gate places the pack's skill in the checkout's .claude/skills for the agent nodes that name it. The
    nodes name it as optional, so a skill the gate cannot place never stops the run."""
    def files(self, folder):
        return {p.relative_to(folder): p.read_bytes() for p in folder.rglob("*") if p.is_file()}

    def test_the_gate_places_the_pack_copy_hidden_from_git_and_finish_removes_it(self):
        self.start_oracle()
        self.assertEqual(self.gates.denials({}), {"written": True})
        placed = self.files(self.repo / rcf.AGENT_SKILL_DIR)
        self.assertEqual(placed, {**self.files(rcf.pack_skill()),
                                  Path(rcf.AGENT_SKILL_MARK): rcf.AGENT_SKILL_MARK_TEXT.encode()})
        self.assertIn(Path("references/rules.md"), placed)
        self.assertEqual(rcf.changed(self.repo), [])
        self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all"), "")
        self.assertIn("Edit(/" + str(self.repo / rcf.AGENT_SKILL_DIR) + "/**)", self.rules())
        self.assertEqual(self.gates.denials({}), {"written": True})  # a resume replaces the gate's own copy
        self.gates.finish({})
        self.assertFalse((self.repo / ".claude").exists())

    def read_only_pack_skill(self):
        """A pack skill as Archon 0.20 freezes a run's source: every file and folder read-only."""
        source = self.root / "frozen" / rcf.AGENT_SKILL
        shutil.copytree(rcf.pack_skill(), source)
        subprocess.run(["chmod", "-R", "a-w", str(source)], check=True)
        self.addCleanup(subprocess.run, ["chmod", "-R", "u+w", str(self.root / "frozen")], check=False)
        return source

    def test_a_read_only_pack_copy_is_placed_writable_and_replaced_on_a_resume(self):
        source = self.read_only_pack_skill()
        with patch.object(rcf, "pack_skill", return_value=source):
            self.assertTrue(rcf.place_agent_skill(self.repo))
            self.assertTrue(rcf.agent_skill_ours(self.repo))
            self.assertEqual(self.files(self.repo / rcf.AGENT_SKILL_DIR),
                             {**self.files(source), Path(rcf.AGENT_SKILL_MARK): rcf.AGENT_SKILL_MARK_TEXT.encode()})
            for path in [self.repo / rcf.AGENT_SKILL_DIR, *(self.repo / rcf.AGENT_SKILL_DIR).rglob("*")]:
                self.assertTrue(os.stat(path).st_mode & 0o200, path)
            self.assertTrue(rcf.place_agent_skill(self.repo))  # a resume replaces the gate's own copy

    def test_a_read_only_copy_left_by_an_earlier_run_is_replaced_and_removed(self):
        self.start_oracle()
        self.gates.denials({})
        folder = self.repo / rcf.AGENT_SKILL_DIR
        subprocess.run(["chmod", "-R", "a-w", str(folder)], check=True)  # as an older gate copied it
        self.addCleanup(subprocess.run, ["chmod", "-R", "u+w", str(self.repo / ".claude")], check=False)
        self.assertTrue(rcf.place_agent_skill(self.repo))
        self.assertTrue(rcf.agent_skill_ours(self.repo))
        subprocess.run(["chmod", "-R", "a-w", str(folder)], check=True)
        self.assertIn(rcf.AGENT_SKILL_DIR, rcf.remove_agent_settings(self.repo))
        self.assertFalse((self.repo / ".claude/skills").exists())

    def test_a_missing_pack_copy_writes_the_denials_without_the_skill(self):
        self.start_oracle()
        with patch.object(rcf, "pack_skill", return_value=self.root / "no-skill"):
            self.assertEqual(self.gates.denials({}), {"written": True})
        self.assertTrue((self.repo / rcf.AGENT_SETTINGS).is_file())
        self.assertFalse((self.repo / ".claude/skills").exists())

    def test_a_pack_copy_with_a_link_is_not_placed(self):
        source = self.root / "pack-skill"
        shutil.copytree(rcf.pack_skill(), source)
        (source / "link").symlink_to(self.oracle)
        self.start_oracle()
        with patch.object(rcf, "pack_skill", return_value=source):
            self.assertEqual(self.gates.denials({}), {"written": True})
        self.assertFalse((self.repo / ".claude/skills").exists())

    def test_a_linked_skills_folder_gets_no_skill(self):
        self.start_oracle()
        (self.root / "elsewhere").mkdir()
        (self.repo / ".claude").mkdir()
        (self.repo / ".claude/skills").symlink_to(self.root / "elsewhere")
        self.assertEqual(self.gates.denials({}), {"written": True})
        self.assertEqual(list((self.root / "elsewhere").iterdir()), [])

    def test_the_projects_own_skill_of_that_name_wins_and_stays(self):
        self.write(rcf.AGENT_SKILL_DIR + "/SKILL.md", "the project's own\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "project skill")
        self.start_oracle()
        self.gates.denials({})
        self.assertEqual(self.files(self.repo / rcf.AGENT_SKILL_DIR), {Path("SKILL.md"): b"the project's own\n"})
        self.gates.finish({})
        self.assertEqual(self.files(self.repo / rcf.AGENT_SKILL_DIR), {Path("SKILL.md"): b"the project's own\n"})

    def test_an_untracked_folder_without_the_mark_stays(self):
        self.start_oracle()
        self.write(rcf.AGENT_SKILL_DIR + "/SKILL.md", "someone else's\n")
        self.gates.denials({})
        self.gates.finish({})
        self.assertEqual(self.files(self.repo / rcf.AGENT_SKILL_DIR), {Path("SKILL.md"): b"someone else's\n"})

    def test_a_staged_skill_file_never_reaches_a_commit(self):
        self.start_oracle()
        self.gates.denials({})
        self.write("src/channels.py", "def width():\n    return 8\n")
        self.git("add", "-f", rcf.AGENT_SKILL_DIR)  # what an agent's shell can do
        self.git("add", "-A")
        self.gates.signed_commit("feat(channels): widen the field")
        self.assertEqual(self.git("show", "--name-only", "--format=", "HEAD"), "src/channels.py")
        self.assertEqual(rcf.changed(self.repo), [])
        self.gates.finish({})
        self.assertFalse((self.repo / ".claude").exists())


class SecretsTests(Denials):
    def test_gate_commands_cannot_reach_the_env_files(self):
        self.start_oracle()
        paths = rcf.secrets_for(self.gates.policy()).paths
        self.assertIn(str(self.home / ".env"), paths)
        self.assertIn(str(self.home / ".env.bak-1"), paths)

    @unittest.skipUnless(T.ISOLATED, "needs macOS sandbox-exec or Linux bubblewrap")
    def test_a_check_cannot_read_the_env_file(self):
        self.start_oracle()
        argv = [T.PY, "-c", READ_PROBE, str(self.home / ".env"), str(self.repo / "SPEC.md")]
        result = self.gates.run({"id": "read", "argv": argv})
        self.assertEqual(result["stdout"].split(), ["denied", "read"], result["stderr"])


READ_PROBE = ("import sys\nfor p in sys.argv[1:]:\n    try:\n        open(p).read()\n        print('read')\n"
              "    except OSError:\n        print('denied')\n")


class UserSettingsTests(T.Repo):
    preflight, problems, one_problem = T.PreflightTests.preflight, T.PreflightTests.problems, T.PreflightTests.one_problem

    def test_the_workflow_loads_project_settings_only(self):
        self.assertEqual(rcf.unprojected_agent_nodes(WORKFLOW.read_text(encoding="utf-8")), [])
        self.assertEqual(rcf.user_settings_problems(), [])

    def test_an_agent_node_without_project_settings_is_found(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        for node in ("oracle-questions", "specification", "qa"):
            with self.subTest(node=node):
                start = text.index("- id: " + node + "\n")
                cut = text.index("settingSources: [project]\n", start)
                line_start = text.rindex("\n", 0, cut) + 1
                changed = text[:line_start] + text[cut + len("settingSources: [project]\n"):]
                self.assertEqual(rcf.unprojected_agent_nodes(changed), [node])
        user = text.replace("settingSources: [project]", "settingSources: [project, user]")
        self.assertEqual(rcf.unprojected_agent_nodes(user),
                         ["oracle-questions", "specification", "implement", "implement-opus", "qa", "review-route",
                          *("review-" + lens for lens in rcf.REVIEW_LENSES),
                          "review-verify-1", "review-verify-2", "review-verify-3"])
        with self.assertRaisesRegex(ValueError, "no agent node"):
            rcf.unprojected_agent_nodes("nodes:\n  - id: a\n    script: a\n")

    def test_preflight_refuses_user_settings(self):
        pack = self.root / "pack"
        (pack / "rcf-deliver").mkdir(parents=True)
        (pack / "rcf-deliver" / "rcf-deliver.yaml").write_text(
            WORKFLOW.read_text(encoding="utf-8").replace("settingSources: [project]", "settingSources: [project, user]"),
            encoding="utf-8")
        with patch.dict(os.environ, {"PACK_DIR": str(pack)}):
            found = self.problems()
        self.assertEqual(len(found), 1, found)
        self.assertTrue(found[0].startswith("Agent nodes oracle-questions, specification, implement, implement-opus, "
                                            "qa, review-route, "), found)
        self.assertIn("do not set settingSources: [project]", found[0])
        shutil.rmtree(pack / "rcf-deliver")
        with patch.dict(os.environ, {"PACK_DIR": str(pack)}):
            self.assertTrue(self.problems()[0].startswith("Cannot check which Claude settings the agents load"))

    def test_preflight_refuses_a_checkout_it_cannot_write_the_denials_to(self):
        self.write(rcf.AGENT_SETTINGS, "{}\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "project settings")
        self.one_problem("The project tracks .claude/settings.json")

    def test_preflight_refuses_a_path_a_rule_cannot_hold(self):
        odd = self.root / "deny list.txt"
        odd.write_text("SecretVendorTool\n", encoding="utf-8")
        with patch.dict(os.environ, {"RCF_TEST_DENY": str(odd)}):
            self.one_problem("Agent read denials: A path the agents must not read cannot be written")


if __name__ == "__main__":
    unittest.main()
