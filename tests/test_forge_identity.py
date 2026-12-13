"""Issue #206: with FACTORY_GH_TOKEN set, every forge action of the gate (gh, and git against the target's remote)
uses the automation account's token and no other credential. Typed forge calls (issue #201) use the credential of
Archon's config, and must act as the token's account. The token is a secret for every command the implementer
influences and appears in no stored text. Tokens here are invented; gh is faked, git and the remotes are real."""
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import forgefake as F  # noqa: E402
import test_rcf as T  # noqa: E402
import refresh  # noqa: E402

rcf = T.rcf
TOKEN = "tok-invented-0123456789-forge"
OTHER = "tok-invented-other-credential"
GIT_ENV = {"RCF_FORGE_TOKEN": TOKEN, "GIT_SSH_COMMAND": "false"}
URL = F.pr_url(1)


def answer(argv, out="", code=0, err=""):
    return {"argv": argv, "exit_code": code, "stdout": out, "stderr": err, "timed_out": False}


class Recorder:
    """Wraps rcf.execute: records the argv and keyword arguments of every call; gh is answered by `gh`."""
    def __init__(self, gh=None):
        self.calls, self.real, self.gh = [], rcf.execute, gh or (lambda argv: answer(argv, "[]"))

    def __call__(self, argv, *args, **kwargs):
        self.calls.append((argv, kwargs))
        return self.gh(argv) if argv[0] == "gh" else self.real(argv, *args, **kwargs)

    def of(self, name, *words):
        return [(a, k) for a, k in self.calls if a[0] == name and all(w in a for w in words)]

    def git_network(self):
        return [(a, k) for a, k in self.calls if a[0] == "git" and any(w in a for w in ("push", "fetch", "ls-remote"))]


class RefreshRecorder(Recorder):
    """The Recorder over the rcf module that the refresh uses."""
    def __init__(self, gh):
        super().__init__(gh)
        self.real = refresh.rcf.execute


class SecretTests(T.Repo):
    def test_the_token_is_a_secret_for_every_command_class(self):
        self.assertIn("FACTORY_GH_TOKEN", rcf.SECRET_ENVS)
        self.start()
        self.assertIn("FACTORY_GH_TOKEN", rcf.secrets_for(self.gates.policy()).env)
        self.assertIn("FACTORY_GH_TOKEN", rcf.secrets_for(self.gates.policy(), keep_env="RCF_PORT_X").env)

    def test_checks_get_no_token(self):
        probe = "import os\nfor name in sorted(os.environ):\n    print(name)\n"
        with patch.dict(os.environ, {"FACTORY_GH_TOKEN": TOKEN}):
            self.start()
            out = self.gates.run({"id": "env", "argv": [T.PY, "-c", probe]})["stdout"].split()
        self.assertNotIn("FACTORY_GH_TOKEN", out)
        self.assertIn("PATH", out)


class CleanEnvTests(unittest.TestCase):
    """forgefake.isolate_forge (issue #380): a test reads none of this machine's forge settings, from its shell or from
    its Archon home."""
    SHELL = {"GITHUB_APP_ID": "123", "GITHUB_APP_PRIVATE_KEY_PATH": "/invented/key.pem", "GITHUB_APP_SLUG": "invented-app",
             "GITHUB_APP_FUTURE_SETTING": "x", "ARCHON_GITHUB_APP_REPO": "owner/project", "ARCHON_GIT_CREDENTIAL": "invented",
             "ARCHON_GIT_CREDENTIAL_PORT": "4321", "GH_TOKEN": "ghs_invented", "GITHUB_TOKEN": "ghs_invented",
             "FACTORY_GH_TOKEN": "tok-invented", "GIT_CONFIG_PARAMETERS": "'credential.helper'='!invented'",
             "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": "!invented",
             "GIT_CONFIG_GLOBAL": "/invented/gitconfig"}
    KEPT = ("GIT_CONFIG_GLOBAL", "PATH")

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="rcf-clean-")
        self.addCleanup(temp.cleanup)
        machine = Path(temp.name) / "machine-home"  # an Archon home with App settings, as on an App-mode machine
        machine.mkdir()
        (machine / ".env").write_text("GITHUB_APP_ID=123\nGITHUB_APP_PRIVATE_KEY=invented-key\n", encoding="utf-8")
        patcher = patch.dict(os.environ, {**self.SHELL, "ARCHON_HOME": str(machine)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.machine = machine

    def test_without_the_helper_the_machine_decides_the_mode(self):
        self.assertEqual("conflict", rcf.forge_mode())
        os.environ.pop("FACTORY_GH_TOKEN")
        self.assertEqual("app", rcf.forge_mode())

    def test_forge_free_removes_every_forge_setting(self):
        home = Path("/invented/home")
        env = F.forge_free(os.environ, home)
        self.assertFalse(set(self.SHELL) - set(self.KEPT) & set(env))
        for name in self.KEPT:
            self.assertEqual(os.environ[name], env[name])
        self.assertEqual(str(home), env["ARCHON_HOME"])

    def test_isolate_forge_reads_no_machine_setting(self):
        home = F.isolate_forge(self)
        self.assertFalse(set(self.SHELL) - set(self.KEPT) & set(os.environ))
        self.assertEqual(str(home), os.environ["ARCHON_HOME"])
        self.assertNotEqual(self.machine, home)
        self.assertEqual(set(), rcf.take_archon_env(rcf.TOOL_FILE_ENVS, "the forge settings"))
        self.assertEqual("none", rcf.forge_mode())


class HelperTests(unittest.TestCase):
    def setUp(self):
        F.isolate_forge(self)
        self.temp = tempfile.TemporaryDirectory(prefix="rcf-forge-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def test_unset_or_empty_is_a_plain_execute(self):
        for value in (None, "", "  "):
            with self.subTest(value=value):
                env = {k: v for k, v in os.environ.items() if k != "FACTORY_GH_TOKEN"}
                if value is not None:
                    env["FACTORY_GH_TOKEN"] = value
                recorder = Recorder()
                with patch.dict(os.environ, env, clear=True), patch.object(rcf, "execute", recorder):
                    rcf.forge_execute(["gh", "pr", "list"], self.root, timeout=120)
                    rcf.forge_execute(["git", "push", "origin", "x"], self.root, timeout=300)
                self.assertEqual(recorder.calls, [(["gh", "pr", "list"], {"timeout": 120}),
                                                  (["git", "push", "origin", "x"], {"timeout": 300})])

    def test_gh_gets_the_token_and_no_other_credential(self):
        recorder = Recorder()
        with patch.dict(os.environ, {"FACTORY_GH_TOKEN": TOKEN, "GITHUB_TOKEN": OTHER}), \
                patch.object(rcf, "execute", recorder):
            rcf.forge_execute(["gh", "pr", "list"], self.root, timeout=120)
        (argv, kwargs), = recorder.calls
        self.assertEqual((argv, kwargs["env"], kwargs["timeout"]), (["gh", "pr", "list"], {"GH_TOKEN": TOKEN}, 120))
        for name in ("GITHUB_TOKEN", "FACTORY_GH_TOKEN", "GH_ENTERPRISE_TOKEN", "SSH_AUTH_SOCK"):
            self.assertIn(name, kwargs["secrets"].env)

    def test_a_real_gh_sees_only_the_token(self):
        gh = self.root / "bin" / "gh"
        gh.parent.mkdir()
        gh.write_text("#!/bin/sh\necho \"GH_TOKEN=$GH_TOKEN\"\necho \"GITHUB_TOKEN=$GITHUB_TOKEN\"\n"
                      "echo \"FACTORY_GH_TOKEN=$FACTORY_GH_TOKEN\"\n", encoding="utf-8")
        gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
        with patch.dict(os.environ, {"FACTORY_GH_TOKEN": TOKEN, "GITHUB_TOKEN": OTHER, "GH_TOKEN": OTHER,
                                     "PATH": str(gh.parent) + os.pathsep + os.environ["PATH"]}):
            seen = rcf.forge_execute(["gh", "pr", "list"], self.root)
        self.assertEqual(seen["stdout"].split("\n")[:3], ["GH_TOKEN=" + rcf.FORGE_MASK, "GITHUB_TOKEN=", "FACTORY_GH_TOKEN="])

    def test_git_gets_the_helper_in_argv_and_the_token_only_in_its_environment(self):
        recorder = Recorder()
        with patch.dict(os.environ, {"FACTORY_GH_TOKEN": TOKEN}), patch.object(rcf, "execute", recorder):
            rcf.forge_execute(["git", "push", "origin", "a:b"], self.root, timeout=300, host="git.example.invalid")
        (argv, kwargs), = recorder.calls
        self.assertEqual(argv[:1] + argv[-3:], ["git", "push", "origin", "a:b"])
        config = [argv[i + 1] for i in range(1, len(argv) - 3, 2) if argv[i] == "-c"]
        self.assertEqual(config[:3], ["credential.helper=", "credential.https://github.com.helper=",
                                      "credential.https://git.example.invalid.helper="])
        self.assertTrue(config[3].startswith("credential.helper=!") and len(config) == 4, config)
        self.assertNotIn(TOKEN, " ".join(argv))
        self.assertEqual(kwargs["env"], GIT_ENV)
        self.assertIn("FACTORY_GH_TOKEN", kwargs["secrets"].env)

    def test_an_ssh_remote_fails_closed_with_the_token(self):
        """A read before preflight must not fall back to the machine's SSH key."""
        repo = self.root / "ssh-repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "remote", "add", "origin", "ssh://git@forge.example.invalid/owner/repo.git"], cwd=repo,
                       check=True)
        with patch.dict(os.environ, {"FACTORY_GH_TOKEN": TOKEN}):
            listed = rcf.forge_execute(["git", "ls-remote", "--heads", "origin"], repo, timeout=60)
        self.assertNotEqual(listed["exit_code"], 0)
        self.assertNotIn(TOKEN, listed["stderr"])

    def test_only_forge_commands_are_accepted(self):
        with patch.dict(os.environ, {"FACTORY_GH_TOKEN": TOKEN}), self.assertRaises(ValueError):
            rcf.forge_execute(["curl", "x"], self.root)

    def fill(self, host, prefix, extra_global="", repo_config=""):
        """`git credential fill` for https://host with a config the machine might have: helpers in a global file and in
        the repository, each of which writes a marker file when git asks it."""
        marker = self.root / ("asked-" + host)
        marker.unlink(missing_ok=True)
        ask = '!f() { touch ' + str(marker) + '; echo username=owner; echo password=' + OTHER + '; }; f'
        glob = self.root / "gitconfig"
        glob.write_text('[credential]\n\thelper = ' + ask + '\n[credential "https://github.com"]\n\thelper = ' + ask
                        + '\n[credential "https://' + host + '"]\n\thelper = ' + ask + "\n" + extra_global, encoding="utf-8")
        repo = self.root / "repo"
        repo.mkdir(exist_ok=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "config", "credential.helper", ask], cwd=repo, check=True)
        subprocess.run(["git", "config", "credential.https://" + host + ".helper", ask], cwd=repo, check=True)
        env = {**os.environ, "GIT_CONFIG_GLOBAL": str(glob), "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
               "RCF_FORGE_TOKEN": TOKEN}
        done = subprocess.run(["git", *prefix, "credential", "fill"], cwd=repo, env=env, capture_output=True, text=True,
                              input="protocol=https\nhost=" + host + "\n\n", timeout=60)
        return done, marker

    def test_configured_helpers_are_not_asked_and_the_token_answers(self):
        for host in ("github.com", "git.example.invalid"):
            with self.subTest(host=host):
                # Without the prefix the machine's helper answers: the test would see the marker.
                done, marker = self.fill(host, [])
                self.assertTrue(marker.exists() and OTHER in done.stdout, done)
                with patch.dict(os.environ, {"FACTORY_GH_TOKEN": TOKEN}):
                    done, marker = self.fill(host, rcf.forge_git_prefix(host))
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertFalse(marker.exists(), "a configured helper was asked")
                self.assertIn("username=x-access-token", done.stdout)
                self.assertIn("password=" + TOKEN, done.stdout)
                self.assertNotIn(OTHER, done.stdout)

    def test_the_output_of_a_command_never_holds_the_token(self):
        leak = "import os, sys\nsys.stderr.write('remote said ' + os.environ['RCF_FORGE_TOKEN'])\nprint(os.environ['RCF_FORGE_TOKEN'])"
        with patch.dict(os.environ, {"FACTORY_GH_TOKEN": TOKEN}):
            done = rcf.execute([T.PY, "-c", leak], self.root, env={"RCF_FORGE_TOKEN": TOKEN})
        self.assertNotIn(TOKEN, json.dumps(done))
        self.assertIn("remote said " + rcf.FORGE_MASK, done["stderr"])

    def test_remote_rule_with_the_token(self):
        repo = self.root / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "remote", "add", "web", "https://git.example.invalid/o/r.git"], cwd=repo, check=True)
        subprocess.run(["git", "remote", "add", "ssh", "git@git.example.invalid:o/r.git"], cwd=repo, check=True)
        subprocess.run(["git", "remote", "add", "disk", str(self.root)], cwd=repo, check=True)
        with patch.dict(os.environ, {"FACTORY_GH_TOKEN": TOKEN}):
            self.assertEqual(rcf.forge_remote_problem(repo, "web"), ("git.example.invalid", None))
            self.assertEqual(rcf.forge_remote_problem(repo, "nowhere"), (None, None))
            for name in ("ssh", "disk"):
                host, problem = rcf.forge_remote_problem(repo, name)
                self.assertIsNone(host)
                self.assertIn("is not an HTTPS URL", problem)
                self.assertNotIn(TOKEN, problem)
        with patch.dict(os.environ, {k: v for k, v in os.environ.items() if k != "FACTORY_GH_TOKEN"}, clear=True):
            self.assertEqual(rcf.forge_remote_problem(repo, "ssh"), (None, None))  # as before


class PublishTests(T.Repo):
    implement, qa_report, round = T.RoundTests.implement, T.RoundTests.qa_report, T.RoundTests.round

    def ready_run(self, **overrides):
        self.start(**overrides)
        self.gates.approve({"check": self.spec()})
        _, _, verdict = self.round()
        self.assertTrue(verdict["ready"], verdict)

    def gh(self, argv):
        return answer(argv, F.LOGIN + "\n" if argv[1] == "api" else "[]")

    def assert_forge_call(self, argv, kwargs):
        if argv[0] == "gh":
            self.assertEqual(kwargs.get("env"), {"GH_TOKEN": TOKEN}, argv)
        else:
            self.assertEqual(kwargs.get("env"), GIT_ENV, argv)
            self.assertEqual(argv[1:3], ["-c", "credential.helper="], argv)
        self.assertIn("FACTORY_GH_TOKEN", kwargs["secrets"].env, argv)
        self.assertNotIn(TOKEN, " ".join(argv))

    def stored(self):
        text = [json.dumps(self.gates.state.value)]
        for base in (self.gates.artifacts, self.repo / ".git" / "config"):
            for path in ([base] if base.is_file() else sorted(base.rglob("*"))):
                if path.is_file():
                    text.append(path.read_bytes().decode("utf-8", "replace"))
        return "\n".join(text)

    def test_publish_uses_the_token_for_push_and_every_gh_call_and_stores_nothing_of_it(self):
        self.ready_run(publication="pull-request")
        recorder = Recorder(self.gh)
        forge = F.Forge(recorder)
        with patch.dict(os.environ, {"FACTORY_GH_TOKEN": TOKEN, "GITHUB_TOKEN": OTHER}), \
                patch.object(rcf, "forge_remote_problem", return_value=("github.com", None)), \
                patch.object(rcf, "execute", forge):
            published = self.gates.publish({})
        self.assertEqual(published["status"], "PR_OPEN")
        pushes = recorder.of("git", "push")
        self.assertEqual(len(pushes), 1)
        self.assertIn("refs/heads/" + self.git("rev-parse", "--abbrev-ref", "HEAD"), pushes[0][0][-1])
        calls = recorder.of("gh") + recorder.git_network()
        self.assertEqual(len(recorder.of("gh", "api", "user")), 1)  # the account the typed calls must act as
        self.assertEqual([op for op, _ in forge.writes()], ["pr.create"])
        self.assertNotIn(TOKEN, json.dumps(forge.calls))
        for argv, kwargs in calls:
            self.assert_forge_call(argv, kwargs)
        self.assertIn("refs/heads/rcf-deliver-1", self.git("ls-remote", "origin"))  # the prefixed push worked
        self.assertNotIn(TOKEN, self.stored())

    def test_a_failing_push_fails_as_before_and_its_message_never_shows_the_token(self):
        self.ready_run(publication="push")
        real = rcf.execute
        calls = []

        def fake(argv, *args, **kwargs):
            if argv[0] == "git" and "push" in argv:
                calls.append(argv)
                return real([T.PY, "-c", "import os, sys\nsys.stderr.write('denied for ' + os.environ['RCF_FORGE_TOKEN'])\nsys.exit(1)"],
                            *args, **kwargs)
            return real(argv, *args, **kwargs)
        with patch.dict(os.environ, {"FACTORY_GH_TOKEN": TOKEN}), \
                patch.object(rcf, "forge_remote_problem", return_value=("github.com", None)), \
                patch.object(rcf, "execute", fake):
            with self.assertRaises(ValueError) as caught:
                self.gates.publish({})
        self.assertIn("Push failed: denied for " + rcf.FORGE_MASK, str(caught.exception))
        self.assertEqual(len(calls), 1)  # no second try with another credential
        self.assertNotIn(TOKEN, self.stored() + str(caught.exception))

    def test_publish_with_the_token_refuses_a_remote_that_is_not_https(self):
        self.ready_run(publication="push")
        recorder = Recorder()
        with patch.dict(os.environ, {"FACTORY_GH_TOKEN": TOKEN}), patch.object(rcf, "execute", recorder):
            with self.assertRaisesRegex(ValueError, "is not an HTTPS URL.*nothing was pushed"):
                self.gates.publish({})
        self.assertEqual(recorder.of("git", "push"), [])
        self.assertNotIn("rcf-deliver-1", self.git("ls-remote", "origin"))

    def test_without_the_token_publish_calls_are_as_before(self):
        self.ready_run(publication="pull-request")
        recorder = Recorder(self.gh)
        with patch.dict(os.environ, {k: v for k, v in os.environ.items() if k != "FACTORY_GH_TOKEN"}, clear=True), \
                patch.object(rcf, "execute", F.Forge(recorder)):
            self.assertEqual(self.gates.publish({})["status"], "PR_OPEN")
        for argv, kwargs in recorder.of("gh") + recorder.git_network():
            self.assertNotIn("env", kwargs)
            self.assertNotIn("secrets", kwargs)
            self.assertNotIn("credential.helper=", argv)

    def test_ci_gate_reads_and_marks_with_the_token(self):
        self.ready_run(publication="pull-request")
        view = {"number": 1, "url": URL, "headRefName": "archon/task-rcf-deliver-1", "headRefOid": self.git("rev-parse", "HEAD"),
                "baseRefName": "main", "isDraft": True, "isCrossRepository": False, "mergeable": "MERGEABLE",
                "mergeStateStatus": "DRAFT", "statusCheckRollup": [{"name": "unit", "status": "COMPLETED",
                                                                    "conclusion": "SUCCESS"}], "labels": []}

        def gh(argv):
            return answer(argv, json.dumps(view) if argv[1:3] == ["pr", "view"] else F.LOGIN + "\n")
        recorder = Recorder(gh)
        forge = F.Forge(recorder)
        with patch.dict(os.environ, {"FACTORY_GH_TOKEN": TOKEN}), \
                patch.object(rcf, "forge_remote_problem", return_value=("github.com", None)), \
                patch.object(rcf, "execute", forge):
            self.gates.publish({})
            recorder.calls.clear()
            self.gates.ci({})
        self.assertTrue(recorder.of("gh", "view") and forge.of("pr.ready"))
        for argv, kwargs in recorder.of("gh"):
            self.assert_forge_call(argv, kwargs)


class ReadyAndRefreshTests(T.Repo):
    BRANCH = "archon/task-rcf-deliver-7"

    def test_ready_and_pr_reads_use_the_token(self):
        draft = {"number": 5, "url": URL, "isDraft": True, "isCrossRepository": False, "headRefName": self.BRANCH,
                 "baseRefName": "main"}
        view = {**draft, "headRefOid": "a" * 40, "mergeable": "MERGEABLE", "mergeStateStatus": "DRAFT", "labels": [],
                "statusCheckRollup": [{"name": "unit", "status": "COMPLETED", "conclusion": "SUCCESS"}]}

        def gh(argv):
            return answer(argv, F.LOGIN if argv[1] == "api" else json.dumps([draft]) if argv[2] == "list"
                          else json.dumps(view))
        recorder = Recorder(gh)
        with patch.dict(os.environ, {"FACTORY_GH_TOKEN": TOKEN}), patch.object(rcf, "execute", F.Forge(recorder)):
            found = rcf.ready_green_prs(self.repo, "origin", "main")
            read = rcf.read_pr(self.repo, "5")
        self.assertEqual(found["ready"], [URL])
        self.assertEqual(read[0]["number"], 5)
        self.assertEqual(len(recorder.of("gh")), 4)  # list, view, api user (before the typed ready), view
        for argv, kwargs in recorder.of("gh"):
            self.assertEqual(kwargs["env"], {"GH_TOKEN": TOKEN}, argv)

    def prepare_refresh(self):
        """A result branch the automation identity signed, behind a target that moved."""
        env = patch.dict(os.environ, {"ARCHON_HOME": str(self.root / "archon-home")})
        env.start()
        self.addCleanup(env.stop)
        self.git("switch", "-q", "main")
        self.write("docs/notes.md", "a\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "notes")
        self.git("push", "-q", "origin", "main")
        self.git("switch", "-q", "-c", self.BRANCH)
        self.write("docs/notes.md", "a\nbranch line\n")
        self.git("-c", "user.name=Automation", "-c", "user.email=auto@localhost", "-c", "gpg.format=ssh", "-c",
                 "user.signingkey=" + str(self.keys / "automation"), "commit", "-q", "-S", "-am", "branch note")
        self.git("push", "-q", "origin", self.BRANCH)
        self.git("switch", "-q", "main")
        other = self.root / "other"
        subprocess.run(["git", "clone", "-q", str(self.root / "origin.git"), str(other)], check=True)
        (other / ".gitattributes").write_text("docs/notes.md merge=union\n", encoding="utf-8")
        (other / "docs/notes.md").write_text("a\nmain line\n", encoding="utf-8")
        for args in (["add", "-A"], ["-c", "user.name=O", "-c", "user.email=o@localhost", "-c", "commit.gpgsign=false",
                                     "commit", "-qm", "main note"], ["push", "-q", "origin", "HEAD:main"]):
            subprocess.run(["git", *args], cwd=other, check=True)
        head = subprocess.run(["git", "rev-parse", "refs/heads/" + self.BRANCH], cwd=self.root / "origin.git", check=True,
                              capture_output=True, text=True).stdout.strip()
        return head, [{"number": 7, "url": URL, "headRefName": self.BRANCH, "headRefOid": head, "isCrossRepository": False,
                       "isDraft": False, "labels": []}]

    def test_refresh_fetches_and_pushes_with_the_token_and_asks_no_other_helper(self):
        before, prs = self.prepare_refresh()
        recorder = RefreshRecorder(lambda argv: answer(argv, F.LOGIN if argv[1:3] == ["api", "user"]
                                                       else "[]" if argv[1] == "api" else json.dumps(prs)))
        refresh.rcf.FORGE_MEMO.clear()
        forge = F.Forge(recorder)
        with patch.dict(os.environ, {"FACTORY_GH_TOKEN": TOKEN}), \
                patch.object(refresh.rcf, "forge_remote_problem", return_value=("github.com", None)), \
                patch.object(refresh.rcf, "live_run_paths", return_value=set()), \
                patch.object(refresh.rcf, "execute", forge):
            found = refresh.refresh_prs(self.repo)
        self.assertEqual((found["refreshed"], found["errors"]), ([URL], []))
        self.assertEqual(len(recorder.of("git", "push")), 1)
        self.assertEqual(len(recorder.of("git", "fetch")), 2)  # the target, then the PR branches
        self.assertEqual([op for op, _ in forge.writes()], ["pr.draft"])
        for argv, kwargs in recorder.of("gh") + recorder.git_network():
            self.assertEqual(kwargs["env"], {"GH_TOKEN": TOKEN} if argv[0] == "gh" else GIT_ENV, argv)
            self.assertNotIn(TOKEN, " ".join(argv))
        after = subprocess.run(["git", "rev-parse", "refs/heads/" + self.BRANCH], cwd=self.root / "origin.git", check=True,
                               capture_output=True, text=True).stdout.strip()
        self.assertNotEqual(after, before)

    def test_refresh_with_the_token_pushes_nothing_to_a_remote_that_is_not_https(self):
        before, prs = self.prepare_refresh()
        recorder = RefreshRecorder(lambda argv: answer(argv, json.dumps(prs)))
        with patch.dict(os.environ, {"FACTORY_GH_TOKEN": TOKEN}), patch.object(refresh.rcf, "execute", recorder):
            found = refresh.refresh_prs(self.repo)
        self.assertEqual(found["refreshed"], [])
        self.assertTrue(any("is not an HTTPS URL" in e for e in found["errors"]), found)
        self.assertEqual(recorder.git_network(), [])


class PreflightTests(T.Repo):
    def preflight(self, gh, **overrides):
        self.write(".archon/radio-cps-factory.json", json.dumps(T.policy(publication="pull-request", **overrides)))
        self.git("commit", "-q", "--allow-empty", "-am", "policy")
        self.git("push", "-q", "origin", "HEAD:main")
        cli = [T.PY, "-c", "print('Archon CLI v0.19.0')"]
        recorder = Recorder(gh)
        with patch.dict(os.environ, {"ARCHON_CLI_COMMAND": json.dumps(cli)}), \
                patch.object(rcf, "execute", F.Forge(recorder)):
            try:
                result = self.gates.preflight({})
            except ValueError:
                result = None
        self.recorder = recorder
        return result, json.loads((self.gates.artifacts / "preflight.json").read_text())

    def login(self, argv):
        return answer(argv, "automation-account\n") if argv[1] == "api" else answer(argv, "[]")

    def test_the_login_is_read_once_with_the_token_and_only_the_login_is_recorded(self):
        with patch.dict(os.environ, {"FACTORY_GH_TOKEN": TOKEN}), \
                patch.object(rcf, "forge_remote_problem", return_value=(None, None)):
            result, saved = self.preflight(self.login)
        self.assertIsNotNone(result, saved["problems"])
        self.assertEqual(saved["forge_login"], "automation-account")
        asked = self.recorder.of("gh", "api", "user")
        self.assertEqual(len(asked), 1)
        self.assertEqual(asked[0][0], ["gh", "api", "user", "--jq", ".login"])
        for argv, kwargs in self.recorder.of("gh"):
            self.assertEqual(kwargs["env"], {"GH_TOKEN": TOKEN}, argv)
        self.assertNotIn(TOKEN, json.dumps(saved))
        self.assertNotIn(TOKEN, (self.gates.artifacts / "preflight.json").read_text())

    def test_an_invalid_token_is_a_problem(self):
        def gh(argv):
            return answer(argv, "", 1, "HTTP 401 Bad credentials " + TOKEN) if argv[1] == "api" else answer(argv, "[]")
        with patch.dict(os.environ, {"FACTORY_GH_TOKEN": TOKEN}), \
                patch.object(rcf, "forge_remote_problem", return_value=(None, None)):
            result, saved = self.preflight(gh)
        self.assertIsNone(result)
        self.assertEqual(saved["problems"], ["FACTORY_GH_TOKEN is not valid: gh could not read the account it belongs to"])
        self.assertIsNone(saved["forge_login"])
        self.assertNotIn(TOKEN, json.dumps(saved))

    def test_a_login_that_could_not_be_read_once_leaves_a_problem(self):
        """The repository and account checks are skipped for it, so a later success must not make the run ready."""
        answers = [("", 1), ("automation-account\n", 0)]

        def gh(argv):
            if argv[1] != "api":
                return answer(argv, "[]")
            return answer(argv, *(answers.pop(0) if len(answers) > 1 else answers[0]))
        rcf.FORGE_MEMO.clear()
        with patch.dict(os.environ, {"FACTORY_GH_TOKEN": TOKEN}), \
                patch.object(rcf, "forge_remote_problem", return_value=(None, None)):
            result, saved = self.preflight(gh)
        self.assertIsNone(result)
        self.assertEqual((len(saved["problems"]), saved["forge_actor"], saved["ready_drafts"]), (1, None, None), saved)

    def test_a_remote_that_is_not_https_is_a_problem(self):
        with patch.dict(os.environ, {"FACTORY_GH_TOKEN": TOKEN}):
            result, saved = self.preflight(self.login)
        self.assertIsNone(result)
        self.assertEqual(len(saved["problems"]), 1, saved["problems"])
        self.assertIn("remote origin is not an HTTPS URL", saved["problems"][0])

    def test_without_the_token_nothing_changes_and_the_note_says_so(self):
        with patch.dict(os.environ, {k: v for k, v in os.environ.items() if k != "FACTORY_GH_TOKEN"}, clear=True):
            result, saved = self.preflight(self.login)
        self.assertIsNotNone(result, saved["problems"])
        self.assertIsNone(saved["forge_login"])
        self.assertIn("machine's own credential", saved["forge_note"])
        self.assertEqual(self.recorder.of("gh", "api", "user"), [])
        for argv, kwargs in self.recorder.of("gh"):
            self.assertNotIn("env", kwargs)


if __name__ == "__main__":
    unittest.main()
