"""Issue #323: GitHub App mode. With GITHUB_APP_ID and a key set and no FACTORY_GH_TOKEN, gh gets a token taken fresh
from Archon's credential helper before each call, git uses that helper, and no other credential is tried. Tokens
here are invented; the helper is a script that counts its calls, gh is faked, git and the remotes are real."""
import base64
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import forgefake as F  # noqa: E402
import test_forge_identity as I  # noqa: E402
import test_rcf as T  # noqa: E402
import analyze  # noqa: E402

rcf = T.rcf
APP_REPO = "owner/project"
REPO = {"host": "github.com", "path": APP_REPO}
BOT = "rcf-test[bot]"
KEY_NAMES = ("GITHUB_APP_PRIVATE_KEY", "GITHUB_APP_PRIVATE_KEY_PATH")


class AppCase(unittest.TestCase):
    """An Archon home with a counting helper, a key file and an App-mode environment."""
    @classmethod
    def setUpClass(cls):
        cls.keys = tempfile.TemporaryDirectory(prefix="rcf-app-key-")
        cls.key = Path(cls.keys.name) / "app.pem"
        subprocess.run(["openssl", "genrsa", "-out", str(cls.key), "2048"], check=True, capture_output=True)
        cls.key.chmod(0o600)

    @classmethod
    def tearDownClass(cls):
        cls.keys.cleanup()

    def setUp(self):
        rcf.FORGE_MEMO.clear()
        rcf.APP_TOKENS.clear()
        self.temp = tempfile.TemporaryDirectory(prefix="rcf-app-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / "home"
        self.count = self.root / "count"
        self.helper = self.helper_script('n=$(($(cat "%s" 2>/dev/null || echo 0)+1)); echo $n > "%s"; '
                                         'cat > "%s.in"; echo "$ARCHON_GIT_CREDENTIAL_PORT $ARCHON_GIT_CREDENTIAL" > "%s.env"; '
                                         'echo username=x-access-token; echo password=ghs_fresh-$n' % (self.count, self.count, self.count, self.count))
        env = F.forge_free(os.environ, self.home)
        env.update({"GITHUB_APP_ID": "123", "GITHUB_APP_PRIVATE_KEY_PATH": str(self.key), "GITHUB_APP_SLUG": "rcf-test",
                    "GH_TOKEN": "ghs_dispatch", "ARCHON_GIT_CREDENTIAL_PORT": "4321", "ARCHON_GIT_CREDENTIAL": "run-secret",
                    "ARCHON_GITHUB_APP_URL": "https://github.com", "ARCHON_GITHUB_APP_REPO": APP_REPO})
        patcher = patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def helper_script(self, body):
        helper = self.home / "bin" / "git-credential-archon"
        helper.parent.mkdir(parents=True, exist_ok=True)
        helper.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        helper.chmod(helper.stat().st_mode | stat.S_IXUSR)
        return helper

    def helper_calls(self):
        return int(self.count.read_text()) if self.count.exists() else 0


class ModeTests(AppCase):
    def test_the_mode_follows_the_settings(self):
        with patch.dict(os.environ, {"GITHUB_APP_PRIVATE_KEY_PATH": ""}):
            self.assertEqual(rcf.forge_mode(), "none")
            with patch.dict(os.environ, {"GITHUB_APP_PRIVATE_KEY": "inline"}):
                self.assertEqual(rcf.forge_mode(), "app")
        self.assertEqual(rcf.forge_mode(), "app")
        with patch.dict(os.environ, {"GITHUB_APP_ID": " "}):
            self.assertEqual(rcf.forge_mode(), "none")
        with patch.dict(os.environ, {"FACTORY_GH_TOKEN": "tok"}):
            self.assertEqual(rcf.forge_mode(), "conflict")
            self.assertIn("keep one", rcf.forge_mode_problem())
            with self.assertRaises(ValueError):
                rcf.forge_execute(["gh", "pr", "list"], self.root)
        with patch.dict(os.environ, {"GITHUB_APP_ID": ""}), patch.dict(os.environ, {"FACTORY_GH_TOKEN": "tok"}):
            self.assertEqual(rcf.forge_mode(), "token")

    def test_a_run_continues_through_archon_serve_in_app_mode_and_through_the_cli_in_token_mode(self):
        """Archon 0.20: approve and reject answer the wait by its ref; resume names the run with --run."""
        app = {"approve": "the Console of archon serve, or `POST /api/attention/answer` with the JSON body "
                          '`{"ref": "<ref>", "choose": ["approve"]}` on that server',
               "reject": "the Console of archon serve, or `POST /api/attention/answer` with the JSON body "
                         '`{"ref": "<ref>", "choose": ["reject"]}` on that server',
               "resume": "the Console of archon serve, or `POST /api/run/resume` with the JSON body "
                         '`{"run": "run1"}` on that server'}
        cli = {"approve": "`archon workflow answer --ref <ref> --choose approve`",
               "reject": "`archon workflow answer --ref <ref> --choose reject`",
               "resume": "`archon workflow resume --run run1`"}
        self.assertEqual(set(rcf.CONTINUE_ACTIONS), set(app))
        for action in rcf.CONTINUE_ACTIONS:
            self.assertEqual(rcf.continue_command(action, "run1"), app[action])
            with patch.dict(os.environ, {"FACTORY_GH_TOKEN": "tok"}):  # conflict: archon serve still acts as the App
                self.assertEqual(rcf.continue_command(action, "run1"), app[action])
            with patch.dict(os.environ, {"GITHUB_APP_ID": "", "FACTORY_GH_TOKEN": "tok"}):
                self.assertEqual(rcf.continue_command(action, "run1"), cli[action])
            with patch.dict(os.environ, {"GITHUB_APP_ID": ""}):
                self.assertEqual(rcf.continue_command(action, "run1"), cli[action])
            self.assertNotIn("/api/workflows/", rcf.continue_command(action, "run1"))  # removed in Archon 0.20
        for action in ("abandon", "run", "respond", "answer", ""):
            with self.assertRaises(ValueError):
                rcf.continue_command(action, "run1")

    def test_abandon_names_the_run_with_the_run_flag(self):
        self.assertEqual(rcf.abandon_command("run1"), "archon workflow abandon --run run1")

    def test_a_reject_carries_its_text_as_the_cli_text_flag_or_the_text_field_of_the_api_body(self):
        self.assertEqual(rcf.continue_command("reject", "run1", "what to change"), "the Console of archon serve, or `POST "
                         '/api/attention/answer` with the JSON body `{"ref": "<ref>", "choose": ["reject"], '
                         '"text": "what to change"}` on that server')
        with patch.dict(os.environ, {"FACTORY_GH_TOKEN": "tok"}):  # conflict: archon serve still acts as the App
            self.assertIn('"text": "what to change"}`', rcf.continue_command("reject", "run1", "what to change"))
        with patch.dict(os.environ, {"GITHUB_APP_ID": "", "FACTORY_GH_TOKEN": "tok"}):
            self.assertEqual(rcf.continue_command("reject", "run1", "what to change"),
                             '`archon workflow answer --ref <ref> --choose reject --text "what to change"`')

    def test_only_a_reject_takes_text_and_only_fixed_plain_words(self):
        for action in rcf.CONTINUE_ACTIONS:
            if action != "reject":
                with self.assertRaises(ValueError):
                    rcf.continue_command(action, "run1", "what to change")
        for text in ('say "no"', "a `b`", "a\\b", "a\nb", "a/b", "x" * 61):
            with self.assertRaises(ValueError):
                rcf.continue_command("reject", "run1", text)


class ExecuteTests(AppCase):
    def test_gh_gets_a_helper_token_and_git_the_archon_helper(self):
        shim = self.home / "bin" / "gh-shim"
        shim.mkdir(parents=True)
        sentinel = self.root / "sentinel"
        sentinel.mkdir()
        path = os.pathsep.join([str(sentinel), str(shim), "/usr/bin", "/bin"])  # the helper script needs cat
        recorder = I.Recorder()
        with patch.dict(os.environ, {"PATH": path}), patch.object(rcf, "execute", recorder):
            rcf.forge_execute(["gh", "pr", "list"], self.root, timeout=120)
            rcf.forge_execute(["git", "push", "origin", "a:b"], self.root, timeout=300)
        gh, = recorder.of("gh")
        self.assertEqual(gh[1]["env"]["GH_TOKEN"], "ghs_fresh-1")
        self.assertEqual(gh[1]["env"]["PATH"].split(os.pathsep), [str(sentinel), "/usr/bin", "/bin"])
        for name in ("ARCHON_GIT_CREDENTIAL", "ARCHON_GIT_CREDENTIAL_PORT", "GH_TOKEN", "GITHUB_APP_PRIVATE_KEY_PATH"):
            self.assertIn(name, gh[1]["secrets"].env)
        self.assertEqual(self.helper_calls(), 1)
        self.assertIn("path=" + APP_REPO, (self.root / "count.in").read_text())
        argv, kwargs = recorder.of("git", "push")[0]
        config = [argv[i + 1] for i in range(1, len(argv), 2) if argv[i] == "-c"]
        self.assertEqual(config[:2], ["credential.helper=", "credential.https://github.com.helper="])
        self.assertIn("credential.helper=!" + str(self.home / "bin" / "git-credential-archon"), config)
        self.assertIn("credential.https://github.com.useHttpPath=true", config)
        self.assertNotIn("RCF_FORGE_TOKEN", " ".join(argv))
        self.assertEqual(kwargs["env"], {"GIT_SSH_COMMAND": "false", "ARCHON_GIT_CREDENTIAL_PORT": "4321",
                                         "ARCHON_GIT_CREDENTIAL": "run-secret"})
        self.assertIn("ARCHON_GIT_CREDENTIAL", kwargs["secrets"].env)

    def test_the_helper_gets_the_credential_source_and_the_run_secret(self):
        self.assertEqual(rcf.app_token(APP_REPO, self.root)[0], "ghs_fresh-1")
        self.assertEqual((self.root / "count.env").read_text().strip(), "4321 run-secret")

    def test_every_call_gets_a_fresh_token_and_no_output_holds_one(self):
        recorder = I.Recorder(lambda argv: I.answer(argv, "saw ghs_fresh-2"))
        with patch.object(rcf, "execute", recorder):
            for _ in range(3):
                rcf.forge_execute(["gh", "pr", "list"], self.root)
        self.assertEqual([k["env"]["GH_TOKEN"] for _, k in recorder.of("gh")], ["ghs_fresh-1", "ghs_fresh-2", "ghs_fresh-3"])
        self.assertEqual(self.helper_calls(), 3)
        done = rcf.execute(["echo", "ghs_fresh-3 and ghs_fresh-1"], self.root)
        self.assertNotIn("ghs_fresh", done["stdout"])

    def test_a_cached_token_from_the_helper_serves_every_call(self):
        self.helper_script("cat >/dev/null; echo username=x-access-token; echo password=ghs_cached")
        self.assertEqual([rcf.app_token(APP_REPO, self.root)[0] for _ in range(3)], ["ghs_cached"] * 3)
        self.assertEqual(rcf.mask_forge_token("saw ghs_cached"), "saw ***")

    def test_no_token_means_no_gh_call_and_no_other_credential(self):
        silent = self.helper_script('echo "no installation" >&2')
        for label, change in (("empty helper", {}), ("no port", {"ARCHON_GIT_CREDENTIAL_PORT": ""}),
                              ("no run secret", {"ARCHON_GIT_CREDENTIAL": ""}), ("no repo", {"ARCHON_GITHUB_APP_REPO": ""})):
            with self.subTest(label), patch.dict(os.environ, change):
                recorder = I.Recorder()
                with patch.object(rcf, "execute", recorder):
                    done = rcf.forge_execute(["gh", "pr", "list"], self.root)
                self.assertEqual(recorder.of("gh"), [])
                self.assertEqual(done["exit_code"], 1)
                self.assertTrue(done["stderr"])
                if label == "no port":
                    self.assertIn("trigger fire", done["stderr"])
        silent.unlink()
        recorder = I.Recorder()
        with patch.object(rcf, "execute", recorder):
            done = rcf.forge_execute(["gh", "pr", "list"], self.root)
        self.assertEqual((recorder.of("gh"), done["exit_code"]), ([], 1))
        self.assertIn("missing", done["stderr"])

    def test_git_asks_only_archon_helper_by_path(self):
        glob = self.root / "gitconfig"
        marker = self.root / "asked"
        ask = '!f() { touch ' + str(marker) + '; echo password=other; }; f'
        glob.write_text('[credential]\n\thelper = ' + ask + '\n[credential "https://github.com"]\n\thelper = ' + ask + "\n")
        repo = self.root / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        env = {**os.environ, "GIT_CONFIG_GLOBAL": str(glob), "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
        done = subprocess.run(["git", *rcf.app_git_prefix(), "credential", "fill"], cwd=repo, env=env, capture_output=True,
                              text=True, input="protocol=https\nhost=github.com\npath=owner/project.git\n\n", timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(marker.exists())
        self.assertIn("password=ghs_fresh-1", done.stdout)
        self.assertIn("path=owner/project.git", (self.root / "count.in").read_text())

    def test_the_remote_must_be_https_on_github(self):
        repo = self.root / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        for name, url in (("web", "https://github.com/o/r.git"), ("other", "https://git.example.invalid/o/r.git"),
                          ("ssh", "git@github.com:o/r.git")):
            subprocess.run(["git", "remote", "add", name, url], cwd=repo, check=True)
        self.assertEqual(rcf.forge_remote_problem(repo, "web"), ("github.com", None))
        self.assertIn("github.com", rcf.forge_remote_problem(repo, "other")[1])
        self.assertIn("not an HTTPS URL", rcf.forge_remote_problem(repo, "ssh")[1])


class IdentityTests(AppCase):
    def call(self, login=BOT, repo=REPO, **change):
        forge = F.Forge(other=rcf.execute, login=login)
        recorder = I.Recorder(lambda argv: I.answer(argv, login + "\n"))
        recorder.real = forge
        with patch.dict(os.environ, change), patch.object(rcf, "execute", recorder):
            try:
                return rcf.forge_call(self.root, repo, "pr.ready", {"ref": {"repo": repo, "number": 1}}), forge
            except ValueError as exc:
                self.failure = str(exc)
                return None, forge

    def test_the_bot_login_passes_without_actor_self(self):
        done, forge = self.call()
        self.assertIsNotNone(done)
        self.assertEqual([op for op, _ in forge.calls], ["pr.ready"])

    def test_another_actor_writes_nothing(self):
        done, forge = self.call(login="other[bot]")
        self.assertIsNone(done)
        self.assertIn("not as " + BOT, self.failure)
        self.assertEqual(forge.calls, [])

    def test_the_helper_path_must_serve_the_typed_calls(self):
        for label, kwargs in (("no credential source", {"change": {"ARCHON_GIT_CREDENTIAL_PORT": ""}}),
                              ("no ghs token", {"change": {"GH_TOKEN": "x"}}), ("no app url", {"change": {"ARCHON_GITHUB_APP_URL": ""}}),
                              ("app url on another host", {"change": {"ARCHON_GITHUB_APP_URL": "https://git.example.invalid"}}),
                              ("another repository", {"repo": {"host": "github.com", "path": "owner/other"}}),
                              ("no slug", {"change": {"GITHUB_APP_SLUG": " "}})):
            with self.subTest(label):
                rcf.FORGE_MEMO.clear()
                done, forge = self.call(**kwargs.get("change", {}), **({"repo": kwargs["repo"]} if "repo" in kwargs else {}))
                self.assertIsNone(done)
                self.assertIn("nothing was written", self.failure)
                self.assertEqual(forge.calls, [])


class PreflightTests(AppCase, T.Repo):
    preflight = I.PreflightTests.preflight

    def setUp(self):
        T.Repo.setUp(self)  # first: it pops the machine's App settings, which AppCase then sets
        AppCase.setUp(self)

    def login(self, argv):
        return I.answer(argv, BOT + "\n") if argv[1] == "api" else I.answer(argv, "[]")

    def app_preflight(self, gh=None, **change):
        with patch.dict(os.environ, change), patch.object(rcf, "forge_remote_problem", return_value=(None, None)), \
                patch.object(rcf, "forge_repository", return_value=REPO):
            return self.preflight(gh or self.login)

    def test_the_bot_is_recorded_as_forge_login(self):
        result, saved = self.app_preflight()
        self.assertIsNotNone(result, saved["problems"])
        self.assertEqual((saved["forge_login"], saved["forge_actor"]), (BOT, BOT))
        self.assertIn("GitHub App mode", saved["forge_note"])
        asked, = self.recorder.of("gh", "api")
        self.assertIn(".data.viewer.login", asked[0])
        self.assertNotIn("ghs_fresh", json.dumps(saved))

    def test_both_settings_stop_preflight(self):
        result, saved = self.app_preflight(FACTORY_GH_TOKEN="tok-invented")
        self.assertIsNone(result)
        self.assertEqual(saved["problems"], [rcf.FORGE_CONFLICT])

    def test_another_actor_and_a_blank_slug_are_problems(self):
        result, saved = self.app_preflight(lambda argv: I.answer(argv, "other[bot]\n"))
        self.assertIsNone(result)
        self.assertTrue(any("not as " + BOT in p for p in saved["problems"]), saved["problems"])
        rcf.FORGE_MEMO.clear()
        result, saved = self.app_preflight(GITHUB_APP_SLUG="")
        self.assertIsNone(result)
        self.assertTrue(any("GITHUB_APP_SLUG" in p for p in saved["problems"]), saved["problems"])

    def test_a_missing_credential_source_is_a_problem_with_the_hint(self):
        result, saved = self.app_preflight(ARCHON_GIT_CREDENTIAL_PORT="")
        self.assertIsNone(result)
        self.assertTrue(any("ARCHON_GIT_CREDENTIAL_PORT" in p and "archon serve" in p
                            and "trigger fire" in p and "wake --watch" in p and "`archon workflow answer`" in p
                            for p in saved["problems"]), saved["problems"])


class SecretTests(AppCase, T.Repo):
    def setUp(self):
        T.Repo.setUp(self)  # first: it pops the machine's App settings, which AppCase then sets
        AppCase.setUp(self)

    def test_checks_do_not_see_the_app_secrets(self):
        probe = "import os\nfor name in sorted(os.environ):\n    print(name)\n"
        self.start()
        out = self.gates.run({"id": "env", "argv": [T.PY, "-c", probe]})["stdout"].split()
        for name in (*KEY_NAMES, "GH_TOKEN", "GITHUB_TOKEN", "ARCHON_GIT_CREDENTIAL_PORT", "ARCHON_GIT_CREDENTIAL", "ARCHON_GITHUB_APP_REPO"):
            self.assertNotIn(name, out)
        self.assertIn("PATH", out)
        self.assertIn(str(self.key), rcf.secrets_for(self.gates.policy()).paths)

    def test_agents_get_blanked_variables_and_cannot_read_the_key(self):
        self.start()
        settings = rcf.agent_settings(self.gates.policy(), self.gates.cwd)
        self.assertEqual(settings["env"], {name: "" for name in rcf.AGENT_BLANK_ENVS})
        self.assertIn("Read(/" + str(self.key) + ")", settings["permissions"]["deny"])
        with patch.dict(os.environ, {"GITHUB_APP_ID": ""}):
            self.assertEqual(list(rcf.agent_settings(self.gates.policy(), self.gates.cwd)), ["permissions"])

    def test_a_data_folder_variable_cannot_be_an_app_secret(self):
        for name in (*KEY_NAMES, "ARCHON_GIT_CREDENTIAL_PORT", "ARCHON_GIT_CREDENTIAL", "ARCHON_GITHUB_APP_REPO"):
            self.assertIn(name, analyze.RESERVED_ENVS)


class OracleTests(AppCase):
    def setUp(self):
        super().setUp()
        self.bare = self.root / "oracle.git"
        work = self.root / "work"
        for argv in (["git", "init", "-q", "-b", "main", str(work)], ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
                     "commit", "-q", "--allow-empty", "-m", "one"], ["git", "-C", str(work), "tag", "v1"],
                     ["git", "clone", "-q", "--bare", str(work), str(self.bare)]):
            subprocess.run(argv, check=True, capture_output=True)
        glob = self.root / "gitconfig"
        glob.write_text('[url "' + str(self.bare) + '"]\n\tinsteadOf = https://github.com/owner/oracle.git\n')
        patcher = patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(glob), "GIT_CONFIG_NOSYSTEM": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.api = []
        self.answers = {"installation": {"id": 7}, "token": {
            "token": "ghs_read", "permissions": {"contents": "read", "metadata": "read"},
            "repositories": [{"full_name": "owner/oracle"}]}}

    def api_call(self, method, path, bearer, body=None):
        self.api.append((method, path, bearer, body))
        return self.answers["installation" if method == "GET" else "token"]

    def checkout(self, allowed, source="owner/oracle@v1"):
        recorder = I.Recorder()
        with patch.object(rcf, "github_api", self.api_call), patch.object(rcf, "execute", recorder):
            done = rcf.oracle_checkout(rcf.parse_oracle_source(source), self.root / "cache", allowed=allowed)
        return done, recorder

    def test_a_named_repository_is_fetched_with_a_read_token_for_it_alone(self):
        (path, commit), recorder = self.checkout({"owner/oracle"})
        self.assertTrue((path / ".git").is_dir() and commit)
        self.assertEqual([(m, p) for m, p, _, _ in self.api],
                         [("GET", "/repos/owner/oracle/installation"), ("POST", "/app/installations/7/access_tokens")])
        self.assertEqual(self.api[1][3], {"repositories": ["oracle"], "permissions": {"contents": "read"}})
        for argv, kwargs in [*recorder.of("git", "clone"), *recorder.of("git", "fetch")]:
            self.assertEqual(kwargs["env"]["RCF_FORGE_TOKEN"], "ghs_read")
            self.assertIn("credential.helper=", argv)
        self.assertEqual(recorder.of("gh") + recorder.of("git", "push"), [])
        header, payload, signature = self.api[0][2].split(".")
        claims = json.loads(base64.urlsafe_b64decode(payload + "=="))
        self.assertEqual(claims["iss"], "123")
        sig = self.root / "sig"
        sig.write_bytes(base64.urlsafe_b64decode(signature + "=="))
        public = subprocess.run(["openssl", "rsa", "-in", str(self.key), "-pubout"], capture_output=True, check=True).stdout
        (self.root / "pub.pem").write_bytes(public)
        verified = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(self.root / "pub.pem"), "-signature", str(sig)],
                                  input=(header + "." + payload).encode(), capture_output=True)
        self.assertEqual(verified.returncode, 0, verified.stderr)

    def test_an_inline_key_signs_without_touching_disk(self):
        inline = self.key.read_text().replace("\n", "\\n")
        with patch.dict(os.environ, {"GITHUB_APP_PRIVATE_KEY_PATH": "", "GITHUB_APP_PRIVATE_KEY": inline}):
            self.assertEqual(len(rcf.app_jwt().split(".")), 3)

    def test_a_grant_wider_than_asked_is_refused_before_any_git_command(self):
        for label, change in (("write", {"permissions": {"contents": "write"}}),
                              ("other repository", {"repositories": [{"full_name": "owner/other"}]}),
                              ("another permission", {"permissions": {"contents": "read", "issues": "read", "metadata": "read"}}),
                              ("two repositories", {"repositories": [{"full_name": "owner/oracle"}, {"full_name": "owner/x"}]})):
            with self.subTest(label):
                self.answers["token"] = {**self.answers["token"], **change}
                recorder = I.Recorder()
                with patch.object(rcf, "github_api", self.api_call), patch.object(rcf, "execute", recorder), \
                        self.assertRaises(ValueError) as caught:
                    rcf.oracle_checkout(rcf.parse_oracle_source("owner/oracle@v1"), self.root / "cache", allowed={"owner/oracle"})
                self.assertIn("did not grant exactly contents: read", str(caught.exception))
                self.assertEqual(recorder.of("git", "clone") + recorder.of("git", "fetch"), [])

    def test_a_repository_no_setting_names_gets_no_token(self):
        with self.assertRaises(ValueError) as caught:
            self.checkout(set())
        self.assertEqual(self.api, [])
        self.assertIn("source_env", str(caught.exception))
        with self.assertRaises(ValueError):
            self.checkout({"owner/other"})
        self.assertEqual(self.api, [])

    def test_a_reference_that_is_no_named_github_repository_is_refused_in_app_mode(self):
        for source in ("git@github.com:owner/oracle.git", "ssh://git@github.com/owner/oracle.git",
                       "https://github.com/owner/oracle/tree/main.git", "file:///tmp/oracle.git"):
            with self.subTest(source):
                recorder = I.Recorder()
                with patch.object(rcf, "github_api", self.api_call), patch.object(rcf, "execute", recorder), \
                        self.assertRaises(rcf.OracleRefused) as caught:
                    rcf.oracle_checkout(rcf.parse_oracle_source(source), self.root / "cache", allowed={"owner/oracle"})
                self.assertIn("source_env", str(caught.exception))
                self.assertEqual((self.api, recorder.calls), ([], []))

    def test_a_refused_oracle_check_names_the_setting_to_change(self):
        refusal = rcf.OracleRefused("set it as the value of an oracle's source_env variable")
        check = {"id": "c", "oracle": "o", "argv": ["tool", "{oracle}"]}
        policy = T.policy(oracles=[{"id": "o", "source_env": "RCF_ORACLE", "fixtures": [], "checks": [check]}])
        holder = types.SimpleNamespace(policy=lambda: policy)
        with patch.dict(os.environ, {"RCF_ORACLE": "git@github.com:o/r.git"}), \
                patch.object(rcf, "oracle_checkout", side_effect=refusal):
            record = rcf.Gates.run_oracle_check(holder, check)
        self.assertIn("source_env", record["stderr"])
        self.assertIsNone(record["exit_code"])

    def test_the_names_come_from_the_policy(self):
        policy = T.policy(oracles=[{"id": "o", "source_env": "RCF_ORACLE", "fixtures": [], "checks": []}])
        with patch.dict(os.environ, {"RCF_ORACLE": "Owner/Oracle@v1"}):
            self.assertEqual(rcf.oracle_repos(policy), {"owner/oracle"})
        with patch.dict(os.environ, {"RCF_ORACLE": "ssh://host/o/r.git"}):
            self.assertEqual(rcf.oracle_repos(policy), set())

    def test_token_mode_still_clones_with_gh(self):
        with patch.dict(os.environ, {"GITHUB_APP_ID": "", "FACTORY_GH_TOKEN": "tok-invented"}):
            recorder = I.Recorder(lambda argv: I.answer(argv, "", 1, "stop here"))
            with patch.object(rcf, "execute", recorder), self.assertRaises(ValueError):
                rcf.oracle_checkout(rcf.parse_oracle_source("owner/oracle"), self.root / "cache")
        self.assertEqual(len(recorder.of("gh", "repo", "clone")), 1)


def tool_permissions(name, constant="PERMISSIONS"):
    """A permissions constant of a tool, read without running it."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parents[1] / "tools" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return getattr(module, constant)


class ToolTokenTests(AppCase):
    """Issue #334: outside a run, a tool in App mode mints a token for exactly its repository."""
    def setUp(self):
        super().setUp()
        for name in ("ARCHON_GIT_CREDENTIAL", "ARCHON_GIT_CREDENTIAL_PORT", "ARCHON_GITHUB_APP_REPO", "ARCHON_GITHUB_APP_URL", "GH_TOKEN"):
            os.environ.pop(name)
        rcf.TOOL_APP.clear()
        self.addCleanup(rcf.TOOL_APP.clear)
        self.project = self.root / "project"
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        subprocess.run(["git", "-C", str(self.project), "remote", "add", "origin", "https://github.com/owner/project.git"], check=True)
        self.api = []
        self.answers = {"installation": {"id": 7}, "token": {"token": "ghs_tool", "repositories": [{"full_name": "owner/project"}]}}

    def api_call(self, method, path, bearer, body=None):
        self.api.append((method, path, body))
        if isinstance(self.answers["installation" if method == "GET" else "token"], Exception):
            raise self.answers["installation" if method == "GET" else "token"]
        return self.answers["installation" if method == "GET" else "token"]

    def mint(self, permissions):
        self.answers["token"]["permissions"] = {**permissions, "metadata": "read"}
        with patch.object(rcf, "github_api", self.api_call):
            rcf.use_tool_app_token(self.project, "origin", permissions)

    def settings_file(self, text):
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / ".env").write_text(text, encoding="utf-8")

    def test_settings_come_from_the_archon_env_file_when_the_environment_has_none(self):
        self.settings_file("GITHUB_APP_ID=555\nexport GITHUB_APP_PRIVATE_KEY_PATH='%s'\nOTHER=1\n" % self.key)
        for name in ("GITHUB_APP_ID", "GITHUB_APP_PRIVATE_KEY_PATH"):
            os.environ.pop(name)
        self.assertEqual(rcf.forge_mode(), "none")
        rcf.load_tool_settings()
        self.assertEqual(rcf.forge_mode(), "app")
        self.assertEqual(os.environ["GITHUB_APP_ID"], "555")
        self.assertNotIn("OTHER", os.environ)

    def test_the_environment_wins_over_the_archon_env_file(self):
        self.settings_file("GITHUB_APP_ID=555\n")
        rcf.load_tool_settings()
        self.assertEqual(os.environ["GITHUB_APP_ID"], "123")

    def test_a_file_token_with_environment_app_settings_is_refused_naming_the_file_only(self):
        self.settings_file("FACTORY_GH_TOKEN=ghp_secretvalue\n")
        with self.assertRaises(ValueError) as caught:
            rcf.load_tool_settings()
        self.assertIn(str(self.home / ".env"), str(caught.exception))
        self.assertNotIn("ghp_secretvalue", str(caught.exception))

    def test_the_tool_entry_point_mints_from_settings_that_only_the_file_holds(self):
        self.settings_file("GITHUB_APP_ID=555\nGITHUB_APP_PRIVATE_KEY_PATH=%s\n" % self.key)
        for name in ("GITHUB_APP_ID", "GITHUB_APP_PRIVATE_KEY_PATH"):
            os.environ.pop(name)
        self.mint({"contents": "read"})
        self.assertEqual((rcf.forge_mode(), rcf.TOOL_APP["token"]), ("app", "ghs_tool"))

    def test_the_tool_entry_point_refuses_a_file_token_before_any_forge_call(self):
        self.settings_file("FACTORY_GH_TOKEN=ghp_secretvalue\n")
        recorder = I.Recorder()
        with patch.object(rcf, "github_api", self.api_call), patch.object(rcf, "execute", recorder), \
                self.assertRaises(ValueError) as caught:
            rcf.use_tool_app_token(self.project, "origin", {"contents": "read"})
        self.assertIn(str(self.home / ".env"), str(caught.exception))
        self.assertNotIn("ghp_secretvalue", str(caught.exception))
        self.assertEqual((self.api, recorder.calls, rcf.TOOL_APP), ([], [], {}))

    def test_an_unreadable_file_is_refused_and_a_missing_one_is_not(self):
        rcf.load_tool_settings()
        self.settings_file("")
        (self.home / ".env").write_bytes(b"GITHUB_APP_ID=\xff\xfe\n")
        with self.assertRaises(ValueError) as caught:
            rcf.load_tool_settings()
        self.assertIn(str(self.home / ".env"), str(caught.exception))

    def test_a_conflict_the_environment_alone_sets_does_not_name_the_file(self):
        self.settings_file("OTHER=1\n")
        os.environ["FACTORY_GH_TOKEN"] = "ghp_fromshell"
        with self.assertRaises(ValueError) as caught:
            rcf.load_tool_settings()
        self.assertNotIn(".env", str(caught.exception))

    def test_a_conflict_the_environment_alone_sets_is_refused_without_a_file(self):
        os.environ["FACTORY_GH_TOKEN"] = "ghp_fromshell"
        with self.assertRaises(ValueError) as caught:
            rcf.load_tool_settings()
        self.assertNotIn(".env", str(caught.exception))

    def test_a_file_setting_that_does_not_decide_the_mode_is_not_blamed_for_a_conflict(self):
        self.settings_file("FACTORY_SIGNING_CONFIG=/somewhere/identity.json\n")
        os.environ["FACTORY_GH_TOKEN"] = "ghp_fromshell"
        with self.assertRaises(ValueError) as caught:
            rcf.load_tool_settings()
        self.assertNotIn(".env", str(caught.exception))

    def test_a_listing_run_asks_for_read_only_permissions(self):
        for name in ("rcf_ready", "rcf_refresh"):
            with self.subTest(name):
                listing = tool_permissions(name, "LIST_PERMISSIONS")
                self.assertEqual(set(listing.values()), {"read"})
                self.assertLessEqual(set(listing), set(tool_permissions(name)))
                self.api.clear()
                self.mint(listing)
                self.assertEqual(self.api[1][2], {"repositories": ["project"], "permissions": listing})

    def test_each_tool_asks_for_its_own_permissions_for_its_repository_alone(self):
        for name in ("rcf_ready", "rcf_refresh"):
            with self.subTest(name):
                self.api.clear()
                permissions = tool_permissions(name)
                self.mint(permissions)
                self.assertEqual(self.api[1][2], {"repositories": ["project"], "permissions": permissions})
                self.assertEqual((rcf.TOOL_APP["repo"], rcf.TOOL_APP["token"]), ("owner/project", "ghs_tool"))
        self.assertNotIn("ghs_tool", os.environ.values())

    def test_calls_carry_the_minted_token_and_never_the_runs_credential_source(self):
        self.mint(tool_permissions("rcf_ready"))
        recorder = I.Recorder()
        with patch.object(rcf, "execute", recorder):
            rcf.forge_execute(["gh", "pr", "list"], self.project)
            rcf.forge_execute(["git", "push", "origin", "a:b"], self.project)
        seen = []
        with patch.object(rcf, "execute", lambda argv, cwd, **kw: seen.append(kw) or I.answer(argv, "{}")), \
                self.assertRaises(ValueError):  # the answer is no forge answer; only the call's environment matters
            rcf.archon_forge(self.project, "pr.ready", {})
        forge, = seen
        self.assertEqual(forge["env"], {"GH_TOKEN": "ghs_tool", "GITHUB_TOKEN": "", "ARCHON_RUN_GITHUB_IDENTITY": "1"})
        gh, = recorder.of("gh")
        self.assertEqual(gh[1]["env"]["GH_TOKEN"], "ghs_tool")
        argv, kwargs = recorder.of("git", "push")[0]
        self.assertEqual(kwargs["env"], {"RCF_FORGE_TOKEN": "ghs_tool", "GIT_SSH_COMMAND": "false"})
        self.assertIn("credential.helper=", argv)
        self.assertEqual(self.helper_calls(), 0)
        self.assertIsNone(rcf.app_forge_problem(REPO))
        self.assertIn("owner/project", rcf.app_forge_problem({"host": "github.com", "path": "owner/other"}))

    def test_a_call_after_the_token_expires_gets_a_freshly_minted_one(self):
        self.mint(tool_permissions("rcf_refresh"))
        self.answers["token"]["token"] = "ghs_second"
        with patch.object(rcf, "github_api", self.api_call):
            self.assertEqual(rcf.tool_token(), "ghs_tool")
            rcf.TOOL_APP["minted"] -= rcf.TOOL_TOKEN_LIFE + 1
            self.assertEqual(rcf.app_token("owner/project", self.project), ("ghs_second", ""))
            self.assertEqual(rcf.tool_forge_env()["GH_TOKEN"], "ghs_second")
        self.assertEqual(self.api[-1][2], {"repositories": ["project"], "permissions": tool_permissions("rcf_refresh")})
        self.assertEqual(len(self.api), 4)

    def test_without_the_app_key_nothing_is_minted_and_nothing_runs(self):
        recorder = I.Recorder()
        with patch.dict(os.environ, {"GITHUB_APP_PRIVATE_KEY_PATH": str(self.root / "missing.pem")}), \
                patch.object(rcf, "github_api", self.api_call), patch.object(rcf, "execute", recorder):
            with self.assertRaises(ValueError) as caught:
                rcf.use_tool_app_token(self.project, "origin", {"contents": "read"})
        self.assertIn("Signing the App's JWT failed", str(caught.exception))
        self.assertEqual((self.api, rcf.TOOL_APP), ([], {}))
        self.assertEqual([a for a, _ in recorder.calls if a[0] in ("gh", "archon")], [])

    def test_an_app_that_is_not_installed_is_named(self):
        self.answers["installation"] = ValueError("GitHub GET /repos/owner/project/installation answered 404")
        with patch.object(rcf, "github_api", self.api_call), self.assertRaises(ValueError) as caught:
            rcf.use_tool_app_token(self.project, "origin", {"contents": "read"})
        self.assertIn("not installed on owner/project", str(caught.exception))
        self.assertEqual([m for m, _, _ in self.api], ["GET"])
        self.assertEqual(rcf.TOOL_APP, {})

    def test_a_grant_wider_than_asked_is_refused(self):
        wanted = tool_permissions("rcf_ready")
        for label, change in (("write more", {"permissions": {**wanted, "contents": "write", "metadata": "read"}}),
                              ("less", {"permissions": {"pull_requests": "write", "metadata": "read"}}),
                              ("another repository", {"repositories": [{"full_name": "owner/other"}]})):
            with self.subTest(label):
                self.answers["token"] = {"token": "ghs_tool", "permissions": {**wanted, "metadata": "read"},
                                         "repositories": [{"full_name": "owner/project"}], **change}
                with patch.object(rcf, "github_api", self.api_call), self.assertRaises(ValueError):
                    rcf.use_tool_app_token(self.project, "origin", wanted)
                self.assertEqual(rcf.TOOL_APP, {})

    def test_token_and_none_mode_mint_nothing(self):
        for change in ({"GITHUB_APP_ID": "", "FACTORY_GH_TOKEN": "tok-invented"}, {"GITHUB_APP_ID": ""}):
            with patch.dict(os.environ, change), patch.object(rcf, "github_api", self.api_call):
                rcf.use_tool_app_token(self.project, "origin", {"contents": "read"})
            self.assertEqual((self.api, rcf.TOOL_APP), ([], {}))


if __name__ == "__main__":
    unittest.main()
