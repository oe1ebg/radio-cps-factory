"""radio-cps-factory gates, run against a real temporary repository with a real automation signing key."""
from copy import deepcopy
import contextlib
import importlib.util
import io
import hashlib
import json
import re
import shlex
import shutil
import os
from pathlib import Path
import platform
import pwd
import signal
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import forgefake as F  # noqa: E402

SHARED = Path(__file__).resolve().parents[1] / ".shared"
sys.path.insert(0, str(SHARED))
spec = importlib.util.spec_from_file_location("rcf", SHARED / "rcf.py")
rcf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rcf)

DARWIN = platform.system() == "Darwin"
PY = sys.executable
_formats = None


def output_format(node_id):
    """The output_format of a node of rcf-deliver.yaml, so gate return values can be checked against it."""
    global _formats
    if _formats is None:
        contracts = importlib.util.spec_from_file_location("contracts", Path(__file__).with_name("test_rcf_contracts.py"))
        module = importlib.util.module_from_spec(contracts)
        contracts.loader.exec_module(module)
        doc = module.load(SHARED.parent / "rcf-deliver" / "rcf-deliver.yaml")
        _formats = {n["id"]: n.get("output_format") for n in module.nodes(doc["nodes"])}
    return _formats[node_id]


TYPES = {"boolean": bool, "integer": int, "string": str, "object": dict, "array": list}


def conforms(node_id, value):
    """Problems of a gate's return value against its node's output_format: required fields and declared types."""
    schema = output_format(node_id)
    problems = ["missing " + k for k in schema.get("required", []) if k not in value]
    for key, prop in (schema.get("properties") or {}).items():
        kind = TYPES.get(prop.get("type"))
        if key in value and kind and not (isinstance(value[key], kind) and not (kind is int and isinstance(value[key], bool))):
            problems.append(key + " is not " + prop["type"])
    if schema.get("additionalProperties") is False:
        problems += ["undeclared " + k for k in value if k not in (schema.get("properties") or {})]
    return problems


def _isolated() -> bool:
    try:
        rcf.isolation_prefix(False)
        return True
    except ValueError:
        return False


ISOLATED = _isolated()  # macOS sandbox-exec, or Linux bubblewrap
# Stand-in radio ports: on macOS two serial devices every Mac has; on Linux create them as root with
# `mknod /dev/ttyUSB90 c 1 3; mknod /dev/ttyUSB91 c 1 3; chmod 666 /dev/ttyUSB9?` (both are /dev/null).
RADIO_PORT, SECOND_PORT = (("/dev/cu.debug-console", "/dev/cu.Bluetooth-Incoming-Port") if DARWIN
                           else ("/dev/ttyUSB90", "/dev/ttyUSB91"))


# App settings that turn on App mode for a test (invented values).
APP_MODE = {"GITHUB_APP_ID": "123", "GITHUB_APP_PRIVATE_KEY": "invented-key"}


COMMENT_URL = "https://github.com/example/product/issues/7#issuecomment-2"  # a comment link gh may print

class MemoryState:
    def __init__(self):
        self.revision, self.value, self.reads = 0, {}, 0

    def get(self):
        self.reads += 1
        return self.revision, deepcopy(self.value)

    def put(self, revision, value):
        if revision != self.revision:
            raise ValueError("CAS conflict")
        self.revision += 1
        self.value = deepcopy(value)


DROP = object()  # a policy() override that removes the key


def policy(**overrides):
    base = {"schema_version": 1, "publication": "push", "stack": False,
            "checks": [{"id": "unit", "argv": [PY, "-m", "unittest", "discover", "-s", "tests"], "timeout_seconds": 120}],
            "oracle_checks": [{"id": "conformance", "argv": [PY, "conformance/check.py"], "timeout_seconds": 60}],
            "oracle_fixtures": ["conformance/oracle/**"],
            "protected_paths": ["src/gate.py", "conformance/oracle/**"],
            "safety_paths": ["src/write/**"], "safety_requirements": ["R10"],
            "qa_allowed_executables": [PY], "deny_list_env": ["RCF_TEST_DENY"],
            "allow_device_access": not ISOLATED, "min_free_gb": 0, "max_rounds": 3}
    base.update(overrides)
    return {k: v for k, v in base.items() if v is not DROP}


def run_review(gates, findings=None, resolved=None, votes=(), route=()):
    """The review nodes of one round as the workflow runs them, with the agents' outputs given: findings and resolved
    by lens, one list of votes per verifier."""
    start = gates.review_start({})
    if not start["review"]:
        return start, None
    gates.review_findings({
        "route": {**{lens: lens in route for lens in rcf.REVIEW_LENSES}, "reason": "r"},
        **{lens: {"findings": (findings or {}).get(lens, []), "resolved": (resolved or {}).get(lens, [])}
           for lens in rcf.REVIEW_LENSES if start[lens] or lens in route}})
    return start, gates.review_gate({"votes%d" % n: {"votes": v} for n, v in enumerate(votes, 1)})


class ReviewedGates(rcf.Gates):
    """Gates whose rounds pass a review without findings before the verdict, for the tests about everything else."""
    def verdict(self, data):
        start = data.get("start") or {}
        if start.get("allowed", True) and not start.get("reask"):
            run_review(self)
        return super().verdict(data)


class Repo(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rcf-test-")
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.root, self.repo = root, root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Fixture owner")
        self.git("config", "user.email", "owner@localhost")
        self.git("config", "commit.gpgsign", "false")
        keys = self.keys = root / "keys"  # not the repository's parent: checks cannot read this folder
        keys.mkdir()
        key = keys / "automation"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
        allowed = keys / "allowed_signers"
        allowed.write_text("auto@localhost " + key.with_suffix(".pub").read_text(), encoding="utf-8")
        signing = keys / "identity.json"
        signing.write_text(json.dumps({"name": "Automation", "email": "auto@localhost", "private_key": str(key),
            "public_key": str(key.with_suffix(".pub")), "allowed_signers": str(allowed)}), encoding="utf-8")
        deny = root / "deny.txt"
        deny.write_text("SecretVendorTool\n", encoding="utf-8")
        env = patch.dict(os.environ, {"FACTORY_SIGNING_CONFIG": str(signing), "RCF_TEST_DENY": str(deny)})
        env.start()
        self.addCleanup(env.stop)
        F.isolate_forge(self)  # a test that wants a forge setting sets it
        rcf.FORGE_MEMO.clear()
        self.write("SPEC.md", "# Spec\n\nR1 Read channels. R10 Never write without a backup.\n")
        self.write(".gitignore", "__pycache__/\n")  # build output stays out, as in a real project (Linux Python writes it here)
        self.write("src/__init__.py", "")
        self.write("src/channels.py", "def width():\n    return 4\n")
        self.write("src/gate.py", "ALLOWED = []\n")
        self.write("src/write/__init__.py", "")
        self.write("tests/__init__.py", "")
        self.write("tests/test_channels.py", "import unittest\nfrom src.channels import width\n\n"
                   "class T(unittest.TestCase):\n    def test_width(self):\n        self.assertGreater(width(), 0)\n")
        self.write("conformance/oracle/manifest.json", json.dumps({"fixtures": [{"id": "F1"}]}))
        self.write("conformance/check.py", "import json\nassert json.load(open('conformance/oracle/manifest.json'))['fixtures']\n")
        self.write(".archon/radio-cps-factory.json", json.dumps(policy()))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "fixture")
        origin = root / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        self.git("remote", "add", "origin", str(origin))
        self.git("push", "-q", "origin", "main")
        self.git("switch", "-q", "-c", "rcf-deliver-1")
        self.gates = ReviewedGates(self.repo, root / "artifacts", "run1", MemoryState())

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True, text=True).stdout.strip()

    def write(self, name, text):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def start(self, **overrides):
        pol = policy(**overrides)
        self.write(".archon/radio-cps-factory.json", json.dumps(pol))
        self.git("commit", "-q", "--allow-empty", "-am", "policy")
        pre = {"ready": True, "policy": rcf.validate_policy(pol), "policy_digest": "d", "pack_digest": "p",
               "identity_public": self.gates.identity()}
        return self.gates.init({"preflight": pre})

    def from_product_issue(self):
        """The run's project is a product project and the run came from issue 7: an ask's full detail is posted."""
        context = self.gates.state.get()[1]["context"]
        self.gates.update(context={**context, "policy_source": {"profile": "product"}}, intake={"issue": 7})

    def posting(self, posted):
        """A stand-in for the pack's only post of an issue comment (intake.post_linked): it records each comment body
        in posted and answers with COMMENT_URL."""
        def post_linked(number, text, cwd, execute=None):
            posted.append(text)
            return {"posted": True, "reason": ""}, COMMENT_URL
        return patch.object(rcf.intake, "post_linked", post_linked)

    def path_review(self, verdict):
        """The full text of a verdict's path review: rounds/<n>/path-review.md, the full detail of its ask."""
        self.assertTrue(verdict["paths_review"].endswith("Full detail: run artifact rounds/" + str(verdict["round"])
                                                         + "/path-review.md"), verdict["paths_review"])
        return (self.gates.artifacts / "rounds" / str(verdict["round"]) / "path-review.md").read_text(encoding="utf-8")

    def spec(self, **overrides):
        report = {"status": "READY", "title": "Wider channels", "commit_message": "feat(channels): widen the field",
                  "summary": "Make the width 8.", "affected_paths": ["src/channels.py"], "dependencies": [],
                  "decisions": [], "questions": [],
                  "requirements": [{"id": "REQ-1", "spec_refs": ["R1"], "statement": "width is 8",
                                    "acceptance": ["width() == 8"], "verification": "test"}]}
        report.update(overrides)
        return self.gates.spec({"report": report})

    def approved(self):
        self.start()
        check = self.spec()
        self.assertEqual(check["status"], "READY", check)
        self.assertEqual(self.gates.approve({"check": check})["status"], "PASS")


class PackDigestTests(unittest.TestCase):
    def test_digest_ignores_vcs_metadata(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"PACK_DIR": tmp}):
            root = Path(tmp)
            (root / "a.txt").write_text("a")
            bare = rcf.pack_digest()
            (root / ".git" / "worktrees" / "w").mkdir(parents=True)
            (root / ".git" / "worktrees" / "w" / "HEAD").write_text("one")
            (root / ".git" / "HEAD").write_text("one")
            self.assertEqual(rcf.pack_digest(), bare)
            (root / ".git" / "HEAD").write_text("two")
            self.assertEqual(rcf.pack_digest(), bare)
            (root / "a.txt").write_text("b")
            self.assertNotEqual(rcf.pack_digest(), bare)

    def test_digest_ignores_git_link_file(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"PACK_DIR": tmp}):
            root = Path(tmp)
            (root / "a.txt").write_text("a")
            bare = rcf.pack_digest()
            (root / ".git").write_text("gitdir: /elsewhere/one")
            self.assertEqual(rcf.pack_digest(), bare)
            (root / ".git").write_text("gitdir: /elsewhere/two")
            self.assertEqual(rcf.pack_digest(), bare)


class PolicyTests(unittest.TestCase):
    def test_valid_policy(self):
        rcf.validate_policy(policy())

    def test_shell_checks_and_shell_executables_are_refused(self):
        with self.assertRaises(ValueError):
            rcf.validate_policy(policy(checks=[{"id": "x", "argv": ["bash", "-c", "true"]}]))
        with self.assertRaises(ValueError):
            rcf.validate_policy(policy(qa_allowed_executables=["sh"]))

    def test_oracle_needs_source_env_and_deny_list(self):
        with self.assertRaises(ValueError):
            rcf.validate_policy(policy(oracle={"enabled": True}))
        with self.assertRaises(ValueError):
            rcf.validate_policy(policy(oracle={"enabled": True, "source_env": "ORACLE_DIR"}, deny_list_env=[]))
        rcf.validate_policy(policy(oracle={"enabled": True, "source_env": "ORACLE_DIR"}))

    def test_commit_trailers_are_distinct_trailer_keys(self):
        rcf.validate_policy(policy(commit_trailers=["Kit-Port", "Refs"]))
        rcf.validate_policy(policy(commit_trailers=[{"key": "Kit-Port", "pattern": "pending|not-needed: .+"}, "Refs"]))
        for bad in ("Kit-Port", ["kit-port"], ["Kit Port"], ["Kit-Port", "Kit-Port"], ["X"] * 11, [1],
                    [{"key": "Kit-Port"}], [{"key": "Kit-Port", "pattern": "("}], [{"key": "Kit-Port", "pattern": "x", "y": 1}],
                    [{"key": "Kit-Port", "pattern": "x"}, "Kit-Port"]):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "commit_trailers"):
                rcf.validate_policy(policy(commit_trailers=bad))

    def test_the_rulings_file_is_inside_the_repository_and_protected(self):
        """Issue #193: a run must never change the owner's standing rulings."""
        protected = policy()["protected_paths"]
        rcf.validate_policy(policy(rulings_file="docs/rulings.md", protected_paths=protected + ["docs/rulings.md"]))
        with self.assertRaisesRegex(ValueError, "rulings_file must be in protected_paths"):
            rcf.validate_policy(policy(rulings_file="docs/rulings.md"))
        for bad in ("/etc/rulings.md", "../rulings.md", "", 7):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "rulings_file"):
                rcf.validate_policy(policy(rulings_file=bad, protected_paths=protected + ["**"]))

    def test_always_affected_never_overlaps_protected_or_safety_paths(self):
        rcf.validate_policy(policy(always_affected=["docs/version.txt", "spec/*.json"]))
        for bad, why in ((["src/gate.py"], "must not overlap"), (["src/**"], "must not overlap"), ("x", "must be a list"),
                         (["../x"], "must be a list"), ([""], "must be a list"), (["x"] * 21, "must be a list")):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "always_affected " + why):
                rcf.validate_policy(policy(always_affected=bad))

    def test_oracle_fixtures_must_be_protected(self):
        with self.assertRaises(ValueError):
            rcf.validate_policy(policy(protected_paths=["src/gate.py"]))

    def test_archon_home_reads_archon_home_then_the_install_home_then_the_default(self):
        """Archon 0.20 gives agent node shells an empty ARCHON_HOME and the home in ARCHON_INSTALL_HOME. A blank value
        counts as unset, so the home is never the working directory."""
        default = Path.home() / ".archon"
        for env, want in (({"ARCHON_HOME": "/srv/a", "ARCHON_INSTALL_HOME": "/srv/b"}, Path("/srv/a")),
                          ({"ARCHON_HOME": "", "ARCHON_INSTALL_HOME": "/srv/b"}, Path("/srv/b")),
                          ({"ARCHON_HOME": "  ", "ARCHON_INSTALL_HOME": "/srv/b"}, Path("/srv/b")),
                          ({"ARCHON_HOME": "", "ARCHON_INSTALL_HOME": ""}, default),
                          ({"ARCHON_HOME": "~/elsewhere"}, Path.home() / "elsewhere")):
            with patch.dict(os.environ, env):
                if "ARCHON_INSTALL_HOME" not in env:
                    os.environ.pop("ARCHON_INSTALL_HOME", None)
                self.assertEqual(rcf.archon_home(), want, env)
        with patch.dict(os.environ, {}):
            os.environ.pop("ARCHON_HOME", None)
            os.environ.pop("ARCHON_INSTALL_HOME", None)
            self.assertEqual(rcf.archon_home(), default)
            self.assertNotEqual(rcf.archon_home(), Path(""))

    def test_the_radio_lock_and_the_oracle_cache_live_in_the_install_home_in_an_agent_shell(self):
        with patch.dict(os.environ, {"ARCHON_HOME": "", "ARCHON_INSTALL_HOME": "/srv/install"}):
            self.assertTrue(str(rcf.radio_lock("/dev/ttyUSB0", 1).path).startswith("/srv/install/radio-cps-factory/locks/"))

    def test_archon_version(self):
        self.assertTrue(rcf.archon_supported("0.21.12"))
        for older in ("Archon CLI v0.15.0", "Archon CLI v0.17.2", "Archon CLI v0.18.0", "Archon CLI v0.19.0", "Archon CLI v0.20.2"):
            self.assertFalse(rcf.archon_supported(older))
        self.assertFalse(rcf.archon_supported("Archon CLI v0.13.2"))
        self.assertTrue(rcf.archon_supported("Archon CLI v0.21.0"))
        self.assertFalse(rcf.archon_supported("Archon CLI v0.22.0"))
        self.assertFalse(rcf.archon_supported("Archon CLI v0.210.0"))
        self.assertFalse(rcf.archon_supported("v10.14.0"))

    def test_run_marker_of_a_pr_body(self):
        """Stacking finds the pack's PRs by the run line of their body, whatever Archon named the branch."""
        self.assertTrue(rcf.RUN_MARKER.search("Summary\n\nradio-cps-factory run `0b1187db-1f2e`. Commits are signed"))
        self.assertFalse(rcf.RUN_MARKER.search("Mentions radio-cps-factory run `x` inside a sentence"))
        self.assertFalse(rcf.RUN_MARKER.search("A pull request someone wrote by hand"))

    def test_digest_skips_passing_tests_whose_names_say_error(self):
        output = "\n".join(["test a_failed_command_is_an_error ... ok", "PASSED tests/test_x.py::test_error_text",
                            "  ✓ reports an error", "", "FAIL tests/radio.test.ts > identify",
                            "ToolkitError: disconnected", "next"])
        self.assertEqual(rcf.digest_lines(output), ["FAIL tests/radio.test.ts > identify",
                                                    "ToolkitError: disconnected", "next"])

    def test_digest_keeps_the_start_and_the_end(self):
        output = "\n".join("error %d" % i for i in range(100))
        digest = rcf.digest_lines(output, limit=8)
        self.assertEqual(digest, ["error 0", "error 1", "error 94", "error 95", "error 96", "error 97", "error 98",
                                  "error 99"])
        self.assertEqual(rcf.ends([1, 2, 3], 5), [1, 2, 3])

    def test_glob_overlap(self):
        self.assertTrue(rcf.overlaps("src/write/**", "src/write/backup.py"))
        self.assertTrue(rcf.overlaps("src/**", "src/write/**"))
        self.assertFalse(rcf.overlaps("src/channels.py", "src/write/**"))

    def test_globs_are_segment_aware(self):
        for name, glob, want in [("src/gate/x.rs", "src/gate/**", True), ("src/a/b.rs", "src/*", False),
                                 ("src/a.rs", "src/*", True), ("a/b", "a/**/b", True), ("a/x/y/b", "a/**/b", True),
                                 ("x/y/b", "**/b", True), ("src/c.rs", "src/[ab].rs", False), ("src/b.rs", "src/[!b].rs", False)]:
            self.assertEqual(rcf.matches(name, [glob]), want, (name, glob))

    def test_glob_overlap_is_exact(self):
        """Issue #10: a wildcard in a directory overlaps only what it can really match."""
        for first, second, want in [("src/*tests.rs", "src/gate.rs", False),      # sibling file, same directory
                                    ("src/*tests.rs", "src/gate/**", False),      # * does not enter a subdirectory
                                    ("src/**", "src/gate/x.rs", True),            # ** does
                                    ("src/gate.rs", "src/gate.rs", True),         # identical paths
                                    ("src/*.rs", "src/gate.rs", True), ("**/gate.rs", "src/a/gate.rs", True),
                                    ("tools/protocol_gate*.py", "tools/*.py", True), ("*.py", "tools/x.py", False),
                                    ("src/[ab].rs", "src/c.rs", True)]:           # a class is undecided: overlap
            self.assertEqual(rcf.overlaps(first, second), want, (first, second))
            self.assertEqual(rcf.overlaps(second, first), want, (second, first))

    def test_policy_refuses_dir_star_in_protected_and_safety_paths(self):
        for key in ("protected_paths", "safety_paths"):
            with self.assertRaisesRegex(ValueError, r"\.github/\*\*"):
                rcf.validate_policy(policy(**{key: [".github/*", "conformance/oracle/**"]}))


class NodeTimeoutTests(unittest.TestCase):
    """Issue #23: the commands one gate node runs must end before Archon ends the node."""
    def plain(self, **overrides):
        return policy(oracle_checks=[], oracle_fixtures=[], protected_paths=["src/gate.py"], **overrides)

    def checks(self, *seconds):
        return [{"id": "c%d" % i, "argv": [PY, "-V"], "timeout_seconds": s} for i, s in enumerate(seconds)]

    def test_checks_of_the_checkpoint_node(self):
        limit = rcf.NODE_TIMEOUT_SECONDS["checkpoint"] - rcf.GATE_MARGIN_SECONDS
        rcf.validate_policy(self.plain(checks=self.checks(limit - 300, 300)))
        with self.assertRaisesRegex(ValueError, "checkpoint node.*%d s" % limit):
            rcf.validate_policy(self.plain(checks=self.checks(limit - 300, 301)))
        with self.assertRaisesRegex(ValueError, "checkpoint node"):  # a check without timeout_seconds runs for 300 s
            rcf.validate_policy(self.plain(checks=[*self.checks(limit - 299), {"id": "plain", "argv": [PY, "-V"]}]))

    def test_oracle_checks_count_with_the_checks(self):
        limit = rcf.NODE_TIMEOUT_SECONDS["checkpoint"] - rcf.GATE_MARGIN_SECONDS
        oracle = [{"id": "conformance", "argv": [PY, "-V"], "timeout_seconds": 600}]
        rcf.validate_policy(policy(checks=self.checks(limit - 600), oracle_checks=oracle))
        with self.assertRaises(ValueError) as caught:
            rcf.validate_policy(policy(checks=self.checks(limit - 599), oracle_checks=oracle))
        # Every command that counts is named, with what must go: an oracle check is easy to miss.
        self.assertIn("(c0 %d, conformance 600); the checkpoint node allows %d s" % (limit - 599, limit), str(caught.exception))
        self.assertIn("Lower timeout_seconds by 1 s in total", str(caught.exception))

    def test_qa_setup_of_the_qa_prepare_node(self):
        limit = rcf.NODE_TIMEOUT_SECONDS["qa-prepare"] - rcf.GATE_MARGIN_SECONDS
        rcf.validate_policy(self.plain(qa_setup=self.checks(limit)))
        with self.assertRaisesRegex(ValueError, "qa-prepare node"):
            rcf.validate_policy(self.plain(qa_setup=self.checks(limit, 1)))

    def test_generate_entries(self):
        good = {"id": "lock", "argv": [PY, "-V"], "outputs": ["pnpm-lock.yaml"], "when_changed": ["**/package.json"]}
        rcf.validate_policy(self.plain(generate=[good]))
        for bad, message in (({**good, "outputs": []}, "outputs must be a non-empty"),
                             ({**good, "outputs": ["../x"]}, "outputs must be"),
                             ({**good, "when_changed": "x"}, "when_changed must be"),
                             ({**good, "shell": True}, "Each generate entry is"),
                             ({**good, "argv": ["sh", "-c", "x"]}, "Shell commands")):
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                rcf.validate_policy(self.plain(generate=[bad]))
        limit = rcf.NODE_TIMEOUT_SECONDS["checkpoint"] - rcf.GATE_MARGIN_SECONDS
        with self.assertRaisesRegex(ValueError, "generate commands, checks and oracle checks .*lock 600"):
            rcf.validate_policy(self.plain(checks=self.checks(limit - 599), generate=[{**good, "timeout_seconds": 600}]))

    def test_every_node_over_its_limit_is_named_at_once(self):
        """A project fixed one limit, ran again and met the next one. One message names them all."""
        checkpoint = rcf.NODE_TIMEOUT_SECONDS["checkpoint"] - rcf.GATE_MARGIN_SECONDS
        qa = rcf.NODE_TIMEOUT_SECONDS["qa-prepare"] - rcf.GATE_MARGIN_SECONDS
        with self.assertRaises(ValueError) as caught:
            rcf.validate_policy(self.plain(checks=self.checks(checkpoint + 1), qa_setup=self.checks(qa + 2)))
        message = str(caught.exception)
        self.assertIn("checkpoint node allows %d s. Lower timeout_seconds by 1 s in total" % checkpoint, message)
        self.assertIn("qa-prepare node allows %d s. Lower timeout_seconds by 2 s in total" % qa, message)

    def test_radio_checks_and_lock_waits_of_the_radio_node(self):
        limit = rcf.NODE_TIMEOUT_SECONDS["radio"] - rcf.GATE_MARGIN_SECONDS

        def radio(seconds, wait):
            return policy(radio={"port_env": "RCF_TEST_PORT", "setup": "Connect it.", "lock_wait_seconds": wait, "checks": [
                {"id": "radio-read", "argv": ["tool", "{port}"], "timeout_seconds": seconds}]})
        rcf.validate_policy(radio(limit - 14400, 14400))
        with self.assertRaisesRegex(ValueError, "radio node"):
            rcf.validate_policy(radio(limit - 14399, 14400))


class GateSignalTests(unittest.TestCase):
    """Issue #23: Archon signals the gate's process group. The command runs in its own session, so the gate
    must end it before the gate exits."""
    GATE = ("import importlib.util, sys\nfrom pathlib import Path\n"
            "spec = importlib.util.spec_from_file_location('rcf', sys.argv[1])\nrcf = importlib.util.module_from_spec(spec)\n"
            "sys.path.insert(0, str(Path(sys.argv[1]).parent))\nspec.loader.exec_module(rcf)\n"
            "rcf.execute([sys.executable, '-c', sys.argv[3], sys.argv[2]], Path(sys.argv[2]).parent, 60, "
            "isolate=sys.argv[4] == 'isolate', device=sys.argv[5] or None)\n")
    CHILD = "import os, sys, time\nopen(sys.argv[1], 'w').write(str(os.getpid()))\ntime.sleep(60)\n"
    STUBBORN = "import signal\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n" + CHILD

    def alive(self, pid):
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False

    def gate_with_child(self, child, isolate=False, device=""):
        temp = tempfile.TemporaryDirectory(prefix="rcf-signal-")
        self.addCleanup(temp.cleanup)
        pid_file = Path(temp.name).resolve() / "child.pid"
        gate = subprocess.Popen([PY, "-c", self.GATE, str(SHARED / "rcf.py"), str(pid_file), child,
                                 "isolate" if isolate else "plain", device], stderr=subprocess.DEVNULL)
        self.addCleanup(gate.wait)
        self.addCleanup(lambda: gate.poll() is None and gate.kill())
        deadline = time.monotonic() + 20
        while not (pid_file.exists() and pid_file.read_text()) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(pid_file.exists() and pid_file.read_text(), "the command did not start")
        pid = int(pid_file.read_text())
        self.addCleanup(lambda: self.alive(pid) and os.kill(pid, signal.SIGKILL))  # a failing test leaves nothing behind
        return gate, pid

    def gone(self, pid, seconds=10):
        deadline = time.monotonic() + seconds
        while self.alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        return not self.alive(pid)

    def test_signalled_gate_leaves_no_command_running(self):
        for name, child, isolate in (("plain", self.CHILD, False), ("ignores SIGTERM", self.STUBBORN, False),
                                     ("isolated", self.CHILD, ISOLATED)):
            for number in (signal.SIGTERM, signal.SIGINT):
                with self.subTest(command=name, signal=number.name):
                    gate, pid = self.gate_with_child(child, isolate)
                    os.kill(gate.pid, number)  # the gate alone: the command's session does not get Archon's signal
                    self.assertEqual(gate.wait(timeout=20), -number)
                    self.assertTrue(self.gone(pid), "the command is still running")

    def test_radio_command_is_not_ended_by_the_gate_yet(self):
        """Unchanged on purpose: what a signal does to a running radio command is the owner's decision."""
        gate, pid = self.gate_with_child(self.CHILD, device="/dev/null")
        os.kill(gate.pid, signal.SIGTERM)
        self.assertEqual(gate.wait(timeout=20), -signal.SIGTERM)
        self.assertTrue(self.alive(pid))

    def test_a_signal_runs_the_cleanup_around_a_command(self):
        """oracle checks remove their temporary copy this way (issue #273)."""
        script = self.GATE.replace("rcf.execute(", "folder = Path(sys.argv[2]).parent / 'copy'\nfolder.mkdir()\n"
                                   "with rcf.cleanup_on_signal(lambda: rcf.remove_tree(folder)):\n    rcf.execute(")
        for number in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(number.name):
                with patch.object(self, "GATE", script):
                    gate, pid = self.gate_with_child(self.CHILD)
                folder = Path(gate.args[4]).parent / "copy"
                self.assertTrue(folder.is_dir())
                os.kill(gate.pid, number)
                self.assertEqual(gate.wait(timeout=20), -number)
                self.assertTrue(self.gone(pid), "the command is still running")
                self.assertFalse(folder.exists())

    def test_sigint_ends_the_gate_without_an_exception_it_could_catch(self):
        """Python's own SIGINT handler raises KeyboardInterrupt; the gate dies of the signal instead, like on SIGTERM."""
        script = self.GATE.replace("rcf.execute(", "try:\n    rcf.execute(") + "except BaseException:\n    pass\n"
        with patch.object(self, "GATE", script):
            gate, pid = self.gate_with_child(self.CHILD)
        os.kill(gate.pid, signal.SIGINT)
        self.assertEqual(gate.wait(timeout=20), -signal.SIGINT)
        self.assertTrue(self.gone(pid), "the command is still running")

    def test_timeout_still_ends_the_command(self):
        with tempfile.TemporaryDirectory(prefix="rcf-signal-") as temp:
            pid_file = Path(temp).resolve() / "child.pid"
            handlers = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT))
            result = rcf.execute([PY, "-c", self.STUBBORN, str(pid_file)], Path(temp), 1)
            self.assertEqual((result["timed_out"], result["exit_code"]), (True, None))
            self.assertTrue(self.gone(int(pid_file.read_text())))
            self.assertEqual((signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)), handlers)  # put back


@unittest.skipUnless(ISOLATED, "needs macOS sandbox-exec or Linux bubblewrap")
class IsolationTests(unittest.TestCase):
    def test_devices_are_blocked_and_tools_still_run(self):
        devices = sorted([*Path("/dev").glob("cu.*"), *Path("/dev").glob("ttyUSB*"), *Path("/dev").glob("ttyACM*")])
        if devices:
            probe = rcf.execute([PY, "-c", "import os,sys; os.open(sys.argv[1], os.O_RDWR | os.O_NONBLOCK)", str(devices[0])],
                                Path.cwd(), isolate=True)
            self.assertNotEqual(probe["exit_code"], 0)
            self.assertRegex(probe["stderr"], "Operation not permitted|No such file")  # macOS denies, Linux hides
        self.assertEqual(rcf.execute([PY, "-c", "print(1)"], Path.cwd(), isolate=True)["exit_code"], 0)


class NestedSandboxEnvTests(unittest.TestCase):
    """Issues #178, #180: browsers cannot set up their own sandbox inside sandbox-exec. A command under the gate's macOS
    sandbox gets Firefox's switches that turn its inner sandbox off, and RCF_NESTED_SANDBOX for a test that passes
    --no-sandbox to Chrome; any other command gets neither."""
    PROBE = [PY, "-c", "import os; print(os.environ.get('MOZ_DISABLE_CONTENT_SANDBOX', '-'))"]

    def test_only_a_sandbox_exec_prefix_adds_the_firefox_switches(self):
        self.assertEqual(rcf.sandbox_env(["/usr/bin/sandbox-exec", "-p", "(version 1)"]), rcf.NESTED_SANDBOX_ENV)
        self.assertEqual(rcf.sandbox_env([]), {})
        self.assertEqual(rcf.sandbox_env(["/usr/bin/bwrap", "--bind", "/", "/", "--"]), {})
        self.assertEqual(set(rcf.NESTED_SANDBOX_ENV.values()), {"1"})

    def test_an_unisolated_command_keeps_firefox_s_sandbox(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MOZ_DISABLE_CONTENT_SANDBOX", None)
            self.assertEqual(rcf.execute(self.PROBE, Path.cwd())["stdout"].strip(), "-")

    @unittest.skipUnless(DARWIN and Path("/usr/bin/sandbox-exec").exists(), "needs macOS sandbox-exec")
    def test_an_isolated_command_on_macos_gets_the_switches(self):
        self.assertEqual(rcf.execute(self.PROBE, Path.cwd(), isolate=True)["stdout"].strip(), "1")

    MARKER = [PY, "-c", "import os; print(os.environ.get('RCF_NESTED_SANDBOX', '-'))"]

    def test_an_unisolated_command_is_not_told_it_runs_in_the_sandbox(self):
        """Issue #180: Chrome has no variable for its sandbox; a test passes --no-sandbox only under the gate's."""
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RCF_NESTED_SANDBOX", None)
            self.assertEqual(rcf.execute(self.MARKER, Path.cwd())["stdout"].strip(), "-")
        self.assertNotIn("RCF_NESTED_SANDBOX", rcf.sandbox_env([]))

    @unittest.skipUnless(DARWIN and Path("/usr/bin/sandbox-exec").exists(), "needs macOS sandbox-exec")
    def test_an_isolated_command_on_macos_is_told_it_runs_in_the_sandbox(self):
        self.assertEqual(rcf.sandbox_env(["/usr/bin/sandbox-exec", "-p", "(version 1)"])["RCF_NESTED_SANDBOX"], "1")
        self.assertEqual(rcf.execute(self.MARKER, Path.cwd(), isolate=True)["stdout"].strip(), "1")


class FirefoxProfileTests(unittest.TestCase):
    """Issue #449: macOS privacy protection can block the content of the personal profiles.ini while the file stays
    visible, and Firefox then exits with "Could not find profile folder". A gate command does not see that folder."""
    EXISTS = "import os, sys\nfor name in sys.argv[1:]:\n    print(os.path.exists(name))\n"

    def setUp(self):
        if not (DARWIN and Path("/usr/bin/sandbox-exec").exists()):
            self.skipTest("needs macOS sandbox-exec")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_a_gate_command_sees_no_personal_firefox_folder(self):
        support = self.root / "Library/Application Support"
        profiles, other = support / "Firefox/profiles.ini", support / "other"
        profiles.parent.mkdir(parents=True)
        for path in (profiles, other):
            path.write_text("invented\n", encoding="utf-8")
        argv = [PY, "-c", self.EXISTS, str(profiles), str(other)]
        # The account's home, not HOME: Firefox ignores HOME.
        with patch.object(pwd, "getpwuid", return_value=types.SimpleNamespace(pw_dir=str(self.root))):
            for name, options in (("no devices", {"isolate": True}),
                                  ("devices allowed", {"secrets": rcf.Secrets(paths=(str(self.root / "secret"),))})):
                with self.subTest(name):
                    result = rcf.execute(argv, Path.cwd(), **options)
                    self.assertEqual(result["stdout"].split(), ["False", "True"], result["stderr"])

    def test_firefox_starts_when_its_profiles_file_is_blocked(self):
        """The real browser. A sandbox rule stands in for the privacy protection; only some Firefox builds fail on it."""
        home = Path(pwd.getpwuid(os.getuid()).pw_dir)
        profiles = home / "Library/Application Support/Firefox/profiles.ini"
        builds = sorted((home / "Library/Caches/ms-playwright").glob("firefox-*/firefox/Nightly.app/Contents/MacOS/firefox"))
        if not profiles.exists() or not builds:
            self.skipTest("needs a personal profiles.ini and a Firefox of Playwright")
        blocked = rcf.DEVICE_PROFILE + "(deny file-read-data (literal " + rcf.sbpl(os.path.realpath(profiles)) + "))"

        def launch(build, name):
            folder = self.root / (build.parents[4].name + "-" + name)
            folder.mkdir()
            shot = folder / "s.png"
            return [str(build), "-no-remote", "-headless", "-profile", str(folder), "-screenshot", str(shot), "about:blank"], shot

        affected = []
        for build in builds:
            control = subprocess.run(["/usr/bin/sandbox-exec", "-p", blocked, *launch(build, "control")[0]], timeout=60,
                                     env={**os.environ, **rcf.NESTED_SANDBOX_ENV}, capture_output=True, text=True)
            if control.returncode and "Could not find profile folder" in control.stdout + control.stderr:
                affected.append(build)
        if not affected:
            self.skipTest("no installed Firefox build fails on a blocked profiles.ini")
        for build in affected:
            with self.subTest(build.parents[4].name), patch.object(rcf, "DEVICE_PROFILE", blocked):
                argv, shot = launch(build, "gate")
                result = rcf.execute(argv, Path.cwd(), timeout=60, isolate=True)
                self.assertEqual(result["exit_code"], 0, result["stdout"] + result["stderr"])
                self.assertTrue(shot.exists())


class CheckLimitsTests(unittest.TestCase):
    """Gate-run commands run niced, are told they run under the gate, and get the optional job cap."""
    PROBE = [PY, "-c", "import os; print(os.nice(0), os.environ.get('RCF_GATE_CHECK'), os.environ.get('RCF_CHECK_JOBS'),"
             " os.environ.get('MAKEFLAGS'), os.environ.get('CARGO_BUILD_JOBS'), os.environ.get('RUST_TEST_THREADS'),"
             " os.environ.get('PYTEST_XDIST_AUTO_NUM_WORKERS'))"]

    def run_probe(self, policy, **kwargs):
        limits = rcf.check_limits(policy)
        with patch.dict(os.environ, {}, clear=False):
            for name in ("RCF_CHECK_JOBS", "MAKEFLAGS"):
                os.environ.pop(name, None)
            return rcf.execute(self.PROBE, Path.cwd(), env=limits["env"], nice=limits["nice"], **kwargs)["stdout"].split()

    @unittest.skipIf(os.name == "nt", "needs POSIX nice")
    def test_default_is_niceness_10_and_the_marker_without_a_job_cap(self):
        base = os.nice(0)
        self.assertEqual(self.run_probe({}), [str(base + 10), "1", "None", "None", "None", "None", "None"])

    @unittest.skipIf(os.name == "nt", "needs POSIX nice")
    def test_niceness_0_leaves_the_priority_and_keeps_the_marker(self):
        self.assertEqual(self.run_probe({"check_niceness": 0})[:2], [str(os.nice(0)), "1"])

    @unittest.skipIf(os.name == "nt", "needs POSIX nice")
    def test_job_cap_sets_the_usual_variables(self):
        self.assertEqual(self.run_probe({"check_jobs": 3})[2:], ["3", "-j3", "3", "3", "3"])

    @unittest.skipUnless(DARWIN and Path("/usr/bin/sandbox-exec").exists(), "needs macOS sandbox-exec")
    def test_niceness_applies_inside_the_isolation(self):
        self.assertEqual(self.run_probe({}, isolate=True)[:2], [str(os.nice(0) + 10), "1"])

    def test_a_missing_nice_command_fails_closed_and_niceness_0_needs_none(self):
        with patch.object(rcf.shutil, "which", return_value=None):
            with self.assertRaisesRegex(ValueError, "check_niceness"):
                rcf.nice_prefix(10)
            self.assertEqual(rcf.nice_prefix(0), [])

    def test_the_marker_does_not_replace_the_sandbox_marker(self):
        self.assertNotIn("RCF_NESTED_SANDBOX", rcf.check_limits({})["env"])


class LinuxIsolationTests(unittest.TestCase):
    """On Linux, bubblewrap gives gate commands an empty /dev; only the radio port is bound in. Fails closed."""
    def linux(self, which="/usr/bin/bwrap", probe=""):
        return (patch.object(rcf.platform, "system", return_value="Linux"),
                patch.object(rcf.shutil, "which", return_value=which),
                patch.object(rcf, "bwrap_works", return_value=probe))

    def test_prefix_hides_devices(self):
        a, b, c = self.linux()
        with a, b, c:
            self.assertEqual(rcf.isolation_prefix(False), ["/usr/bin/bwrap", "--bind", "/", "/", "--dev", "/dev", "--"])
            self.assertEqual(rcf.isolation_prefix(True), [])

    def test_port_is_bound_under_both_names(self):
        a, b, c = self.linux()
        with a, b, c, patch.object(rcf.os.path, "realpath", return_value="/dev/ttyUSB0"):
            prefix = rcf.isolation_prefix(False, "/dev/serial/by-id/usb-radio-if00")
        self.assertEqual(prefix[6:], ["--dev-bind", "/dev/ttyUSB0", "/dev/serial/by-id/usb-radio-if00",
                                      "--dev-bind", "/dev/ttyUSB0", "/dev/ttyUSB0", "--"])

    def test_missing_or_broken_bwrap_fails_closed(self):
        a, b, c = self.linux(which=None)
        with a, b, c, self.assertRaisesRegex(ValueError, "bubblewrap"):
            rcf.isolation_prefix(False)
        a, b, c = self.linux(probe="setting up uid map: Permission denied")
        with a, b, c, self.assertRaisesRegex(ValueError, "user namespaces"):
            rcf.isolation_prefix(False)

    def test_other_platforms_fail_closed(self):
        with patch.object(rcf.platform, "system", return_value="Windows"), self.assertRaises(ValueError):
            rcf.isolation_prefix(False)


class PortTests(unittest.TestCase):
    def test_port_names(self):
        for good in ("/dev/cu.usbserial-1410", "/dev/tty.usbmodem14201", "/dev/ttyUSB0", "/dev/ttyACM12",
                     "/dev/serial/by-id/usb-Silicon_Labs_CP2105-if00-port0", "/dev/serial/by-path/pci-0000:00:14.0-usb-0:2:1.0"):
            self.assertTrue(rcf.PORT_PATTERN.fullmatch(good), good)
        for bad in ("/dev/sda", "/dev/ttyS0", "/dev/tty", "/dev/serial/by-id/../sda", "/tmp/ttyUSB0", "/dev/ttyUSB0 x"):
            self.assertFalse(rcf.PORT_PATTERN.fullmatch(bad), bad)

    def test_one_key_per_physical_port(self):
        self.assertEqual(rcf.port_key("/dev/tty.not-attached-x"), rcf.port_key("/dev/cu.not-attached-x"))
        with tempfile.TemporaryDirectory() as tmp:
            real, link = Path(tmp) / "ttyUSB0", Path(tmp) / "by-id"
            real.touch()
            link.symlink_to(real)
            self.assertEqual(rcf.port_key(str(link)), rcf.port_key(str(real)))


class SeedTests(Repo):
    """Issue #64: read-only seed sources from another registered project at one commit."""
    KEY = "example/seedsrc"

    def setUp(self):
        super().setUp()
        self.src = self.root / "seedsrc"
        self.src.mkdir()
        run = lambda *a: subprocess.run(["git", *a], cwd=self.src, check=True, capture_output=True, text=True).stdout.strip()
        run("init", "-q", "-b", "main")
        run("config", "user.email", "owner@localhost")
        run("config", "user.name", "Fixture owner")
        run("config", "commit.gpgsign", "false")
        for name, text in {"shell/a.py": "A = 1\n", "shell/sub/b.py": "B = 2\n", "schemas/x.json": "{}\n",
                           "README.md": "seed\n"}.items():
            (self.src / name).parent.mkdir(parents=True, exist_ok=True)
            (self.src / name).write_text(text, encoding="utf-8")
        (self.src / "shell/link.py").symlink_to("/etc/hosts")
        run("add", "-A")
        run("commit", "-q", "-m", "seed")
        self.commit = run("rev-parse", "HEAD")
        (self.src / "shell/a.py").write_text("A = 99\n", encoding="utf-8")  # the working tree is never read
        run("commit", "-qam", "later")
        self.projects = [{"key": self.KEY, "path": str(self.src)}]
        self.real_lookup = rcf.Gates.registered_projects
        lookup = patch.object(rcf.Gates, "registered_projects", lambda gates: self.projects)
        lookup.start()
        self.addCleanup(lookup.stop)

    def init(self, seed=None, paths="shell/**,schemas/*.json", **overrides):
        pol = policy(**{"seed_sources": [self.KEY], **overrides})
        self.write(".archon/radio-cps-factory.json", json.dumps(pol))
        self.git("commit", "-q", "--allow-empty", "-am", "policy")
        pre = {"ready": True, "policy": rcf.validate_policy(pol), "policy_digest": "d", "pack_digest": "p",
               "identity_public": self.gates.identity()}
        return self.gates.init({"preflight": pre, "seed": seed if seed is not None else self.KEY + "@" + self.commit,
                                "seed_paths": paths})

    def test_exports_the_listed_regular_files_at_the_commit_with_hashes(self):
        context = self.init()
        seed = self.gates.artifacts / "seed"
        files = sorted(str(p.relative_to(seed)) for p in seed.rglob("*") if p.is_file())
        self.assertEqual(files, ["schemas/x.json", "shell/a.py", "shell/sub/b.py"])  # no README, no symlink
        self.assertEqual((seed / "shell/a.py").read_text(), "A = 1\n")  # the commit, not the later commit or tree
        self.assertFalse(os.access(seed / "shell/a.py", os.W_OK) and os.geteuid() != 0)
        manifest = json.loads((self.gates.artifacts / "seed.json").read_text())
        self.assertEqual((manifest["project"], manifest["commit"]), (self.KEY, self.commit))
        self.assertEqual(manifest["files"][1], {"path": "shell/a.py", "bytes": 6,
                                                "sha256": hashlib.sha256(b"A = 1\n").hexdigest()})
        self.assertEqual((context["seed"]["files"], context["seed"]["commit"]), (3, self.commit))
        self.assertFalse(rcf.changed(self.repo))  # nothing in the checkout

    def test_a_seed_that_is_not_allowed_or_not_exact_stops_before_any_agent(self):
        cases = {
            "not in the policy's seed_sources": dict(seed_sources=[]),
            "full 40-character commit SHA": dict(seed=self.KEY + "@" + self.commit[:12]),
            "is not a commit of": dict(seed=self.KEY + "@" + "0" * 40),
            "is not a registered Archon project": dict(seed="example/other@" + self.commit),
            "match no file at": dict(paths="shell/**,docs/**"),
            "without . or .. segments": dict(paths="shell/../README.md"),
            "at least one path": dict(paths=" , "),
        }
        for message, kwargs in cases.items():
            with self.subTest(message):
                self.gates.state.delete() if hasattr(self.gates.state, "delete") else None
                with self.assertRaisesRegex(ValueError, message):
                    self.init(**kwargs)
                self.assertFalse((self.gates.artifacts / "seed").exists())

    def test_a_policy_may_name_the_project_without_its_owner(self):
        """A target project's deny list may block the owner's name in tracked files."""
        context = self.init(seed_sources=["seedsrc"])
        self.assertEqual((context["seed"]["project"], context["seed"]["files"]), (self.KEY, 3))  # the full key

    def test_the_run_input_may_name_the_project_without_its_owner(self):
        context = self.init(seed="seedsrc@" + self.commit, seed_sources=["seedsrc"])
        self.assertEqual(context["seed"]["project"], self.KEY)

    def archon_0_20_list(self):
        """`archon project list --json` of Archon 0.20.2 (sanitized), with the seed project's checkout here."""
        listed = json.loads((Path(__file__).parent / "fixtures" / "archon-0.20.2-project-list.json").read_text())
        for project in listed["projects"]:
            if project["key"] == self.KEY:
                project["path"] = str(self.src)
        return json.dumps(listed)

    def test_archon_0_20_project_list_is_read(self):
        """Archon 0.20 names the checkout `path`, not `default_cwd`; every registered project is found."""
        self.assertEqual(rcf.archon_projects(self.archon_0_20_list()),
                         [{"key": "example/other", "path": "/checkouts/other"}, {"key": self.KEY, "path": str(self.src)},
                          {"key": "example/tools", "path": "/checkouts/tools"}])
        self.assertEqual(rcf.archon_projects(json.dumps({"projects": [{"key": "example/old", "default_cwd": "/c/old"}]})),
                         [{"key": "example/old", "path": "/c/old"}])  # Archon before 0.20
        for text in ("", "[]", "{}", json.dumps({"projects": "x"})):
            self.assertIsNone(rcf.archon_projects(text), text)

    def test_a_seed_named_without_its_owner_resolves_from_archon_0_20s_project_list(self):
        """jayt run 6479552a stopped with "Seed project rigpack is not a registered Archon project" on Archon 0.20.2."""
        real_execute, listed = rcf.execute, self.archon_0_20_list()

        def execute(argv, cwd, *args, **kwargs):
            if argv == ["archon", "project", "list", "--json"]:
                return {"exit_code": 0, "stdout": listed, "stderr": ""}
            return real_execute(argv, cwd, *args, **kwargs)
        with patch.object(rcf.Gates, "registered_projects", self.real_lookup), patch.object(rcf, "execute", execute):
            context = self.init(seed="seedsrc@" + self.commit, seed_sources=["seedsrc"])
        self.assertEqual((context["seed"]["project"], context["seed"]["files"]), (self.KEY, 3))

    def test_a_name_that_fits_two_projects_or_another_project_stops(self):
        self.projects.append({"key": "other/seedsrc", "path": str(self.src)})
        with self.assertRaisesRegex(ValueError, "fits more than one registered Archon project; use the full key"):
            self.init(seed_sources=["seedsrc"])
        self.projects.append({"key": "example/third", "path": str(self.src)})
        with self.assertRaisesRegex(ValueError, "is not in the policy's seed_sources"):
            self.init(seed="example/third@" + self.commit, seed_sources=[self.KEY])

    def test_size_limits(self):
        with patch.object(rcf, "SEED_MAX_FILES", 2), self.assertRaisesRegex(ValueError, "at most 2"):
            self.init()
        with patch.object(rcf, "SEED_MAX_BYTES", 8), self.assertRaisesRegex(ValueError, "larger than"):
            self.init()
        self.assertFalse((self.gates.artifacts / "seed").exists())

    def test_a_changed_or_missing_seed_is_restored_each_round_and_removed_at_finish(self):
        self.init()
        seed = self.gates.artifacts / "seed"
        target = seed / "shell/a.py"
        target.chmod(0o644)
        target.write_text("tampered\n")
        (seed / "extra.py").write_text("x\n")
        self.gates.restore_seed(self.gates.context())
        self.assertEqual(target.read_text(), "A = 1\n")
        self.assertFalse((seed / "extra.py").exists())
        finished = self.gates.finish({})
        self.assertIn("seed", finished["removed"])
        self.assertNotIn("publication", finished)  # publish runs after finish (issue #109)
        self.assertFalse(seed.exists())
        self.assertTrue((self.gates.artifacts / "seed.json").exists())  # evidence stays
        self.gates.restore_seed(self.gates.context())  # a resumed run gets it back
        self.assertEqual(target.read_text(), "A = 1\n")

    def test_a_seed_that_changed_since_init_stops_the_run(self):
        self.init()
        shutil.rmtree(self.gates.artifacts / "seed")
        context = self.gates.context()
        with patch.object(self.gates, "context", return_value={**context, "seed": {**context["seed"], "digest": "0" * 64}}):
            with self.assertRaisesRegex(ValueError, "The seed changed since the run started"):
                self.gates.restore_seed(self.gates.context())

    def test_no_seed_changes_nothing(self):
        pol = policy()
        pre = {"ready": True, "policy": rcf.validate_policy(pol), "policy_digest": "d", "pack_digest": "p",
               "identity_public": self.gates.identity()}
        self.assertIsNone(self.gates.init({"preflight": pre, "seed": "", "seed_paths": ""})["seed"])
        self.assertFalse((self.gates.artifacts / "seed.json").exists())
        self.gates.restore_seed(self.gates.context())

    def test_policy_seed_sources_must_be_strings(self):
        with self.assertRaisesRegex(ValueError, "seed_sources must be a list of strings"):
            rcf.validate_policy(policy(seed_sources="example/seedsrc"))

    def test_pr_body_names_commit_and_count_but_not_the_project(self):
        self.init()
        self.gates.save("rounds/1/qa.json", {"coverage": {}, "tests": []})
        self.gates.save("rounds/1/checkpoint.json", {"checks": [], "fixtures_unchanged": True})
        self.gates.save("approved-spec.json", {"summary": "s", "requirements": [], "decisions": []})
        body = self.gates.pr_body({"summary": "s", "requirements": []}, {"commit": "c" * 40, "round": 1}, "main")
        self.assertIn("**Seed source:** 3 files at commit `" + self.commit[:12] + "`", body)
        self.assertNotIn(self.KEY, body)

    # The issue's Seed lines: the same export as the run inputs, in the request gate, before any agent starts.
    def from_issue(self, lines, source="issue"):
        got = {"request": "# T\n\nBody\n\n" + lines, "issue": 7, "source": source, "label_actor": "o",
               "labeled_at": "2026-01-01T00:00:00Z"}
        with patch.object(rcf.intake, "request", return_value=got):
            return self.gates.request({"issue": 7})

    def lines(self, seed=None, paths="`shell/**`, schemas/*.json"):
        return "Seed: " + (seed or self.KEY + "@" + self.commit) + "\nSeed paths: " + paths + "\n"

    def test_the_issue_seed_lines_export_the_seed_and_the_context_records_it(self):
        self.init(seed="")
        self.from_issue(self.lines())
        seed = self.gates.context()["seed"]
        self.assertEqual((seed["project"], seed["commit"], seed["files"], seed["from"]), (self.KEY, self.commit, 3, "issue"))
        self.assertEqual(self.gates.read("context.json")["seed"], seed)
        self.assertEqual(self.gates.state.get()[1]["intake"], {"issue": 7})
        self.assertEqual((self.gates.artifacts / "seed/shell/a.py").read_text(), "A = 1\n")
        shutil.rmtree(self.gates.artifacts / "seed")
        self.from_issue(self.lines())  # a repeated node keeps the recorded seed and restores its files
        self.assertEqual(self.gates.context()["seed"], seed)
        self.assertTrue((self.gates.artifacts / "seed/shell/a.py").is_file())

    def test_an_issue_seed_that_is_not_allowed_or_not_exact_stops_and_records_nothing(self):
        cases = {
            "not in the policy's seed_sources": self.lines(seed="example/other@" + self.commit),
            "full 40-character commit SHA": self.lines(seed=self.KEY + "@" + self.commit[:12]),
            "match no file at": self.lines(paths="shell/**, docs/**"),
            "without . or .. segments": self.lines(paths="shell/../README.md"),
            "seed_line_invalid": "Seed: " + self.KEY + "@" + self.commit + "\n",
        }
        self.projects.append({"key": "example/other", "path": str(self.src)})
        for message, lines in cases.items():
            with self.subTest(message):
                self.init(seed="")
                with self.assertRaisesRegex(ValueError, message):
                    self.from_issue(lines)
                self.assertIsNone(self.gates.context()["seed"])
                self.assertNotIn("intake", self.gates.state.get()[1])
                self.assertFalse((self.gates.artifacts / "seed").exists())

    def test_the_inputs_and_the_issue_lines_together_are_refused(self):
        self.init()
        recorded = self.gates.context()["seed"]
        with self.assertRaisesRegex(ValueError, "give one of them"):
            self.from_issue(self.lines())
        self.assertEqual(self.gates.context()["seed"], recorded)

    def test_a_typed_message_with_seed_lines_seeds_nothing(self):
        self.init(seed="")
        self.from_issue(self.lines(), source="message")
        self.assertIsNone(self.gates.context()["seed"])


class SpecificationTests(Repo):
    def test_routine_spec_needs_no_owner(self):
        self.start()
        check = self.spec()
        self.assertEqual((check["status"], check["approval_required"]), ("READY", False))

    def test_a_question_stops_even_a_ready_specification(self):
        self.start()
        self.assertEqual(self.spec(questions=["Should the cache step go too?"])["status"], "STOP")

    def test_unknown_spec_ids_stop(self):
        self.start()
        req = {"id": "REQ-1", "spec_refs": ["R99"], "statement": "s", "acceptance": ["a"], "verification": "test"}
        self.assertEqual(self.spec(requirements=[req])["status"], "STOP")

    def openspec(self):
        """Two OpenSpec capability specs; the requirement IDs sit in the requirement titles."""
        self.write("openspec/specs/alpha/spec.md", "# Alpha\n\n### Requirement: R5.1 Read the channel list\n")
        self.write("openspec/specs/beta/spec.md", "# Beta\n\n### Requirement: R7.2 Back up before a write\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "openspec")
        return self.start(spec_files=["openspec/specs/*/spec.md"], requirement_pattern=r"R\d+(?:\.\d+)?")

    def test_the_known_ids_are_those_of_every_capability_spec(self):
        out = self.openspec()
        self.assertEqual(out["spec_files"], ["openspec/specs/alpha/spec.md", "openspec/specs/beta/spec.md"])
        self.assertEqual(self.gates.context()["spec_ids"], ["R5.1", "R7.2"])  # SPEC.md is not read
        change = {"change_dir": "openspec/changes/tone/", "affected_paths": ["src/channels.py", "openspec/changes/tone/**"]}
        for ref in ("R5.1", "R7.2"):
            req = {"id": "REQ-1", "spec_refs": [ref], "statement": "s", "acceptance": ["a"], "verification": "test"}
            self.assertEqual(self.spec(requirements=[req], **change)["status"], "READY", ref)
        req = {"id": "REQ-1", "spec_refs": ["R99"], "statement": "s", "acceptance": ["a"], "verification": "test"}
        check = self.spec(requirements=[req], **change)
        self.assertEqual(check["status"], "STOP")
        self.assertIn("names unknown specification IDs: R99", " ".join(check["problems"]))

    def test_without_spec_files_the_spec_file_is_read_as_before(self):
        out = self.start()
        self.assertEqual(out["spec_files"], ["SPEC.md"])
        self.assertEqual(self.gates.context()["spec_ids"], ["R1", "R10"])

    def test_without_spec_files_a_custom_spec_file_is_read(self):
        self.write("docs/REQS.md", "# Requirements\n\nR42 Keep the channel names.\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "requirements")
        out = self.start(spec_file="docs/REQS.md")
        self.assertEqual(out["spec_files"], ["docs/REQS.md"])
        self.assertEqual(self.gates.context()["spec_ids"], ["R42"])

    def test_stop_names_the_overlapping_pair(self):
        self.start()
        check = self.spec(affected_paths=["src/*/backup.py", "src/*tests.py"])
        self.assertEqual(check["status"], "STOP")
        problems = " ".join(check["problems"])
        self.assertIn("src/*/backup.py overlaps src/write/**", problems)
        self.assertNotIn("src/*tests.py", problems)

    def test_protected_paths_stop(self):
        self.start()
        self.assertEqual(self.spec(affected_paths=["src/gate.py"])["status"], "STOP")

    def test_owner_text_at_approval_becomes_part_of_the_approved_specification(self):
        self.start()
        check = self.spec(decisions=["Width 8 or 16?"])
        self.assertTrue(check["approval_required"])
        leaked = self.gates.approve({"decision": {"decision": "approve", "text": "16, see /Users/x/notes"}})
        self.assertEqual((leaked["status"], leaked["specify"]), ("REWORK", True))  # the owner is asked again
        self.assertIn("leak filter (path)", leaked["reason"])
        self.assertIn("unchanged", json.loads(leaked["brief"])["keep"])
        self.assertNotIn("/Users/x", leaked["brief"])
        self.assertFalse((self.gates.artifacts / "approved-spec.json").exists())
        again = self.spec(decisions=["Width 8 or 16?"])  # the same specification, checked again in round 2
        self.assertIn("Your last text was not used: the leak filter withheld it (path)", again["review"])
        self.assertNotIn("/Users/x", again["review"])
        self.assertEqual(self.gates.approve({"decision": {"decision": "approve", "text": " Use 16. "}})["status"], "PASS")
        approved = self.gates.approved()  # the digest covers the owner's text
        self.assertEqual(approved["owner_decision"], "Use 16.")
        self.assertEqual(approved["decisions"], ["Width 8 or 16?"])

    def owner_text_is_never_cut(self, **fields):
        """A cut answer reads as a complete one. Too long: the owner is asked again, and the review says why."""
        longest = ("Use width 16. " * rcf.OWNER_TEXT_MAX)[:rcf.OWNER_TEXT_MAX - 4] + "end."
        self.start()
        self.spec(**fields)
        refused = self.gates.approve({"decision": {"decision": "approve", "text": longest + "!"}})
        self.assertEqual(refused["status"], "REWORK")
        self.assertIn("longer than " + str(rcf.OWNER_TEXT_MAX), refused["reason"])
        brief = json.loads(refused["brief"])
        self.assertIn("unchanged", brief["keep"])
        self.assertNotIn("Use width 16", refused["brief"])  # nothing of the long text reaches the agent
        again = self.spec(**fields)
        self.assertTrue(again["owner"])
        self.assertIn("Your last text was not used: it has " + str(rcf.OWNER_TEXT_MAX + 1) + " characters",
                      again["review"])
        return longest, self.gates.approve({"decision": {"decision": "approve", "text": longest}})

    def test_owner_approval_text_is_never_cut(self):
        longest, kept = self.owner_text_is_never_cut(decisions=["Width 8 or 16?"])
        self.assertEqual(kept["status"], "PASS")
        self.assertEqual(self.gates.approved()["owner_decision"], longest)  # whole, not cut

    def test_owner_answers_are_never_cut(self):
        longest, kept = self.owner_text_is_never_cut(status="QUESTIONS", questions=["8 or 16 bits?"])
        self.assertEqual(kept["status"], "REWORK")
        self.assertEqual(json.loads(kept["brief"])["owner_answers"], longest)
        self.assertNotIn("not used", self.spec()["review"])  # the notice is gone once an answer was used

    def test_approval_without_text_adds_no_owner_decision(self):
        self.start()
        check = self.spec(decisions=["Width 8 or 16?"])
        self.gates.approve({"check": check, "decision": {"decision": "approve", "text": ""}})
        self.assertNotIn("owner_decision", self.gates.approved())
        self.assertNotIn("owner_answers", self.gates.approved())
        self.start()
        self.gates.approve({"check": self.spec(), "decision": None})
        self.assertNotIn("owner_decision", self.gates.approved())
        self.assertNotIn("owner_answers", self.gates.approved())

    def test_a_rejection_text_stays_in_the_approved_specification(self):
        self.start()
        self.spec(decisions=["Width 8 or 16?"])
        self.assertEqual(self.gates.approve({"decision": {"decision": "reject", "text": "Cover width 0"}})["status"], "REWORK")
        self.spec(decisions=["Width 8 or 16?"])
        self.assertEqual(self.gates.approve({"decision": {"decision": "approve", "text": ""}})["status"], "PASS")
        approved = self.gates.approved()
        self.assertEqual(approved["owner_answers"], ["Cover width 0"])
        self.assertNotIn("owner_decision", approved)

    def test_answers_and_approval_text_are_both_kept_in_order(self):
        self.start()
        self.spec(status="QUESTIONS", questions=["8 or 16 bits?"])
        self.gates.approve({"decision": {"decision": "approve", "text": "16 bits"}})
        self.spec(decisions=["Signed?"])
        self.gates.approve({"decision": {"decision": "reject", "text": "Unsigned"}})
        self.spec(decisions=["Signed?"])
        self.assertEqual(self.gates.approve({"decision": {"decision": "approve", "text": "Use 16."}})["status"], "PASS")
        approved = self.gates.approved()
        self.assertEqual((approved["owner_answers"], approved["owner_decision"]), (["16 bits", "Unsigned"], "Use 16."))

    def test_a_withheld_answer_text_refuses_the_approval_and_is_not_used(self):
        self.start()
        self.spec(status="QUESTIONS", questions=["Where?"])
        self.gates.approve({"decision": {"decision": "approve", "text": "see /Users/x/notes"}})
        self.spec(decisions=["Width 8 or 16?"])
        refused = self.gates.approve({"decision": {"decision": "approve", "text": "Use 16."}})
        self.assertEqual((refused["status"], refused["specify"]), ("REWORK", True))
        self.assertIn("leak filter (path)", refused["reason"])
        self.assertNotIn("/Users/x", refused["brief"])
        self.assertFalse((self.gates.artifacts / "approved-spec.json").exists())
        self.spec(decisions=["Width 8 or 16?"])
        self.assertEqual(self.gates.approve({"decision": {"decision": "approve", "text": "Use 16."}})["status"], "PASS")
        self.assertNotIn("owner_answers", self.gates.approved())  # the withheld text was dropped

    def test_a_gate_approved_specification_keeps_the_owner_answers(self):
        self.start()
        self.spec(status="QUESTIONS", questions=["8 or 16 bits?"])
        self.gates.approve({"decision": {"decision": "approve", "text": "16 bits"}})
        self.spec()
        self.assertEqual(self.gates.approve({"decision": None})["status"], "PASS")
        self.assertEqual(self.gates.approved()["owner_answers"], ["16 bits"])

    def test_a_withheld_answer_stops_a_gate_approval_instead_of_dropping_it(self):
        self.start()
        self.spec(status="QUESTIONS", questions=["Where?"])
        self.gates.approve({"decision": {"decision": "approve", "text": "see /Users/x/notes"}})
        self.spec()
        stopped = self.gates.approve({"decision": None})
        self.assertEqual(stopped["status"], "STOPPED")
        self.assertIn("leak filter (path)", stopped["reason"])
        self.assertNotIn("/Users/x", stopped["reason"])
        self.assertFalse((self.gates.artifacts / "approved-spec.json").exists())

    def test_the_first_iteration_opens_round_1(self):
        self.start()
        first = self.gates.approve({"decision": ""})
        self.assertEqual((first["status"], first["specify"], first["round"]), ("SPECIFY", True, 1))
        self.assertEqual(rcf.SPEC_REWORKS, 3)

    def test_gate_problems_go_back_to_the_specification_without_the_owner(self):
        self.start()
        self.gates.approve({"decision": ""})
        bad = {"id": "REQ-1", "spec_refs": ["R99"], "statement": "s", "acceptance": ["a"], "verification": "test"}
        for number in (1, 2, 3):
            check = self.spec(requirements=[bad])
            self.assertEqual((check["status"], check["owner"]), ("STOP", False))
            decided = self.gates.approve({"decision": ""})
            self.assertEqual((decided["status"], decided["round"]), ("REWORK", number + 1))
            brief = json.loads(decided["brief"])
            self.assertIn("unknown specification IDs: R99", " ".join(brief["problems"]))
            self.assertTrue(brief["previous_specification"].endswith("spec.json"))
        last = self.spec(requirements=[bad])  # round 4 is the last: the owner sees the stop
        self.assertTrue(last["owner"])
        stopped = self.gates.approve({"decision": {"decision": "approve", "text": ""}})
        self.assertEqual((stopped["status"], stopped["specify"]), ("STOPPED", False))
        self.assertEqual(self.gates.spec_result({})["status"], "STOPPED")

    def test_an_older_answer_does_not_count_for_a_round_without_the_owner(self):
        self.start()
        self.spec(status="QUESTIONS", questions=["8 or 16 bits?"])
        self.assertEqual(self.gates.approve({"decision": {"decision": "approve", "text": "16 bits"}})["status"], "REWORK")
        bad = {"id": "REQ-1", "spec_refs": ["R99"], "statement": "s", "acceptance": ["a"], "verification": "test"}
        self.assertFalse(self.spec(requirements=[bad])["owner"])
        # the wait was skipped; even if the iteration-1 answer came through again, the gate problems are reworked
        stale = self.gates.approve({"decision": {"decision": "approve", "text": "16 bits"}})
        self.assertEqual(stale["status"], "REWORK")
        self.assertEqual(json.loads(stale["brief"])["owner_answers"], "")
        self.assertIn("unknown specification IDs: R99", " ".join(json.loads(stale["brief"])["problems"]))

    def test_the_owner_answers_questions_and_the_specification_is_reworked(self):
        self.start()
        check = self.spec(status="QUESTIONS", questions=["8 or 16 bits?"])
        self.assertEqual((check["status"], check["owner"]), ("STOP", True))
        answered = self.gates.approve({"decision": json.dumps({"decision": "approve", "text": "16 bits"})})
        self.assertEqual(answered["status"], "REWORK")
        brief = json.loads(answered["brief"])
        self.assertEqual((brief["questions"], brief["owner_answers"]), (["8 or 16 bits?"], "16 bits"))
        self.spec(status="QUESTIONS", questions=["Signed?"])
        self.assertEqual(self.gates.approve({"decision": {"decision": "reject", "text": ""}})["status"], "STOPPED")

    def test_the_owner_asks_for_changes_or_rejects(self):
        self.start()
        self.spec(decisions=["Width 8 or 16?"])
        feedback = self.gates.approve({"decision": {"decision": "reject", "text": "Also cover width 0"}})
        self.assertEqual((feedback["status"], json.loads(feedback["brief"])["owner_feedback"]), ("REWORK", "Also cover width 0"))
        self.spec(decisions=["Width 8 or 16?"])
        rejected = self.gates.approve({"decision": {"decision": "reject", "text": ""}})
        self.assertEqual((rejected["status"], rejected["specify"]), ("REJECTED", False))
        stopped = self.gates.spec_result({})
        self.assertEqual(stopped["status"], "REJECTED")
        # The run is cancelled here and never reaches result: spec-result records the run.
        self.assertEqual(([m["name"] for m in stopped["metrics"]], stopped["metric_dimensions"]),
                         (["rcf.deliver_runs", "rcf.runs"], [{}, {"workflow": "rcf-deliver", "outcome": "rcf-deliver/rejected"}]))

    def test_a_resumed_decision_returns_the_same_result(self):
        self.start()
        self.spec(decisions=["Width 8 or 16?"])
        first = self.gates.approve({"decision": {"decision": "reject", "text": "Also cover width 0"}})
        again = self.gates.approve({"decision": {"decision": "reject", "text": "Also cover width 0"}})
        self.assertEqual(first, again)
        self.assertEqual(self.gates.state.get()[1]["spec_round"], 2)

    def test_spec_result_routes_an_approved_specification(self):
        self.approved()
        self.assertEqual(self.gates.spec_result({}), {"status": "PASS", "reason": "Approved by gate"})
        again = self.gates.approve({"decision": ""})  # the loop's next iteration only decides: PASS again
        self.assertEqual(set(again), {"status", "specify", "round", "brief", "reason"})
        self.assertEqual((again["status"], again["specify"]), ("PASS", False))

    def test_safety_change_needs_safety_requirements_owner_and_opus(self):
        self.start()
        self.assertEqual(self.spec(affected_paths=["src/write/backup.py"])["status"], "STOP")
        reqs = [{"id": "REQ-1", "spec_refs": ["R10"], "statement": "s", "acceptance": ["a"], "verification": "test"}]
        check = self.spec(affected_paths=["src/write/backup.py"], requirements=reqs)
        self.assertEqual((check["status"], check["approval_required"], check["safety"]), ("READY", True, True))
        self.assertEqual(self.gates.approve({"decision": {"decision": "reject"}})["status"], "REJECTED")
        self.start()  # another run: a different specification
        self.spec(affected_paths=["src/write/backup.py"], requirements=reqs, title="Backup width")
        self.assertEqual(self.gates.approve({"decision": {"decision": "approve"}})["status"], "PASS")
        self.assertEqual(self.gates.state.get()[1]["model"], "sonnet")
        self.assertTrue(self.gates.approved()["safety"])  # only the safety-path part runs on opus

    def sized(self, requirements=1, paths=1, **overrides):
        reqs = [{"id": "REQ-%d" % i, "spec_refs": ["R1"], "statement": "s", "acceptance": ["a"], "verification": "test"}
                for i in range(1, requirements + 1)]
        return self.spec(requirements=reqs, affected_paths=["src/part%d.py" % i for i in range(paths)], **overrides)

    def test_large_order_needs_the_owner_and_says_its_size(self):
        """Issue #33, defaults from #82: more than 15 requirements or more than 40 affected paths."""
        self.start()
        for requirements, paths, reason in ((15, 40, None), (16, 40, "16 requirements (more than 15)"),
                                            (15, 41, "41 affected paths (more than 40)")):
            check = self.sized(requirements, paths)
            self.assertEqual((check["status"], check["approval_required"]), ("READY", reason is not None), (requirements, paths))
            self.assertEqual(check["reasons"], ["The order is large: " + reason] if reason else [])
            if reason:
                self.assertIn("The order is large: " + reason, check["review"])
        check = self.sized(16, 41)
        self.assertEqual(check["reasons"], ["The order is large: 16 requirements (more than 15), 41 affected paths (more than 40)"])
        self.assertEqual(self.gates.approve({"check": check})["status"], "REJECTED")  # no owner decision
        # A decided specification round keeps its decision (resume cache): approve another specification.
        self.start()
        self.sized(16, 41, title="Large order, approved")
        self.assertEqual(self.gates.approve({"decision": {"decision": "approve"}})["status"], "PASS")

    def test_order_size_thresholds_come_from_the_policy(self):
        self.start(approve_over_requirements=2, approve_over_affected_paths=3)
        self.assertFalse(self.sized(2, 3)["approval_required"])
        self.assertEqual(self.sized(3, 3)["reasons"], ["The order is large: 3 requirements (more than 2)"])
        self.assertEqual(self.sized(2, 4)["reasons"], ["The order is large: 4 affected paths (more than 3)"])

    def test_order_size_thresholds_are_validated(self):
        for key, top in (("approve_over_requirements", 20), ("approve_over_affected_paths", 200)):
            for bad in (-1, top + 1, "8", 1.5, True):
                with self.subTest(key=key, bad=bad), self.assertRaisesRegex(ValueError, key):
                    rcf.validate_policy(policy(**{key: bad}))
            for good in (0, 1, top):
                rcf.validate_policy(policy(**{key: good}))

    def test_bad_commit_message_and_verification_stop(self):
        self.start()
        self.assertEqual(self.spec(commit_message="did stuff")["status"], "STOP")
        req = {"id": "REQ-1", "spec_refs": ["R1"], "statement": "s", "acceptance": ["a"], "verification": "check:nope"}
        self.assertEqual(self.spec(requirements=[req])["status"], "STOP")


class RulingsTests(Repo):
    def test_a_rulings_file_leaves_the_specification_gate_unchanged(self):
        """Issue #193: the rulings only inform the specification agent; decisions still go to the owner."""
        self.start(rulings_file="docs/rulings.md", protected_paths=policy()["protected_paths"] + ["docs/rulings.md"])
        plain = self.spec()
        self.assertEqual((plain["status"], plain["approval_required"], plain["owner"]), ("READY", False, False))
        decided = self.spec(decisions=["Width 8 or 16?"])
        self.assertEqual((decided["status"], decided["approval_required"], decided["owner"]), ("READY", True, True))


class CoChangeTests(Repo):
    """Issue #186: the specification missed files that change together with the listed ones."""

    def history(self):
        for n in range(5):  # the version file changes with every change of the channels; so does a file removed later
            self.write("src/channels.py", "def width():\n    return %d\n" % (5 + n))
            self.write("docs/version.txt", str(n))
            self.write("old.txt", str(n))
            self.git("add", "-A")
            self.git("commit", "-q", "-m", "change %d" % n)
        self.git("rm", "-q", "old.txt")
        self.git("commit", "-q", "-m", "drop old")
        for n in range(301):  # a bulk commit counts for nothing
            self.write("bulk/f%d.txt" % n, "x")
        self.write("src/channels.py", "def width():\n    return 10\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "bulk")

    def test_co_changes_lists_the_files_that_usually_change_with_the_paths(self):
        self.history()
        self.start()
        found = self.gates.co_changes({"paths": ["src/channels.py"]})["companions"]
        self.assertEqual(found, [{"path": "docs/version.txt", "with": "src/channels.py", "together": 5, "of": 6}])
        self.assertEqual(self.gates.co_changes({"paths": ["src/*.py"]})["companions"][0]["with"], "src/*.py")
        self.assertEqual(self.gates.co_changes({"paths": ["src/channels.py", "docs/*"]})["companions"], [])

    def test_co_changes_refuses_anything_but_a_list_of_paths(self):
        self.start()
        for bad in (None, [], "src/channels.py", [""], [1]):
            with self.subTest(paths=bad), self.assertRaisesRegex(ValueError, "paths must be"):
                self.gates.co_changes({"paths": bad})

    def test_the_owner_review_names_the_companions_that_are_still_missing(self):
        self.history()
        self.start()
        detail = self.gates.artifacts / "00-specification.md"
        check = self.spec()
        self.assertIn("Often changed together with the affected paths, but not listed: docs/version.txt "
                      "(5 of 6 commits with src/channels.py)", detail.read_text())
        self.assertEqual(check["status"], "READY")  # information only
        self.spec(affected_paths=["src/channels.py", "docs/version.txt"])
        self.assertNotIn("Often changed", detail.read_text())


class OpenSpecChangeTests(Repo):
    """Issue #437: a project with openspec/ names its OpenSpec change directory in the specification. Init records the
    base tree's facts once (openspec_changes); the specification gate checks change_dir against them."""
    NEW = "openspec/changes/7-add-tone/"

    def project(self, changes=(), issue=7, config=True, links=()):
        self.write("openspec/specs/alpha/spec.md", "# Alpha\n\n### Requirement: R5.1 Read the channel list\n")
        if config:
            self.write("openspec/config.yaml", "schema: spec-driven\n")
        for name in changes:
            self.write("openspec/changes/" + name + "/proposal.md", "# Proposal\n")
        self.write("openspec/changes/archive/2026-01-01-1-old/proposal.md", "# Done\n")
        for name in links:
            (self.repo / "openspec/changes" / name).symlink_to(self.root)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "openspec")
        pol = policy(spec_files=["openspec/specs/*/spec.md"], requirement_pattern=r"R\d+(?:\.\d+)?")
        self.write(".archon/radio-cps-factory.json", json.dumps(pol))
        self.git("commit", "-q", "--allow-empty", "-am", "policy")
        pre = {"ready": True, "policy": rcf.validate_policy(pol), "policy_digest": "d", "pack_digest": "p",
               "identity_public": self.gates.identity()}
        return self.gates.init({"preflight": pre, "issue": "" if issue is None else str(issue)})

    def change(self, change_dir=NEW, affected=None, **overrides):
        reqs = [{"id": "REQ-1", "spec_refs": ["R5.1"], "statement": "s", "acceptance": ["a"], "verification": "test"},
                {"id": "REQ-2", "spec_refs": ["new"], "statement": "t", "acceptance": ["b"], "verification": "test"}]
        paths = affected if affected is not None else ["src/channels.py", *([change_dir + "**"] if change_dir else [])]
        return self.spec(requirements=reqs, affected_paths=paths, **({"change_dir": change_dir} if change_dir else {}),
                         **overrides)

    def refused(self, problem, **kwargs):
        check = self.change(**kwargs)
        self.assertEqual((check["status"], check["problems"]), ("STOP", [problem]))

    def test_the_facts_of_the_base_tree(self):
        self.assertEqual(rcf.openspec_changes(self.repo, 7),
                         {"present": False, "config": "", "active": [], "mine": [], "issue": 7})
        out = self.project(["7-old", "8-other"], links=["7-link"])
        facts = {"present": True, "config": "openspec/config.yaml", "active": ["7-old", "8-other"], "mine": ["7-old"],
                 "issue": 7}
        self.assertEqual((out["openspec"], self.gates.context()["openspec"]), (facts, facts))
        self.assertEqual(rcf.openspec_changes(self.repo, None)["mine"], [])
        self.assertEqual(rcf.openspec_changes(self.repo, 70)["mine"], [])

    def test_a_tracked_tree_without_config_has_no_config(self):
        self.assertEqual(self.project(config=False)["openspec"]["config"], "")

    def test_a_new_change_is_named_listed_and_recorded(self):
        self.project()
        check = self.change()
        self.assertEqual(check["status"], "READY", check)
        spec = self.gates.read("spec.json")
        self.assertEqual(spec["change_dir"], self.NEW)
        self.assertIn(self.NEW + "**", spec["affected_paths"])
        self.assertEqual([r["spec_refs"] for r in spec["requirements"]], [["R5.1"], ["new"]])
        self.assertIn("OpenSpec change: " + self.NEW + " (new)", (self.gates.artifacts / "00-specification.md").read_text())
        report = {**self.gates.read("spec.json"), "status": "READY", "questions": []}
        self.assertIn("OpenSpec change: " + self.NEW + " (new); the run archives it",
                      self.gates.spec_check({"report": report})["ask"]["extras"])

    def test_a_missing_change_dir_is_refused(self):
        self.project()
        self.refused("change_dir must name the OpenSpec change directory, openspec/changes/<issue>-<slug>/",
                     change_dir=None, affected=["src/channels.py"])

    def test_a_change_dir_outside_openspec_changes_is_refused(self):
        self.project()
        rule = ("change_dir must be openspec/changes/<name>/ with the name 7-<slug>, at most 64 characters of lowercase "
                "letters, digits and hyphens")
        for bad in ("openspec/specs/x/", "../x/", "openspec/changes/../x/", "/abs/", "openspec/changes/archive/",
                    "openspec/changes/add-tone/", "openspec/changes/8-add-tone/", "openspec/changes/7-add-tone",
                    "openspec/changes/7-Add-Tone/", "openspec/changes/7-" + "add-" * 16 + "x/"):
            with self.subTest(bad):
                self.refused(rule, change_dir=bad)

    def test_a_change_dir_missing_from_affected_paths_is_refused(self):
        self.project()
        for affected in (["src/channels.py"], ["src/channels.py", self.NEW + "proposal.md"], ["openspec/**"]):
            with self.subTest(affected):
                self.refused("affected_paths must list " + self.NEW + "**", affected=affected)

    def test_a_second_change_of_the_issue_is_refused_and_the_active_one_continued(self):
        self.project(["7-old", "8-other"])
        self.refused("The branch already has the active change openspec/changes/7-old/ of this issue: continue it, "
                     "do not open a second one")
        check = self.change(change_dir="openspec/changes/7-old/")
        self.assertEqual(check["status"], "READY", check)
        self.assertIn("OpenSpec change: openspec/changes/7-old/ (continued)",
                      (self.gates.artifacts / "00-specification.md").read_text())

    def test_two_active_changes_of_the_issue_are_refused(self):
        self.project(["7-old", "7-older"])
        self.refused("The branch has 2 active changes of issue #7 (7-old, 7-older); at most one may belong to the issue",
                     change_dir="openspec/changes/7-old/")

    def test_a_symlinked_change_dir_is_refused(self):
        self.project(links=["7-add-tone"])
        self.refused("change_dir " + self.NEW + " is a symlink or leads outside openspec/changes/")

    def test_a_run_without_an_issue_uses_a_slug(self):
        self.assertIsNone(self.project(["7-old"], issue=None)["openspec"]["issue"])
        check = self.change(change_dir="openspec/changes/add-tone/")
        self.assertEqual(check["status"], "READY", check)

    def test_a_leaking_change_dir_is_refused_with_its_field(self):
        self.project()
        bad = "openspec/changes/7-secretvendortool/"
        self.refused("change_dir fails the outbound leak filter (deny_term). Publish would refuse it: write it without "
                     "that content", change_dir=bad)

    def test_a_project_without_openspec_refuses_change_dir_and_is_unchanged_without_it(self):
        self.start()
        self.assertEqual(self.gates.context()["openspec"]["present"], False)
        check = self.spec(change_dir=self.NEW, affected_paths=["src/channels.py", self.NEW + "**"])
        self.assertEqual((check["status"], check["problems"]), ("STOP", ["change_dir is only for a project with openspec/"]))
        check = self.spec()
        self.assertEqual(check["status"], "READY", check)
        self.assertNotIn("change_dir", self.gates.read("spec.json"))
        self.assertNotIn("OpenSpec", (self.gates.artifacts / "00-specification.md").read_text())


class OpenSpecRoundTests(Repo):
    """Issue #438: in a project with openspec/ every round's checkpoint holds the OpenSpec rules as the check entry
    @openspec, made by the gate at the commit: no active change is left, and every declared change of behaviour
    changes its spec file. The checkpoint record keeps what the PR body says about the change."""
    CHANGE = "openspec/changes/7-add-tone/"
    ALPHA = "openspec/specs/alpha/spec.md"
    ARCHIVED = "openspec/changes/archive/2026-12-14-7-add-tone/"

    def approve(self, spec_change=True, new=False, changes=("8-other",), parent=None, earlier=None, ref="R5.1",
                change=CHANGE):
        """Init and an approved specification. parent: the ALPHA text of a local commit that the target lacks, as in
        a stacked run. earlier: an earlier run's commit that rewords R5.1, adds R5.2 and archives the change, on a
        local-only branch that this run carries ("carried") or on this run's branch with an open PR ("continued")."""
        self.write(self.ALPHA, "# Alpha\n\n### Requirement: R5.1 Read the channel list\n")
        for name in changes:
            self.write("openspec/changes/" + name + "/proposal.md", "# Proposal\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "openspec")
        pol = policy(spec_files=["openspec/specs/*/spec.md"], requirement_pattern=r"R\d+(?:\.\d+)?")
        self.write(".archon/radio-cps-factory.json", json.dumps(pol))
        self.git("commit", "-q", "-am", "policy")
        self.git("push", "-q", "origin", "HEAD:main")  # the target already has the project's OpenSpec tree
        if parent:
            self.write(self.ALPHA, parent)
            self.git("commit", "-q", "-am", "stack parent")
        if earlier:
            run = self.git("rev-parse", "--abbrev-ref", "HEAD")
            if earlier == "carried":
                self.git("switch", "-q", "-c", "archon/task-earlier")
            self.write(self.ALPHA, "# Alpha\n\n### Requirement: R5.1 Eight wide\n\n### Requirement: R5.2 Tone\n")
            self.write(self.ARCHIVED + "proposal.md", "# Proposal\n")
            self.git("add", "-A")
            self.git("commit", "-q", "-m", "earlier run")
            self.git("switch", "-q", run)
        pre = {"ready": True, "policy": rcf.validate_policy(pol), "policy_digest": "d", "pack_digest": "p",
               "identity_public": self.gates.identity()}
        with patch.object(self.gates, "stack_parent", return_value={
                "status": "CONTINUES" if earlier == "continued" else "NONE", "branch": "main"}):
            self.gates.init({"preflight": pre, "issue": "7",
                             **({"target_ref": "refs/heads/archon/task-earlier"} if earlier == "carried" else {})})
        reqs = [{"id": "REQ-1", "spec_refs": [ref], "statement": "width is 8", "acceptance": ["width() == 8"],
                 "verification": "test", **({"spec_change": True} if spec_change else {})}]
        reqs += [{"id": "REQ-2", "spec_refs": ["new"], "statement": "t", "acceptance": ["b"], "verification": "test"}] if new else []
        check = self.spec(requirements=reqs, change_dir=change,
                          affected_paths=["src/channels.py", "openspec/specs/**", change + "**",
                                          "openspec/changes/archive/**"])
        self.assertEqual(check["status"], "READY", check)
        decision = {"decision": {"decision": "approve"}} if earlier == "carried" else {}  # it always asks the owner
        self.assertEqual(self.gates.approve({"check": check, **decision})["status"], "PASS")

    def round(self, files):
        """One round whose implementer writes files ({path: text}) and widens the channel; the checkpoint's result."""
        self.gates.round_start({})
        self.write("src/channels.py", "def width():\n    return 8\n")
        for name, text in files.items():
            self.write(name, text)
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        return point, self.gates.read("rounds/1/checkpoint.json")

    def line(self, record):
        """The OpenSpec line of the PR body, which must pass the filter that publish runs on the body."""
        self.gates.save("rounds/1/qa.json", {"coverage": {}, "tests": []})
        body = self.gates.pr_body(self.gates.approved(), {"commit": record["commit"], "round": 1}, "main")
        found = [x for x in body.splitlines() if x.startswith("**OpenSpec:** ")]
        self.assertEqual(len(found), 1, body)
        self.assertEqual(rcf.leakguard.scan_outbound({"body": found[0]}, self.gates.terms()), [])
        return found[0].removeprefix("**OpenSpec:** ")

    def entry(self, record):
        found = [c for c in record["checks"] if c["id"] == "@openspec"]
        self.assertEqual(len(found), 1, record["checks"])
        return found[0]

    def test_an_archived_change_with_updated_specs_passes_and_is_recorded(self):
        self.approve(new=True)
        point, record = self.round({
            self.ALPHA: "# Alpha\n\n### Requirement: R5.1 Read the channel list, eight wide\n",
            "openspec/specs/gamma/spec.md": "# Gamma\n\n### Requirement: R8.1 Tone\n",
            "openspec/changes/archive/2026-12-15-7-add-tone/proposal.md": "# Proposal\n"})
        self.assertEqual((self.entry(record)["exit_code"], point["failing"], point["qa"]), (0, [], True))
        self.assertEqual(record["openspec"], {"archived": ["2026-12-15-7-add-tone"], "added": ["R8.1"],
                                              "modified": ["R5.1"], "undeclared": []})
        self.assertEqual(self.line(record),
                         "archived openspec/changes/archive/2026-12-15-7-add-tone/; added R8.1; modified R5.1")

    def test_the_pr_line_names_a_spec_edit_that_no_requirement_declares(self):
        self.approve(spec_change=False)
        _, record = self.round({self.ALPHA: "# Alpha\n\n### Requirement: R5.1 Eight wide\n"})
        self.assertEqual(self.entry(record)["exit_code"], 0)
        self.assertEqual(self.line(record), "no archived change; changed spec files that no requirement declares: "
                         + self.ALPHA)

    def test_the_pr_line_says_when_a_declared_change_is_not_archived(self):
        self.approve()
        _, record = self.round({self.ALPHA: "# Alpha\n\n### Requirement: R5.1 Eight wide\n"})
        self.assertEqual(self.entry(record)["exit_code"], 0)
        self.assertEqual(self.line(record), "no archived change; modified R5.1")

    def test_an_active_change_left_fails_and_names_it(self):
        self.approve()
        point, record = self.round({self.ALPHA: "# Alpha\n\n### Requirement: R5.1 Eight wide\n",
                                    self.CHANGE + "proposal.md": "# Proposal\n"})
        self.assertEqual((point["failing"], point["qa"]), (["@openspec"], False))
        self.assertEqual(self.entry(record)["digest"],
                         ["error: OpenSpec change openspec/changes/7-add-tone/ is still active: archive it"])
        self.assertEqual(record["openspec"]["archived"], [])
        self.assertNotIn("8-other", json.dumps(record["checks"]))  # the target's own active change is not the run's

    def test_a_declared_change_without_its_spec_file_fails_and_names_the_requirement(self):
        self.approve()
        point, record = self.round({})
        self.assertEqual(point["failing"], ["@openspec"])
        self.assertEqual(self.entry(record)["digest"], ["error: REQ-1 changes R5.1 (" + self.ALPHA + "): the change does "
                                                        "not modify that spec file"])
        verdict = self.gates.verdict({"start": {"allowed": True}})
        self.assertFalse(verdict["ready"])
        brief = self.gates.round_start({})["brief"]
        brief = json.loads(brief) if isinstance(brief, str) else brief
        self.assertEqual([c["id"] for c in brief["previous"]["failing_checks"]], ["@openspec"])

    def test_new_behaviour_needs_a_new_requirement_id_in_a_changed_spec_file(self):
        self.approve(spec_change=False, new=True)
        _, record = self.round({self.ALPHA: "# Alpha\n\n### Requirement: R5.1 Eight wide\n"})
        self.assertEqual(self.entry(record)["digest"], ["error: REQ-2 is new behaviour: the change adds no requirement "
                                                        "ID to the spec files"])
        self.write(self.ALPHA, "# Alpha\n\n### Requirement: R5.1 Eight wide\n\n### Requirement: R5.2 Tone\n")
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.assertEqual(point["failing"], [])
        self.assertEqual(self.gates.read("rounds/1/checkpoint.json")["openspec"]["added"], ["R5.2"])

    def test_an_id_the_target_added_is_not_the_runs_own(self):
        """A sibling run's requirement ID that the round merged in with the target neither satisfies ["new"] nor is
        listed as added."""
        self.approve(spec_change=False, new=True)
        sibling = self.root / "sibling"
        subprocess.run(["git", "clone", "-q", str(self.root / "origin.git"), str(sibling)], check=True)
        (sibling / self.ALPHA).write_text("# Alpha\n\n### Requirement: R5.1 Read the channel list\n\n"
                                          "### Requirement: R5.3 Scan\n", encoding="utf-8")
        for args in (["-c", "user.name=Sibling", "-c", "user.email=sibling@example.invalid", "commit", "-qam", "R5.3"],
                     ["push", "-q", "origin", "HEAD:main"]):
            subprocess.run(["git", *args], cwd=sibling, check=True)
        _, record = self.round({self.ALPHA: "# Alpha\n\n### Requirement: R5.1 Eight wide\n\n### Requirement: R5.3 Scan\n"})
        self.assertIn("R5.3", (self.repo / self.ALPHA).read_text())  # the round merged the target
        self.assertEqual(self.entry(record)["digest"], ["error: REQ-2 is new behaviour: the change adds no requirement "
                                                        "ID to the spec files"])
        self.assertEqual(record["openspec"]["added"], [])

    def test_an_id_of_the_stack_parent_is_not_the_runs_own(self):
        """The target lacks the stack parent's ID, so only init's base knows it."""
        text = "# Alpha\n\n### Requirement: R5.1 %s\n\n### Requirement: R5.3 Scan\n"
        self.approve(spec_change=False, new=True, parent=text % "Read the channel list")
        _, record = self.round({self.ALPHA: text % "Eight wide"})
        self.assertEqual(self.entry(record)["digest"], ["error: REQ-2 is new behaviour: the change adds no requirement "
                                                        "ID to the spec files"])
        self.assertEqual(record["openspec"]["added"], [])

    def test_the_pr_line_names_what_an_earlier_run_left_in_the_pr(self):
        """The PR of a carried branch holds the earlier run's commits; this run changes only code."""
        self.approve(spec_change=False, earlier="carried")
        self.assertEqual(self.gates.context()["pr_base"]["carried"]["commits"], 1)
        _, record = self.round({})
        self.assertEqual(self.entry(record)["exit_code"], 0)
        self.assertEqual(self.line(record), "archived " + self.ARCHIVED + "; added R5.2; changed spec files that no "
                         "requirement declares: " + self.ALPHA)

    def test_the_pr_line_names_an_archive_of_another_name(self):
        """A new specification may pick another change_dir than the earlier run whose archive the PR holds."""
        self.approve(spec_change=False, earlier="carried", change="openspec/changes/7-fix-tone-width/")
        _, record = self.round({})
        self.assertEqual(self.line(record), "archived " + self.ARCHIVED + "; added R5.2; changed spec files that no "
                         "requirement declares: " + self.ALPHA)

    def test_the_pr_line_names_every_archive_of_the_pr(self):
        self.approve(new=True, earlier="carried", change="openspec/changes/7-tone-field/")
        own = "openspec/changes/archive/2026-12-15-7-tone-field/"
        _, record = self.round({own + "proposal.md": "# Proposal\n"})
        self.assertEqual(self.line(record), "archived " + self.ARCHIVED + ", " + own + "; added R5.2; modified R5.1")

    def test_an_edit_to_an_archive_of_the_target_is_not_an_archived_change(self):
        self.approve(spec_change=False, changes=("archive/2026-01-01-1-old",))
        _, record = self.round({"openspec/changes/archive/2026-01-01-1-old/proposal.md": "# Proposal, corrected\n"})
        self.assertEqual(record["openspec"]["archived"], [])

    def test_a_carried_spec_edit_satisfies_the_declared_changes(self):
        """reuse_spec brings the requirements along; their spec edits are in the earlier run's commits."""
        self.approve(new=True, earlier="carried")
        _, record = self.round({})
        self.assertEqual((self.entry(record)["exit_code"], self.entry(record)["digest"]), (0, []))
        self.assertEqual(self.line(record), "archived " + self.ARCHIVED + "; added R5.2; modified R5.1")

    def test_a_continued_pr_is_judged_as_a_whole(self):
        self.approve(new=True, earlier="continued")
        self.assertEqual(self.gates.context()["stack_parent"]["status"], "CONTINUES")
        _, record = self.round({})
        self.assertEqual((self.entry(record)["exit_code"], self.entry(record)["digest"]), (0, []))
        self.assertEqual(self.line(record), "archived " + self.ARCHIVED + "; added R5.2; modified R5.1")

    def test_a_requirement_may_change_an_id_that_the_earlier_run_added(self):
        """The specification gate knows R5.2 from init's tree; the target does not have it. For the PR it is added."""
        self.approve(earlier="carried", ref="R5.2")
        _, record = self.round({})
        self.assertEqual((self.entry(record)["exit_code"], self.entry(record)["digest"]), (0, []))
        self.assertEqual(self.line(record), "archived " + self.ARCHIVED + "; added R5.2")

    def test_a_continued_change_is_archived_when_no_requirement_declares_one(self):
        """The review, the gate and the PR line agree: an active change_dir is archived whatever is declared."""
        self.approve(spec_change=False, changes=("7-add-tone",))
        review = (self.gates.artifacts / "00-specification.md").read_text()
        self.assertIn("OpenSpec change: " + self.CHANGE + " (continued); the run archives it", review)
        self.assertNotIn("none is written", review)
        _, record = self.round({})
        self.assertEqual(self.entry(record)["digest"],
                         ["error: OpenSpec change openspec/changes/7-add-tone/ is still active: archive it"])
        shutil.move(self.repo / self.CHANGE, self.repo / "openspec/changes/archive/2026-12-15-7-add-tone")
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        record = self.gates.read("rounds/1/checkpoint.json")
        self.assertEqual(self.entry(record)["exit_code"], 0)
        self.assertEqual(self.line(record), "archived openspec/changes/archive/2026-12-15-7-add-tone/")

    def test_the_review_shows_the_declared_change(self):
        self.approve()
        review = (self.gates.artifacts / "00-specification.md").read_text()
        self.assertIn("| REQ-1 | R5.1 (changes spec) | test |", review)
        self.assertIn("OpenSpec change: " + self.CHANGE + " (new)", review)

    def test_the_review_says_when_no_change_is_written(self):
        self.approve(spec_change=False)
        review = (self.gates.artifacts / "00-specification.md").read_text()
        self.assertIn("| REQ-1 | R5.1 | test |", review)
        self.assertIn('OpenSpec change: none is written (no requirement has spec_change or ["new"])', review)
        self.assertNotIn("(new)", review)

    def test_no_new_behaviour_passes_without_an_openspec_change(self):
        self.approve(spec_change=False)
        point, record = self.round({})
        self.assertEqual((self.entry(record)["exit_code"], point["qa"]), (0, True))
        self.assertEqual(record["openspec"], {"archived": [], "added": [], "modified": [], "undeclared": []})
        self.assertEqual(self.line(record), "no OpenSpec change (no new behaviour)")

    def test_a_reused_checkpoint_makes_the_openspec_entry_again(self):
        self.approve(spec_change=False)
        self.round({})
        with patch.object(self.gates, "openspec_problems", return_value=(["REQ-1 invented"], {})):
            point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})  # nothing new: checks reused
        record = self.gates.read("rounds/1/checkpoint.json")
        self.assertEqual((record["reused_from"], point["failing"]), (1, ["@openspec"]))
        self.assertEqual(self.entry(record)["digest"], ["error: REQ-1 invented"])

    def test_a_checkpoint_without_the_openspec_entry_is_not_validated(self):
        self.approve(spec_change=False)
        self.round({})
        point = self.gates.read("rounds/1/checkpoint.json")
        qa = {"status": "PASS", "commit": self.gates.head(), "coverage": {"REQ-1": "PASS"}}
        self.assertTrue(self.gates.validated(point, qa))
        point["checks"] = [c for c in point["checks"] if c["id"] != "@openspec"]
        self.assertFalse(self.gates.validated(point, qa))

    def test_spec_change_is_checked_by_the_specification_gate(self):
        self.approve(spec_change=False)
        for value, problem in ((False, "REQ-1: spec_change must be true, or left out"),
                               ("yes", "REQ-1: spec_change must be true, or left out")):
            with self.subTest(value):
                req = {"id": "REQ-1", "spec_refs": ["R5.1"], "statement": "s", "acceptance": ["a"],
                       "verification": "test", "spec_change": value}
                check = self.spec(requirements=[req], change_dir=self.CHANGE, affected_paths=[self.CHANGE + "**"])
                self.assertEqual(check["problems"], [problem])
        req = {"id": "REQ-1", "spec_refs": ["new"], "statement": "s", "acceptance": ["a"], "verification": "test",
               "spec_change": True}
        check = self.spec(requirements=[req], change_dir=self.CHANGE, affected_paths=[self.CHANGE + "**"])
        self.assertEqual(check["problems"], ['REQ-1: spec_change is implied by ["new"]'])

    def test_a_project_without_openspec_has_no_openspec_rules(self):
        self.start()
        req = {"id": "REQ-1", "spec_refs": ["R1"], "statement": "s", "acceptance": ["a"], "verification": "test",
               "spec_change": True}
        self.assertEqual(self.spec(requirements=[req])["problems"], ["REQ-1: spec_change needs openspec/"])
        self.gates.approve({"check": self.spec()})
        _, record = self.round({})
        self.assertEqual([c["id"] for c in record["checks"]], ["unit", "conformance"])
        self.assertNotIn("openspec", record)


class ReuseSpecTests(Repo):
    """Issue #82 item 3: a continuation run reuses the approved specification of an earlier run of the project. The
    earlier run's state and artifacts come through Archon; here a stand-in command serves them from a directory."""
    CLI = ("import json, pathlib, sys\n"
           "base = pathlib.Path(sys.argv[0]).parent / 'earlier'\n"
           "a = sys.argv[1:]\n"
           "if a[:2] == ['state', 'get']:\n"
           "    f = base / (a[2].split('/')[-1] + '.state.json')\n"
           "    print(json.dumps({'revision': 1 if f.exists() else 0, 'value': json.loads(f.read_text()) if f.exists() else None}))\n"
           "elif a[:2] == ['workflow', 'artifacts']:\n"
           "    f = base / a[2] / a[3]\n"
           "    if not f.is_file():\n"
           "        print('Workflow run not found: ' + a[2], file=sys.stderr)\n"
           "        sys.exit(1)\n"
           "    sys.stdout.write(f.read_text())\n"
           "else:\n"
           "    sys.exit(2)\n")
    REF = "refs/heads/rcf-deliver-1"

    def setUp(self):
        super().setUp()
        (self.root / "earlier").mkdir()
        cli = self.root / "cli.py"
        cli.write_text(self.CLI, encoding="utf-8")
        env = patch.dict(os.environ, {"ARCHON_CLI_COMMAND": json.dumps([PY, str(cli)])})
        env.start()
        self.addCleanup(env.stop)

    def earlier_run(self, owner_text=None, decisions=None, extra=None, **overrides):
        """Run 'run1' to its approved specification and publish its state and artifacts to the stand-in command."""
        self.start(**overrides)
        check = self.spec(decisions=decisions or [])
        self.assertEqual(check["status"], "READY", check)
        if check["approval_required"]:
            answer = json.dumps({"decision": "approve", "text": owner_text or ""})
            self.assertEqual(self.gates.approve({"decision": answer})["status"], "PASS")
        else:
            self.assertEqual(self.gates.approve({})["status"], "PASS")
        return self.publish_earlier("run1", extra)

    def publish_earlier(self, run_id, extra=None):
        approved = json.loads((self.gates.artifacts / "approved-spec.json").read_text())
        state = self.gates.state.value
        if extra:  # what a path approval of a later round adds to the approved specification
            approved = {**approved, **extra}
            state = {**state, "approved_spec_digest": rcf.sha(approved)}
        folder = self.root / "earlier" / run_id
        folder.mkdir(exist_ok=True)
        (folder / "approved-spec.json").write_text(json.dumps(approved, indent=2), encoding="utf-8")
        (self.root / "earlier" / (run_id + ".state.json")).write_text(json.dumps(state), encoding="utf-8")
        return approved

    def second(self, reuse="run1", target_ref=REF, **overrides):
        """The continuation run: a new Gates object with its own state and artifacts."""
        pol = policy(**overrides)
        self.write(".archon/radio-cps-factory.json", json.dumps(pol))
        self.git("commit", "-q", "--allow-empty", "-am", "policy two")
        gates = rcf.Gates(self.repo, self.root / "artifacts2", "run2", MemoryState())
        pre = {"ready": True, "policy": rcf.validate_policy(pol), "policy_digest": "d", "pack_digest": "p",
               "identity_public": gates.identity()}
        self.second_gates = gates
        data = {"preflight": pre, "target_ref": target_ref}
        if reuse is not None:
            data["reuse_spec"] = reuse
        return gates.init(data)

    def refused(self, why, reuse="run1", **kwargs):
        with self.assertRaisesRegex(ValueError, "reuse_spec " + reuse + " refused: .*" + why) as caught:
            self.second(reuse, **kwargs)
        self.assertIn("without reuse_spec", str(caught.exception))
        # Nothing was approved: the loop could never pass without the specification agent.
        self.assertIsNone(self.second_gates.state.value.get("approved_spec_digest"))
        self.assertFalse((self.second_gates.artifacts / "approved-spec.json").exists())

    def named_failing_run(self, approved_ids):
        """An earlier approved specification, and a continuation whose base fails the named check unit."""
        self.earlier_run(extra={"baseline_failing_allowed": approved_ids} if approved_ids else None)
        self.write("tests/test_base_fails.py", "import unittest\n\n\nclass F(unittest.TestCase):\n"
                   "    def test_fail(self):\n        self.fail('x')\n")
        self.git("add", "-A")
        self.second()
        self.second_gates.baselines = MemoryState()
        self.second_gates.update(intake={"issue": 7, "baseline_allowed": ["unit"]})

    def test_a_reused_approval_that_showed_the_failing_check_covers_it(self):
        self.named_failing_run(["unit"])
        self.assertEqual(self.second_gates.baseline({})["status"], "ALLOWED")

    def test_a_reused_approval_never_covers_a_failing_check_it_did_not_show(self):
        self.named_failing_run(None)
        with self.assertRaisesRegex(ValueError, "reuse_spec run1 was not approved .*unit"):
            self.second_gates.baseline({})
        self.assertNotIn("baseline", self.second_gates.state.value)

    def test_a_reused_specification_keeps_its_owner_answers(self):
        self.start()
        self.spec(decisions=["Width 8 or 16?"])
        self.gates.approve({"decision": {"decision": "reject", "text": "Cover width 0"}})
        self.spec(decisions=["Width 8 or 16?"])
        self.assertEqual(self.gates.approve({"decision": {"decision": "approve", "text": ""}})["status"], "PASS")
        earlier = self.publish_earlier("run1")
        self.second()
        self.assertEqual(self.second_gates.approved(), earlier)
        self.assertEqual(self.second_gates.approved()["owner_answers"], ["Cover width 0"])

    def test_a_reused_specification_whose_owner_answer_leaks_is_refused(self):
        self.start()
        self.spec(decisions=["Width 8 or 16?"])
        self.gates.approve({"decision": {"decision": "reject", "text": "Cover width 0"}})
        self.spec(decisions=["Width 8 or 16?"])
        self.gates.approve({"decision": {"decision": "approve", "text": ""}})
        self.publish_earlier("run1", extra={"owner_answers": ["see /Users/x/notes"]})
        with self.assertRaisesRegex(ValueError, "leak filter"):
            self.second()

    def test_reuse_keeps_the_specification_trailers(self):
        """Issue #187: the trailers are part of the approved specification."""
        rule = [{"key": "Kit-Port", "pattern": "not-needed: .+"}]
        self.start(commit_trailers=rule)
        check = self.spec(trailers=[{"key": "Kit-Port", "value": "not-needed: tooling"}])
        self.assertEqual(check["status"], "READY", check)
        self.assertEqual(self.gates.approve({})["status"], "PASS")
        earlier = self.publish_earlier("run1")
        self.second(commit_trailers=rule)
        self.assertEqual(self.second_gates.approved()["trailers"], [{"key": "Kit-Port", "value": "not-needed: tooling"}])
        self.assertEqual(self.second_gates.approved(), earlier)

    def test_reuse_keeps_the_openspec_change_dir(self):
        """Issue #437: the change directory is part of the approved specification; a continuation reuses it."""
        self.write("openspec/specs/alpha/spec.md", "# Alpha\n\nR1 Read channels.\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "openspec")
        self.start()
        change = "openspec/changes/add-tone/"
        check = self.spec(change_dir=change, affected_paths=["src/channels.py", change + "**"])
        self.assertEqual(check["status"], "READY", check)
        self.assertEqual(self.gates.approve({})["status"], "PASS")
        earlier = self.publish_earlier("run1")
        self.second()
        self.assertEqual(self.second_gates.approved(), earlier)
        self.assertEqual(self.second_gates.approved()["change_dir"], change)

    def test_reuse_skips_the_specification_agent_and_keeps_the_owner_approval(self):
        earlier = self.earlier_run(owner_text="Use 8.", decisions=["Width 8 or 16?"])
        self.assertEqual(earlier["owner_decision"], "Use 8.")
        self.second()
        gates = self.second_gates
        state = gates.state.value
        # spec-decide ends the loop in its first iteration: no specification node, no check, no owner wait.
        decided = gates.approve({})
        self.assertEqual((decided["status"], decided["specify"], decided["round"]), ("PASS", False, 1))
        self.assertEqual(conforms("spec-decide", decided), [])
        self.assertIn("run1", decided["reason"])
        self.assertEqual(gates.spec_result({})["status"], "PASS")
        self.assertEqual(gates.approved(), earlier)  # same specification, same digest, with the owner's text
        self.assertEqual(state["approved_spec_digest"], rcf.sha(earlier))
        self.assertEqual(state["approval"], {"by": "owner", "text": "Use 8.", "reused_from": "run1"})
        review = (gates.artifacts / "00-specification.md").read_text()
        self.assertIn("Reused the approved specification of run run1 (approved by owner)", review)
        # A second call, as after a resume, returns the same decision.
        self.assertEqual(gates.approve({}), decided)

    def test_reuse_keeps_path_approvals_and_gate_approval(self):
        earlier = self.earlier_run(extra=None)
        extra = {"affected_paths": [*earlier["affected_paths"], "src/extra.py"],
                 "path_approvals": [{"round": 1, "paths": ["src/extra.py"]}]}
        self.publish_earlier("run1", extra)
        self.second()
        approved = self.second_gates.approved()
        self.assertEqual(approved["path_approvals"], extra["path_approvals"])
        self.assertIn("src/extra.py", approved["affected_paths"])
        self.assertEqual(self.second_gates.state.value["approval"]["by"], "gate")

    def test_without_the_input_nothing_changes(self):
        self.earlier_run()
        self.second(reuse=None)
        state = self.second_gates.state.value
        self.assertNotIn("reuse", state)
        self.assertNotIn("spec_check", state)
        self.assertNotIn("approved_spec_digest", state)
        first = self.second_gates.approve({})
        self.assertEqual((first["status"], first["specify"], first["round"]), ("SPECIFY", True, 1))
        self.second(reuse="")  # the input's default is the empty string
        self.assertNotIn("reuse", self.second_gates.state.value)

    def test_digest_mismatch_stops_the_run(self):
        earlier = self.earlier_run()
        folder = self.root / "earlier" / "run1" / "approved-spec.json"
        folder.write_text(json.dumps({**earlier, "summary": "Changed after approval."}), encoding="utf-8")
        self.refused("does not match the approved_spec_digest")

    def test_missing_run_stops_the_run(self):
        self.earlier_run()
        self.refused("no state of a run with that ID", reuse="nope")

    def test_run_without_approved_specification_stops_the_run(self):
        self.earlier_run()
        state = json.loads((self.root / "earlier" / "run1.state.json").read_text())
        state.pop("approved_spec_digest")
        (self.root / "earlier" / "run1.state.json").write_text(json.dumps(state), encoding="utf-8")
        self.refused("never approved a specification")

    def test_missing_artifact_stops_the_run(self):
        self.earlier_run()
        (self.root / "earlier" / "run1" / "approved-spec.json").unlink()
        self.refused("Archon cannot read approved-spec.json")

    def test_run_of_another_project_has_no_state_here(self):
        self.earlier_run()
        # Archon state is per project: another project's run is a state document that does not exist here.
        (self.root / "earlier" / "run1.state.json").unlink()
        self.refused("no state of a run with that ID")

    def test_current_policy_refuses_a_protected_path(self):
        self.earlier_run()
        self.refused("protected paths", protected_paths=["src/gate.py", "conformance/oracle/**", "src/channels.py"])

    def test_current_policy_refuses_a_later_approved_protected_path(self):
        earlier = self.earlier_run()
        self.publish_earlier("run1", {"affected_paths": [*earlier["affected_paths"], "src/extra.py"],
                                      "path_approvals": [{"round": 1, "paths": ["src/extra.py"]}]})
        self.refused("approved later", protected_paths=["src/gate.py", "conformance/oracle/**", "src/extra.py"])

    def test_spec_ids_must_still_exist(self):
        self.earlier_run()
        self.write("SPEC.md", "# Spec\n\nR10 Never write without a backup.\n")
        self.git("commit", "-q", "-am", "R1 removed")
        self.refused("unknown specification IDs: R1")

    def test_new_safety_rule_refuses(self):
        self.earlier_run()
        self.refused("safety", safety_paths=["src/channels.py"], safety_requirements=["R10"])

    def test_a_reason_the_earlier_approval_did_not_cover_stops_the_run(self):
        self.earlier_run()  # approved by the gate: no reason for the owner then
        self.refused("does not cover: The order is large", approve_over_requirements=0)

    def test_the_reasons_the_owner_approved_stay_covered(self):
        self.earlier_run(owner_text="Fine.", decisions=["Width 8 or 16?"], approve_over_requirements=0)
        self.second(approve_over_requirements=0)
        self.assertEqual(self.second_gates.state.value["approval"]["by"], "owner")

    def test_reuse_without_a_branch_starts_from_the_target_branch(self):
        # The earlier run left no branch: the new run implements again from the target branch, with the approved spec.
        earlier = self.earlier_run()
        context = self.second(target_ref="")
        self.assertEqual((context["target_ref"], context["pr_base"]), (None, {"branch": "main", "carried": None}))
        decided = self.second_gates.approve({})
        self.assertEqual((decided["status"], decided["specify"]), ("PASS", False))
        self.assertEqual(self.second_gates.approved(), earlier)
        self.assertEqual(self.second_gates.state.value["approval"]["reused_from"], "run1")

    def test_reuse_needs_another_run(self):
        self.earlier_run()
        with self.assertRaisesRegex(ValueError, "not of this run"):
            self.second("run2")
        with self.assertRaisesRegex(ValueError, "not of this run"):
            self.second("../run1")


class RoundTests(Repo):
    def implement(self, width=8):
        self.write("src/channels.py", "def width():\n    return %d\n" % width)

    def qa_report(self, expected=8):
        self.write(".factory-qa/test_req1.py", "import sys\nsys.path.insert(0, '.')\nfrom src.channels import width\n"
                   "assert width() == %d, width()\n" % expected)
        return {"status": "PASS", "tests": [{"id": "t1", "argv": [PY, ".factory-qa/test_req1.py"], "requirement_ids": ["REQ-1"]}],
                "defects": []}

    def round(self, width=8, expected=8):
        start = self.gates.round_start({})
        self.implement(width)
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        if point["qa"]:
            self.gates.qa_prepare({})
            self.gates.qa({"report": self.qa_report(expected)})
        return start, point, self.gates.verdict({"start": start})

    def test_the_brief_carries_the_output_of_a_failing_qa_test(self):
        """Issue #133: the implementer got only the id of a failing QA test and cannot see QA's files."""
        self.approved()
        _, _, verdict = self.round(width=8, expected=9)
        self.assertFalse(verdict["ready"])
        brief = self.gates.round_start({})["brief"]
        brief = json.loads(brief) if isinstance(brief, str) else brief
        failure = brief["previous"]["qa_failures"][0]
        self.assertEqual((failure["id"], failure["requirement_ids"]), ("t1", ["REQ-1"]))
        self.assertIn("AssertionError: 8", failure["output"])

    def test_run_check_runs_a_policy_check_on_the_uncommitted_checkout(self):
        """Issue #124: the implementer runs a check outside its sandbox through the gate."""
        self.approved()
        self.gates.round_start({})
        self.write("tests/test_width.py", "import unittest\nfrom src.channels import width\n\n\n"
                   "class W(unittest.TestCase):\n    def test_width(self):\n        self.assertEqual(width(), 8)\n")
        self.implement(15)  # not committed; another length than 8, so Python does not reuse its cached bytecode
        failed = self.gates.run_check({"id": "unit"})
        self.assertNotEqual(failed["exit_code"], 0)
        self.assertTrue(failed["digest"])
        self.implement(8)
        passed = self.gates.run_check({"id": "unit"})
        self.assertEqual((passed["exit_code"], passed["digest"]), (0, []))
        logs = sorted(p.name for p in (self.gates.artifacts / "rounds/1/agent-checks").iterdir())
        self.assertEqual(logs, ["unit-1.log", "unit-2.log"])
        self.assertEqual(Path(passed["log"]).name, "unit-2.log")
        self.assertIn("src/channels.py", self.git("status", "--porcelain"))  # the gate commits nothing here

    def a_check_that_leaves_files(self):
        """A project test that writes a report into the checkout and changes a tracked file, as a failing browser
        test does with its screenshots."""
        self.write("tests/test_report.py", "import pathlib\nimport unittest\n\n\nclass R(unittest.TestCase):\n"
                   "    def test_report(self):\n        pathlib.Path('reports').mkdir(exist_ok=True)\n"
                   "        pathlib.Path('reports/shot.png').write_bytes(b'x')\n"
                   "        pathlib.Path('src/gate.py').write_text('ALLOWED = [1]\\n')\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "a test that leaves files")

    def test_the_checkpoint_removes_what_its_checks_left(self):
        """Issue #184: the next round committed the files a check wrote, outside the approved paths."""
        self.a_check_that_leaves_files()
        self.approved()
        _, point, verdict = self.round()
        self.assertTrue(verdict["ready"], verdict)
        self.assertEqual(self.gates.read("rounds/1/checkpoint.json")["cleaned"], ["reports/shot.png", "src/gate.py"])
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual((self.repo / "src/gate.py").read_text(encoding="utf-8"), "ALLOWED = []\n")

    def test_run_check_removes_what_the_check_left_and_keeps_the_implementers_work(self):
        self.a_check_that_leaves_files()
        self.approved()
        self.gates.round_start({})
        self.implement(8)
        result = self.gates.run_check({"id": "unit"})
        self.assertEqual(result["cleaned"], ["reports/shot.png", "src/gate.py"])
        self.assertEqual(self.git("status", "--porcelain"), "M src/channels.py")

    def test_run_check_runs_only_the_policy_checks(self):
        self.approved()
        self.gates.round_start({})
        for name in ("conformance", "", "../unit"):  # an oracle check, nothing, a path
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "the policy's checks are unit"):
                self.gates.run_check({"id": name})
        self.assertFalse((self.gates.artifacts / "rounds/1/agent-checks").exists())

    def test_ready_round_is_signed_and_published(self):
        self.approved()
        _, point, verdict = self.round()
        self.assertTrue(verdict["ready"], verdict)
        self.assertIn("G", self.git("log", "-1", "--format=%G?", "--", ) + self.git(
            "-c", "gpg.ssh.allowedSignersFile=" + str(self.keys / "allowed_signers"), "log", "-1", "--format=%G?"))
        self.assertEqual(self.git("log", "-1", "--format=%s"), "feat(channels): widen the field")
        self.assertFalse((self.repo / ".factory-qa").exists())
        result = self.gates.result({})
        self.assertEqual(result["status"], "READY")
        self.assertEqual({r["name"]: r["value"] for r in result["metrics"]},
                         {"rcf.deliver_runs": 1, "rcf.deliver_escalated": 0, "rcf.deliver_rounds": verdict["round"],
                          "rcf.runs": 1})
        self.assertEqual(result["metric_dimensions"][-1], {"workflow": "rcf-deliver", "outcome": "rcf-deliver/ready"})
        published = self.gates.publish({})
        self.assertEqual(published["status"], "PUSHED")
        self.assertEqual({r["name"]: r["value"] for r in published["metrics"]}, {"rcf.deliver_prs_opened": 0})
        self.assertNotIn("metrics", self.gates.read("publication.json"))
        self.assertIn("rcf-deliver-1", subprocess.run(["git", "branch", "--list"], cwd=self.root / "origin.git",
                                                      capture_output=True, text=True).stdout)

    def test_a_ready_verdict_on_a_changed_checkout_is_escalated_not_ready(self):
        """Issue #244: the ended comment posts this status; a stopped run must never read `result READY`."""
        self.approved()
        _, _, verdict = self.round()
        self.assertTrue(verdict["ready"], verdict)
        self.write("stray.txt", "x\n")
        result = self.gates.result({})
        self.assertEqual((result["ready"], result["status"]), (False, "ESCALATED"))
        self.assertEqual({r["name"]: r["value"] for r in result["metrics"]},
                         {"rcf.deliver_runs": 1, "rcf.deliver_escalated": 1, "rcf.runs": 1})

    def test_a_ready_verdict_without_a_round_does_not_raise(self):
        """Issue #369: result() reads the verdict's round with .get, as it reads every other field."""
        self.approved()
        _, _, verdict = self.round()
        self.assertTrue(verdict["ready"], verdict)
        state = self.gates.state.value
        del state["verdict"]["round"], state["round"]  # with no round anywhere, the bare read raised KeyError
        result = self.gates.result({})
        self.assertEqual(result["status"], "READY")
        self.assertTrue(result["detail"].startswith("Round 0: "), result["detail"])
        self.assertEqual({r["name"]: r["value"] for r in result["metrics"]}["rcf.deliver_rounds"], 0)

    def test_metric_records_hold_numbers_only(self):
        records = rcf.metric_records({name: 1 for name in rcf.METRICS})
        for record in records:
            self.assertEqual(set(record), {"name", "kind", "unit", "subject", "value"})
            self.assertIsNone(record["subject"])
        with self.assertRaises(KeyError):
            rcf.metric_records({"rcf.no_such_metric": 1})

    def test_metric_output_counts_the_run_by_workflow_and_outcome(self):
        """Issue #369: one dimensions entry per record, at the same position; the run record is last."""
        out = rcf.metric_output("rcf-bench", "DONE", {"rcf.deliver_runs": 1, "rcf.deliver_escalated": 0})
        self.assertEqual([r["name"] for r in out["metrics"]], ["rcf.deliver_runs", "rcf.deliver_escalated", "rcf.runs"])
        self.assertEqual(out["metric_dimensions"], [{}, {}, {"workflow": "rcf-bench", "outcome": "rcf-bench/done"}])
        self.assertEqual(rcf.metric_output("rcf-analyze", "OPEN", {})["metric_dimensions"],
                         [{"workflow": "rcf-analyze", "outcome": "rcf-analyze/open"}])
        for status in ("NOT A STATUS", "x" * 64):  # no dimension value: still counted, as other
            with self.subTest(status=status):
                self.assertEqual(rcf.metric_output("rcf-bench", status, {})["metric_dimensions"][-1],
                                 {"workflow": "rcf-bench", "outcome": "rcf-bench/other"})

    def remote_refs(self):
        return subprocess.run(["git", "for-each-ref", "--format=%(refname) %(objectname)"], cwd=self.root / "origin.git",
                              capture_output=True, text=True, check=True).stdout

    def unchanged_round(self, advance=False):
        """Issue #31: every requirement is verified by a check that already passes, so the implementer changes nothing."""
        self.start()
        req = {"id": "REQ-1", "spec_refs": ["R1"], "statement": "s", "acceptance": ["a"], "verification": "check:unit"}
        self.gates.approve({"check": self.spec(requirements=[req])})
        self.git("push", "-q", "origin", "HEAD:main")  # the fixture's policy commit is on the target, as in a real project
        if advance:
            self.advance_target()
        start = self.gates.round_start({})
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "Nothing to change."}})
        self.assertTrue(point["qa"], point)
        self.gates.qa_prepare({})
        self.assertEqual(self.gates.qa({"report": {"status": "PASS", "tests": [], "defects": []}})["status"], "PASS")
        return self.gates.verdict({"start": start})

    def test_candidate_without_a_commit_of_its_own_is_not_ready(self):
        verdict = self.unchanged_round()
        self.assertEqual((verdict["ready"], verdict["stop"]), (False, True))
        self.assertIn("no commit of its own", verdict["reason"])
        result = self.gates.result({})
        self.assertFalse(result["ready"])
        self.assertIn("no commit of its own", result["detail"])

    def test_merges_of_the_target_alone_do_not_make_a_candidate(self):
        verdict = self.unchanged_round(advance=True)  # round_start merges the target: one merge commit, nothing of the run's own
        self.assertEqual(len(self.git("log", "-1", "--format=%P").split()), 2)
        self.assertEqual((verdict["ready"], verdict["stop"]), (False, True))
        self.assertIn("no commit of its own", verdict["reason"])

    def test_work_inside_a_merge_commit_counts_as_work(self):
        """A conflict resolution that matches neither side lives only in the merge commit."""
        self.approved()
        head = self.git("rev-parse", "HEAD")
        self.git("switch", "-q", "-c", "side")
        self.implement(5)
        self.git("commit", "-qam", "side")
        target = self.git("rev-parse", "HEAD")
        self.git("switch", "-q", "rcf-deliver-1")
        self.assertEqual(self.gates.ahead(target), 0)  # HEAD has nothing the target lacks
        self.implement(9)
        self.git("add", "-A")
        tree = self.git("write-tree")
        merge = self.git("-c", "commit.gpgsign=false", "commit-tree", tree, "-p", head, "-p", target, "-m", "merge")
        self.git("reset", "-q", "--hard", merge)
        self.assertEqual(len(self.git("log", "-1", "--format=%P").split()), 2)
        self.assertEqual(self.gates.ahead(target), 1)

    def test_publish_refuses_an_unchanged_candidate_before_any_push(self):
        self.unchanged_round()
        before = self.remote_refs()
        for mode in ("push", "pull-request", "none"):
            state = self.gates.state.value
            state["context"]["policy"]["publication"] = mode
            state["verdict"] = {"ready": True, "commit": self.gates.head(), "round": 1}  # as if a verdict had passed it
            with self.assertRaisesRegex(ValueError, "no commit of its own.*nothing was pushed"):
                self.gates.publish({})
        self.assertEqual(self.remote_refs(), before)
        self.assertFalse((self.gates.artifacts / "publication.json").exists())

    def other_key(self, name="other"):
        key = self.root / name
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
        return key

    def force_ready(self):
        """As if a verdict had passed the current commit: publish must still refuse on its own evidence."""
        self.gates.state.value["verdict"] = {"ready": True, "commit": self.gates.head(), "round": self.gates.state.value["round"]}

    def test_unverifiable_commit_is_never_ready_or_published_even_after_a_second_checkpoint(self):
        """Issue #24: the allowed signers stop accepting the automation key after preflight."""
        self.approved()
        (self.keys / "allowed_signers").write_text("auto@localhost " + self.other_key().with_suffix(".pub").read_text())
        start = self.gates.round_start({})
        before = self.gates.head()
        self.implement()
        with self.assertRaisesRegex(ValueError, "does not verify against the allowed signers"):
            self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.assertNotEqual(self.gates.head(), before)  # the commit exists, but nothing can verify it
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})  # nothing left to commit
        self.assertTrue(point["qa"], point)
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_report()})
        verdict = self.gates.verdict({"start": start})
        self.assertEqual((verdict["ready"], verdict["stop"]), (False, True))
        self.assertIn("no valid signature of the automation identity: " + self.gates.head()[:12], verdict["reason"])
        self.assertFalse(self.gates.result({})["ready"])
        before = self.remote_refs()
        with self.assertRaisesRegex(ValueError, "No ready verdict"):
            self.gates.publish({})
        self.force_ready()
        with self.assertRaisesRegex(ValueError, "no valid signature of the automation identity.*nothing was pushed"):
            self.gates.publish({})
        self.assertEqual(self.remote_refs(), before)

    def test_commit_that_the_automation_did_not_sign_is_never_ready_or_published(self):
        for signed_by_another_key in (False, True):
            with self.subTest(signed_by_another_key=signed_by_another_key):
                self.setUp()
                self.approved()
                start = self.gates.round_start({})
                self.implement()
                if signed_by_another_key:  # a key the allowed signers accept, but not the automation key
                    key = self.other_key()
                    with open(self.keys / "allowed_signers", "a") as handle:
                        handle.write("owner@localhost " + key.with_suffix(".pub").read_text())
                    self.git("-c", "gpg.format=ssh", "-c", "user.signingkey=" + str(key), "commit", "-q", "-S", "-am", "feat: own commit")
                else:
                    self.git("commit", "-qam", "feat: own commit")  # the implementer committed, against its boundaries
                self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
                self.gates.qa_prepare({})
                self.gates.qa({"report": self.qa_report()})
                verdict = self.gates.verdict({"start": start})
                self.assertEqual((verdict["ready"], verdict["stop"]), (False, True))
                self.assertIn("no valid signature of the automation identity", verdict["reason"])
                self.force_ready()
                with self.assertRaisesRegex(ValueError, "no valid signature of the automation identity"):
                    self.gates.publish({})

    def test_signed_merge_of_an_unsigned_target_commit_is_ready(self):
        """Commits that come from the target are the target's own: only the run's commits need the automation signature."""
        self.approved()
        self.advance_target()  # an unsigned commit on the target
        _, _, verdict = self.round()
        self.assertEqual(len(self.git("log", "-1", "--format=%P", "HEAD~1").split()), 2)
        self.assertTrue(verdict["ready"], verdict)
        self.assertEqual(self.gates.publish({})["status"], "PUSHED")

    def install_hook(self, word="FORBIDDEN", says="hook: a forbidden word is in the change"):
        """A project pre-commit hook that rejects a commit whose added lines contain the word."""
        hook = Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "hooks")) / "pre-commit"
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_text("#!/bin/sh\nif git diff --cached | grep -q '^+.*%s'; then echo '%s' >&2; exit 1; fi\n" % (word, says))
        hook.chmod(0o755)

    def hook(self, name, body):
        hook = Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "hooks")) / name
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_text("#!/bin/sh\n" + body)
        hook.chmod(0o755)

    @unittest.skipUnless(ISOLATED and Path(RADIO_PORT).exists(), "needs device isolation and a stand-in device")
    def test_a_commit_hook_has_no_device_access(self):
        """Issue #47: project hooks run in the gate's commit under the same device isolation as the checks."""
        self.approved()
        probe = self.root / "probe.txt"
        code = ("import errno,os,sys\ntry:\n    os.close(os.open(sys.argv[1], os.O_RDWR | os.O_NONBLOCK)); r = 'open'\n"
                "except OSError as e:\n    r = errno.errorcode.get(e.errno, str(e.errno))\nopen(sys.argv[2], 'w').write(r)\n")
        self.hook("pre-commit", "'%s' -c \"%s\" '%s' '%s'\n" % (PY, code, RADIO_PORT, probe))
        self.gates.round_start({})
        self.implement()
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.assertFalse(point["commit_rejected"])
        self.assertIn(probe.read_text(), ("EPERM", "ENOENT"))  # macOS denies the device, Linux hides it

    HOOK_PROBE = ("import json,os,sys\nseen = {'env': sorted(os.environ), 'read': {}, "
                  "'filtered': os.environ.get('RCF_DIFF_FILTERED')}\n"
                  "for name in sys.argv[2:]:\n    try:\n        open(name, 'rb').read(1); seen['read'][name] = 'read'\n"
                  "    except OSError as e:\n        seen['read'][name] = 'denied'\n"
                  "open(sys.argv[1], 'w').write(json.dumps(seen))\n")

    def probe_hook(self, *paths):
        probe = self.root / "hook-probe.json"
        self.hook("pre-commit", "'%s' -c \"%s\" '%s' %s\n" % (PY, self.HOOK_PROBE, probe, " ".join("'%s'" % p for p in paths)))
        return probe

    def test_a_commit_hook_has_no_secrets_and_the_commit_is_still_signed(self):
        """Issue #81: the hook of the gate's commit runs without the factory's variables. The signature is added after it."""
        self.approved()
        probe = self.probe_hook()
        self.gates.round_start({})
        self.implement()
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.assertFalse(point["commit_rejected"])
        env = json.loads(probe.read_text())["env"]
        self.assertIn("PATH", env)
        self.assertIn("HOME", env)
        for name in ("FACTORY_SIGNING_CONFIG", "RCF_TEST_DENY"):
            self.assertNotIn(name, env)
        self.assertEqual(json.loads(probe.read_text())["filtered"], "1")  # the hook may skip its own deny-list check
        self.assertEqual(self.git("-c", "gpg.ssh.allowedSignersFile=" + str(self.keys / "allowed_signers"),
                                  "log", "-1", "--format=%G?"), "G")  # signed with the automation key
        self.assertEqual(self.git("log", "-1", "--format=%an <%ae>"), "Automation <auto@localhost>")

    @unittest.skipUnless(ISOLATED, "needs macOS sandbox-exec or Linux bubblewrap")
    def test_a_commit_hook_cannot_read_the_signing_folder_or_a_deny_list(self):
        self.approved()
        probe = self.probe_hook(str(self.keys / "automation"), str(self.keys / "identity.json"),
                                str(self.root / "deny.txt"), str(self.repo / "SPEC.md"))
        self.gates.round_start({})
        self.implement()
        self.assertFalse(self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})["commit_rejected"])
        read = json.loads(probe.read_text())["read"]
        self.assertEqual(sorted(read.values()), ["denied", "denied", "denied", "read"], read)
        self.assertEqual(read[str(self.repo / "SPEC.md")], "read")

    def test_a_failed_signature_leaves_no_unsigned_commit(self):
        self.approved()
        head = self.gates.head()
        self.gates.round_start({})
        self.implement()
        key = self.keys / "automation"
        key.write_text("not a key\n")
        os.chmod(key, 0o600)
        with self.assertRaisesRegex(ValueError, "git commit failed"):
            self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.assertEqual(self.gates.head(), head)

    def test_gate_git_commands_run_no_project_hooks(self):
        """Issue #47: only the gate's commit runs the project's hooks; a checkout, merge or push does not."""
        self.approved()
        marker = self.root / "hook-ran"
        self.hook("post-checkout", "touch '%s'\n" % marker)
        self.write("src/channels.py", "def width():\n    return 1\n")
        self.gates.restore("src/channels.py")  # a file checkout
        self.assertFalse(marker.exists())
        self.assertEqual(rcf.execute(["git", "checkout", "HEAD", "--", "src/channels.py"], self.repo, hooks=True)["exit_code"], 0)
        self.assertTrue(marker.exists())  # the hook itself works

    def rejected_round(self):
        start = self.gates.round_start({})
        self.write("src/channels.py", "# FORBIDDEN\ndef width():\n    return 8\n")
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        return start, point, self.gates.verdict({"start": start})

    def test_commit_rejected_by_a_project_hook_goes_back_to_the_implementer(self):
        """Issue #25: a rejection by a project hook is a failed check, not a gate error."""
        self.approved()
        self.install_hook()
        head = self.gates.head()
        _, point, verdict = self.rejected_round()
        self.assertEqual((point["commit_rejected"], point["qa"], point["commit"], self.gates.head()), (True, False, head, head))
        saved = json.loads((self.gates.artifacts / "rounds/1/checkpoint.json").read_text())
        self.assertEqual(saved["commit_rejected"], {"message": "hook: a forbidden word is in the change", "withheld": []})
        self.assertEqual((saved["committed"], saved["checks"], saved["blocked"]), (False, [], False))
        self.assertEqual((verdict["ready"], verdict["stop"]), (False, False))
        self.assertIn("commit hook rejected the commit", verdict["reason"])
        result = self.gates.result({})
        self.assertFalse(result["ready"])
        self.assertIn("commit hook rejected the commit", result["detail"])
        self.assertNotIn("Failing checks: none", result["detail"])
        self.assertFalse(self.gates.finish({})["clean"])  # the rejected work is still in the checkout
        again = self.gates.round_start({})
        self.assertTrue(again["implement"])
        self.assertEqual(json.loads(again["brief"])["commit_rejected"]["message"], "hook: a forbidden word is in the change")
        self.assertIn("FORBIDDEN", (self.repo / "src/channels.py").read_text())  # the next round works on from here
        self.implement()  # the fix
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.assertEqual((point["commit_rejected"], point["qa"]), (False, True))
        self.assertNotEqual(self.gates.head(), head)
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_report()})
        self.assertTrue(self.gates.verdict({"start": again})["ready"])

    def trailer_round(self, trailers):
        self.start(commit_trailers=["Kit-Port"])
        self.gates.approve({"check": self.spec()})
        self.hook("commit-msg", 'grep -q "^Kit-Port: " "$1" || { echo "hook: no Kit-Port trailer" >&2; exit 1; }\n')
        self.gates.round_start({})
        self.implement()
        return self.gates.checkpoint({"report": {"status": "DONE", "summary": "s", "commit_trailers": trailers}})

    def test_the_commit_carries_the_trailers_the_policy_allows(self):
        """Issue #188: a project hook required a trailer that only the gate could write."""
        point = self.trailer_round([{"key": "Kit-Port", "value": "not-needed: test tooling only"},
                                    {"key": "Signed-off-by", "value": "someone"}])
        self.assertEqual((point["commit_rejected"], point["qa"]), (False, True))
        self.assertEqual(self.git("log", "-1", "--format=%B").strip(),
                         "feat(channels): widen the field\n\nKit-Port: not-needed: test tooling only")
        saved = self.gates.read("rounds/1/checkpoint.json")
        self.assertEqual(saved["trailers"], ["Kit-Port: not-needed: test tooling only"])
        self.assertEqual(saved["trailers_refused"], ["Signed-off-by: not a trailer key of the policy (Kit-Port)"])
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_report()})
        self.gates.verdict({"start": {}})
        brief = json.loads(self.gates.round_start({})["brief"])
        self.assertEqual(brief["trailers_refused"], saved["trailers_refused"])

    def spec_trailer_round(self, trailers, implementer=None, rule=None):
        self.start(commit_trailers=rule or [{"key": "Kit-Port", "pattern": "(not-needed: .+|pending|[0-9a-f]{40})"}])
        check = self.spec(trailers=trailers)
        if check["status"] != "READY":
            return check, None
        self.gates.approve({"check": check})
        self.hook("commit-msg", 'grep -q "^Kit-Port: " "$1" || { echo "hook: no Kit-Port trailer" >&2; exit 1; }\n')
        start = self.gates.round_start({})
        self.implement()
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s", "commit_trailers": implementer or []}})
        return check, (start, point)

    def test_a_specification_trailer_is_approved_with_the_specification_and_on_every_commit(self):
        """Issue #187: the owner approves the trailer before code is written; the PR body lists it."""
        check, (start, point) = self.spec_trailer_round(
            [{"key": "Kit-Port", "value": "not-needed: test tooling only"}],
            implementer=[{"key": "Kit-Port", "value": "pending"}])
        self.assertIn("Commit trailers on every round's commit: Kit-Port: not-needed: test tooling only",
                      (self.gates.artifacts / "00-specification.md").read_text())
        self.assertEqual(self.gates.approved()["trailers"], [{"key": "Kit-Port", "value": "not-needed: test tooling only"}])
        self.assertEqual((point["commit_rejected"], point["qa"]), (False, True))
        self.assertTrue(self.git("log", "-1", "--format=%B").strip().endswith("\n\nKit-Port: not-needed: test tooling only"))
        saved = self.gates.read("rounds/1/checkpoint.json")
        self.assertEqual(saved["trailers_refused"], ["Kit-Port: the approved specification sets this trailer"])
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_report()})
        verdict = self.gates.verdict({"start": start})
        self.assertTrue(verdict["ready"], verdict)
        self.assertIn("**Commit trailers:** `Kit-Port: not-needed: test tooling only`",
                      self.gates.pr_body(self.gates.approved(), self.gates.read("rounds/1/verdict.json"), "main"))

    def test_a_specification_trailer_the_policy_does_not_allow_stops_the_specification(self):
        cases = [([{"key": "Signed-off-by", "value": "x"}], "trailers: Signed-off-by: not a trailer key of the policy"),
                 ([{"key": "Kit-Port", "value": "maybe later"}], "trailers: Kit-Port: the value does not match the policy's pattern"),
                 ([{"key": "Kit-Port", "value": "not-needed: from SecretVendorTool"}], "trailers: Kit-Port: fails the outbound leak filter"),
                 ([{"key": "Kit-Port", "value": "pending"}, {"key": "Kit-Port", "value": "pending"}], "trailers: Kit-Port is given twice")]
        for trailers, problem in cases:
            with self.subTest(problem=problem):
                self.setUp()
                check, _ = self.spec_trailer_round(trailers)
                self.assertEqual(check["status"], "STOP")
                self.assertTrue(any(p.startswith(problem) for p in check["problems"]), check["problems"])
                self.assertFalse(any("SecretVendorTool" in p for p in check["problems"]))

    def test_without_commit_trailers_in_the_policy_a_specification_trailer_stops(self):
        self.start()
        check = self.spec(trailers=[{"key": "Kit-Port", "value": "pending"}])
        self.assertEqual(check["status"], "STOP")
        self.assertIn("trailers: Kit-Port: not a trailer key of the policy (none)", check["problems"])
        self.assertEqual(self.spec()["status"], "READY")
        self.assertNotIn("trailers", self.gates.read("spec.json"))  # a specification without trailers keeps its shape

    def test_a_trailer_that_fails_the_leak_filter_is_left_out_without_its_value(self):
        point = self.trailer_round([{"key": "Kit-Port", "value": "ported from SecretVendorTool"}])
        self.assertTrue(point["commit_rejected"])  # the hook still wants the trailer
        refused = self.gates.read("rounds/1/checkpoint.json")["trailers_refused"]
        self.assertEqual(len(refused), 1)
        self.assertTrue(refused[0].startswith("Kit-Port: fails the outbound leak filter ("), refused)
        self.assertNotIn("SecretVendorTool", refused[0])

    def test_a_trailer_value_is_one_short_line(self):
        for value in ("two\nlines", "", "x" * 201):
            with self.subTest(value=value[:10]):
                self.setUp()
                point = self.trailer_round([{"key": "Kit-Port", "value": value}])
                self.assertTrue(point["commit_rejected"])
                self.assertIn("one line of printable text", self.gates.read("rounds/1/checkpoint.json")["trailers_refused"][0])

    def test_same_rejection_twice_stops_and_says_why(self):
        self.approved()
        self.install_hook()
        self.assertFalse(self.rejected_round()[2]["stop"])
        verdict = self.rejected_round()[2]
        self.assertTrue(verdict["stop"])
        self.assertIn("No progress", verdict["reason"])
        self.assertIn("commit hook rejected the commit again", verdict["reason"])

    def test_rejection_after_a_failing_round_is_not_no_progress(self):
        self.approved()
        self.install_hook()
        self.assertFalse(self.round(width=7)[2]["stop"])
        self.assertFalse(self.rejected_round()[2]["stop"])  # same commit as before, but a new reason

    def test_hook_message_that_fails_the_leak_filter_is_withheld(self):
        self.approved()
        self.install_hook(says="hook: found SecretVendorTool")
        _, _, verdict = self.rejected_round()
        saved = json.loads((self.gates.artifacts / "rounds/1/checkpoint.json").read_text())
        self.assertEqual(saved["commit_rejected"], {"message": "", "withheld": ["deny_term"]})
        brief = self.gates.round_start({})["brief"]
        self.assertEqual(json.loads(brief)["commit_rejected"], {"message": "", "withheld": ["deny_term"]})
        self.assertNotIn("SecretVendorTool", brief + json.dumps(self.gates.state.value) + self.gates.result({})["detail"])

    def test_long_hook_message_is_cut(self):
        self.approved()
        self.install_hook(says="x" * 5000)
        self.rejected_round()
        saved = json.loads((self.gates.artifacts / "rounds/1/checkpoint.json").read_text())
        self.assertLessEqual(len(saved["commit_rejected"]["message"]), 2001)

    def test_blocked_report_with_a_rejected_commit_is_a_rejection(self):
        self.approved()
        self.install_hook()
        start = self.gates.round_start({})
        self.write("src/channels.py", "# FORBIDDEN\ndef width():\n    return 8\n")
        self.gates.checkpoint({"report": {"status": "BLOCKED", "summary": "partly done"}})
        self.assertIn("commit hook rejected the commit", self.gates.verdict({"start": start})["reason"])

    def test_commit_that_fails_without_a_hook_is_still_a_gate_error(self):
        self.approved()
        self.gates.round_start({})
        self.implement()
        (self.keys / "automation").write_text("not a key\n")
        os.chmod(self.keys / "automation", 0o600)
        with self.assertRaisesRegex(ValueError, "git commit failed"):
            self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})

    def test_rejected_work_waits_for_its_commit_before_the_target_is_merged(self):
        self.approved()
        self.install_hook()
        self.rejected_round()
        self.advance_target("src/channels.py", "def width():\n    return 6\n")  # would not merge into the uncommitted work
        again = self.gates.round_start({})
        self.assertEqual((again["allowed"], again["implement"]), (True, True))
        self.assertEqual(self.gates.state.value["sync"]["status"], "DEFERRED")
        self.assertIn("FORBIDDEN", (self.repo / "src/channels.py").read_text())

    def test_hook_that_rejects_the_merge_of_the_target_goes_to_the_implementer(self):
        self.approved()
        self.install_hook()
        self.advance_target("docs/upstream.md", "FORBIDDEN\n")
        start = self.gates.round_start({})
        self.assertEqual((start["allowed"], start["implement"]), (True, True))
        self.assertEqual(json.loads(start["brief"])["commit_rejected"]["message"], "hook: a forbidden word is in the change")
        self.assertTrue(self.gates.merging())
        self.implement()
        self.write("docs/upstream.md", "allowed\n")
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.assertEqual((point["commit_rejected"], point["qa"]), (False, True))
        self.assertEqual(len(self.git("log", "-1", "--format=%P").split()), 2)

    def test_the_hook_of_a_target_merge_commit_also_learns_the_diff_is_filtered(self):
        """A hook that checks deny lists skips that check in the gate's commits, also in the merge of the target."""
        self.approved()
        probe = self.probe_hook()
        self.advance_target("docs/upstream.md", "upstream\n")
        start = self.gates.round_start({})
        self.assertFalse(self.gates.merging(), start)
        seen = json.loads(probe.read_text())
        self.assertEqual(seen["filtered"], "1")
        self.assertNotIn("RCF_TEST_DENY", seen["env"])

    def test_pr_base_that_is_not_on_the_remote_falls_back_to_the_target_branch(self):
        self.start(publication="pull-request")
        self.gates.approve({"check": self.spec()})
        _, _, verdict = self.round()
        self.assertTrue(verdict["ready"], verdict)
        _, main_sha = self.gates.target()
        forge = F.Forge(rcf.execute)
        with patch.object(self.gates, "target", return_value=("refs/heads/never-pushed", main_sha)), \
                patch.object(rcf, "execute", forge):
            published = self.gates.publish({})
        self.assertEqual((published["status"], published["base"]), ("PR_OPEN", "main"))
        self.assertEqual(forge.of("pr.create")[0]["base"], "main")
        self.assertEqual({r["name"]: r["value"] for r in published["metrics"]}, {"rcf.deliver_prs_opened": 1})

    def start_on(self, ref, publish_earlier=False, cut_from_main=False, **overrides):
        pol = policy(publication="pull-request", **overrides)
        self.write(".archon/radio-cps-factory.json", json.dumps(pol))
        self.git("commit", "-q", "--allow-empty", "-am", "policy")
        self.git("push", "-q", "origin", "HEAD:main")
        self.git("switch", "-q", "-c", "archon/task-earlier")
        self.write("src/earlier.py", "X = 1\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "feat: earlier run's work")
        if publish_earlier:
            self.git("push", "-q", "origin", "archon/task-earlier")
        # A real run's branch is cut from the target branch, not from the earlier run's branch.
        self.git("switch", "-q", "-c", "archon/task-now", "origin/main" if cut_from_main else "HEAD")
        pre = {"ready": True, "policy": rcf.validate_policy(pol), "policy_digest": "d", "pack_digest": "p",
               "identity_public": self.gates.identity()}
        return self.gates.init({"preflight": pre, "target_ref": ref})

    def publish_with_fake_forge(self, view=None, fail=(), **forge):
        rcf.FORGE_MEMO.clear()  # every publish is its own gate process
        self.forge = F.Forge(rcf.execute, view=view, fail=fail, **forge)
        with patch.object(rcf, "execute", self.forge):
            published = self.gates.publish({})
        opened = self.forge.of("pr.create")
        return published, opened[0]["base"] if opened else None, (self.gates.artifacts / "pr-body.md").read_text()

    def continue_open_pr(self):
        """A run on the branch of the earlier run's open PR, for example to bring it up to date."""
        self.start_on("refs/heads/main", cut_from_main=True)
        self.gates.approve({"check": self.spec()})
        _, _, verdict = self.round()
        self.assertTrue(verdict["ready"], verdict)
        return self.git("rev-parse", "--abbrev-ref", "HEAD")

    def test_a_run_on_an_open_prs_branch_updates_that_pr(self):
        branch = self.continue_open_pr()
        published, created_base, body = self.publish_with_fake_forge(view=F.open_pr(52))
        self.assertEqual((published["status"], published["pr_url"], created_base), ("PR_UPDATED", F.pr_url(52), None))
        # A later run on an open PR does not count it as opened again.
        self.assertEqual({r["name"]: r["value"] for r in published["metrics"]}, {"rcf.deliver_prs_opened": 0})
        self.assertEqual(self.forge.of("pr.view"), [{"selector": {
            "kind": "head", "repo": F.REPO, "headRepo": F.REPO, "head": branch, "state": "open"}}])
        comment, = self.forge.of("comment.upsert")
        self.assertEqual((comment["ref"], comment["marker"]), ({"repo": F.REPO, "number": 52}, "<!-- rcf-publish run1 -->"))
        self.assertEqual(comment["body"], "<!-- rcf-publish run1 -->\n\n" + body)
        self.assertIn(branch, self.remote_refs())  # pushed, without force
        self.assertEqual(json.loads((self.gates.artifacts / "publication.json").read_text())["status"], "PR_UPDATED")

    def drafted(self):
        return [(op, request["ref"]["number"]) for op, request in self.forge.writes() if op in ("pr.ready", "pr.draft")]

    def test_a_pr_to_the_target_branch_opens_as_a_draft_and_stays_one(self):
        """Issues #119, #203: publish never marks a PR ready; the ci gate does, when the checks have passed."""
        branch = self.continue_open_pr()
        published, base, body = self.publish_with_fake_forge()
        created, = self.forge.of("pr.create")
        self.assertEqual(created, {"repo": F.REPO, "headRepo": F.REPO, "head": branch, "headRevision": self.gates.head(),
                                   "base": "main", "title": self.gates.approved()["commit_message"], "body": body,
                                   "draft": True})
        self.assertEqual(self.drafted(), [])
        self.assertEqual((published["status"], published["pr_url"], published["draft"], published["ci_due"]),
                         ("PR_OPEN", F.pr_url(1), True, True))
        self.assertIn("This PR stays a draft until its checks have passed.", body)
        self.assertTrue(self.gates.state.get()[1]["publication"]["draft"])

    def test_another_account_or_repository_stops_before_the_push(self):
        """Issue #201: the typed calls must act as the automation account, on the repository the branch goes to."""
        branch = self.continue_open_pr()
        other = {"ARCHON_RUN_REPOSITORY": json.dumps({"repo": {"host": "example.invalid", "path": "someone/else"}})}
        for env, login, message in ((other, F.LOGIN, "run's repository is example.invalid/someone/else"),
                                    ({"FACTORY_GH_TOKEN": "tok-invented"}, "owner", "acts as owner")):
            with self.subTest(message), patch.dict(os.environ, env), \
                    patch.object(rcf, "token_login", return_value=F.LOGIN), \
                    patch.object(rcf, "forge_remote_problem", return_value=(None, None)), \
                    self.assertRaisesRegex(ValueError, "nothing was pushed.*" + message):
                self.publish_with_fake_forge(login=login)
            self.assertNotIn(branch, self.remote_refs())
            self.assertEqual(self.forge.writes(), [])
        with patch.dict(os.environ, {"FACTORY_GH_TOKEN": ""}):  # without the token there is no account to compare with
            self.assertEqual(self.publish_with_fake_forge(login="owner")[0]["status"], "PR_OPEN")

    def test_the_leak_filter_refuses_before_any_forge_call(self):
        self.continue_open_pr()
        with patch.object(self.gates, "pr_body", return_value="uses SecretVendorTool"), \
                self.assertRaisesRegex(ValueError, "leak filter"):
            self.publish_with_fake_forge()
        self.assertEqual(self.forge.calls, [])

    def test_a_pr_that_cannot_be_opened_or_commented_fails_after_the_push(self):
        branch = self.continue_open_pr()
        for view, fail, message, ops in ((None, "pr.create", "opening the PR failed", ["pr.create"]),
                                         (F.open_pr(52), "comment.upsert", "commenting on PR #52 failed",
                                          ["comment.upsert"])):
            with self.subTest(fail), self.assertRaisesRegex(ValueError, "Pushed, but " + message + ".*forbidden"):
                self.publish_with_fake_forge(view=view, fail={fail})
            self.assertEqual([op for op, _ in self.forge.writes()], ops)  # one try, no second way
            self.assertEqual(json.loads((self.gates.artifacts / "publication.json").read_text())["status"], "PUSHED")
        self.assertIn(branch, self.remote_refs())

    def test_a_pr_to_a_stack_parent_branch_stays_a_draft_and_has_no_checks_gate(self):
        self.start_on("refs/heads/archon/task-earlier", publish_earlier=True)
        self.gates.approve({"check": self.spec()})
        _, _, verdict = self.round()
        self.assertTrue(verdict["ready"], verdict)
        published, base, body = self.publish_with_fake_forge()
        self.assertTrue(self.forge.of("pr.create")[0]["draft"])
        self.assertEqual(self.drafted(), [])
        self.assertEqual((base, published["draft"], published["ci_due"]), ("archon/task-earlier", True, False))
        self.assertIn("This PR stays a draft until its checks have passed and its base `archon/task-earlier` is merged.", body)

    def test_the_body_without_ci_checks_names_the_conflict_rule(self):
        self.continue_open_pr()
        with patch.object(self.gates, "policy", return_value={**self.gates.policy(), "ci_checks": False}):
            _, _, body = self.publish_with_fake_forge()
        self.assertIn("This PR stays a draft until it has no conflict with `main`.", body)

    def test_a_ready_pr_that_cannot_go_back_to_draft_is_pushed_and_says_why(self):
        self.continue_open_pr()
        published, _, _ = self.publish_with_fake_forge(view=F.open_pr(52, draft=False), fail={"pr.draft"})
        self.assertEqual((published["status"], published["draft"], published["ci_due"]), ("PR_UPDATED", False, True))
        self.assertIn("forbidden", published["draft_error"])
        saved = json.loads((self.gates.artifacts / "publication.json").read_text())
        self.assertEqual((saved["draft"], saved["draft_error"]), (False, published["draft_error"]))

    def test_an_updated_pr_ends_as_a_draft_and_a_ready_one_goes_back_before_the_push(self):
        branch = self.continue_open_pr()
        for is_draft, expected in ((True, []), (False, [("pr.draft", 52)])):
            with self.subTest(is_draft=is_draft):
                published, _, _ = self.publish_with_fake_forge(view=F.open_pr(52, draft=is_draft))
                self.assertEqual((published["status"], published["draft"], self.drafted()), ("PR_UPDATED", True, expected))
                self.assertEqual(published["ci_due"], True)
        self.assertIn(branch, self.remote_refs())

    def test_the_draft_is_restored_before_the_push(self):
        """A push starts the checks again. When the PR is ready, the undo comes before the push."""
        self.continue_open_pr()
        order, real = [], rcf.execute
        forge = F.Forge(real, view=F.open_pr(52, draft=False))

        def fake(argv, *args, **kwargs):
            order.append("pr.draft" if "pr.draft" in argv else " ".join(argv[:2]) if "push" not in argv else "push")
            return forge(argv, *args, **kwargs)
        with patch.object(rcf, "execute", fake):
            self.gates.publish({})
        self.assertLess(order.index("pr.draft"), order.index("push"))

    def test_an_updated_ready_pr_to_a_stack_parent_branch_goes_back_to_draft(self):
        self.start_on("refs/heads/archon/task-earlier", publish_earlier=True)
        self.gates.approve({"check": self.spec()})
        _, _, verdict = self.round()
        self.assertTrue(verdict["ready"], verdict)
        published, _, _ = self.publish_with_fake_forge(view=F.open_pr(7, base="archon/task-earlier", draft=False))
        self.assertEqual((published["status"], published["draft"]), ("PR_UPDATED", True))
        self.assertEqual(self.drafted(), [("pr.draft", 7)])

    def test_an_open_pr_to_another_base_or_an_unreadable_pr_stops_before_the_push(self):
        branch = self.continue_open_pr()
        for view, fail, message in ((F.open_pr(9, base="release"), (), "goes to release, not to main.*nothing was pushed"),
                                    (None, {"pr.view"}, "nothing was pushed.*forbidden"),
                                    ({"title": "no pr"}, (), "could not be read; nothing was pushed")):
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                self.publish_with_fake_forge(view=view, fail=fail)
            self.assertNotIn(branch, self.remote_refs())
            self.assertEqual(self.forge.writes(), [])

    def test_local_only_target_ref_is_planned_at_the_start_and_named_in_the_pr(self):
        """Issue #11: continuing from an unpublished run's branch."""
        context = self.start_on("refs/heads/archon/task-earlier")
        self.assertEqual(context["pr_base"], {"branch": "main", "carried": {"branch": "archon/task-earlier", "commits": 1}})
        check = self.spec()
        self.assertTrue(check["approval_required"])
        self.assertIn("carry 1 unpublished commits of archon/task-earlier", " ".join(check["reasons"]))
        self.gates.approve({"check": check, "decision": {"decision": "approve"}})
        _, _, verdict = self.round()
        self.assertTrue(verdict["ready"], verdict)
        published, base, body = self.publish_with_fake_forge()
        self.assertEqual((published["status"], base), ("PR_OPEN", "main"))
        self.assertIn("**Earlier work included:** 1 commits of the unpublished branch `archon/task-earlier`", body)

    def test_a_carried_run_integrates_the_current_target_branch_with_its_protected_changes(self):
        """A live run built on a local-only branch, PR to main: main had changed a protected file, and the gate never
        merged main, so a requirement that the candidate contains main failed every round."""
        self.start_on("refs/heads/archon/task-earlier")
        self.gates.approve({"check": self.spec(), "decision": {"decision": "approve"}})
        self.advance_target("src/gate.py", "ALLOWED = ['owner']\n")  # an owner change to a protected path on main
        _, _, verdict = self.round()
        self.assertTrue(verdict["ready"], verdict)
        main = subprocess.run(["git", "rev-parse", "main"], cwd=self.root / "origin.git", capture_output=True,
                              text=True, check=True).stdout.strip()
        self.assertEqual(subprocess.run(["git", "merge-base", "--is-ancestor", main, "HEAD"], cwd=self.repo).returncode, 0)
        self.assertEqual(self.git("show", "HEAD:src/gate.py"), "ALLOWED = ['owner']")  # main's version, kept
        self.assertEqual(self.git("show", "HEAD:src/earlier.py"), "X = 1")  # and the carried work
        published, base, _ = self.publish_with_fake_forge()
        self.assertEqual((published["status"], base), ("PR_OPEN", "main"))

    def test_run_that_only_carries_an_earlier_runs_commits_is_a_candidate(self):
        """The earlier run's commits are ahead of the PR base, so a run that adds nothing can still publish them."""
        self.start_on("refs/heads/archon/task-earlier")
        req = {"id": "REQ-1", "spec_refs": ["R1"], "statement": "s", "acceptance": ["a"], "verification": "check:unit"}
        self.gates.approve({"check": self.spec(requirements=[req]), "decision": {"decision": "approve"}})
        start = self.gates.round_start({})
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "Nothing to change."}})
        self.gates.qa_prepare({})
        self.gates.qa({"report": {"status": "PASS", "tests": [], "defects": []}})
        verdict = self.gates.verdict({"start": start})
        self.assertTrue(verdict["ready"], verdict)
        self.assertEqual(self.publish_with_fake_forge()[0]["status"], "PR_OPEN")

    def test_published_target_ref_is_the_pr_base(self):
        context = self.start_on("refs/heads/archon/task-earlier", publish_earlier=True)
        self.assertEqual(context["pr_base"], {"branch": "archon/task-earlier", "carried": None})
        self.gates.approve({"check": self.spec()})
        _, _, verdict = self.round()
        self.assertTrue(verdict["ready"], verdict)
        _, base, body = self.publish_with_fake_forge()
        self.assertEqual(base, "archon/task-earlier")
        self.assertNotIn("Earlier work included", body)

    def test_target_ref_moves_the_checkout_before_the_specification(self):
        for ref, publish in (("refs/heads/archon/task-earlier", False), ("refs/remotes/origin/archon/task-earlier", True)):
            with self.subTest(ref=ref):
                self.setUp()
                context = self.start_on(ref, publish_earlier=publish, cut_from_main=True)
                earlier = self.git("rev-parse", "archon/task-earlier")
                self.assertEqual((context["base_sha"], self.gates.head()), (earlier, earlier))
                self.assertTrue((self.repo / "src/earlier.py").exists())
                self.assertEqual(self.git("rev-parse", "--abbrev-ref", "HEAD"), "archon/task-rcf-deliver-run1")

    def start_adopted_on_main(self, prs):
        """An adopted run: its branch holds its PR's commit, and the run is started with target_ref the target branch."""
        pol = policy(publication="pull-request")
        self.write(".archon/radio-cps-factory.json", json.dumps(pol))
        self.git("commit", "-q", "--allow-empty", "-am", "policy")
        self.git("push", "-q", "origin", "HEAD:main")
        self.git("switch", "-q", "-c", "archon/task-adopted")
        self.write("src/pr.py", "X = 1\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "feat: the PR's work")
        self.git("push", "-q", "origin", "archon/task-adopted")
        pre = {"ready": True, "policy": rcf.validate_policy(pol), "policy_digest": "d", "pack_digest": "p",
               "identity_public": self.gates.identity()}
        self.forge = F.Forge(rcf.execute, view=prs)
        with patch.object(rcf, "execute", self.forge):
            return self.gates.init({"preflight": pre, "target_ref": "refs/remotes/origin/main"})

    def test_target_ref_that_drops_the_commits_of_the_runs_own_pr_is_refused(self):
        head = None
        with self.assertRaisesRegex(ValueError, "open PR #12.*would be dropped"):
            head = self.start_adopted_on_main(F.open_pr(12))
        self.assertIsNone(head)
        self.assertTrue((self.repo / "src/pr.py").exists())  # nothing was reset
        self.assertEqual(self.forge.of("pr.view")[0]["selector"]["head"], "archon/task-adopted")

    def test_target_ref_on_an_unpublished_branch_asks_no_forge(self):
        self.start_on("refs/heads/main", cut_from_main=True)  # nothing is faked: a forge call would fail the init
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "HEAD"), "archon/task-rcf-deliver-run1")

    def test_target_ref_on_a_branch_without_an_open_pr_still_moves_the_checkout(self):
        context = self.start_adopted_on_main(None)
        self.assertEqual(context["base_sha"], self.git("rev-parse", "origin/main"))
        self.assertFalse((self.repo / "src/pr.py").exists())

    def test_unknown_target_ref_fails_at_the_start(self):
        with self.assertRaisesRegex(ValueError, "neither a branch in this checkout nor on origin"):
            self.start_on("refs/heads/no-such-branch")
        for bad in ("main", "refs/heads/../x", "refs/tags/v1"):
            with self.assertRaisesRegex(ValueError, "target_ref must be"):
                self.gates.plan_base(policy(), bad)

    def test_project_without_oracle_is_not_told_about_oracle_checks(self):
        self.start(oracle_checks=[], oracle_fixtures=[], protected_paths=["src/gate.py"])
        self.gates.approve({"check": self.spec()})
        _, _, verdict = self.round()
        self.assertTrue(verdict["ready"], verdict)
        self.assertEqual(verdict["reason"][:42], "Validated: checks and independent QA passe")
        body = self.gates.pr_body(self.gates.approved(), self.gates.state.value["verdict"], "main")
        self.assertNotIn("Oracle", body)

    def test_project_with_oracle_names_its_oracle_checks(self):
        self.approved()
        _, _, verdict = self.round()
        self.assertIn("oracle checks", verdict["reason"])
        body = self.gates.pr_body(self.gates.approved(), self.gates.state.value["verdict"], "main")
        self.assertIn("**Oracle checks:** conformance passed", body)
        self.assertIn("**Oracle fixtures:** unchanged", body)

    def test_failing_qa_repairs_then_stops_without_progress(self):
        self.approved()
        _, _, first = self.round(width=7)
        self.assertEqual((first["ready"], first["stop"]), (False, False))
        _, _, second = self.round(width=7)
        self.assertTrue(second["stop"])
        self.assertFalse(self.gates.result({})["ready"])

    def test_round_limit(self):
        self.approved()
        for width in (5, 6, 7):
            _, _, verdict = self.round(width=width)
        self.assertTrue(verdict["stop"])
        refused = self.gates.round_start({})
        self.assertFalse(refused["allowed"])
        self.assertEqual(conforms("start", refused), [])

    def test_gate_outputs_satisfy_their_nodes_output_format(self):
        self.approved()
        start = self.gates.round_start({})
        self.assertEqual(conforms("start", start), [])
        self.implement()
        point = self.gates.checkpoint({"report": {}})
        self.assertEqual(conforms("checkpoint", point), [])
        self.assertEqual(conforms("verdict", self.gates.verdict({"start": start})), [])
        self.assertEqual(conforms("result", self.gates.result({})), [])
        self.assertEqual(conforms("start", {"allowed": False, "round": 2}), ["missing implement"])  # the check bites

    def test_protected_and_qa_paths_are_reverted(self):
        self.approved()
        self.gates.round_start({})
        self.implement()
        self.write("src/gate.py", "ALLOWED = ['everything']\n")
        self.write(".factory-qa/planted.py", "x = 1\n")
        point = self.gates.checkpoint({"report": {}})
        self.assertIn("src/gate.py", point["reverted"])
        self.assertEqual((self.repo / "src/gate.py").read_text(), "ALLOWED = []\n")
        self.assertNotIn("src/gate.py", self.git("show", "--name-only", "--format=", "HEAD"))

    def open_merge(self, *changes, **overrides):
        """Round 1 needs a repair; then the target changes src/channels.py (a conflict) and the given files cleanly.
        Round 2 opens with the merge still open and the conflict resolved by the implementer."""
        if overrides:
            self.start(**overrides)
            self.assertEqual(self.gates.approve({"check": self.spec()})["status"], "PASS")
        else:
            self.approved()
        self.assertFalse(self.round(width=3)[2]["stop"])
        RoundTests.advance_target(self, "src/channels.py", "def width():\n    return 5\n")
        for name, text in changes:
            RoundTests.advance_target(self, name, text)
        start = self.gates.round_start({})
        self.assertIn("src/channels.py", json.loads(start["brief"])["conflicts"])
        self.implement(8)

    def test_an_open_merge_keeps_the_targets_change_to_a_protected_file(self):
        """Issue #51: the target's clean change to a protected file reaches the commit and is not reported."""
        self.open_merge(("src/gate.py", "ALLOWED = ['target']\n"))
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.assertIn("'target'", self.git("show", "HEAD:src/gate.py"))
        self.assertNotIn("src/gate.py", point["reverted"])

    def test_an_open_merge_keeps_a_protected_file_the_target_added(self):
        self.open_merge(("config/limits.txt", "max=4\n"),
                        protected_paths=["src/gate.py", "config/**", "conformance/oracle/**"])
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.assertEqual(self.git("show", "HEAD:config/limits.txt"), "max=4")
        self.assertNotIn("config/limits.txt", point["reverted"])

    def test_an_edit_to_a_protected_file_goes_back_to_the_targets_version(self):
        self.open_merge(("src/gate.py", "ALLOWED = ['target']\n"))
        self.write("src/gate.py", "ALLOWED = ['everything']\n")  # the implementer edits a protected file
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.assertIn("src/gate.py", point["reverted"])
        self.assertEqual(self.git("show", "HEAD:src/gate.py"), "ALLOWED = ['target']")

    def test_a_safety_edit_in_an_order_without_safety_paths_is_out_of_scope(self):
        self.approved()
        start = self.gates.round_start({})
        self.assertEqual((start["model"], start["safety"]), ("sonnet", False))
        self.implement()
        self.write("src/write/backup.py", "def backup():\n    pass\n")
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.assertNotIn("src/write/backup.py", point["reverted"])  # no switch to opus: the scope rule decides
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_report()})
        verdict = self.gates.verdict({"start": start})
        self.assertEqual((verdict["ready"], verdict["stop"]), (False, True))
        saved = json.loads((self.gates.artifacts / "rounds/1/verdict.json").read_text())
        self.assertEqual(saved["outside_scope"], ["src/write/backup.py"])
        self.assertEqual(self.gates.round_start({}).get("model", "sonnet"), "sonnet")

    def safety_order(self):
        self.start()
        reqs = [{"id": "REQ-1", "spec_refs": ["R10"], "statement": "s", "acceptance": ["a"], "verification": "test"}]
        check = self.spec(affected_paths=["src/channels.py", "src/write/backup.py"], requirements=reqs)
        self.assertEqual(self.gates.approve({"check": check, "decision": {"decision": "approve"}})["status"], "PASS")

    def test_in_a_safety_order_opus_works_only_in_safety_paths(self):
        self.safety_order()
        start = self.gates.round_start({})
        self.assertEqual((start["model"], start["safety"]), ("sonnet", True))
        # sonnet: the plain part, and an edit in a safety path that is opus's part
        self.implement(8)
        self.write("src/write/backup.py", "def backup():\n    return 'sonnet'\n")
        handoff = self.gates.handoff({})
        self.assertEqual((handoff["reverted"], handoff["files"]), (["src/write/backup.py"], ["src/channels.py"]))
        self.assertFalse((self.repo / "src/write/backup.py").exists())
        # opus: the safety part, but it also changes and adds files outside the safety paths
        self.write("src/write/backup.py", "def backup():\n    return 'opus'\n")
        self.implement(3)
        self.write("src/extra.py", "x = 1\n")
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "plain part", "notes": ["backup needs width()"]},
                                       "report_opus": {"status": "DONE", "summary": "safety part"}})
        self.assertEqual(sorted(point["reverted"]), ["src/channels.py", "src/extra.py"])
        self.assertIn("return 8", self.git("show", "HEAD:src/channels.py"))  # sonnet's version
        self.assertIn("'opus'", self.git("show", "HEAD:src/write/backup.py"))
        self.assertNotIn("src/extra.py", self.git("show", "--name-only", "--format=", "HEAD"))
        record = json.loads((self.gates.artifacts / "rounds/1/checkpoint.json").read_text())
        self.assertEqual(record["report"]["summary"], "plain part / safety part")
        self.assertEqual(record["report"]["notes"], ["backup needs width()"])

    def test_an_open_merge_keeps_the_targets_change_to_a_safety_file(self):
        self.safety_order()
        start, _, verdict = self.round(width=3)  # round 1: committed, QA fails, repair needed
        self.assertFalse(verdict["stop"])
        RoundTests.advance_target(self, "src/channels.py", "def width():\n    return 5\n")  # conflicts with round 1
        RoundTests.advance_target(self, "src/write/backup.py", "def backup():\n    return 'target'\n")  # clean
        start = self.gates.round_start({})
        self.assertIn("src/channels.py", json.loads(start["brief"])["conflicts"])
        self.implement(8)  # sonnet resolves the conflict
        self.gates.handoff({})
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}, "report_opus": {"status": "DONE", "summary": "s"}})
        self.assertIn("'target'", self.git("show", "HEAD:src/write/backup.py"))

    def test_a_conflict_in_a_safety_file_goes_back_to_opus(self):
        self.safety_order()
        start = self.gates.round_start({})
        self.implement(3)
        self.write("src/write/backup.py", "def backup():\n    return 'run'\n")  # round 1 commits a safety file
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_report()})
        self.assertFalse(self.gates.verdict({"start": start})["stop"])
        RoundTests.advance_target(self, "src/write/backup.py", "def backup():\n    return 'target'\n")
        self.assertIn("src/write/backup.py", json.loads(self.gates.round_start({})["brief"])["conflicts"])
        self.write("src/write/backup.py", "def backup():\n    return 'sonnet'\n")  # sonnet resolves it anyway
        handoff = self.gates.handoff({})
        self.assertIn("src/write/backup.py", handoff["reverted"])
        text = (self.repo / "src/write/backup.py").read_text()
        self.assertIn("<<<<<<<", text)  # opus gets the conflict, not sonnet's resolution
        self.assertIn("'target'", text)

    def test_a_blocked_safety_implementer_blocks_the_round(self):
        self.safety_order()
        self.gates.round_start({})
        self.gates.handoff({})
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "nothing to do"},
                                       "report_opus": {"status": "BLOCKED", "summary": "needs an owner decision"}})
        self.assertFalse(point["qa"])
        self.assertTrue(json.loads((self.gates.artifacts / "rounds/1/checkpoint.json").read_text())["blocked"])

    def test_checkpoint_removes_empty_sandbox_folders_and_nothing_else(self):
        """The agents' sandbox leaves `.claude/.cc-writes`; checks must see the tree of the commit."""
        self.approved()
        self.gates.round_start({})
        self.implement()
        cwd = self.gates.cwd
        for leftover in (".claude", "src/.claude", "docs/deep/.claude"):
            (cwd / leftover / ".cc-writes").mkdir(parents=True)
        (cwd / "keep" / ".claude" / ".cc-writes").mkdir(parents=True)
        (cwd / "keep" / ".claude" / "settings.json").write_text("{}")
        (cwd / "full" / ".claude" / ".cc-writes").mkdir(parents=True)
        (cwd / "full" / ".claude" / ".cc-writes" / "note").write_text("x")
        (cwd / "bare" / ".claude").mkdir(parents=True)
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.assertFalse(point["commit_rejected"])
        for leftover in (".claude", "src/.claude", "docs/deep/.claude"):
            self.assertFalse((cwd / leftover).exists(), leftover)
        self.assertTrue((cwd / "keep" / ".claude" / ".cc-writes").is_dir())
        self.assertTrue((cwd / "full" / ".claude" / ".cc-writes" / "note").is_file())
        self.assertTrue((cwd / "bare" / ".claude").is_dir())

    def test_leaking_file_is_not_committed(self):
        self.approved()
        self.gates.round_start({})
        self.write("src/channels.py", "# values from SecretVendorTool\ndef width():\n    return 8\n")
        point = self.gates.checkpoint({"report": {}})
        self.assertEqual(point["leaks"], 1)
        self.assertNotIn("SecretVendorTool", self.git("show", "HEAD:src/channels.py"))
        self.assertFalse(point["qa"])

    def test_an_allowed_literal_with_a_deny_term_is_committed_and_the_bare_term_is_not(self):
        """Policy leak_allow_literals: a manifest that pins a repository URL holding a deny term is committed; the
        same term elsewhere in the round is still withheld, and the PR text may name the URL."""
        url = "git.example.org/SecretVendorTool/kit"
        self.start(leak_allow_literals=[url])
        self.spec()
        self.gates.approve({"decision": {"decision": "approve"}})
        self.gates.round_start({})
        self.write("src/channels.py", '# from https://' + url + '\ndef width():\n    return 8\n')
        self.write("src/notes.py", "# SecretVendorTool\n")
        point = self.gates.checkpoint({"report": {}})
        self.assertEqual(point["leaks"], 1)
        self.assertIn(url, self.git("show", "HEAD:src/channels.py"))
        self.assertNotIn("src/notes.py", self.git("ls-tree", "-r", "--name-only", "HEAD"))

    def test_next_round_learns_the_reason_a_file_was_withheld(self):
        self.approved()
        self.gates.round_start({})
        self.write("src/channels.py", "# owner: jane@mailbox.org\ndef width():\n    return 8\n")
        self.gates.checkpoint({"report": {}})
        self.gates.verdict({"start": {"allowed": True}})
        brief = self.gates.round_start({})["brief"]
        leak = json.loads(brief)["previous"]["leaks"][0]
        copy = self.gates.artifacts / "rounds" / "1" / "withheld" / "src" / "channels.py"
        self.assertEqual(leak, {"file": "src/channels.py", "reasons": ["email"],
                                "lines": [{"line": 1, "reasons": ["email"]}], "copy": str(copy)})
        self.assertNotIn("mailbox", brief)  # the text stays in the local copy, outside the checkout and the commit
        self.assertIn("mailbox", copy.read_text())
        self.assertNotIn("mailbox", self.git("show", "HEAD:src/channels.py"))

    def failing_then(self, edit):
        """Round 1 fails the unit check. Then two rounds whose only change is `edit`; returns their verdicts."""
        self.start(max_rounds=6)
        self.gates.approve({"check": self.spec()})
        _, point, first = self.round(width=0)
        self.assertEqual((point["failing"], first["stop"]), (["unit"], False))
        verdicts = []
        for _ in range(2):
            start = self.gates.round_start({})
            edit()
            self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
            verdicts.append(self.gates.verdict({"start": start}))
        return verdicts

    def test_withheld_fix_gets_another_round_and_the_same_withheld_file_twice_stops(self):
        """Issue #26: the leak filter withholds the fix, so the commit and the failing check are unchanged."""
        second, third = self.failing_then(
            lambda: self.write("src/channels.py", "# values from SecretVendorTool\ndef width():\n    return 8\n"))
        self.assertEqual((second["stop"], second["reason"]), (False, "Repair needed"))
        brief = json.loads((self.gates.artifacts / "rounds/3/brief.json").read_text())
        self.assertEqual([(x["file"], x["reasons"], x["lines"]) for x in brief["previous"]["leaks"]],
                         [("src/channels.py", ["deny_term"], [{"line": 1, "reasons": ["deny_term"]}])])
        self.assertTrue(third["stop"])
        self.assertEqual(third["reason"], "No progress since the previous round. The leak filter withheld the same "
                         "files again: src/channels.py (deny_term)")
        detail = self.gates.result({})["detail"]
        self.assertIn("Withheld by the leak filter: src/channels.py (deny_term)", detail)
        self.assertIn("Failing checks: unit", detail)
        self.assertNotIn("SecretVendorTool", detail + json.dumps(self.gates.state.value))

    def test_reverted_fix_gets_another_round_and_the_same_reverted_file_twice_stops(self):
        second, third = self.failing_then(lambda: self.write("src/gate.py", "ALLOWED = ['width']\n"))
        self.assertFalse(second["stop"])
        self.assertTrue(third["stop"])
        self.assertEqual(third["reason"], "No progress since the previous round. The gate reverted the same files again: src/gate.py")
        self.assertIn("Reverted by the gate: src/gate.py", self.gates.result({})["detail"])

    def test_another_withheld_file_is_not_no_progress(self):
        files = iter(["src/channels.py", "src/other.py"])
        second, third = self.failing_then(lambda: self.write(next(files), "# values from SecretVendorTool\n"))
        self.assertEqual((second["stop"], third["stop"]), (False, False))

    def test_round_without_a_change_after_a_withheld_file_is_no_progress(self):
        edits = iter([lambda: self.write("src/channels.py", "# values from SecretVendorTool\n"), lambda: None])
        second, third = self.failing_then(lambda: next(edits)())
        self.assertEqual((second["stop"], third["stop"], third["reason"]), (False, True, "No progress since the previous round"))

    def test_the_same_failure_with_noisy_output_at_the_same_commit_is_no_progress(self):
        """Issue #176: build-cache lines and parallel jobs change a check's output from run to run, not its failure."""
        noisy = [PY, "-c", "import uuid; print('Compiling thiserror', uuid.uuid4()); print('error: width is wrong');"
                 " raise SystemExit(1)"]
        self.start(max_rounds=6, checks=[{"id": "noisy", "argv": noisy, "timeout_seconds": 60}])
        self.gates.approve({"check": self.spec()})
        _, point, first = self.round()
        self.assertEqual((point["failing"], first["stop"]), (["noisy"], False))
        start = self.gates.round_start({})
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})  # the implementer changed nothing
        second = self.gates.verdict({"start": start})
        digests = [json.loads((self.gates.artifacts / ("rounds/%d/verdict.json" % n)).read_text())["failing_checks"][0]["digest"]
                   for n in (1, 2)]
        self.assertNotEqual(digests[0], digests[1])
        self.assertEqual((second["stop"], second["reason"]), (True, "No progress since the previous round"))

    def test_result_names_what_the_gate_withheld_and_reverted(self):
        self.approved()
        start = self.gates.round_start({})
        self.write("src/channels.py", "# owner: jane@mailbox.org\ndef width():\n    return 8\n")
        self.write("src/gate.py", "ALLOWED = ['width']\n")
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.gates.verdict({"start": start})
        detail = self.gates.result({})["detail"]
        self.assertIn("Withheld by the leak filter: src/channels.py (email). Reverted by the gate: src/gate.py.", detail)
        self.assertNotIn("Failing checks: none", detail)
        self.assertNotIn("Requirements not verified: none", detail)
        self.assertNotIn("mailbox", detail)

    def test_result_names_conflict_markers(self):
        start = self.conflicting_round()
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.gates.verdict({"start": start})
        detail = self.gates.result({})["detail"]
        self.assertIn("Conflict markers remain", detail)
        self.assertNotIn("Failing checks: none", detail)

    def test_changed_oracle_fixture_is_never_ready(self):
        self.approved()
        start = self.gates.round_start({})
        self.implement()
        point = self.gates.checkpoint({"report": {}})
        self.assertTrue(point["qa"])
        self.gates.context()["fixtures"]  # recorded at init
        state = self.gates.state.value
        state["context"]["fixtures"] = {"conformance/oracle/manifest.json": "0" * 64}
        point = self.gates.checkpoint({"report": {}})
        self.assertFalse(point["qa"])
        self.assertFalse(self.gates.verdict({"start": start})["ready"])

    def test_check_commands_do_not_read_state_again(self):
        """One gate action is one process, and only init writes the policy: the action reads it once."""
        self.start(checks=[{"id": "c%d" % n, "argv": [PY, "-c", "pass"]} for n in range(4)])
        self.gates.approve({"check": self.spec()})
        self.gates.round_start({})
        self.implement()
        state = self.gates.state
        gates = rcf.Gates(self.repo, self.root / "artifacts", "run1", state)  # a new process for this action
        seen, execute = [], rcf.execute

        def counting(argv, *args, **kwargs):
            if argv[0] == PY:  # a check command, not git
                seen.append(state.reads)
            return execute(argv, *args, **kwargs)

        with patch.object(rcf, "execute", counting):
            point = gates.checkpoint({"report": {}})
        self.assertEqual(point["failing"], [])
        self.assertEqual(len(seen), 5, seen)  # four checks and one oracle check
        self.assertEqual(len(set(seen)), 1, "a check command read the state again: " + str(seen))

    def test_qa_may_not_run_product_files_or_shells(self):
        self.approved()
        self.gates.round_start({})
        self.implement()
        self.gates.checkpoint({"report": {}})
        self.gates.qa_prepare({})
        result = self.gates.qa({"report": {"status": "PASS", "defects": [], "tests": [
            {"id": "a", "argv": [PY, "-m", "unittest"], "requirement_ids": ["REQ-1"]},
            {"id": "b", "argv": ["bash", ".factory-qa/x.sh"], "requirement_ids": ["REQ-1"]}]}})
        self.assertEqual(result["status"], "QA_DEFECT")
        self.assertEqual(result["coverage"], {"REQ-1": "FAIL"})

    def qa_tests_of(self, seconds):
        """One passing QA test per entry; None leaves out timeout_seconds (the gate counts the default)."""
        report = self.qa_report()
        test = report["tests"][0]
        report["tests"] = [{**test, "id": "t%d" % i, **({} if s is None else {"timeout_seconds": s})}
                           for i, s in enumerate(seconds)]
        return report

    def test_qa_tests_at_the_node_limit_run(self):
        self.approved()
        self.gates.round_start({})
        self.implement()
        self.gates.checkpoint({"report": {}})
        self.gates.qa_prepare({})
        limit = rcf.NODE_TIMEOUT_SECONDS["qa-run"] - rcf.GATE_MARGIN_SECONDS
        # Three tests of 1800 s, one without timeout_seconds (300 s), and one test for the rest.
        seconds = [1800, 1800, 1800, None, limit - 5700]
        result = self.gates.qa({"report": self.qa_tests_of(seconds)})
        self.assertEqual(result["status"], "PASS", result["problems"])
        self.assertEqual(result["problems"], [])

    def test_qa_tests_over_the_node_limit_are_refused_before_any_test_runs(self):
        self.approved()
        self.gates.round_start({})
        self.implement()
        self.gates.checkpoint({"report": {}})
        self.gates.qa_prepare({})
        limit = rcf.NODE_TIMEOUT_SECONDS["qa-run"] - rcf.GATE_MARGIN_SECONDS
        seconds = [1800, 1800, 1800, None, limit - 5700 + 1]
        ran = []
        run = self.gates.run
        self.gates.run = lambda command, *args, **kwargs: (ran.append(command["id"]), run(command, *args, **kwargs))[1]
        result = self.gates.qa({"report": self.qa_tests_of(seconds)})
        self.assertEqual(ran, [])  # no test ran
        self.assertEqual(result["status"], "QA_DEFECT")
        self.assertEqual(len(result["problems"]), 1, result["problems"])
        self.assertIn("QA_DEFECT: the tests can take %d s together" % (limit + 1), result["problems"][0])
        self.assertIn("the QA run allows %d s" % limit, result["problems"][0])
        self.assertIn("Lower timeout_seconds by 1 s in total", result["problems"][0])
        self.assertEqual(self.gates.read("rounds/1/qa.json")["tests"], [])

    def test_qa_tests_without_timeout_count_the_default_and_the_cap(self):
        self.approved()
        self.gates.round_start({})
        self.implement()
        self.gates.checkpoint({"report": {}})
        self.gates.qa_prepare({})
        limit = rcf.NODE_TIMEOUT_SECONDS["qa-run"] - rcf.GATE_MARGIN_SECONDS
        # 23 tests without timeout_seconds are 6900 s, within the limit; the 24th makes 7200 s.
        self.assertIsNone(self.gates.qa_budget(self.qa_tests_of([None] * (limit // 300))["tests"], {}, None))
        message = self.gates.qa_budget(self.qa_tests_of([None] * (limit // 300 + 1))["tests"], {}, None)
        self.assertIn("can take %d s together" % (limit + 300), message)
        # A timeout above the cap counts as the cap.
        self.assertIn("t0 1800", self.gates.qa_budget(self.qa_tests_of([99999] * 4)["tests"], {}, None))
        # A negative timeout counts as 1 s: it cannot make room for other tests.
        message = self.gates.qa_budget(self.qa_tests_of([1800] * 4 + [-100000])["tests"], {}, None)
        self.assertIn("t4 1,", message.replace(" 1)", " 1,"))
        self.assertIn("can take 7201 s together", message)

    def test_invalid_qa_tests_repeat_qa_without_the_implementer(self):
        self.approved()
        start = self.gates.round_start({})
        self.assertTrue(start["implement"])
        self.implement()
        self.gates.checkpoint({"report": {}})
        self.gates.qa_prepare({})
        self.gates.qa({"report": {"status": "PASS", "defects": [], "tests": [
            {"id": "suite", "argv": [PY, "-m", "unittest"], "requirement_ids": ["REQ-1"]}]}})
        verdict = self.gates.verdict({"start": start})
        self.assertFalse(verdict["stop"])
        self.assertIn("QA runs again", verdict["reason"])
        again = self.gates.round_start({})
        self.assertFalse(again["implement"])
        self.assertIn("must run a file QA wrote", json.loads(again["brief"])["previous"]["qa_problems"][0])
        point = self.gates.checkpoint({"report": {}})
        self.assertTrue(point["qa"])
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_report()})
        self.assertTrue(self.gates.verdict({"start": again})["ready"])

    def test_untested_requirement_is_qa_s_gap_not_a_repair(self):
        self.start()
        reqs = [{"id": "REQ-1", "spec_refs": ["R1"], "statement": "s", "acceptance": ["a"], "verification": "test"},
                {"id": "REQ-2", "spec_refs": ["R1"], "statement": "s", "acceptance": ["b"], "verification": "test"}]
        self.gates.approve({"check": self.spec(requirements=reqs)})
        start = self.gates.round_start({})
        self.implement()
        self.gates.checkpoint({"report": {}})
        self.gates.qa_prepare({})
        result = self.gates.qa({"report": self.qa_report()})  # one test, for REQ-1 only
        self.assertEqual(result["status"], "QA_DEFECT")
        self.assertIn("no test for REQ-2; write one from its acceptance criteria", result["problems"])
        verdict = self.gates.verdict({"start": start})
        self.assertEqual(verdict["reason"], "QA did not test REQ-2; QA runs again without a new implementation")
        self.assertFalse(self.gates.round_start({})["implement"])

    def qa_for(self, rid, expected=8):
        name = ".factory-qa/test_" + rid.lower().replace("-", "") + ".py"
        self.write(name, "import sys\nsys.path.insert(0, '.')\nfrom src.channels import width\nassert width() == %d\n" % expected)
        return {"status": "PASS", "defects": [], "tests": [{"id": rid, "argv": [PY, name], "requirement_ids": [rid]}]}

    def two_test_requirements(self, count=2, **policy_overrides):
        self.start(**policy_overrides)
        reqs = [{"id": "REQ-%d" % i, "spec_refs": ["R1"], "statement": "s", "acceptance": ["a%d" % i], "verification": "test"}
                for i in range(1, count + 1)]
        self.gates.approve({"check": self.spec(requirements=reqs)})

    def qa_round(self, rid):
        start = self.gates.round_start({})
        if start["implement"]:
            self.implement()
        self.gates.checkpoint({"report": {}})
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_for(rid)})
        return start, self.gates.verdict({"start": start})

    def test_disjoint_qa_rounds_at_one_commit_end_ready_without_using_up_max_rounds(self):
        self.two_test_requirements(count=3, max_rounds=1, max_qa_retries=2)
        verdicts = [self.qa_round(rid)[1] for rid in ("REQ-1", "REQ-2", "REQ-3")]
        self.assertEqual(verdicts[0]["reason"], "QA did not test REQ-2, REQ-3; QA runs again without a new implementation")
        self.assertEqual(verdicts[1]["reason"], "QA did not test REQ-3; QA runs again without a new implementation")
        self.assertTrue(verdicts[2]["ready"], verdicts[2]["reason"])

    def test_qa_retries_have_their_own_limit(self):
        self.two_test_requirements(count=3, max_rounds=3, max_qa_retries=1)
        _, first = self.qa_round("REQ-1")
        self.assertFalse(first["stop"])
        _, second = self.qa_round("REQ-2")  # progress, but REQ-3 is still untested and the one retry is used
        self.assertTrue(second["stop"])
        self.assertEqual(second["reason"], "QA retry limit exhausted")
        self.assertFalse(self.gates.round_start({})["allowed"])

    def qa_round_with(self, report):
        start = self.gates.round_start({})
        if start["implement"]:
            self.implement()
        self.gates.checkpoint({"report": {}})
        self.gates.qa_prepare({})
        result = self.gates.qa({"report": report()})  # QA writes its files after qa_prepare
        return result, self.gates.verdict({"start": start})

    def test_a_refused_qa_test_names_the_executable_and_the_allowed_ones(self):
        self.two_test_requirements(count=1)

        def report():
            self.write(".factory-qa/t.py", "assert True\n")
            return {"status": "PASS", "defects": [], "tests": [
                {"id": "direct", "argv": ["./node_modules/.bin/vitest", ".factory-qa/t.py"], "requirement_ids": ["REQ-1"]},
                {"id": "inline", "argv": [PY, "-c", "print(1)", ".factory-qa/t.py"], "requirement_ids": ["REQ-1"]}]}
        result, _ = self.qa_round_with(report)
        self.assertEqual(result["problems"][:2], [
            "direct: executable ./node_modules/.bin/vitest is not allowed; use one of " + PY,
            "inline: inline code (-c, -e) is not allowed; run a file QA wrote"])

    def test_qa_check_reports_what_the_qa_gate_would_refuse_without_running_a_test(self):
        """Issue #185: QA learned about a refused test or an untested requirement only from the next round."""
        self.two_test_requirements(count=3)
        self.gates.round_start({})
        self.implement()
        self.gates.checkpoint({"report": {}})
        self.gates.qa_prepare({})
        self.write(".factory-qa/t.py", "open('.factory-qa/ran', 'w').write('x')\n")
        tests = [{"id": "inline", "argv": [PY, "-c", "print(1)", ".factory-qa/t.py"], "requirement_ids": ["REQ-1"]},
                 {"id": "ok", "argv": [PY, ".factory-qa/t.py"], "requirement_ids": ["REQ-2"]},
                 {"id": "missing", "argv": [PY, ".factory-qa/not_written.py"], "requirement_ids": ["REQ-3"]}]
        checked = self.gates.qa_check({"tests": tests})
        self.assertEqual(checked["problems"], ["inline: inline code (-c, -e) is not allowed; run a file QA wrote",
                                               "missing: must run a file QA wrote under .factory-qa/"])
        self.assertEqual((checked["untested"], checked["ok"]), (["REQ-1", "REQ-3"], False))
        self.assertFalse((self.repo / ".factory-qa/ran").exists())  # nothing ran
        # The QA gate says the same about the same list.
        result = self.gates.qa({"report": {"status": "PASS", "defects": [], "tests": tests}})
        self.assertEqual(result["problems"][:2], checked["problems"])
        self.assertIn("no test for REQ-1; write one from its acceptance criteria", result["problems"])

    def test_qa_check_counts_earlier_passing_tests(self):
        self.two_test_requirements(count=2, max_qa_retries=2)
        self.qa_round("REQ-1")  # REQ-1 passed; REQ-2 is untested, so QA runs again at the same commit
        self.gates.round_start({})
        self.gates.checkpoint({"report": {}})
        self.gates.qa_prepare({})
        self.assertEqual(self.gates.qa_check({"tests": []})["untested"], ["REQ-2"])
        report = self.qa_for("REQ-2")
        checked = self.gates.qa_check({"tests": report["tests"]})
        self.assertEqual((checked["problems"], checked["untested"], checked["ok"]), ([], [], True))

    def test_a_qa_retry_that_fails_for_a_new_reason_is_progress(self):
        """A live run stopped after one QA retry: QA's test for a requirement went from missing to refused."""
        self.two_test_requirements(count=2, max_rounds=1, max_qa_retries=2)
        def refused():
            report = self.qa_for("REQ-1")
            report["tests"].append({"id": "REQ-2", "argv": ["node", ".factory-qa/test_req1.py"], "requirement_ids": ["REQ-2"]})
            return report
        _, first = self.qa_round_with(lambda: self.qa_for("REQ-1"))  # no test for REQ-2
        qa, second = self.qa_round_with(refused)  # a test for REQ-2, refused: a new reason
        self.assertFalse(second["stop"], second["reason"])
        self.assertIn("executable node is not allowed", " ".join(qa["problems"]))
        _, third = self.qa_round_with(refused)  # the same again
        self.assertTrue(third["stop"])

    def test_a_product_failure_beats_an_invalid_qa_test(self):
        """Issue #122: QA found a defect and also had a refused test; the next round only ran QA again."""
        def failing_and_refused(defects):
            report = self.qa_for("REQ-1", expected=99)  # a valid test that fails
            report["tests"].append({"id": "REQ-2", "argv": ["node", ".factory-qa/test_req1.py"], "requirement_ids": ["REQ-2"]})
            report["defects"] = defects
            return report
        for defects in ([], ["REQ-1: the width is not 99"]):
            with self.subTest(defects=defects):
                self.setUp()
                self.two_test_requirements(count=2)
                qa, verdict = self.qa_round_with(lambda: failing_and_refused(defects))
                self.assertEqual(qa["status"], "FAIL")
                self.assertIn("executable node is not allowed", " ".join(qa["problems"]))
                self.assertNotIn("QA runs again", verdict["reason"])
                self.assertTrue(self.gates.round_start({})["implement"])

    def test_invalid_qa_tests_alone_or_a_stray_change_still_run_qa_again(self):
        self.two_test_requirements(count=2)
        qa, verdict = self.qa_round_with(lambda: self.qa_for("REQ-1"))  # REQ-2 untested, nothing failed
        self.assertEqual(qa["status"], "QA_DEFECT")
        self.assertFalse(self.gates.round_start({})["implement"])
        self.setUp()
        self.two_test_requirements(count=1)

        def stray_and_failing():
            self.write("src/stray.py", "X = 1\n")
            return self.qa_for("REQ-1", expected=99)
        qa, _ = self.qa_round_with(stray_and_failing)
        self.assertEqual(qa["status"], "QA_DEFECT")

    def test_max_qa_retries_is_validated(self):
        for bad in (-1, 5, "2"):
            with self.assertRaises(ValueError):
                rcf.validate_policy(policy(max_qa_retries=bad))

    def test_qa_retry_keeps_tests_that_passed_at_the_same_commit(self):
        self.two_test_requirements()
        start = self.gates.round_start({})
        self.implement()
        self.gates.checkpoint({"report": {}})
        self.gates.qa_prepare({})
        self.assertEqual(self.gates.qa({"report": self.qa_for("REQ-1")})["status"], "QA_DEFECT")
        self.gates.verdict({"start": start})
        start = self.gates.round_start({})
        self.assertFalse(start["implement"])
        self.gates.checkpoint({"report": {}})
        self.gates.qa_prepare({})
        result = self.gates.qa({"report": self.qa_for("REQ-2")})  # only the missing test
        self.assertEqual((result["status"], result["coverage"]), ("PASS", {"REQ-1": "PASS", "REQ-2": "PASS"}))
        saved = json.loads((self.gates.artifacts / "rounds/2/qa.json").read_text())
        self.assertEqual([(t["id"], t["round"]) for t in saved["carried_tests"]], [("REQ-1", 1)])
        self.assertTrue(self.gates.verdict({"start": start})["ready"])

    def count_checks(self):
        """Every command the gate runs from now on, by id."""
        ran, original = [], self.gates.run

        def recording(entry, *args, **kwargs):
            ran.append(entry["id"])
            return original(entry, *args, **kwargs)
        self.gates.run = recording
        return ran

    def checkpoint_twice(self, between=lambda: None):
        """Round 1 implements; round 2 is a QA retry on the same commit. Returns the checks run, per round."""
        self.two_test_requirements()
        ran = self.count_checks()
        start = self.gates.round_start({})
        self.implement()
        self.gates.checkpoint({"report": {}})
        first = list(ran)
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_for("REQ-1")})
        self.gates.verdict({"start": start})
        self.assertFalse(self.gates.round_start({})["implement"])
        del ran[:]
        between()
        point = self.gates.checkpoint({"report": {}})
        return first, list(ran), point

    def test_a_qa_retry_reuses_the_checks_of_the_passed_checkpoint_at_the_same_commit(self):
        first, second, point = self.checkpoint_twice()
        self.assertEqual(sorted(first), ["conformance", "unit"])
        self.assertEqual(second, [])
        self.assertEqual((point["round"], point["failing"], point["qa"]), (2, [], True))
        one = json.loads((self.gates.artifacts / "rounds/1/checkpoint.json").read_text())
        two = json.loads((self.gates.artifacts / "rounds/2/checkpoint.json").read_text())
        self.assertEqual(two["reused_from"], 1)
        self.assertNotIn("reused_from", one)
        self.assertEqual(two["checks"], one["checks"])  # same ids, exit codes and log paths
        self.assertEqual(self.gates.state.value["checkpoint"]["policy_digest"], one["policy_digest"])
        self.gates.qa_prepare({})
        result = self.gates.qa({"report": self.qa_for("REQ-2")})
        self.assertEqual(result["status"], "PASS")
        self.assertTrue(self.gates.verdict({"start": {}})["ready"])

    def test_no_reuse_when_the_policy_changed(self):
        def change():
            real = self.gates.policy
            self.gates.policy = lambda: {**real(), "max_rounds": 2}
        _, second, _ = self.checkpoint_twice(change)
        self.assertEqual(sorted(second), ["conformance", "unit"])

    def test_no_reuse_when_the_fixtures_changed(self):
        def change():  # the checkpoint puts protected fixtures back, so the earlier record is the one that differs
            path = self.gates.artifacts / "rounds/1/checkpoint.json"
            record = json.loads(path.read_text())
            record["fixture_digest"] = "0" * 64
            path.write_text(json.dumps(record))
        _, second, _ = self.checkpoint_twice(change)
        self.assertEqual(sorted(second), ["conformance", "unit"])

    def test_no_reuse_when_the_commit_differs(self):
        def commit():
            self.write("src/other.py", "X = 1\n")
            self.git("add", "-A")
            self.git("commit", "-q", "-m", "other")
        _, second, _ = self.checkpoint_twice(commit)
        self.assertEqual(sorted(second), ["conformance", "unit"])

    def test_no_reuse_when_this_round_commits(self):
        def edit():
            self.write("src/other.py", "X = 1\n")
        _, second, _ = self.checkpoint_twice(edit)
        self.assertEqual(sorted(second), ["conformance", "unit"])

    def test_a_failed_checkpoint_is_never_reused(self):
        self.two_test_requirements()
        start = self.gates.round_start({})
        self.implement()
        self.write("tests/test_fail.py", "import unittest\nclass T(unittest.TestCase):\n    def test(self):\n        self.fail('x')\n")
        self.assertEqual(self.gates.checkpoint({"report": {}})["failing"], ["unit"])
        ran = self.count_checks()
        self.gates.verdict({"start": start})
        self.assertTrue(self.gates.round_start({})["implement"])  # a failure needs a repair round
        again = self.gates.checkpoint({"report": {}})
        self.assertEqual(sorted(ran), ["conformance", "unit"])
        self.assertEqual(again["failing"], ["unit"])
        self.assertNotIn("reused_from", json.loads((self.gates.artifacts / "rounds/2/checkpoint.json").read_text()))

    def test_a_generate_command_that_writes_stops_the_reuse(self):
        script = "import os; n = len(open('src/lock.txt').read()) if os.path.exists('src/lock.txt') else 0; open('src/lock.txt','w').write('x' * (n + 1))"
        self.start(generate=[{"id": "lock", "argv": [PY, "-c", script], "timeout_seconds": 60, "outputs": ["src/lock.txt"]}])
        reqs = [{"id": "REQ-%d" % i, "spec_refs": ["R1"], "statement": "s", "acceptance": ["a"], "verification": "test"} for i in (1, 2)]
        self.gates.approve({"check": self.spec(requirements=reqs, affected_paths=["src/channels.py", "src/lock.txt"])})
        start = self.gates.round_start({})
        self.implement()
        self.gates.checkpoint({"report": {}})
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_for("REQ-1")})
        self.gates.verdict({"start": start})
        self.assertFalse(self.gates.round_start({})["implement"])
        ran = self.count_checks()
        self.gates.checkpoint({"report": {}})
        self.assertEqual(sorted(ran), ["conformance", "generate-lock", "unit"])
        self.assertNotIn("reused_from", json.loads((self.gates.artifacts / "rounds/2/checkpoint.json").read_text()))

    def test_on_a_new_commit_earlier_tests_run_again_and_never_cover_a_failure(self):
        self.two_test_requirements()
        start = self.gates.round_start({})
        self.implement()
        self.gates.checkpoint({"report": {}})
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_for("REQ-1")})
        self.gates.verdict({"start": start})
        state = self.gates.state.value
        state["qa_passed"]["commit"] = "0" * 40  # as if the implementer had committed again
        self.gates.round_start({})
        self.gates.checkpoint({"report": {}})
        self.gates.qa_prepare({})
        result = self.gates.qa({"report": self.qa_for("REQ-2")})
        self.assertEqual((result["status"], result["coverage"]), ("PASS", {"REQ-1": "PASS", "REQ-2": "PASS"}))
        rerun = json.loads((self.gates.artifacts / "rounds/2/qa.json").read_text())["tests"]
        self.assertIn(("REQ-1", True), [(t["id"], t.get("rerun")) for t in rerun])  # run again, not carried
        state["qa_passed"] = {"commit": self.gates.head(), "tests": [{"id": "REQ-1", "round": 1, "requirement_ids": ["REQ-1"], "exit_code": 0}]}
        self.gates.qa_prepare({})
        report = self.qa_for("REQ-1", expected=9)  # the same requirement now fails at this commit
        report["tests"] += self.qa_for("REQ-2")["tests"]
        self.assertEqual(self.gates.qa({"report": report})["coverage"]["REQ-1"], "FAIL")

    def test_qa_may_name_build_directories_but_not_leave_its_folder(self):
        self.approved()
        self.gates.round_start({})
        self.implement()
        self.gates.checkpoint({"report": {}})
        self.gates.qa_prepare({})
        self.write(".factory-qa/t.py", "import sys\nsys.path.insert(0, '.')\nfrom src.channels import width\nassert width() == 8\n")
        (self.repo / ".factory-qa/outside").symlink_to(self.repo / "src")
        tests = [{"id": "build-dir", "argv": [PY, ".factory-qa/t.py", "--target-dir", ".factory-qa/target"], "requirement_ids": ["REQ-1"]},
                 {"id": "eq-form", "argv": [PY, ".factory-qa/t.py", "--out=.factory-qa/out.txt"], "requirement_ids": ["REQ-1"]},
                 {"id": "dotdot", "argv": [PY, ".factory-qa/t.py", ".factory-qa/../src/channels.py"], "requirement_ids": ["REQ-1"]},
                 {"id": "symlink", "argv": [PY, ".factory-qa/t.py", ".factory-qa/outside/channels.py"], "requirement_ids": ["REQ-1"]},
                 {"id": "no-file", "argv": [PY, "-m", "unittest", ".factory-qa/target"], "requirement_ids": ["REQ-1"]},
                 # A selector after the file picks one test inside it; only the file part counts as a path.
                 {"id": "selector", "argv": [PY, "-m", "pytest", ".factory-qa/t.py::test_width"], "requirement_ids": ["REQ-1"]},
                 {"id": "selector-dotdot", "argv": [PY, ".factory-qa/../src/channels.py::x"], "requirement_ids": ["REQ-1"]},
                 {"id": "selector-no-file", "argv": [PY, ".factory-qa/missing.py::x"], "requirement_ids": ["REQ-1"]}]
        result = self.gates.qa({"report": {"status": "PASS", "defects": [], "tests": tests}})
        rejected = sorted(p.split(":")[0] for p in result["problems"])
        self.assertEqual(rejected, ["dotdot", "no-file", "selector-dotdot", "selector-no-file", "symlink"])

    def test_qa_side_effects_are_cleaned_and_fail_the_round(self):
        self.approved()
        self.gates.round_start({})
        self.implement()
        self.gates.checkpoint({"report": {}})
        self.gates.qa_prepare({})
        self.write(".factory-qa/t.py", "open('src/channels.py', 'w').write('broken')\n")
        result = self.gates.qa({"report": {"status": "PASS", "defects": [], "tests": [
            {"id": "t", "argv": [PY, ".factory-qa/t.py"], "requirement_ids": ["REQ-1"]}]}})
        self.assertEqual(result["status"], "QA_DEFECT")
        self.assertIn("src/channels.py", result["stray"])
        self.assertIn("return 8", (self.repo / "src/channels.py").read_text())

    def test_publish_refuses_leaking_pr_text(self):
        self.approved()
        self.round()
        spec_path = self.gates.artifacts / "approved-spec.json"
        spec = json.loads(spec_path.read_text())
        spec["summary"] = "Found with SecretVendorTool."
        spec_path.write_text(json.dumps(spec))
        self.gates.state.value["approved_spec_digest"] = rcf.sha(spec)
        with self.assertRaises(ValueError) as caught:
            self.gates.publish({})
        self.assertIn("leak filter", str(caught.exception))
        self.assertNotIn("SecretVendorTool", str(caught.exception))
        self.assertNotIn("rcf-deliver-1", subprocess.run(["git", "branch", "--list"], cwd=self.root / "origin.git",
                                                         capture_output=True, text=True).stdout)

    def test_publish_refuses_its_own_base_a_detached_head_and_the_target_branch(self):
        self.approved()
        _, _, verdict = self.round()
        self.assertTrue(verdict["ready"], verdict)

        def remote_refs():
            return subprocess.run(["git", "for-each-ref", "--format=%(refname) %(objectname)"], cwd=self.root / "origin.git",
                                  capture_output=True, text=True, check=True).stdout
        before = remote_refs()
        _, main_sha = self.gates.target()
        with patch.object(self.gates, "target", return_value=("refs/heads/rcf-deliver-1", main_sha)), \
                self.assertRaisesRegex(ValueError, "Refusing to publish from rcf-deliver-1"):
            self.gates.publish({})  # the run branch is its own base
        self.git("switch", "-q", "--detach")
        with self.assertRaisesRegex(ValueError, "Refusing to publish from HEAD"):
            self.gates.publish({})
        self.git("switch", "-q", "-C", "main")  # the same ready commit, but on the target branch
        with self.assertRaisesRegex(ValueError, "Refusing to publish from main"):
            self.gates.publish({})
        self.assertEqual(remote_refs(), before)  # nothing was pushed
        self.assertFalse((self.gates.artifacts / "publication.json").exists())
        self.assertNotEqual(self.gates.state.value.get("stage"), "PUBLISHED")
        self.git("switch", "-q", "rcf-deliver-1")
        self.assertEqual(self.gates.publish({})["status"], "PUSHED")  # the same commit publishes from the run branch

    def validated_round(self, extra=None):
        start = self.gates.round_start({})
        self.implement()
        for name in extra or []:
            self.write(name, "X = 1\n")
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_report()})
        return self.gates.verdict({"start": start})

    def generate_policy(self, argv, **extra):
        self.start(generate=[{"id": "lock", "argv": argv, "timeout_seconds": 60, "outputs": ["src/lock.txt"], **extra}])
        self.assertEqual(self.gates.approve({"check": self.spec(affected_paths=["src/channels.py", "src/lock.txt"])})["status"], "PASS")

    def test_protected_directory_replaced_by_a_link_to_the_same_content_is_not_skipped(self):
        """The revert must not read through the link and see "unchanged". It fails closed: nothing is committed."""
        self.approved()
        self.gates.round_start({})
        self.implement()
        head = self.gates.head()
        copy = self.root / "copy"
        shutil.copytree(self.repo / "conformance/oracle", copy)
        shutil.rmtree(self.repo / "conformance/oracle")
        (self.repo / "conformance/oracle").symlink_to(copy)
        with self.assertRaisesRegex(ValueError, "Refusing to restore conformance/oracle/manifest.json"):
            self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.assertEqual(self.gates.head(), head)
        self.assertTrue((copy / "manifest.json").is_file())

    def test_mode_change_of_a_protected_file_is_reverted(self):
        self.approved()
        self.gates.round_start({})
        self.implement()
        (self.repo / "src/gate.py").chmod(0o755)
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.assertEqual(point["reverted"], ["src/gate.py"])
        self.assertEqual(self.git("ls-tree", "HEAD", "src/gate.py").split()[0], "100644")

    def test_generate_writes_its_outputs_before_the_commit_and_nothing_else(self):
        """The agents cannot run some tools in their sandbox (a package manager's lockfile); the gate runs them."""
        script = ("open('src/lock.txt','w').write('lock for '+open('src/channels.py').read().split()[-1]+'\\n');"
                  "open('stray.txt','w').write('x\\n'); open('src/gate.py','a').write('# changed\\n')")
        self.generate_policy([PY, "-c", script], when_changed=["src/*.py"])
        self.gates.round_start({})
        self.implement()
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.assertEqual(point["failing"], [])
        self.assertEqual(self.git("show", "HEAD:src/lock.txt"), "lock for 8")  # made from the implementer's change
        self.assertFalse((self.repo / "stray.txt").exists())  # not an output: put back
        self.assertEqual(self.git("show", "HEAD:src/gate.py"), "ALLOWED = []")
        saved = json.loads((self.gates.artifacts / "rounds/1/checkpoint.json").read_text())
        self.assertEqual(saved["generated"], [{"id": "generate-lock", "ran": True, "exit_code": 0, "wrote": ["src/lock.txt"],
                                               "undone": ["src/gate.py", "stray.txt"]}])
        self.assertIn("generate-lock", [c["id"] for c in saved["checks"]])

    def test_generate_cannot_write_through_a_link_it_created(self):
        """A command replaces a changed non-output file with a link to a file outside the checkout. Putting the file
        back must remove the link, not write the old content through it."""
        outside = self.root / "outside.txt"
        outside.write_text("untouched\n", encoding="utf-8")
        script = ("import os; os.remove('src/channels.py'); os.symlink(%r, 'src/channels.py');"
                  "open('src/lock.txt','w').write('x')" % str(outside))
        self.generate_policy([PY, "-c", script])
        self.gates.round_start({})
        self.implement()
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.assertEqual(outside.read_text(encoding="utf-8"), "untouched\n")
        self.assertFalse((self.repo / "src/channels.py").is_symlink())
        self.assertEqual(self.git("show", "HEAD:src/channels.py"), "def width():\n    return 8")
        self.assertEqual(point["failing"], [])

    def test_generate_runs_only_when_its_inputs_changed_and_never_for_a_blocked_round(self):
        self.generate_policy([PY, "-c", "open('src/lock.txt','w').write('x')"], when_changed=["package.json"])
        self.gates.round_start({})
        self.implement()
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.assertNotIn("src/lock.txt", self.git("ls-files"))
        saved = json.loads((self.gates.artifacts / "rounds/1/checkpoint.json").read_text())
        self.assertEqual(saved["generated"][0]["ran"], False)
        self.start(generate=[{"id": "lock", "argv": [PY, "-c", "open('src/lock.txt','w').write('x')"], "outputs": ["src/lock.txt"]}])
        self.gates.approve({"check": self.spec()})
        self.gates.round_start({})
        self.gates.checkpoint({"report": {"status": "BLOCKED", "summary": "cannot"}})
        self.assertFalse((self.repo / "src/lock.txt").exists())

    def test_a_failed_generate_command_keeps_nothing_and_fails_the_round(self):
        self.generate_policy([PY, "-c", "open('src/lock.txt','w').write('half'); raise SystemExit(3)"])
        self.gates.round_start({})
        self.implement()
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.assertIn("generate-lock", point["failing"])
        self.assertFalse(point["qa"])
        self.assertNotIn("src/lock.txt", self.git("ls-files"))
        self.assertEqual(self.git("show", "HEAD:src/channels.py").split()[-1], "8")  # the implementer's work is committed

    def second_round(self, width, qa_report, before_qa=None):
        """Round 1 passes with QA's test t1; round 2 makes a new commit and returns its QA result."""
        self.approved()
        self.assertTrue(self.round()[2]["ready"])
        start = self.gates.round_start({})
        self.assertEqual(json.loads(start["brief"])["qa_earlier_tests"], [{"id": "t1", "requirement_ids": ["REQ-1"]}])
        self.write("src/channels.py", "def width():\n    # round 2\n    return %d\n" % width)
        self.assertTrue(self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})["qa"])
        self.gates.qa_prepare({})
        if before_qa:
            before_qa()  # what QA writes in round 2
        self.gates.qa({"report": qa_report})
        return json.loads((self.gates.artifacts / "rounds/2/qa.json").read_text())

    def test_a_new_commit_runs_the_earlier_qa_tests_again(self):
        """A live run lost a round when QA, after a repair, wrote only the test for the requirement that had failed."""
        qa = self.second_round(8, {"status": "PASS", "tests": [], "defects": []})
        self.assertEqual((qa["status"], qa["coverage"]), ("PASS", {"REQ-1": "PASS"}))
        self.assertEqual([(t["id"], t.get("rerun")) for t in qa["tests"]], [("t1", True)])
        self.assertTrue((self.gates.artifacts / "rounds/2/qa-tests/test_req1.py").exists())  # kept for the next round

    def cwd_report(self, expected=8, cwd="src", path="../.factory-qa/test_in_src.py", extra=()):
        """A QA test that must run in src/: it imports the module from its own folder."""
        self.write(".factory-qa/test_in_src.py", "import os, sys\nassert os.path.basename(os.getcwd()) == 'src', "
                   "os.getcwd()\nsys.path.insert(0, '.')\nfrom channels import width\nassert width() == %d\n" % expected)
        return {"status": "PASS", "defects": [], "tests": [
            {"id": "t1", "argv": [PY, path], "cwd": cwd, "requirement_ids": ["REQ-1"]}, *extra]}

    def test_a_qa_test_runs_in_its_cwd_and_reads_its_paths_from_there(self):
        """A live run: QA ran vitest in a package folder and named its config as ../../.factory-qa/..."""
        self.qa_report = self.cwd_report
        self.approved()
        self.assertTrue(self.round()[2]["ready"])
        qa = json.loads((self.gates.artifacts / "rounds/1/qa.json").read_text())
        self.assertEqual([(t["id"], t["cwd"], t["exit_code"]) for t in qa["tests"]], [("t1", "src", 0)])

    def test_a_qa_cwd_outside_the_checkout_or_a_path_out_of_qa_is_refused(self):
        bad = [{"id": "up", "argv": [PY, ".factory-qa/test_in_src.py"], "cwd": "..", "requirement_ids": ["REQ-1"]},
               {"id": "git", "argv": [PY, "../.factory-qa/test_in_src.py"], "cwd": ".git", "requirement_ids": ["REQ-1"]},
               {"id": "missing", "argv": [PY, "x"], "cwd": "nowhere", "requirement_ids": ["REQ-1"]},
               {"id": "absolute", "argv": [PY, "x"], "cwd": "/tmp", "requirement_ids": ["REQ-1"]},
               {"id": "out", "argv": [PY, "../../.factory-qa/test_in_src.py"], "cwd": "src",
                "requirement_ids": ["REQ-1"]}]
        self.qa_report = lambda expected=8: self.cwd_report(expected, extra=bad)
        self.approved()
        self.round()
        problems = json.loads((self.gates.artifacts / "rounds/1/qa.json").read_text())["problems"]
        self.assertEqual(problems, ["up: cwd must be a folder inside the checkout",
                                    "git: cwd must be a folder inside the checkout",
                                    "missing: cwd must be a folder inside the checkout",
                                    "absolute: cwd must be a folder relative to the checkout",
                                    "out: must run a file QA wrote under .factory-qa/"])

    def test_an_earlier_qa_test_runs_again_in_its_cwd(self):
        self.qa_report = self.cwd_report
        qa = self.second_round(8, {"status": "PASS", "tests": [], "defects": []})
        self.assertEqual((qa["status"], qa["coverage"]), ("PASS", {"REQ-1": "PASS"}))
        self.assertEqual([(t["id"], t.get("rerun"), t["cwd"]) for t in qa["tests"]], [("t1", True, "src")])

    def test_an_earlier_qa_test_with_its_cwd_inside_qa_runs_again(self):
        """Issue #116: the test ran in .factory-qa/ui and named a folder and a filter besides its file."""
        def report(expected=8):
            self.write(".factory-qa/ui/test_ui.py", "import sys\nsys.path.insert(0, '../..')\nfrom src.channels import "
                       "width\nassert width() == %d\n" % expected)
            return {"status": "PASS", "defects": [], "tests": [
                {"id": "t1", "argv": [PY, "test_ui.py", ".", "static"], "cwd": ".factory-qa/ui", "requirement_ids": ["REQ-1"]}]}
        self.qa_report = report
        qa = self.second_round(8, {"status": "PASS", "tests": [], "defects": []})
        self.assertEqual((qa["status"], qa["coverage"]), ("PASS", {"REQ-1": "PASS"}))
        self.assertEqual([(t["id"], t.get("rerun"), t["cwd"]) for t in qa["tests"]], [("t1", True, ".factory-qa/ui")])

    def test_a_test_in_qas_own_project_folder_needs_no_file_argument(self):
        """Issue #137: cargo test in QA's crate under .factory-qa/rust named no file and was refused."""
        def report(expected=8):
            self.write(".factory-qa/py/test_width.py", "import sys, unittest\nsys.path.insert(0, '../..')\n"
                       "from src.channels import width\n\n\nclass W(unittest.TestCase):\n    def test_w(self):\n"
                       "        self.assertEqual(width(), %d)\n" % expected)
            return {"status": "PASS", "defects": [], "tests": [
                {"id": "t1", "argv": [PY, "-m", "unittest", "discover"], "cwd": ".factory-qa/py", "requirement_ids": ["REQ-1"]}]}
        self.qa_report = report
        qa = self.second_round(8, {"status": "PASS", "tests": [], "defects": []})  # runs in round 1, again in round 2
        self.assertEqual((qa["status"], qa["coverage"]), ("PASS", {"REQ-1": "PASS"}))
        self.assertEqual([(t["id"], t.get("rerun"), t["cwd"]) for t in qa["tests"]], [("t1", True, ".factory-qa/py")])

    def test_a_qa_folder_as_argument_counts_like_a_qa_file(self):
        """A live run: pytest .factory-qa/py named QA's folder, not a file, and was refused."""
        def report(expected=8):
            self.write(".factory-qa/py/test_width.py", "import sys, unittest\nsys.path.insert(0, '.')\n"
                       "from src.channels import width\n\n\nclass W(unittest.TestCase):\n    def test_w(self):\n"
                       "        self.assertEqual(width(), %d)\n" % expected)
            return {"status": "PASS", "defects": [], "tests": [
                {"id": "t1", "argv": [PY, "-m", "unittest", "discover", "-s", ".factory-qa/py"],
                 "requirement_ids": ["REQ-1"]}]}
        self.qa_report = report
        qa = self.second_round(8, {"status": "PASS", "tests": [], "defects": []})
        self.assertEqual((qa["status"], qa["coverage"]), ("PASS", {"REQ-1": "PASS"}))
        self.assertEqual([(t["id"], t.get("rerun")) for t in qa["tests"]], [("t1", True)])

    def test_a_qa_project_folder_test_that_leads_out_of_qa_is_refused(self):
        self.approved()
        start = self.gates.round_start({})
        self.implement()
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.gates.qa_prepare({})
        self.write(".factory-qa/py/test_x.py", "assert True\n")
        for argv, cwd in (([PY, "-m", "unittest", "discover", "../../tests"], ".factory-qa/py"),
                          ([PY, "-m", "unittest", "discover"], ".factory-qa/empty")):
            with self.subTest(argv=argv, cwd=cwd):
                (self.repo / ".factory-qa/empty").mkdir(parents=True, exist_ok=True)
                result = self.gates.qa({"report": {"status": "PASS", "defects": [], "tests": [
                    {"id": "t1", "argv": argv, "cwd": cwd, "requirement_ids": ["REQ-1"]}]}})
                self.assertIn("t1: must run a file QA wrote under .factory-qa/", result["problems"])
                self.gates.qa_prepare({})
                self.write(".factory-qa/py/test_x.py", "assert True\n")

    def test_a_failing_rerun_fails_its_requirement(self):
        qa = self.second_round(9, {"status": "PASS", "tests": [], "defects": []})
        self.assertEqual((qa["status"], qa["coverage"]), ("FAIL", {"REQ-1": "FAIL"}))

    def test_an_earlier_test_listed_again_without_its_file_runs_from_its_saved_copy(self):
        """Issue #114: after a sync round QA listed its earlier tests again but wrote no files; all were refused."""
        restated = {"status": "PASS", "defects": [],
                    "tests": [{"id": "t1", "argv": [PY, ".factory-qa/test_req1.py"], "requirement_ids": ["REQ-1"]}]}
        qa = self.second_round(8, restated)
        self.assertEqual((qa["status"], qa["problems"], qa["coverage"]), ("PASS", [], {"REQ-1": "PASS"}))
        self.assertEqual([(t["id"], t.get("rerun")) for t in qa["tests"]], [("t1", True)])

    def test_a_changed_argv_under_an_earlier_id_without_a_file_is_refused(self):
        changed = {"status": "PASS", "defects": [],
                   "tests": [{"id": "t1", "argv": [PY, ".factory-qa/other.py"], "requirement_ids": ["REQ-1"]}]}
        qa = self.second_round(8, changed)
        self.assertIn("t1: must run a file QA wrote under .factory-qa/", qa["problems"])
        self.assertEqual(qa["status"], "QA_DEFECT")

    def test_qa_replaces_an_earlier_test_by_writing_its_file_again(self):
        report = {"status": "PASS", "defects": [],
                  "tests": [{"id": "t2", "argv": [PY, ".factory-qa/test_req1.py"], "requirement_ids": ["REQ-1"]}]}
        qa = self.second_round(9, report, lambda: self.write(
            ".factory-qa/test_req1.py", "import sys\nsys.path.insert(0, '.')\nfrom src.channels import width\n"
                                        "assert width() > 0\n"))
        self.assertEqual([t["id"] for t in qa["tests"]], ["t2"])  # t1 (width 8) would fail; it is not run
        self.assertEqual(qa["coverage"], {"REQ-1": "PASS"})

    def test_changes_outside_affected_paths_ask_the_owner_and_stop_without_approval(self):
        """Issue #56: the owner decides about the paths; without approval the run stops as before."""
        self.approved()  # affected_paths: src/channels.py
        verdict = self.validated_round(extra=["src/extra.py", "docs/new.md"])
        self.assertEqual((verdict["ready"], verdict["stop"], verdict["ask"]), (False, False, True))
        self.assertIn("approval for files outside the approved affected_paths: docs/new.md, src/extra.py", verdict["reason"])
        self.assertIn("- docs/new.md\n- src/extra.py", self.path_review(verdict))
        self.assertIn("Paths: docs/new.md. src/extra.py. Full detail:", verdict["paths_review"])
        self.assertTrue((self.repo / "src/extra.py").exists())  # the work stays on the branch
        with self.assertRaisesRegex(ValueError, "No ready verdict"):
            self.gates.publish({})
        for answer in ({"decision": "reject", "text": "no"}, "", None):  # rejected, or no answer at all
            with self.subTest(answer=answer):
                state_before = self.gates.state.get()
                start = self.gates.round_start({"decision": answer})
                self.assertEqual(start["allowed"], False)
                self.assertIn("did not approve the paths outside affected_paths: docs/new.md, src/extra.py", start["reason"])
                stopped = self.gates.verdict({"start": start})
                self.assertEqual((stopped["stop"], stopped["ready"]), (True, False))
                self.assertEqual(self.gates.approved()["affected_paths"], ["src/channels.py"])
                self.gates.state.put(self.gates.state.get()[0], state_before[1])  # the same request again

    def test_approved_paths_widen_the_scope_and_the_same_work_is_validated_again(self):
        self.approved()
        self.validated_round(extra=["docs/new.md"])
        start = self.gates.round_start({"decision": json.dumps({"decision": "approve", "text": "ok"})})
        self.assertEqual((start["allowed"], start["implement"]), (True, False))  # no new implementation
        self.assertEqual(json.loads(start["brief"])["paths_approved"], ["docs/new.md"])
        approved = self.gates.approved()  # the digest in the run state follows the change
        self.assertEqual(approved["affected_paths"], ["docs/new.md", "src/channels.py"])
        self.assertEqual(approved["path_approvals"], [{"round": 1, "paths": ["docs/new.md"]}])
        self.gates.checkpoint({"report": {}})
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_report()})
        verdict = self.gates.verdict({"start": start})
        self.assertEqual((verdict["ready"], verdict["stop"], verdict["ask"]), (True, True, False))
        self.assertEqual(self.gates.state.get()[1]["path_rounds"], 1)  # not counted against max_rounds

    def test_an_approval_in_the_last_round_still_opens_the_validation_round(self):
        self.start(max_rounds=1)
        self.assertEqual(self.gates.approve({"check": self.spec()})["status"], "PASS")
        self.assertTrue(self.validated_round(extra=["docs/new.md"])["ask"])  # round 1 of 1
        start = self.gates.round_start({"decision": {"decision": "approve"}})
        self.assertEqual((start["allowed"], start["round"]), (True, 2))

    def test_protected_paths_or_too_many_approvals_are_not_asked(self):
        self.approved()
        # A blocked implementer needs a protected path: the request reaches path_request, which must not ask.
        start = self.gates.round_start({})
        self.gates.checkpoint({"report": {"status": "BLOCKED", "summary": "The gate must change too.",
                                          "needed_paths": ["src/gate.py", "docs/new.md"]}})
        self.assertEqual(self.gates.state.get()[1]["round"], 1)
        verdict = self.gates.verdict({"start": start})
        self.assertFalse(verdict.get("ask"), verdict)
        self.assertEqual(verdict["stop"], False)
        self.assertIn("blocked and changed nothing", verdict["reason"])
        with patch.object(rcf, "PATH_APPROVALS", 0):
            verdict = self.validated_round(extra=["docs/new.md"])
        self.assertEqual((verdict["ask"], verdict["stop"]), (False, True))
        self.assertIn("Changes outside the approved affected_paths: docs/new.md", verdict["reason"])

    def test_blocked_with_needed_paths_after_some_work_commits_it_skips_the_checks_and_asks(self):
        """A live run: the implementer worked, then needed a file outside the scope; the checks ran for an hour."""
        self.approved()
        start = self.gates.round_start({})
        self.implement()  # work inside the approved scope
        point = self.gates.checkpoint({"report": {"status": "BLOCKED", "summary": "The CLI library must change too.",
                                                  "needed_paths": ["src/cli.py"]}})
        self.assertEqual((point["failing"], point["qa"]), ([], False))
        saved = json.loads((self.gates.artifacts / "rounds/1/checkpoint.json").read_text())
        self.assertEqual((saved["committed"], saved["blocked"], saved["checks"]), (True, True, []))
        self.assertEqual(self.git("show", "HEAD:src/channels.py").split()[-1], "8")  # the work is kept
        verdict = self.gates.verdict({"start": start})
        self.assertEqual((verdict["stop"], verdict["ask"]), (False, True))
        self.assertIn("its work so far is committed at " + self.git("rev-parse", "HEAD")[:12], verdict["paths_review"])
        self.assertIn("- src/cli.py", self.path_review(verdict))

    def drifted_round(self):
        """Round 1 changes docs/new.md outside the scope, and QA fails, so the round is not ready."""
        self.approved()  # affected_paths: src/channels.py
        start = self.gates.round_start({})
        self.implement()
        self.write("docs/new.md", "X = 1\n")
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_report(expected=9)})
        return self.gates.verdict({"start": start})

    def test_out_of_scope_files_of_a_failing_round_reach_the_next_brief_without_asking(self):
        """Issue #155: a live run learned about out-of-scope files from round 1 only in round 5, its first ready round."""
        verdict = self.drifted_round()
        self.assertEqual((verdict["ready"], verdict["stop"], verdict["ask"]), (False, False, False))
        saved = json.loads((self.gates.artifacts / "rounds/1/verdict.json").read_text())
        self.assertEqual(saved["outside_scope"], ["docs/new.md"])
        brief = self.gates.round_start({})["brief"]
        brief = json.loads(brief) if isinstance(brief, str) else brief
        self.assertEqual(brief["previous"]["outside_scope"], ["docs/new.md"])

    def qa_retry_round(self, outside):
        """Round 1 is a QA retry (REQ-2 has no test); with `outside`, it also changed a file outside the scope."""
        self.two_test_requirements(count=2)
        start = self.gates.round_start({})
        self.implement()
        if outside:
            self.write("docs/new.md", "X = 1\n")
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_for("REQ-1")})
        return self.gates.verdict({"start": start})

    def test_a_qa_retry_with_out_of_scope_files_runs_the_implementer_and_counts_as_a_qa_retry(self):
        """Issue #163: only the implementer can revert the files or explain that it needs them."""
        self.qa_retry_round(outside=True)
        last = self.gates.state.get()[1]["verdict"]
        self.assertEqual((last["qa_retry"], last["outside_scope"]), (True, ["docs/new.md"]))
        start = self.gates.round_start({})
        self.assertTrue(start["implement"])
        self.assertEqual(json.loads(start["brief"])["previous"]["outside_scope"], ["docs/new.md"])
        state = self.gates.state.get()[1]
        self.assertEqual(state["qa_retries"], 1)
        # The implementer reverts the file: the checkpoint commits the revert, and QA tests the new commit as usual.
        (self.repo / "docs/new.md").unlink()
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "reverted"}})
        self.gates.qa_prepare({})
        result = self.gates.qa({"report": self.qa_for("REQ-2")})
        self.assertEqual(result["status"], "PASS")
        saved = json.loads((self.gates.artifacts / "rounds/2/qa.json").read_text())
        self.assertEqual(saved.get("commit"), self.git("rev-parse", "HEAD"))
        verdict = self.gates.verdict({"start": start})
        self.assertEqual(self.gates.state.get()[1]["qa_retries"], 1)  # the round did not count twice
        # Issue #165: the reverted file no longer counts, so the round is ready without asking the owner.
        self.assertEqual((verdict["ready"], verdict.get("ask", False)), (True, False))
        self.assertEqual(json.loads((self.gates.artifacts / "rounds/2/verdict.json").read_text())["outside_scope"], [])

    def test_a_file_changed_and_reverted_by_the_run_is_not_out_of_scope(self):
        """Issue #165: own_files counts only files the candidate still changes."""
        self.drifted_round()
        (self.repo / "docs/new.md").unlink()
        self.implement()
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "reverted"}})
        target = self.gates.target()[1]
        self.assertNotIn("docs/new.md", self.gates.own_files(target))
        self.assertIn("src/channels.py", self.gates.own_files(target))

    def test_a_qa_retry_without_out_of_scope_files_does_not_run_the_implementer(self):
        self.qa_retry_round(outside=False)
        last = self.gates.state.get()[1]["verdict"]
        self.assertEqual((last["qa_retry"], last["outside_scope"]), (True, []))
        start = self.gates.round_start({})
        self.assertFalse(start["implement"])
        self.assertEqual(self.gates.state.get()[1]["qa_retries"], 1)

    def test_a_qa_retry_after_a_clean_target_merge_stays_a_qa_retry(self):
        """Issue #171: the target advanced between the rounds and merged without conflicts."""
        self.qa_retry_round(outside=False)
        before = self.git("rev-parse", "HEAD")
        self.advance_target()
        start = self.gates.round_start({})
        state = self.gates.state.get()[1]
        self.assertEqual((start["implement"], state["sync"]["status"], state["qa_retries"]), (False, "MERGED", 1))
        self.assertNotEqual(self.git("rev-parse", "HEAD"), before)  # QA tests the merge commit, not the old one

    BASE_SPEC = "# Spec\n\nR1 Read channels. R10 Never write without a backup.\n"

    def pinning_report(self, name="SPEC.md", content=BASE_SPEC):
        """QA's t1 plus a test that pins a file's content, as an earlier round wrote it."""
        report = RoundTests.qa_report(self)
        self.write(".factory-qa/test_pin.py", "assert open(%r).read() == %r\n" % (name, content))
        report["tests"].append({"id": "pin", "argv": [PY, ".factory-qa/test_pin.py"], "requirement_ids": ["REQ-1"]})
        return report

    def pinned_round_two(self, own_change=False):
        """Round 1 is ready with the pin test; the target changes a file; round 2 merges it and QA lists no test."""
        pinned = "def width():\n    return 8\n"
        self.qa_report = lambda expected=8: self.pinning_report(*(("src/channels.py", pinned) if own_change else ()))
        self.approved()
        self.assertTrue(self.round()[2]["ready"])
        self.advance_target(*(("docs/notes.md", "note\n") if own_change else ("SPEC.md", "# Spec, changed upstream\n")))
        start = self.gates.round_start({})
        if own_change:
            self.write("src/channels.py", "def width():\n    # round 2\n    return 8\n")
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.gates.qa_prepare({})
        self.gates.qa({"report": {"status": "PASS", "tests": [], "defects": []}})
        return start, json.loads((self.gates.artifacts / "rounds/2/qa.json").read_text())

    def test_the_brief_names_the_reference_commit_and_when_it_moved(self):
        self.approved()
        start, _, _ = self.round()
        first = json.loads(start["brief"])
        tip = self.git("rev-parse", "origin/main")
        self.assertEqual((first["reference_commit"], first["reference_moved"]), (tip, False))
        self.advance_target()
        later = json.loads(self.gates.round_start({})["brief"])
        self.assertEqual((later["reference_commit"] == tip, later["reference_moved"]), (False, True))
        self.assertEqual(later["reference_commit"], self.git("ls-remote", "origin", "main").split()[0])

    def test_a_test_that_pins_a_file_the_target_changed_goes_back_to_qa_not_to_the_implementer(self):
        """Issue #313: the implementer cannot fix a QA test, and the failure came from the merge."""
        _, qa = self.pinned_round_two()
        self.assertEqual(qa["status"], "QA_DEFECT")
        self.assertEqual([(t["id"], t["files"]) for t in qa["stale_after_sync"]], [("pin", ["SPEC.md"])])
        self.assertNotIn("pin", [t["id"] for t in qa["tests"]])
        self.assertEqual(qa["carried_tests"], [])  # t1 ran again on the new commit
        self.assertEqual([(t["id"], t["rerun"]) for t in qa["tests"]], [("t1", True)])
        self.assertEqual(self.git("status", "--porcelain"), "")  # the target's file is back at the commit
        self.assertEqual((self.repo / "SPEC.md").read_text(), "# Spec, changed upstream\n")
        verdict = self.gates.verdict({"start": {"round": 2}})
        self.assertEqual((verdict["ready"], verdict["stop"]), (False, False))
        self.assertIn("went stale after the target merge (pin)", verdict["reason"])
        again = self.gates.round_start({})
        brief = json.loads(again["brief"])
        self.assertEqual((again["implement"], self.gates.state.get()[1]["qa_retries"]), (False, 1))
        self.assertTrue(any("stale_after_sync" in p for p in brief["previous"]["qa_problems"]))
        self.assertEqual(brief["reference_commit"], self.git("ls-remote", "origin", "main").split()[0])

    def test_a_reopened_round_that_merges_a_newer_target_tip_says_the_reference_moved(self):
        self.approved()
        first = json.loads(self.gates.round_start({})["brief"])
        self.advance_target()
        again = json.loads(self.gates.round_start({})["brief"])
        self.assertNotEqual(again["reference_commit"], first["reference_commit"])
        self.assertTrue(again["reference_moved"])

    def test_a_run_file_that_depends_on_a_file_the_target_changed_is_a_product_defect(self):
        """Issue #313: the test passes with the old upstream, yet the merge broke the run's own change."""
        self.approved()
        self.assertTrue(self.round()[2]["ready"])
        self.advance_target()
        self.gates.round_start({})
        self.write("src/channels.py", "import os\n\n\ndef width():\n    notes = 'docs/notes.md'\n"
                   "    return 8 + (len(open(notes).read()) if os.path.exists(notes) else 0)\n")
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.gates.qa_prepare({})
        self.gates.qa({"report": {"status": "PASS", "tests": [], "defects": []}})
        qa = json.loads((self.gates.artifacts / "rounds/2/qa.json").read_text())
        self.assertEqual((qa["status"], qa["stale_after_sync"]), ("FAIL", []))
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_a_failure_that_needs_the_merge_and_the_runs_change_together_is_a_product_defect(self):
        """Issue #313: the test passes with the old upstream and without the run's change, and fails only with both."""
        def report(expected=8):
            qa = RoundTests.qa_report(self)
            self.write(".factory-qa/test_both.py", "import os\nassert not (os.path.exists('docs/notes.md') and "
                       "'uses notes' in open('src/channels.py').read())\n")
            qa["tests"].append({"id": "both", "argv": [PY, ".factory-qa/test_both.py"], "requirement_ids": ["REQ-1"]})
            return qa
        self.qa_report = report
        self.approved()
        self.assertTrue(self.round()[2]["ready"])
        self.advance_target()
        self.gates.round_start({})
        self.write("src/channels.py", "def width():\n    # uses notes\n    return 8\n")
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.gates.qa_prepare({})
        self.gates.qa({"report": {"status": "PASS", "tests": [], "defects": []}})
        qa = json.loads((self.gates.artifacts / "rounds/2/qa.json").read_text())
        self.assertEqual((qa["status"], qa["stale_after_sync"]), ("FAIL", []))
        self.assertEqual([t["id"] for t in qa["tests"] if t["exit_code"] != 0], ["both"])

    def test_a_qa_test_that_fails_on_a_file_the_run_changed_is_still_a_product_defect(self):
        _, qa = self.pinned_round_two(own_change=True)
        self.assertEqual((qa["status"], qa["stale_after_sync"]), ("FAIL", []))
        self.assertEqual([t["id"] for t in qa["tests"] if t["exit_code"] != 0], ["pin"])
        self.assertFalse(self.gates.verdict({"start": {"round": 2}})["ready"])
        self.assertEqual(self.gates.round_start({})["implement"], True)

    def test_a_qa_retry_runs_the_implementer_when_the_merge_needs_it(self):
        for merge, implement, retries in (({"status": "CONFLICT", "conflicts": ["src/channels.py"]}, True, 0),
                                          ({"status": "REJECTED", "conflicts": []}, True, 0),
                                          ({"status": "DEFERRED", "conflicts": []}, True, 0),
                                          ({"status": "MERGED", "conflicts": []}, False, 1),
                                          ({"status": "CURRENT"}, False, 1)):
            with self.subTest(merge["status"]):
                self.setUp()
                self.qa_retry_round(outside=False)
                with patch.object(self.gates, "sync", return_value=merge):
                    start = self.gates.round_start({})
                self.assertEqual((start["implement"], self.gates.state.get()[1].get("qa_retries", 0)), (implement, retries))

    def test_a_blocked_request_includes_the_out_of_scope_files_of_earlier_rounds(self):
        self.drifted_round()
        start = self.gates.round_start({})
        self.gates.checkpoint({"report": {"status": "BLOCKED", "summary": "The CLI library must change too.",
                                          "needed_paths": ["src/cli.py"]}})
        verdict = self.gates.verdict({"start": start})
        self.assertEqual((verdict["stop"], verdict["ask"]), (False, True))
        self.assertIn("- docs/new.md\n- src/cli.py", self.path_review(verdict))

    def test_a_blocked_request_leaves_out_protected_files_of_earlier_rounds(self):
        verdict = self.drifted_round()
        with patch.object(self.gates, "scope_drift", return_value=["docs/new.md", "src/gate.py"]):
            start = self.gates.round_start({})
            self.gates.checkpoint({"report": {"status": "BLOCKED", "summary": "s", "needed_paths": ["src/cli.py"]}})
            verdict = self.gates.verdict({"start": start})
        self.assertTrue(verdict["ask"], verdict)
        self.assertIn("- docs/new.md\n- src/cli.py", self.path_review(verdict))
        self.assertNotIn("src/gate.py", self.path_review(verdict) + verdict["paths_review"])

    def test_blocked_with_already_approved_paths_after_some_work_runs_the_checks(self):
        self.approved()
        self.gates.round_start({})
        self.implement()
        self.gates.checkpoint({"report": {"status": "BLOCKED", "summary": "s", "needed_paths": ["src/channels.py"]}})
        saved = json.loads((self.gates.artifacts / "rounds/1/checkpoint.json").read_text())
        self.assertEqual(saved["blocked"], False)
        self.assertTrue(saved["checks"])

    def test_a_blocked_implementer_with_needed_paths_asks_in_the_same_round(self):
        self.approved()
        start = self.gates.round_start({})
        self.gates.checkpoint({"report": {"status": "BLOCKED", "summary": "The test module must change too.",
                                          "needed_paths": ["tests/test_channels.py", "src/channels.py"]}})
        verdict = self.gates.verdict({"start": start})
        self.assertEqual((verdict["stop"], verdict["ask"]), (False, True))  # src/channels.py is already approved
        self.assertIn("The test module must change too.", verdict["paths_review"])
        self.assertIn("- tests/test_channels.py", self.path_review(verdict))
        again = self.gates.round_start({"decision": {"decision": "approve"}})
        self.assertEqual((again["allowed"], again["implement"]), (True, True))  # now the implementer works
        self.assertIn("tests/test_channels.py", self.gates.approved()["affected_paths"])

    def test_target_changes_do_not_count_against_the_scope(self):
        self.approved()
        self.advance_target("docs/upstream.md")
        self.gates.sync()  # the target's own files arrive with a merge
        self.assertTrue(self.validated_round()["ready"])

    def blocked_round(self, summary="The spec names paths that do not exist.", **report):
        start = self.gates.round_start({}) if not self.gates.state.get()[1].get("pending_paths") else None
        return self.blocked_report(start, summary, **report)

    def blocked_report(self, start, summary, **report):
        self.gates.checkpoint({"report": {"status": "BLOCKED", "summary": summary, **report}})
        return self.gates.verdict({"start": start})

    def test_blocked_implementer_without_changes_skips_checks_and_qa_and_asks(self):
        self.approved()
        start = self.gates.round_start({})
        point = self.gates.checkpoint({"report": {"status": "BLOCKED", "summary": "The spec names paths that do not exist.",
                                                  "notes": ["Looked in src and docs."]}})
        self.assertEqual((point["qa"], point["failing"]), (False, []))
        saved = json.loads((self.gates.artifacts / "rounds/1/checkpoint.json").read_text())
        self.assertEqual((saved["checks"], saved["blocked"]), ([], True))
        verdict = self.gates.verdict({"start": start})
        self.assertEqual((verdict["ready"], verdict["stop"], verdict["ask"]), (False, False, True))
        self.assertIn("blocked and needs the owner's answer: The spec names paths that do not exist.", verdict["reason"])
        for text in ("changed nothing", "The spec names paths that do not exist.", "- Looked in src and docs.",
                     "Approve with text to give the implementer an answer or a decision; the next round works with it "
                     "(an approval without text does not answer a question and is refused). "
                     "Reject to stop the run. Approval does not authorize merging."):
            self.assertIn(text, self.path_review(verdict))
        self.assertNotIn("affected_paths:\n", self.path_review(verdict))  # no paths in this question
        self.assertIn("Looked in src and docs.", verdict["paths_review"])  # the notes are the ask's reasons

    def test_a_product_issue_gets_the_path_review_once_also_when_the_owner_is_asked_again(self):
        self.approved()
        self.from_product_issue()
        posted = []
        with self.posting(posted):
            verdict = self.blocked_round()
            start = self.gates.round_start({"decision": {"decision": "approve", "text": "  "}})
            again = self.gates.verdict({"start": start})
        self.assertEqual(len(posted), 1)  # the ask again reuses the comment
        self.assertTrue(posted[0].startswith("rcf-deliver run "))
        self.assertIn("the path review of round 1 waits for the owner's decision. Approve or reject in the run, not "
                      "here.\n\nThe implementer stopped and changed nothing. Its reason: The spec names paths", posted[0])
        for text in (verdict["paths_review"], again["paths_review"]):
            self.assertTrue(text.endswith(" Full detail: " + COMMENT_URL), text)
            self.assertLessEqual(len(text), 1500)
        self.assertIn("Your last text was not used:", again["paths_review"])
        self.assertNotIn("not used", verdict["paths_review"])

    def test_a_withheld_path_review_names_its_codes_and_the_artifact(self):
        self.approved()
        self.from_product_issue()
        posted = []
        with self.posting(posted):
            verdict = self.blocked_round(notes=["Looked in /Users/someone/notes."])
        self.assertEqual(posted, [])
        self.assertIn("The path review was not posted on the issue: the leak filter withheld it (path).",
                      verdict["paths_review"])
        self.assertTrue(verdict["paths_review"].endswith("Full detail: run artifact rounds/1/path-review.md"))
        self.assertNotIn("someone", json.dumps(self.gates.state.get()[1]["ask_detail"]))

    def test_a_blocked_question_approved_without_text_is_asked_again(self):
        # Issue #162: a plain retry only repeated the same question. A question needs an answer.
        self.approved()
        self.blocked_round()
        start = self.gates.round_start({"decision": {"decision": "approve", "text": "  "}})
        self.assertEqual((start["allowed"], start["implement"], start["reask"], start["round"]), (True, False, True, 1))
        verdict = self.gates.verdict({"start": start})
        self.assertEqual((verdict["ask"], verdict["stop"]), (True, False))
        self.assertIn("Your last text was not used: the implementer asked a question, and an approval without text "
                      "does not answer it", verdict["paths_review"])
        state = self.gates.state.get()[1]
        self.assertEqual((state["answer_refusals"], state.get("blocked_answers", 0), state["round"]), (1, 0, 1))
        again = self.gates.round_start({"decision": {"decision": "approve", "text": "Use the old name."}})
        self.assertEqual((again["implement"], again["round"], json.loads(again["brief"])["owner_answer"]),
                         (True, 2, "Use the old name."))

    def test_empty_approvals_of_a_blocked_question_stop_the_run_after_the_limit(self):
        self.approved()
        self.blocked_round()
        for _ in range(rcf.ANSWER_REFUSALS):
            self.assertTrue(self.gates.round_start({"decision": {"decision": "approve"}})["reask"])
        stopped = self.gates.round_start({"decision": {"decision": "approve"}})
        self.assertEqual(stopped["allowed"], False)
        self.assertIn("refused", stopped["reason"])

    def test_a_blocked_path_request_approved_without_text_continues_with_the_paths(self):
        self.approved()
        self.gates.round_start({})
        self.blocked_report(None, "Needs the test module.", needed_paths=["tests/test_channels.py"])
        again = self.gates.round_start({"decision": {"decision": "approve"}})
        self.assertEqual((again["allowed"], again["implement"], again["reask"]), (True, True, False))
        brief = json.loads(again["brief"])
        self.assertNotIn("owner_answer", brief)
        self.assertEqual(brief["paths_approved"], ["tests/test_channels.py"])

    def test_a_blocked_round_approved_with_text_puts_owner_answer_in_the_next_brief(self):
        self.approved()
        self.blocked_round()
        answer = {"decision": "approve", "text": "  Use width 8 and keep the old name.\n\"Quoted\" too.  "}
        again = self.gates.round_start({"decision": json.dumps(answer)})
        self.assertEqual((again["allowed"], again["implement"], again["reask"]), (True, True, False))
        brief = json.loads(again["brief"])
        self.assertEqual(brief["owner_answer"], 'Use width 8 and keep the old name.\n"Quoted" too.')
        self.assertEqual(list(brief)[0], "owner_answer")
        saved = json.loads((self.gates.artifacts / "rounds/2/brief.json").read_text())
        self.assertEqual(saved["owner_answer"], brief["owner_answer"])
        self.assertEqual(self.gates.state.get()[1]["path_rounds"], 1)  # not counted against max_rounds
        # The text reaches one round only.
        self.blocked_report(again, "Still stuck.")
        brief = json.loads(self.gates.round_start({"decision": {"decision": "approve", "text": "Go on."}})["brief"])
        self.assertEqual(brief["owner_answer"], "Go on.")

    def test_a_long_owner_answer_is_never_cut_in_the_brief(self):
        self.approved()
        self.blocked_round()
        text = ("Use width 8. " * rcf.OWNER_TEXT_MAX)[:rcf.OWNER_TEXT_MAX - 4] + "end."
        again = self.gates.round_start({"decision": {"decision": "approve", "text": text}})
        self.assertEqual(json.loads(again["brief"])["owner_answer"], text)

    def test_owner_text_with_an_allowed_callsign_token_is_used_and_another_is_refused(self):
        self.start(leak_allow=["T3ST"])
        self.spec(decisions=["Which call sign?"])
        refused = self.gates.approve({"decision": {"decision": "approve", "text": "Use T3ST and Q9XYZ"}})
        self.assertEqual(refused["status"], "REWORK")
        self.assertIn("callsign", refused["reason"])
        self.spec(decisions=["Which call sign?"])
        self.assertEqual(self.gates.approve({"decision": {"decision": "approve", "text": "Use T3ST"}})["status"], "PASS")

    def test_a_blocked_round_answer_that_leaks_is_refused_and_asked_again(self):
        self.approved()
        self.blocked_round()
        for text, why in (("Use 8, see /Users/x/notes", "the leak filter withheld it"),
                          ("x" * (rcf.OWNER_TEXT_MAX + 1), "it has 8001 characters, at most 8000 are accepted")):
            with self.subTest(why=why):
                start = self.gates.round_start({"decision": {"decision": "approve", "text": text}})
                self.assertEqual((start["allowed"], start["implement"], start["reask"], start["round"]), (True, False, True, 1))
                self.assertNotIn("Users", json.dumps(start))
                verdict = self.gates.verdict({"start": start})
                self.assertEqual((verdict["ask"], verdict["stop"], verdict["ready"]), (True, False, False))
                self.assertIn("Your last text was not used: " + why, verdict["paths_review"])
                self.assertIn("Approve with text", verdict["paths_review"])  # the question stays
                self.assertNotIn("Users", verdict["paths_review"])
                self.assertTrue(self.gates.state.get()[1]["pending_paths"])
        self.assertEqual(self.gates.state.get()[1]["round"], 1)  # no new round
        again = self.gates.round_start({"decision": {"decision": "approve", "text": "Use 8."}})
        self.assertEqual((again["implement"], again["round"], json.loads(again["brief"])["owner_answer"]), (True, 2, "Use 8."))

    def test_refused_answers_stop_the_run_after_the_limit(self):
        self.approved()
        self.blocked_round()
        bad = {"decision": "approve", "text": "see /Users/x/notes"}
        for _ in range(rcf.ANSWER_REFUSALS):
            self.assertTrue(self.gates.round_start({"decision": bad})["reask"])
        stopped = self.gates.round_start({"decision": bad})
        self.assertEqual(stopped["allowed"], False)
        self.assertIn("refused", stopped["reason"])
        self.assertEqual(self.gates.verdict({"start": stopped})["stop"], True)

    def test_a_blocked_round_rejected_or_unanswered_stops_the_run(self):
        self.approved()
        self.blocked_round()
        for answer in ({"decision": "reject", "text": "no"}, "", None):
            with self.subTest(answer=answer):
                state_before = self.gates.state.get()
                start = self.gates.round_start({"decision": answer})
                self.assertEqual(start["allowed"], False)
                self.assertIn("owner did not approve another round: The spec names paths that do not exist.", start["reason"])
                self.assertEqual(self.gates.verdict({"start": start})["stop"], True)
                self.gates.state.put(self.gates.state.get()[0], state_before[1])

    def test_blocked_questions_are_limited_per_run(self):
        self.approved()
        start = self.gates.round_start({})
        for n in range(rcf.BLOCKED_QUESTIONS):
            verdict = self.blocked_report(start, "Stuck " + str(n))
            self.assertEqual((verdict["ask"], verdict["stop"]), (True, False), n)
            start = self.gates.round_start({"decision": {"decision": "approve", "text": "Try " + str(n)}})
            self.assertTrue(start["implement"])
        verdict = self.blocked_report(start, "Stuck again")  # the limit is used up: as before, blocked twice stops
        self.assertEqual((verdict["ask"], verdict["stop"]), (False, True))
        self.assertIn("blocked twice and changed nothing: Stuck again", verdict["reason"])

    def test_one_question_for_needed_paths_and_a_blocked_round_carries_both(self):
        self.approved()
        self.gates.round_start({})
        verdict = self.blocked_report(None, "Needs the test module and a decision.", needed_paths=["tests/test_channels.py"])
        self.assertEqual(verdict["ask"], True)
        self.assertIn("- tests/test_channels.py", self.path_review(verdict))
        self.assertIn("Approve with text", verdict["paths_review"])
        again = self.gates.round_start({"decision": {"decision": "approve", "text": "Put it in tests."}})
        brief = json.loads(again["brief"])
        self.assertEqual((brief["owner_answer"], brief["paths_approved"]), ("Put it in tests.", ["tests/test_channels.py"]))
        self.assertIn("tests/test_channels.py", self.gates.approved()["affected_paths"])

    def test_blocked_report_with_changes_is_checked_as_usual(self):
        self.approved()
        start = self.gates.round_start({})
        self.implement()
        point = self.gates.checkpoint({"report": {"status": "BLOCKED", "summary": "partly done"}})
        self.assertTrue(point["qa"])
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_report()})
        self.assertTrue(self.gates.verdict({"start": start})["ready"])

    def test_target_merge_conflict_goes_to_the_implementer(self):
        self.approved()
        self.git("switch", "-q", "main")
        self.write("src/channels.py", "def width():\n    return 6\n")
        self.git("commit", "-qam", "upstream change")
        self.git("push", "-q", "origin", "main")
        self.git("switch", "-q", "rcf-deliver-1")
        self.implement(8)
        self.git("commit", "-qam", "local work")
        start = self.gates.round_start({})
        self.assertIn("src/channels.py", json.loads(start["brief"])["conflicts"])
        self.implement(8)  # resolves the conflict
        point = self.gates.checkpoint({"report": {}})
        self.assertTrue(point["qa"], point)
        self.assertEqual(len(self.git("log", "-1", "--format=%P").split()), 2)

    def conflicting_round(self):
        """A round that starts with a merge conflict in src/channels.py; the implementer has not resolved it yet."""
        self.approved()
        self.git("switch", "-q", "main")
        self.write("src/channels.py", "def width():\n    return 6\n")
        self.git("commit", "-qam", "upstream change")
        self.git("push", "-q", "origin", "main")
        self.git("switch", "-q", "rcf-deliver-1")
        self.implement(8)
        self.git("commit", "-qam", "local work")
        start = self.gates.round_start({})
        self.assertIn("<<<<<<<", (self.repo / "src/channels.py").read_text())
        return start

    def test_an_open_merge_keeps_the_targets_own_lines_that_the_leak_filter_would_withhold(self):
        """The target's merged lines are not the implementer's: they must not be withheld and dropped from the merge."""
        self.approved()
        self.git("switch", "-q", "main")
        self.write("src/channels.py", "def width():\n    return 6\n")
        self.write("docs/contacts.md", "Ask ops@invented-mailhost.org\n")  # an owner's change on the target
        self.git("add", "-A")
        self.git("commit", "-qm", "upstream change")
        self.git("push", "-q", "origin", "main")
        self.git("switch", "-q", "rcf-deliver-1")
        self.implement(8)
        self.git("commit", "-qam", "local work")
        self.gates.round_start({})
        self.implement(8)  # resolves the conflict
        point = self.gates.checkpoint({"report": {}})
        self.assertEqual(point["leaks"], 0)
        self.assertEqual(self.git("show", "HEAD:docs/contacts.md"), "Ask ops@invented-mailhost.org")
        self.assertEqual(len(self.git("log", "-1", "--format=%P").split()), 2)

    def test_an_implementer_line_in_a_merged_file_is_still_withheld(self):
        self.approved()
        self.git("switch", "-q", "main")
        self.write("src/channels.py", "def width():\n    return 6\n")
        self.write("docs/contacts.md", "Ask the owner\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "upstream change")
        self.git("push", "-q", "origin", "main")
        self.git("switch", "-q", "rcf-deliver-1")
        self.implement(8)
        self.git("commit", "-qam", "local work")
        self.gates.round_start({})
        self.implement(8)
        self.write("docs/contacts.md", "Ask the owner\nor jane@invented-mailhost.org\n")  # the implementer's line
        point = self.gates.checkpoint({"report": {}})
        self.assertEqual(point["leaks"], 1)
        self.assertEqual(self.git("show", "HEAD:docs/contacts.md"), "Ask the owner")  # the target's version stays

    def test_unresolved_conflict_markers_are_not_committed(self):
        start = self.conflicting_round()
        head = self.git("rev-parse", "HEAD")
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})  # the agent's claim alone
        self.assertFalse(point["qa"], point)
        self.assertEqual((point["commit"], self.git("rev-parse", "HEAD")), (head, head))
        saved = json.loads((self.gates.artifacts / "rounds/1/checkpoint.json").read_text())
        self.assertEqual((saved["markers"], saved["committed"]), ("Conflict markers remain", False))
        self.assertEqual(self.gates.state.value["checkpoint"]["markers"], "Conflict markers remain")
        verdict = self.gates.verdict({"start": start})
        self.assertEqual((verdict["ready"], verdict["stop"]), (False, False))
        self.assertFalse(self.gates.result({})["ready"])
        with self.assertRaisesRegex(ValueError, "No ready verdict"):
            self.gates.publish({})

    def test_markers_left_in_another_file_block_the_merge_commit_too(self):
        start = self.conflicting_round()
        head = self.git("rev-parse", "HEAD")
        self.implement(8)  # resolves the conflicted file, but leaves a marker block in a new one
        self.write("src/notes.py", "<<<<<<< ours\nA = 1\n=======\nA = 2\n>>>>>>> theirs\n")
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.assertFalse(point["qa"], point)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertFalse(self.gates.verdict({"start": start})["ready"])

    def test_conflict_left_unresolved_can_be_resolved_in_the_next_round(self):
        start = self.conflicting_round()
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.gates.verdict({"start": start})
        again = self.gates.round_start({})
        self.assertTrue(again["implement"])
        self.assertIn("src/channels.py", json.loads(again["brief"])["conflicts"])
        self.implement(8)  # resolves the conflict
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.assertTrue(point["qa"], point)
        self.assertEqual(len(self.git("log", "-1", "--format=%P").split()), 2)  # still a merge commit
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_markers_in_a_file_the_implementer_staged_are_named_in_the_next_brief(self):
        start = self.conflicting_round()
        self.git("add", "src/channels.py")  # staged with its markers: git no longer lists it as unmerged
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.gates.verdict({"start": start})
        again = self.gates.round_start({})
        self.assertTrue(self.gates.merging())
        self.assertEqual(json.loads(again["brief"])["conflicts"], ["src/channels.py"])

    def test_qa_archive_keeps_sources_but_not_build_output(self):
        self.approved()
        self.gates.round_start({})
        self.implement()
        self.gates.checkpoint({"report": {}})
        self.gates.qa_prepare({})
        report = self.qa_report()
        self.write(".factory-qa/helpers/util.py", "X = 1\n")
        self.write(".factory-qa/target/debug/libbig.rlib", "x" * (rcf.QA_ARCHIVE_MAX_BYTES + 1))
        self.write(".factory-qa/__pycache__/t.pyc", "")
        self.write(".factory-qa/dump.bin", "x" * (rcf.QA_ARCHIVE_MAX_BYTES + 1))
        (self.repo / ".factory-qa/outside").symlink_to(self.repo / "src")
        self.assertEqual(self.gates.qa({"report": report})["status"], "PASS")
        saved = self.gates.artifacts / "rounds/1/qa-tests"
        kept = sorted(str(p.relative_to(saved)) for p in saved.rglob("*") if p.is_file())
        self.assertEqual(kept, ["helpers/util.py", "test_req1.py"])

    def advance_target(self, name="docs/notes.md", text="note\n"):
        """Another PR lands on the target (for example the stacked parent) while the run works."""
        other = self.root / ("other-" + str(len(list(self.root.glob("other-*")))))
        subprocess.run(["git", "clone", "-q", str(self.root / "origin.git"), str(other)], check=True)
        (other / name).parent.mkdir(parents=True, exist_ok=True)
        (other / name).write_text(text, encoding="utf-8")
        for args in (["add", "-A"], ["-c", "user.name=O", "-c", "user.email=o@localhost", "-c", "commit.gpgsign=false",
                                     "commit", "-qm", "upstream: " + name], ["push", "-q", "origin", "HEAD:main"]):
            subprocess.run(["git", *args], cwd=other, check=True)

    def validated_then_target_moves(self):
        start = self.gates.round_start({})
        if start["implement"]:
            self.implement()
        self.gates.checkpoint({"report": {}})
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_report()})
        self.advance_target("docs/notes-%d.md" % start["round"])
        return start, self.gates.verdict({"start": start})

    def test_files_out_of_scope_when_the_target_advanced_are_named_and_the_implementer_runs(self):
        """Issue #175: the round was not validated, and only the implementer can revert the files or ask for them."""
        self.start(max_rounds=1)
        self.gates.approve({"check": self.spec()})
        start = self.gates.round_start({})
        self.implement()
        self.write("docs/new.md", "X = 1\n")
        self.gates.checkpoint({"report": {}})
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_report()})
        self.advance_target("docs/notes-1.md")
        verdict = self.gates.verdict({"start": start})
        self.assertEqual((verdict["ready"], verdict["stop"]), (False, False))
        self.assertNotIn("Validated", verdict["reason"])
        self.assertIn("files outside the approved affected_paths changed: docs/new.md", verdict["reason"])
        start = self.gates.round_start({})  # a sync round: max_rounds=1 does not stop it
        self.assertEqual((start["allowed"], start["implement"]), (True, True))
        self.assertEqual(json.loads(start["brief"])["previous"]["outside_scope"], ["docs/new.md"])
        self.assertEqual(self.gates.state.get()[1]["sync_rounds"], 1)

    def test_target_that_advanced_after_a_ready_round_gets_a_sync_round(self):
        self.start(max_rounds=1)
        self.gates.approve({"check": self.spec()})
        _, verdict = self.validated_then_target_moves()
        self.assertEqual((verdict["ready"], verdict["stop"]), (False, False))
        self.assertIn("the target advanced; the next round merges it and validates again", verdict["reason"])
        start = self.gates.round_start({})  # max_rounds=1 is used up, but a sync round does not count
        self.assertEqual((start["allowed"], start["implement"]), (True, False))
        self.assertEqual(len(self.git("log", "-1", "--format=%P").split()), 2)
        self.assertTrue((self.repo / "docs/notes-1.md").exists())
        self.assertTrue(self.gates.checkpoint({"report": {}})["qa"])
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_report()})
        self.assertTrue(self.gates.verdict({"start": start})["ready"])
        self.assertEqual(self.gates.publish({})["status"], "PUSHED")

    def test_target_that_keeps_advancing_stops_after_the_sync_rounds(self):
        self.approved()
        for _ in range(rcf.SYNC_ROUNDS):
            self.assertFalse(self.validated_then_target_moves()[1]["stop"])
        verdict = self.validated_then_target_moves()[1]
        self.assertEqual((verdict["ready"], verdict["stop"]), (False, True))
        self.assertIn("kept advancing after %d sync rounds" % rcf.SYNC_ROUNDS, verdict["reason"])
        with self.assertRaisesRegex(ValueError, "No ready verdict"):
            self.gates.publish({})

    def test_sync_round_with_conflicts_goes_to_the_implementer(self):
        self.approved()
        self.validated_then_target_moves()
        self.advance_target("src/channels.py", "def width():\n    return 6\n")
        start = self.gates.round_start({})
        self.assertTrue(start["implement"])
        self.assertIn("src/channels.py", json.loads(start["brief"])["conflicts"])

    def test_round_that_failed_before_its_verdict_is_named_in_the_escalation(self):
        self.approved()
        self.gates.round_start({})  # the implementer then fails, for example on the provider's usage limit
        failed = self.gates.result({})
        detail = failed["detail"]
        self.assertEqual(failed["metric_dimensions"][-1], {"workflow": "rcf-deliver", "outcome": "rcf-deliver/escalated"})
        self.assertIn("Round 1 did not reach a verdict: a node failed (IMPLEMENTING)", detail)
        self.assertIn("archon workflow logs run1", detail)
        self.assertNotIn("Failing checks: none", detail)
        _, _, verdict = self.round(width=3)  # the run resumes: round 1 is opened again and finishes
        self.assertEqual((verdict["round"], verdict["reason"]), (1, "Repair needed"))
        self.gates.round_start({})  # round 2 fails before its verdict
        result = self.gates.result({})
        self.assertFalse(result["ready"])
        self.assertIn("Round 2 did not reach a verdict", result["detail"])
        self.assertNotIn("Repair needed", result["detail"])

    def outcomes(self, *errors):
        """Archon's node outcomes for this invocation: rounds failed with each error, finish already failed."""
        nodes = [{"node_id": "rounds" if i == 0 else "radio-" + str(i), "state": "failed", "error": e}
                 for i, e in enumerate(errors)]
        nodes += [{"node_id": "preflight", "state": "completed"},
                  {"node_id": "rounds.implement", "state": "failed", "error": "a node inside the loop"},
                  {"node_id": "finish", "state": "failed", "error": "stopped at the provider's limit"},
                  {"node_id": "radio-plan", "state": "skipped"}, {"node_id": "result", "state": "pending"}]
        path = self.repo.parent / "outcomes.json"
        path.write_text(json.dumps({"run_id": "run1", "nodes": nodes}), encoding="utf-8")
        return patch.dict(os.environ, {"NODE_OUTCOMES_FILE": str(path)})

    LIMIT = ("Loop-group node 'rounds' failed at iteration 2: 'implement': Node 'implement' failed: the provider's "
             "usage or credit limit is used up until 2030-01-01T00:00:00.000Z: You've hit your limit")

    def test_a_provider_limit_fails_finish_and_result_so_archon_resumes_the_run(self):
        self.approved()
        self.gates.round_start({})
        self.write(".factory-qa/left.py", "")
        with self.outcomes(self.LIMIT):
            with self.assertRaises(ValueError) as finish:
                self.gates.finish({})
            with self.assertRaises(ValueError) as result:
                self.gates.result({})
        self.assertFalse((self.repo / ".factory-qa").exists())
        self.assertEqual(json.loads((self.gates.artifacts / "finish.json").read_text())["failed_nodes"], ["rounds"])
        for caught in (finish, result):
            self.assertIn("Round 1 stopped at the agent provider's usage limit (rounds)", str(caught.exception))
            self.assertIn("archon workflow resume --run run1", str(caught.exception))
        with self.outcomes(self.LIMIT), patch.dict(os.environ, APP_MODE):
            with self.assertRaises(ValueError) as app:
                self.gates.result({})
        self.assertIn("`POST /api/run/resume` with the JSON body `{\"run\": \"run1\"}`", str(app.exception))
        self.assertNotIn("archon workflow resume", str(app.exception))
        with self.outcomes("Node 'qa' failed: provider reported rate_limited: slow down"):
            with self.assertRaises(ValueError):
                self.gates.result({})

    def test_any_other_failed_node_fails_the_run_and_names_the_node(self):
        self.approved()
        self.gates.round_start({})
        for errors in (["Loop-group node 'rounds' failed at iteration 1: 'checkpoint': exit code 1"],
                       [self.LIMIT, "Node 'radio' failed: exit code 1"]):
            with self.outcomes(*errors):
                for gate in (self.gates.finish, self.gates.result):
                    with self.assertRaises(ValueError) as caught:
                        gate({})
                    text = str(caught.exception)
                    self.assertTrue(text.startswith("Node rounds failed: Loop-group node 'rounds'"), text)
                    self.assertIn("archon workflow resume --run run1", text)
                    self.assertIn("archon workflow abandon --run run1", text)
                    self.assertNotIn("usage limit (rounds)", text)
                    with patch.dict(os.environ, APP_MODE), self.assertRaises(ValueError) as app:
                        gate({})
                    self.assertIn("the Console of archon serve, or `POST /api/run/resume`", str(app.exception))
                    self.assertNotIn("archon workflow resume", str(app.exception))
                    self.assertIn("archon workflow abandon --run run1", str(app.exception))

    def test_a_run_whose_first_node_failed_must_start_again(self):
        self.approved()
        path = self.repo.parent / "outcomes.json"
        path.write_text(json.dumps({"nodes": [
            {"node_id": "preflight", "state": "failed", "error": "Preflight failed: Signing identity: not set"},
            {"node_id": "init", "state": "skipped"}, {"node_id": "finish", "state": "running"}]}), encoding="utf-8")
        with patch.dict(os.environ, {"NODE_OUTCOMES_FILE": str(path)}):
            with self.assertRaises(ValueError) as caught:
                self.gates.result({})
        self.assertIn("Node preflight failed: Preflight failed: Signing identity", str(caught.exception))
        self.assertIn("start the run again. Nothing completed, so it cannot be resumed", str(caught.exception))
        self.assertNotIn("workflow resume", str(caught.exception))

    def run_issue_failed(self, nodes, issue=7, code=0, post=None, data=None):
        """issue_failed with Archon's node outcomes `nodes` (id, state, error); returns its output and the comments."""
        path = self.repo.parent / "outcomes.json"
        path.write_text(json.dumps({"run_id": "run1", "nodes": [
            {"node_id": n, "state": st, **({"error": e} if e else {})} for n, st, e in nodes]}), encoding="utf-8")
        self.gates.update(intake={"issue": issue} if issue else {})
        sent = []

        def fake(argv, cwd, timeout=None, host=None, stdin=None):
            sent.append((argv, stdin))
            return {"exit_code": code, "stdout": "", "stderr": ""}
        with patch.dict(os.environ, {"NODE_OUTCOMES_FILE": str(path)}):
            return rcf.issue_failed(data or {}, fake, self.gates), sent

    PREFLIGHT_FAILED = [("preflight", "failed", "Preflight failed: Signing identity: not set in /Users/someone/x"),
                        ("init", "skipped", ""), ("result", "failed", "Node preflight failed")]

    def test_a_run_that_failed_at_preflight_comments_on_its_input_issue(self):
        done, sent = self.run_issue_failed(self.PREFLIGHT_FAILED, issue=None, data={"issue": "7"})
        self.assertEqual(done, {"posted": True, "reason": ""})
        self.assertEqual(len(sent), 1)
        argv, text = sent[0]
        self.assertEqual(argv[:4], ["gh", "issue", "comment", "7"])
        self.assertIn("ended: failed, node preflight", text)
        self.assertIn("archon workflow attention", text)
        for leak in ("Signing identity", "/Users"):
            self.assertNotIn(leak, text)

    def test_a_run_that_failed_at_preflight_without_the_input_issue_posts_nothing(self):
        for data in ({}, {"issue": ""}):
            done, sent = self.run_issue_failed(self.PREFLIGHT_FAILED, issue=None, data=data)
            self.assertEqual((done["posted"], sent), (False, []))
            self.assertEqual(done["reason"], rcf.intake.NOT_FROM_ISSUE)

    def test_a_refused_intake_posts_nothing_even_with_an_input_issue(self):
        nodes = [("preflight", "completed", ""), ("init", "completed", ""), ("request", "failed", "refused"),
                 ("result", "failed", "Node request failed")]
        done, sent = self.run_issue_failed(nodes, issue=None, data={"issue": "7"})
        self.assertEqual((done["posted"], sent), (False, []))
        self.assertEqual(done["reason"], rcf.intake.NOT_FROM_ISSUE)

    def test_an_input_issue_that_is_no_positive_whole_number_posts_nothing(self):
        for value in ("0", "-3", "7.5", "abc", "07", "12345678901", 0, 7.5, True, ["7"]):
            with self.subTest(value=value):
                done, sent = self.run_issue_failed(self.PREFLIGHT_FAILED, issue=None, data={"issue": value})
                self.assertEqual((done["posted"], sent), (False, []))

    def failing_baseline(self, check="unit"):
        self.start(checks=[{"id": check, "argv": [PY, "-c", "raise SystemExit(1)"], "timeout_seconds": 60}])
        self.gates.update(intake={"issue": 7})
        with self.assertRaisesRegex(ValueError, "Baseline failed"):
            self.gates.baseline({})
        return [("preflight", "completed", ""), ("baseline", "failed", "Baseline failed: Repair the base first (log /tmp/x/unit.log)"),
                ("result", "failed", "Node baseline failed")]

    def test_a_failed_baseline_comments_the_node_the_check_ids_and_the_base_commit(self):
        done, sent = self.run_issue_failed(self.failing_baseline())
        self.assertEqual(done, {"posted": True, "reason": ""})
        self.assertEqual(len(sent), 1)
        argv, text = sent[0]
        self.assertEqual(argv[:4], ["gh", "issue", "comment", "7"])
        for want in ("ended: failed, node baseline", "failing checks unit", "base commit " + self.gates.head(),
                     "`Baseline failing:`", "`baseline: continue`"):
            self.assertIn(want, text)
        for leak in ("/", ".log", "Repair the base first", "Node baseline failed"):
            self.assertNotIn(leak, text.replace("`archon workflow attention`", ""))

    def test_a_check_id_that_the_leak_filter_finds_is_withheld_and_the_comment_still_posts(self):
        done, sent = self.run_issue_failed(self.failing_baseline("secretvendortool-unit"))
        self.assertEqual(done, {"posted": True, "reason": ""})
        text = sent[0][1]
        self.assertNotIn("secretvendortool", text)
        self.assertNotIn(self.gates.head(), text)
        self.assertIn("ended: failed, node baseline", text)
        self.assertIn("leak filter withheld the check ids", text)

    def test_another_failed_node_comments_its_id_and_resume_or_restart_advice(self):
        error = "Node rounds failed: exit code 1 in /Users/someone/work/rounds.log"
        done, sent = self.run_issue_failed([("preflight", "completed", ""), ("rounds", "failed", error),
                                            ("result", "failed", "x")])
        self.assertTrue(done["posted"])
        text = sent[0][1]
        self.assertIn("ended: failed, node rounds", text)
        self.assertIn("archon workflow resume --run run1", text)
        self.assertNotIn("/Users", text + "".join(sent[0][0]))
        with patch.dict(os.environ, APP_MODE):
            _, sent = self.run_issue_failed([("preflight", "completed", ""), ("rounds", "failed", error), ("result", "failed", "x")])
        self.assertIn("`POST /api/run/resume`", sent[0][1])
        self.assertNotIn("archon workflow resume", sent[0][1])

    def baseline_record(self, checks, allowed=(), fixed=()):
        """A baseline record of this checkout with `checks` as (id, exit_code, timed_out), and a failing-baseline run."""
        self.start(checks=[{"id": i, "argv": [PY, "-c", "pass"], "timeout_seconds": 60} for i, _, _ in checks])
        self.gates.save("baseline/baseline.json", {"commit": self.gates.head(), "continued": False, "allowed": list(allowed),
                                                   "fixed_on_target": [{"id": i} for i in fixed],
                                                   "checks": [{"id": i, "exit_code": c, "timed_out": t} for i, c, t in checks]})
        self.gates.update(intake={"issue": 7})
        return [("preflight", "completed", ""), ("baseline", "failed", "x"), ("result", "failed", "x")]

    def test_the_comment_names_exactly_the_checks_the_baseline_stopped_on(self):
        for label, checks, allowed, fixed, want in (
                ("allowed check beside a blocker", [("named", 1, False), ("other", 1, False)], ["named"], [], "failing checks other,"),
                ("fixed on the target beside a blocker", [("healed", 1, False), ("other", 1, False)], [], ["healed"], "failing checks other,"),
                ("named check with no result", [("named", None, False)], ["named"], [], "failing checks named,")):
            with self.subTest(label):
                nodes = self.baseline_record(checks, allowed, fixed)
                self.assertEqual(self.gates.baseline_blocked()[0], [want.split()[2].rstrip(",")])
                _, sent = self.run_issue_failed(nodes)
                self.assertIn(want.rstrip(","), sent[0][1])
                self.assertEqual(len(sent[0][1].split("failing checks ")[1].split(", base commit")[0].split(", ")), 1)

    def withheld_comment(self, ids):
        done, sent = self.run_issue_failed(self.baseline_record([(i, 1, False) for i in ids]))
        self.assertEqual(done, {"posted": True, "reason": ""})
        self.assertIn("to list here", sent[0][1])
        self.assertNotIn("leak filter", sent[0][1])
        self.assertIn("base commit " + self.gates.head(), sent[0][1])
        self.assertNotIn(ids[0], sent[0][1])

    def test_a_deliver_run_whose_leak_terms_cannot_be_read_withholds_the_check_ids_and_the_commit(self):
        nodes = self.baseline_record([("unit", 1, False)])
        with patch.object(rcf.Gates, "terms", side_effect=ValueError("unreadable")):
            done, sent = self.run_issue_failed(nodes)
        self.assertEqual(done, {"posted": True, "reason": ""})
        self.assertIn("leak filter withheld the check ids", sent[0][1])
        self.assertNotIn("unit,", sent[0][1])
        self.assertNotIn(self.gates.head(), sent[0][1])

    def test_a_check_id_too_long_to_list_is_left_unlisted_and_the_comment_still_posts(self):
        self.withheld_comment(["a" * 65])

    def test_more_failing_checks_than_the_comment_lists_are_unlisted_and_the_comment_still_posts(self):
        self.withheld_comment(["zc%d" % i for i in range(21)])

    def test_a_baseline_failure_without_a_record_falls_back_to_the_resume_advice(self):
        _, sent = self.run_issue_failed([("preflight", "completed", ""), ("baseline", "failed", "x"), ("result", "failed", "x")])
        self.assertIn("node baseline", sent[0][1])
        self.assertNotIn("failing checks", sent[0][1])
        self.assertIn("archon workflow resume --run run1", sent[0][1])

    def test_nothing_is_posted_for_a_provider_limit_a_normal_end_or_a_run_without_an_issue(self):
        for nodes, issue, reason in (
                ([("rounds", "failed", self.LIMIT), ("result", "failed", "x")], 7, "provider_limit"),
                ([("rounds", "completed", ""), ("result", "completed", "")], 7, "not_failed"),
                ([("rounds", "failed", "boom"), ("result", "failed", "x")], 0, "not_from_issue")):
            with self.subTest(reason=reason):
                done, sent = self.run_issue_failed(nodes, issue)
                self.assertEqual((done, sent), ({"posted": False, "reason": reason}, []))
        with patch.dict(os.environ, {"NODE_OUTCOMES_FILE": str(self.repo.parent / "missing.json")}):
            self.assertEqual(rcf.issue_failed({}, None, self.gates)["reason"], "not_failed")

    def test_a_failed_comment_never_fails_the_action(self):
        done, _ = self.run_issue_failed([("rounds", "failed", "boom"), ("result", "failed", "x")], code=1)
        self.assertEqual(done, {"posted": False, "reason": "issue_comment_failed"})
        path = self.repo.parent / "outcomes.json"
        env = {**os.environ, "NODE_OUTCOMES_FILE": str(path), "WORKFLOW_ID": "run1", "PYTHONDONTWRITEBYTECODE": "1"}
        env.pop("ARTIFACTS_DIR", None)
        done = subprocess.run([sys.executable, "-I", str(Path(__file__).resolve().parent.parent / ".shared" / "rcf.py"), "issue_failed"], cwd=self.repo, env=env,
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(json.loads(done.stdout)["posted"])

    def run_other_issue_failed(self, workflow, nodes, data=None, deny="secretvendortool", policy_text=None, drop_policy=False):
        """issue_failed for rcf-bench or rcf-analyze: no run state, the project's policy file for the leak filter."""
        path = self.repo.parent / "outcomes.json"
        path.write_text(json.dumps({"run_id": "run1", "nodes": [
            {"node_id": n, "state": st, **({"error": e} if e else {})} for n, st, e in nodes]}), encoding="utf-8")
        self.start()
        if policy_text is not None:
            self.write(".archon/radio-cps-factory.json", policy_text)
        if drop_policy:
            (self.repo / ".archon" / "radio-cps-factory.json").unlink()
        sent = []

        def fake(argv, cwd, timeout=None, host=None, stdin=None):
            sent.append((argv, stdin))
            return {"exit_code": 0, "stdout": "", "stderr": ""}
        before = Path.cwd()
        os.chdir(self.repo)
        try:
            with patch.dict(os.environ, {"NODE_OUTCOMES_FILE": str(path), "WORKFLOW_ID": "run1", "RCF_TEST_DENY": deny}):
                return rcf.issue_failed({"workflow": workflow, **(data or {})}, fake), sent
        finally:
            os.chdir(before)

    def test_bench_and_analyze_comment_the_failed_node_on_the_input_issue(self):
        after_request = [("preflight", "completed", ""), ("request", "completed", ""), ("queue-check", "failed", "boom in /Users/x"),
                         ("result", "failed", "Node queue-check failed")]
        for workflow in ("bench", "analyze"):
            for nodes, node, advice in ((after_request, "queue-check", "workflow resume --run run1"),
                                        (self.PREFLIGHT_FAILED, "preflight", "start the run again")):
                with self.subTest(workflow=workflow, node=node):
                    done, sent = self.run_other_issue_failed(workflow, nodes, {"issue": "7"})
                    self.assertEqual(done, {"posted": True, "reason": ""})
                    self.assertEqual(len(sent), 1)
                    argv, text = sent[0]
                    self.assertEqual(argv[:4], ["gh", "issue", "comment", "7"])
                    self.assertIn("rcf-" + workflow + " run run1 ended: failed, node " + node, text)
                    self.assertIn(advice, text)
                    for leak in ("boom", "/Users", "Signing identity"):
                        self.assertNotIn(leak, text)

    def test_bench_and_analyze_post_nothing_when_the_leak_filter_finds_something(self):
        for workflow in ("bench", "analyze"):
            with self.subTest(workflow=workflow):
                done, sent = self.run_other_issue_failed(workflow, self.PREFLIGHT_FAILED, {"issue": "7"}, deny="run1")
                self.assertEqual((done, sent), ({"posted": False, "reason": "comment_withheld"}, []))

    def test_bench_and_analyze_post_the_fixed_words_when_the_policy_cannot_be_read(self):
        bad = json.dumps({**policy(), "oracles": [{"deny_list_env": ["RCF_TEST_DENY"]}]})
        for workflow in ("bench", "analyze"):
            for label, text in (("invalid policy", bad), ("policy value of the wrong type", json.dumps({**policy(), "deny_list_env": "RCF_TEST_DENY"})),
                                ("policy that is no JSON", "{")):
                with self.subTest(workflow=workflow, case=label):
                    done, sent = self.run_other_issue_failed(workflow, self.PREFLIGHT_FAILED, {"issue": "7"}, policy_text=text)
                    self.assertEqual((done, len(sent)), ({"posted": True, "reason": ""}, 1))

    def test_bench_and_analyze_post_the_fixed_words_when_the_project_has_no_policy_file(self):
        for workflow in ("bench", "analyze"):
            with self.subTest(workflow=workflow):
                done, sent = self.run_other_issue_failed(workflow, self.PREFLIGHT_FAILED, {"issue": "7"}, policy_text=None, drop_policy=True)
                self.assertEqual((done, len(sent)), ({"posted": True, "reason": ""}, 1))

    def test_bench_and_analyze_comment_on_the_input_issue_when_request_failed(self):
        nodes = [("preflight", "completed", ""), ("request", "failed", "refused"), ("result", "failed", "x")]
        for workflow in ("bench", "analyze"):
            with self.subTest(workflow=workflow):
                done, sent = self.run_other_issue_failed(workflow, nodes, {"issue": "7"})
                self.assertEqual(done, {"posted": True, "reason": ""})
                self.assertEqual(sent[0][0][:4], ["gh", "issue", "comment", "7"])
                done, sent = self.run_other_issue_failed(workflow, nodes, {"issue": "x"})
                self.assertEqual((done, sent), ({"posted": False, "reason": "not_from_issue"}, []))

    def test_bench_and_analyze_post_nothing_without_an_issue_for_a_limit_or_a_normal_end(self):
        for nodes, data, reason in (
                (self.PREFLIGHT_FAILED, {}, "not_from_issue"),
                (self.PREFLIGHT_FAILED, {"issue": ""}, "not_from_issue"),
                ([("preflight", "failed", self.LIMIT), ("result", "failed", "x")], {"issue": "7"}, "provider_limit"),
                ([("preflight", "completed", ""), ("result", "completed", "")], {"issue": "7"}, "not_failed")):
            for workflow in ("bench", "analyze"):
                with self.subTest(workflow=workflow, reason=reason, data=data):
                    done, sent = self.run_other_issue_failed(workflow, nodes, data)
                    self.assertEqual((done, sent), ({"posted": False, "reason": reason}, []))

    def test_without_a_failed_node_result_routes_to_the_escalation(self):
        self.approved()
        self.gates.round_start({})
        with patch.dict(os.environ, {"NODE_OUTCOMES_FILE": str(self.repo.parent / "missing.json")}):
            self.assertIsNone(self.gates.result({}).get("error"))
            self.assertEqual(self.gates.finish({})["failed_nodes"], [])
        _, _, verdict = self.round(width=3)
        with self.outcomes():
            result = self.gates.result({})
        self.assertFalse(result["ready"])
        self.assertIn("Repair needed", result["detail"])

    def test_a_resumed_round_keeps_its_number_and_budget(self):
        self.approved()
        self.assertEqual(self.gates.round_start({})["round"], 1)  # fails at the provider limit, no verdict
        again = self.gates.round_start({})  # Archon resumes the run from the start of the loop
        self.assertEqual((again["allowed"], again["round"]), (True, 1))
        self.implement()
        self.gates.checkpoint({"report": {}})
        self.assertNotIn("(round", self.git("log", "-1", "--format=%s"))
        self.gates.verdict({"start": again})
        self.assertEqual(self.gates.round_start({})["round"], 2)

    def test_finish_removes_qa_scratch(self):
        self.approved()
        self.write(".factory-qa/left.py", "")
        self.assertEqual(self.gates.finish({})["removed"], [".factory-qa"])


class NoticeTests(Repo):
    """Issue #150: gates tell the operator what happened through Archon notices. A stand-in command records them."""
    RECORDER = ("import json, os, sys\n"
                "with open(os.environ['RCF_NOTICE_LOG'], 'a') as log:\n"
                "    log.write(json.dumps(sys.argv[1:]) + '\\n')\n"
                "sys.exit(int(os.environ.get('RCF_NOTICE_EXIT', '0')))\n")
    implement, qa_report, round = RoundTests.implement, RoundTests.qa_report, RoundTests.round
    publish_with_fake_forge = RoundTests.publish_with_fake_forge
    advance_target, validated_then_target_moves = RoundTests.advance_target, RoundTests.validated_then_target_moves

    def setUp(self):
        super().setUp()
        recorder = self.root / "archon.py"
        recorder.write_text(self.RECORDER, encoding="utf-8")
        self.log = self.root / "notices.log"
        env = patch.dict(os.environ, {"RCF_NOTICE_LOG": str(self.log)})
        env.start()
        self.addCleanup(env.stop)
        self.gates.state.command = [PY, str(recorder)]

    def notices(self):
        """(text, labels) of every notice sent, in order."""
        calls = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        sent = []
        for argv in calls:
            self.assertEqual(argv[:2], ["workflow", "notice"])
            labels = dict(argv[i + 1].split("=", 1) for i in range(3, len(argv), 2) if argv[i] == "--label")
            sent.append((argv[2], labels))
        return sent

    def test_a_run_sends_one_notice_per_event(self):
        self.start(publication="pull-request")
        self.assertEqual(self.gates.approve({"check": self.spec()})["status"], "PASS")
        self.assertEqual(self.gates.spec_result({})["status"], "PASS")
        self.round(width=8, expected=9)
        _, _, verdict = self.round()
        self.assertTrue(verdict["ready"], verdict)
        published, _, _ = self.publish_with_fake_forge()
        self.assertEqual(published["status"], "PR_OPEN")
        self.gates.spec_result({})  # a resumed node sends nothing again
        self.assertEqual(self.notices(), [
            ("Specification approved", {"stage": "specification", "status": "pass"}),
            ("Round 1: repair needed (0 failing checks, 1 failing QA tests)", {"stage": "round", "round": "1", "status": "repair"}),
            ("Round 2: candidate ready", {"stage": "round", "round": "2", "status": "ready"}),
            ("Opened draft PR https://example.invalid/pull/1", {"stage": "publish", "status": "pr_open"})])

    def test_a_round_validated_on_a_moved_target_is_reported_as_a_sync(self):
        """Issue #158: a live run reported such a round as "repair needed (0 failing checks, 0 failing QA tests)"."""
        self.approved()
        _, verdict = self.validated_then_target_moves()
        self.assertEqual((verdict["ready"], verdict["stop"]), (False, False))
        self.assertEqual(self.notices()[-1], ("Round 1: validated, but the target advanced; the next round merges it",
                                              {"stage": "round", "round": "1", "status": "sync"}))

    def test_a_run_without_a_ready_candidate_sends_the_escalation(self):
        self.approved()
        self.round(width=8, expected=9)
        self.assertFalse(self.gates.result({})["ready"])
        self.assertEqual(self.notices()[-1], ("Escalated: no ready candidate after round 1; nothing was pushed",
                                              {"stage": "escalation", "status": "repair"}))

    def test_a_failing_notice_never_fails_the_gate_and_is_sent_on_the_next_try(self):
        self.approved()
        with patch.dict(os.environ, {"RCF_NOTICE_EXIT": "1"}):
            self.assertEqual(self.gates.spec_result({})["status"], "PASS")
        self.assertNotIn("notices", self.gates.state.value)
        self.gates.spec_result({})
        self.assertEqual([text for text, _ in self.notices()], ["Specification approved", "Specification approved"])
        self.assertEqual(self.gates.state.value["notices"], ["specification"])

    def test_a_missing_archon_command_never_fails_the_gate(self):
        self.gates.state.command = [str(self.root / "no-such-archon")]
        self.approved()
        self.assertEqual(self.gates.spec_result({})["status"], "PASS")

    def test_state_without_an_archon_command_sends_no_notice(self):
        del self.gates.state.command
        self.approved()
        self.gates.spec_result({})
        self.assertEqual(self.notices(), [])


class OracleTests(Repo):
    def test_answers_are_filtered_again_in_the_parent(self):
        self.start(oracle={"enabled": True, "source_env": "RCF_TEST_ORACLE"})
        questions = self.gates.oracle_questions({"report": {"questions": [{"id": "Q1", "question": "Width?"}]}})
        self.assertTrue(questions["ask"])
        self.assertEqual(questions["groups"], [{"oracle": "default", "questions": [{"id": "Q1", "question": "Width?"}],
                                                "fixture_ids": ["F1"]}])
        leaked = {"oracle": "default", "answers": [{"question_id": "Q1", "status": "ANSWERED", "note": "via SecretVendorTool",
                                                    "facts": [], "fixture_ids": []}], "withheld": [], "unanswered": []}
        result = self.gates.oracle_answers({"questions": questions, "answers": [leaked]})
        self.assertEqual(result["answers"], [])
        self.assertEqual(result["withheld"][0]["question_id"], "Q1")

    def test_failed_child_leaves_its_questions_unanswered(self):
        self.start(oracle={"enabled": True, "source_env": "RCF_TEST_ORACLE"})
        questions = self.gates.oracle_questions({"report": {"questions": [{"id": "Q1", "question": "Width?"}]}})
        result = self.gates.oracle_answers({"questions": questions,
                                            "answers": [{"archon_failed": True, "error": "x", "status": "failed"}]})
        self.assertEqual((result["answers"], result["unanswered"]), ([], ["Q1"]))
        self.assertEqual(result["failed"], [questions["groups"][0]["oracle"]])

    def test_answered_child_is_not_listed_as_failed(self):
        self.start(oracle={"enabled": True, "source_env": "RCF_TEST_ORACLE"})
        questions = self.gates.oracle_questions({"report": {"questions": [{"id": "Q1", "question": "Width?"}]}})
        oracle = questions["groups"][0]["oracle"]
        result = self.gates.oracle_answers({"questions": questions, "answers": [
            {"oracle": oracle, "answers": [], "withheld": [], "unanswered": ["Q1"]}]})
        self.assertEqual((result["failed"], result["unanswered"]), ([], ["Q1"]))


class MultiOracleTests(Repo):
    """A shared kit is checked against several oracles; each oracle desk sees only its own questions."""
    def setUp(self):
        super().setUp()
        self.write("conformance/oracle/beta/manifest.json", json.dumps({"fixtures": [{"id": "B1"}]}))
        self.write("conformance/beta.py", "import json\nassert json.load(open('conformance/oracle/beta/manifest.json'))\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "second oracle fixtures")

    def two(self, **overrides):
        base = policy(protected_paths=["src/gate.py", "conformance/oracle/**"], safety_paths=[], safety_requirements=[])
        for key in ("oracle_checks", "oracle_fixtures"):
            base.pop(key)
        base["oracles"] = [
            {"id": "alpha", "source_env": "RCF_ALPHA", "fixtures": ["conformance/oracle/manifest.json"],
             "checks": [{"id": "conformance-alpha", "argv": [PY, "conformance/check.py"]}]},
            {"id": "beta", "source_env": "RCF_BETA", "fixtures": ["conformance/oracle/beta/**"],
             "checks": [{"id": "conformance-beta", "argv": [PY, "conformance/beta.py"]}], "deny_list_env": ["RCF_BETA_DENY"]}]
        base.update(overrides)
        return base

    def start_two(self):
        beta_deny = self.root / "beta-deny.txt"
        beta_deny.write_text("BetaOnlyTool\n", encoding="utf-8")
        env = patch.dict(os.environ, {"RCF_BETA_DENY": str(beta_deny)})
        env.start()
        self.addCleanup(env.stop)
        pol = self.two()
        self.write(".archon/radio-cps-factory.json", json.dumps(pol))
        self.git("commit", "-q", "-am", "two oracles")
        pre = {"ready": True, "policy": rcf.validate_policy(pol), "policy_digest": "d", "pack_digest": "p",
               "identity_public": self.gates.identity()}
        return self.gates.init({"preflight": pre})

    def test_policy_rules(self):
        rcf.validate_policy(self.two())
        with self.assertRaises(ValueError):  # both forms at once
            rcf.validate_policy({**self.two(), "oracle_checks": []})
        dup = self.two()
        dup["oracles"][1]["id"] = "alpha"
        with self.assertRaises(ValueError):
            rcf.validate_policy(dup)
        clash = self.two()
        clash["oracles"][1]["checks"][0]["id"] = "unit"
        with self.assertRaises(ValueError):
            rcf.validate_policy(clash)
        unprotected = self.two(protected_paths=["src/gate.py"])
        with self.assertRaises(ValueError):
            rcf.validate_policy(unprotected)

    def test_oracle_runner_rules(self):
        def runner_policy(change=lambda p: None):
            pol = self.two()
            pol["oracles"][0]["runner_env"] = "RCF_ALPHA_RUNNER"
            pol["oracles"][0]["checks"][0]["argv"] = ["{oracle_runner}", "conformance/check.py"]
            change(pol)
            return pol
        rcf.validate_policy(runner_policy())
        self.assertIn("RCF_ALPHA_RUNNER", rcf.secrets_for(runner_policy()).env)  # never in a command's environment
        refused = {
            "no runner_env": (lambda p: p["oracles"][0].pop("runner_env"), "alpha uses {oracle_runner} but has no runner_env"),
            "another oracle's check": (lambda p: p["oracles"][1]["checks"][0].update(argv=["{oracle_runner}"]),
                                       "beta uses {oracle_runner} but has no runner_env"),
            "a project check": (lambda p: p["checks"][0].update(argv=["{oracle_runner}"]), "only in an oracle's own checks"),
            "qa_setup": (lambda p: p.update(qa_setup=[{"id": "s", "argv": ["{oracle_runner}"]}]), "only in an oracle's own checks"),
            "generate": (lambda p: p.update(generate=[{"id": "g", "argv": ["{oracle_runner}"], "outputs": ["x"]}]),
                         "only in an oracle's own checks"),
            "{oracle} in generate": (lambda p: p.update(generate=[{"id": "g", "argv": [PY, "{oracle}"], "outputs": ["x"]}]),
                                     "only in an oracle's own checks"),
            "part of an argument": (lambda p: p["oracles"][0]["checks"][0].update(argv=[PY, "--tool={oracle_runner}"]),
                                    "alpha: {oracle_runner} must be a whole argument"),
            "not a variable name": (lambda p: p["oracles"][0].update(runner_env="alpha runner"), "alpha runner_env must name"),
        }
        for case, (change, message) in refused.items():
            with self.subTest(case), self.assertRaisesRegex(ValueError, re.escape(message)):
                rcf.validate_policy(runner_policy(change))

    def test_questions_are_split_per_oracle_and_need_an_oracle(self):
        self.assertEqual(self.start_two()["oracles"], ["alpha", "beta"])
        with self.assertRaises(ValueError):
            self.gates.oracle_questions({"report": {"questions": [{"id": "Q1", "question": "Width?"}]}})
        result = self.gates.oracle_questions({"report": {"questions": [
            {"id": "Q1", "question": "Alpha width?", "oracle": "alpha"},
            {"id": "Q2", "question": "Beta width?", "oracle": "beta"},
            {"id": "Q3", "question": "Beta order?", "oracle": "beta"}]}})
        groups = {g["oracle"]: g for g in result["groups"]}
        self.assertEqual([q["id"] for q in groups["alpha"]["questions"]], ["Q1"])
        self.assertEqual([q["id"] for q in groups["beta"]["questions"]], ["Q2", "Q3"])
        self.assertEqual((groups["alpha"]["fixture_ids"], groups["beta"]["fixture_ids"]), (["F1"], ["B1"]))

    def test_each_deny_list_applies_to_every_oracle(self):
        self.start_two()
        questions = self.gates.oracle_questions({"report": {"questions": [
            {"id": "Q1", "question": "Alpha width?", "oracle": "alpha"}, {"id": "Q2", "question": "Beta?", "oracle": "beta"}]}})
        def child(oracle, qid, note):
            return {"oracle": oracle, "answers": [{"question_id": qid, "status": "ANSWERED", "note": note,
                                                   "facts": [], "fixture_ids": []}], "withheld": [], "unanswered": []}
        # alpha's answer names a term only beta's deny list knows; it is withheld all the same
        result = self.gates.oracle_answers({"questions": questions, "answers": [
            child("alpha", "Q1", "like BetaOnlyTool"), child("beta", "Q2", "four bits")]})
        self.assertEqual([(a["question_id"], a["oracle"]) for a in result["answers"]], [("Q2", "beta")])
        self.assertEqual(result["withheld"][0]["oracle"], "alpha")

    def test_answer_from_the_wrong_oracle_is_not_accepted(self):
        self.start_two()
        questions = self.gates.oracle_questions({"report": {"questions": [{"id": "Q1", "question": "Alpha?", "oracle": "alpha"}]}})
        impostor = {"oracle": "beta", "answers": [{"question_id": "Q1", "status": "ANSWERED", "note": "",
                                                   "facts": [], "fixture_ids": []}], "withheld": [], "unanswered": []}
        result = self.gates.oracle_answers({"questions": questions, "answers": [impostor]})
        self.assertEqual((result["answers"], result["unanswered"]), ([], ["Q1"]))

    def test_every_round_runs_every_oracles_checks_and_verification_can_name_one(self):
        self.start_two()
        reqs = [{"id": "REQ-1", "spec_refs": ["R1"], "statement": "s", "acceptance": ["a"], "verification": "oracle:beta"},
                {"id": "REQ-2", "spec_refs": ["R1"], "statement": "s", "acceptance": ["a"], "verification": "oracle"}]
        check = self.spec(requirements=reqs)
        self.assertEqual(check["status"], "READY", check)
        self.assertEqual(self.spec(requirements=[{**reqs[0], "verification": "oracle:gamma"}])["status"], "STOP")
        check = self.spec(requirements=reqs)
        self.gates.approve({"check": check})
        start = self.gates.round_start({})
        self.write("src/channels.py", "def width():\n    return 8\n")
        point = self.gates.checkpoint({"report": {}})
        self.assertTrue(point["qa"], point)
        stored = self.gates.read("rounds/1/checkpoint.json")["checks"]
        self.assertEqual({c["id"]: c["oracle"] for c in stored if c["oracle"]},
                         {"conformance-alpha": "alpha", "conformance-beta": "beta"})
        self.gates.qa_prepare({})
        self.assertEqual(self.gates.qa({"report": {"status": "PASS", "tests": [], "defects": []}})["coverage"],
                         {"REQ-1": "PASS", "REQ-2": "PASS"})
        self.assertTrue(self.gates.verdict({"start": start})["ready"])

    def test_broken_beta_conformance_blocks_a_kit_change(self):
        self.start_two()
        reqs = [{"id": "REQ-1", "spec_refs": ["R1"], "statement": "s", "acceptance": ["a"], "verification": "oracle:alpha"}]
        self.gates.approve({"check": self.spec(requirements=reqs)})
        start = self.gates.round_start({})
        self.write("conformance/beta.py", "raise SystemExit(1)\n")  # not protected: a kit change breaks beta
        point = self.gates.checkpoint({"report": {}})
        self.assertIn("conformance-beta", point["failing"])
        self.assertFalse(self.gates.verdict({"start": start})["ready"])


class OracleSourceTests(Repo):
    def test_oracle_sources(self):
        self.assertEqual(rcf.parse_oracle_source("owner/oracle@v2"), {"kind": "repo", "repo": "owner/oracle", "ref": "v2"})
        self.assertEqual(rcf.parse_oracle_source("git@host:team/oracle.git@feature/x")["ref"], "feature/x")
        self.assertEqual(rcf.parse_oracle_source("ssh://git@host/team/oracle.git")["ref"], "")
        self.assertEqual(rcf.parse_oracle_source(str(self.root))["kind"], "path")
        for bad in ("", "just-a-word", "/no/such/dir", "owner/repo@../x"):
            with self.assertRaises(ValueError):
                rcf.parse_oracle_source(bad)

    def test_oracle_repository_is_cloned_outside_the_project_and_pinned(self):
        upstream = self.root / "oracle-src"
        upstream.mkdir()
        for args in (("init", "-q", "-b", "main"), ("config", "user.name", "t"), ("config", "user.email", "t@localhost"),
                     ("config", "commit.gpgsign", "false")):
            subprocess.run(["git", *args], cwd=upstream, check=True)
        (upstream / "notes.md").write_text("v1\n")
        subprocess.run(["git", "add", "-A"], cwd=upstream, check=True)
        subprocess.run(["git", "commit", "-qm", "one"], cwd=upstream, check=True)
        subprocess.run(["git", "tag", "v1"], cwd=upstream, check=True)
        (upstream / "notes.md").write_text("v2\n")
        subprocess.run(["git", "commit", "-qam", "two"], cwd=upstream, check=True)
        bare = self.root / "oracle.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(upstream), str(bare)], check=True)
        cache = self.root / "cache"
        path, commit = rcf.oracle_checkout(rcf.parse_oracle_source("file://" + str(bare) + "@v1"), cache)
        self.assertEqual((path / "notes.md").read_text(), "v1\n")
        self.assertTrue(cache in path.parents and self.repo not in path.parents)
        path, _ = rcf.oracle_checkout(rcf.parse_oracle_source("file://" + str(bare)), cache)
        self.assertEqual((path / "notes.md").read_text(), "v2\n")
        self.assertEqual(len([p for p in cache.iterdir() if p.is_dir()]), 2)  # one clone per reference
        self.assertNotIn(str(path), self.git("worktree", "list"))

    def test_oracle_clone_is_per_reference_and_a_second_run_waits(self):
        upstream = self.root / "oracle-src2"
        upstream.mkdir()
        for args in (("init", "-q", "-b", "main"), ("config", "user.name", "t"), ("config", "user.email", "t@localhost"),
                     ("config", "commit.gpgsign", "false")):
            subprocess.run(["git", *args], cwd=upstream, check=True)
        (upstream / "notes.md").write_text("v1\n")
        subprocess.run(["git", "add", "-A"], cwd=upstream, check=True)
        subprocess.run(["git", "commit", "-qm", "one"], cwd=upstream, check=True)
        subprocess.run(["git", "tag", "v1"], cwd=upstream, check=True)
        (upstream / "notes.md").write_text("v2\n")
        subprocess.run(["git", "commit", "-qam", "two"], cwd=upstream, check=True)
        bare = self.root / "oracle2.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(upstream), str(bare)], check=True)
        upstream = bare
        cache = self.root / "cache2"
        one, _ = rcf.oracle_checkout(rcf.parse_oracle_source("file://" + str(upstream) + "@v1"), cache)
        two, _ = rcf.oracle_checkout(rcf.parse_oracle_source("file://" + str(upstream) + "@main"), cache)
        self.assertNotEqual(one, two)
        self.assertEqual((one / "notes.md").read_text(), "v1\n")  # the second reference left the first alone
        # A run that holds the lock makes the next one wait, then fail with a clear error.
        import fcntl, threading, time
        with open(one.with_name(one.name + ".lock"), "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with patch.object(rcf, "ORACLE_CLONE_WAIT", 0):
                with self.assertRaises(ValueError) as caught:
                    rcf.oracle_checkout(rcf.parse_oracle_source("file://" + str(upstream) + "@v1"), cache)
            self.assertIn("Another run", str(caught.exception))
        with open(one.with_name(one.name + ".lock"), "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            timer = threading.Timer(1.5, lambda: fcntl.flock(held, fcntl.LOCK_UN))
            timer.start()
            started = time.monotonic()
            again, _ = rcf.oracle_checkout(rcf.parse_oracle_source("file://" + str(upstream) + "@v1"), cache)
            timer.join()
        self.assertGreaterEqual(time.monotonic() - started, 1.0)  # it waited for the first run
        self.assertEqual(again, one)

    def test_disabled_oracle_asks_nothing(self):
        self.start()
        self.assertFalse(self.gates.oracle_questions({"report": {"questions": [{"id": "Q1", "question": "x"}]}})["ask"])


class SecretDenialTests(Repo):
    """Issue #81: commands the implementer wrote or influences run without the factory's secrets. Network access stays."""
    ENV_PROBE = "import os\nfor name in sorted(os.environ):\n    print(name)\n"
    READ_PROBE = ("import sys\nfor name in sys.argv[1:]:\n    try:\n        open(name, 'rb').read(1); print('read')\n"
                  "    except OSError:\n        print('denied')\n")

    def start_secret_policy(self, **overrides):
        env = patch.dict(os.environ, {"RCF_TEST_ORACLE": str(self.root), "RCF_PORT_A": "/dev/ttyUSB1",
                                      "RCF_PORT_B": "/dev/ttyUSB2", "GH_TOKEN": "invented-token"})
        env.start()
        self.addCleanup(env.stop)
        radios = [{"id": "alpha", "port_env": "RCF_PORT_A", "setup": "Connect alpha.", "lock_wait_seconds": 0,
                   "checks": [{"id": "alpha-read", "argv": ["tool", "{port}"]}]},
                  {"id": "beta", "port_env": "RCF_PORT_B", "setup": "Connect beta.", "lock_wait_seconds": 0,
                   "checks": [{"id": "beta-read", "argv": ["tool", "{port}"]}]}]
        return self.start(oracle={"enabled": True, "source_env": "RCF_TEST_ORACLE"}, deny_list_env=["RCF_TEST_DENY"],
                          radios=radios, **overrides)

    def test_checks_get_no_secret_variables(self):
        self.start_secret_policy()
        out = self.gates.run({"id": "env", "argv": [PY, "-c", self.ENV_PROBE]})["stdout"].split()
        for name in ("FACTORY_SIGNING_CONFIG", "RCF_TEST_DENY", "RCF_TEST_ORACLE", "RCF_PORT_A", "RCF_PORT_B", "GH_TOKEN"):
            self.assertNotIn(name, out)
        for name in ("PATH", "HOME"):  # a build needs these
            self.assertIn(name, out)
        self.assertIn("RCF_TEST_DENY", os.environ)  # the gate itself keeps its environment

    def test_a_gate_run_check_starts_with_the_policy_limits(self):
        self.start_secret_policy(check_niceness=4, check_jobs=2)
        seen = []
        with patch.object(rcf, "execute", lambda argv, cwd, *a, **kw: seen.append(kw) or
                          {"argv": argv, "exit_code": 0, "stdout": "", "stderr": "", "timed_out": False}):
            self.gates.run({"id": "unit", "argv": ["tool"]})
        self.assertEqual(seen[0]["nice"], 4)
        self.assertEqual((seen[0]["env"]["RCF_GATE_CHECK"], seen[0]["env"]["RCF_CHECK_JOBS"]), ("1", "2"))

    def test_a_radio_check_starts_niced_with_the_limits(self):
        popen = patch.object(rcf.subprocess, "Popen")
        with popen as started, patch.object(rcf, "isolation_prefix", return_value=["iso"]):
            started.return_value.communicate.return_value = ("", "")
            started.return_value.returncode = 0
            rcf.run_radio_command(["tool"], self.repo, 30, RADIO_PORT, (), None, rcf.check_limits({"check_jobs": 2}))
        argv, env = started.call_args.args[0], started.call_args.kwargs["env"]
        self.assertEqual(argv[:2], ["iso", shutil.which("nice")])
        self.assertEqual(argv[-1], "tool")
        self.assertEqual((env["RCF_GATE_CHECK"], env["RCF_CHECK_JOBS"]), ("1", "2"))

    def test_oracle_checks_and_generate_commands_get_none_either(self):
        self.start_secret_policy()
        seen = []
        with patch.object(rcf, "execute", lambda argv, cwd, *a, **kw: seen.append(kw.get("secrets")) or
                          {"argv": argv, "exit_code": 0, "stdout": "", "stderr": "", "timed_out": False}):
            self.gates.run_oracle_check({"id": "o", "oracle": "default", "argv": ["tool"]})
            self.gates.run({"id": "generate-x", "argv": ["tool"]})
        self.assertEqual(len(seen), 2)
        for secrets in seen:
            self.assertTrue({"FACTORY_SIGNING_CONFIG", "RCF_TEST_DENY", "RCF_TEST_ORACLE", "RCF_PORT_A"} <= secrets.env)

    def test_scope_lists_the_signing_folder_and_the_deny_file(self):
        self.start_secret_policy()
        paths = rcf.secrets_for(self.gates.policy()).paths
        self.assertIn(str(self.keys), paths)
        self.assertIn(str(self.keys / "identity.json"), paths)
        self.assertIn(str(self.root / "deny.txt"), paths)
        self.assertNotIn(str(self.root), paths)  # the checkout is not hidden

    def test_a_key_in_the_home_directory_hides_only_the_key(self):
        self.start_secret_policy()
        with patch.object(rcf.Path, "home", return_value=self.keys):
            paths = rcf.secrets_for(self.gates.policy()).paths
        self.assertIn(str(self.keys / "automation"), paths)
        self.assertNotIn(str(self.keys), paths)

    def test_the_bench_job_key_is_hidden_but_not_its_folder(self):
        self.start_secret_policy()
        folder = self.root / "job-keys"
        folder.mkdir()
        key = folder / "job-key"
        key.write_text("invented key\n", encoding="utf-8")
        with patch.dict(os.environ, {rcf.bench.JOB_KEY_ENV: str(key)}):
            secrets = rcf.secrets_for(self.gates.policy())
            denied = rcf.agent_denials(self.gates.policy(), self.repo)
        self.assertIn(rcf.bench.JOB_KEY_ENV, secrets.env)
        for paths in (secrets.paths, denied):
            self.assertIn(str(key), paths)
            self.assertNotIn(str(folder), paths)

    def test_an_unreadable_identity_fails_closed(self):
        self.start_secret_policy()
        (self.keys / "identity.json").write_text("not json")
        with self.assertRaisesRegex(ValueError, "cannot be read"):
            rcf.secrets_for(self.gates.policy())

    @unittest.skipUnless(ISOLATED, "needs macOS sandbox-exec or Linux bubblewrap")
    def test_checks_cannot_read_the_signing_folder_or_a_deny_list(self):
        for allow_devices in (False, True):
            with self.subTest(allow_device_access=allow_devices):
                self.start_secret_policy(allow_device_access=allow_devices)
                argv = [PY, "-c", self.READ_PROBE, str(self.keys / "automation"), str(self.keys / "identity.json"),
                        str(self.root / "deny.txt"), str(self.repo / "SPEC.md")]
                result = self.gates.run({"id": "read", "argv": argv})
                self.assertEqual(result["stdout"].split(), ["denied", "denied", "denied", "read"], result["stderr"])

    @unittest.skipUnless(ISOLATED, "needs macOS sandbox-exec or Linux bubblewrap")
    def test_devices_stay_denied_with_the_secret_denial(self):
        self.start_secret_policy()
        devices = sorted([*Path("/dev").glob("cu.*"), *Path("/dev").glob("ttyUSB*")])
        if devices:
            probe = rcf.execute([PY, "-c", "import os,sys; os.open(sys.argv[1], os.O_RDWR | os.O_NONBLOCK)", str(devices[0])],
                                self.repo, isolate=True, secrets=rcf.secrets_for(self.gates.policy()))
            self.assertNotEqual(probe["exit_code"], 0)

    @unittest.skipUnless(DARWIN and ISOLATED, "needs macOS sandbox-exec")
    def test_one_command_is_denied_the_devices_the_secrets_and_the_firefox_folder(self):
        """Issue #449: the rule for the Firefox folder leaves the other denials in place."""
        self.start_secret_policy()
        profiles = self.root / "home/Library/Application Support/Firefox/profiles.ini"
        profiles.parent.mkdir(parents=True)
        profiles.write_text("invented\n", encoding="utf-8")
        denied = [self.keys / "automation", self.keys / "identity.json", self.root / "deny.txt", profiles,
                  *sorted(Path("/dev").glob("cu.*"))[:1]]
        probe = ("import os, sys\nfor name in sys.argv[1:]:\n    try:\n        os.open(name, os.O_RDONLY | os.O_NONBLOCK); print('read')\n"
                 "    except PermissionError:\n        print('denied')\n")
        with patch.object(pwd, "getpwuid", return_value=types.SimpleNamespace(pw_dir=str(self.root / "home"))):
            result = rcf.execute([PY, "-c", probe, *map(str, denied), str(self.repo / "SPEC.md")], self.repo,
                                 isolate=True, secrets=rcf.secrets_for(self.gates.policy()))
        self.assertEqual(result["stdout"].split(), ["denied"] * len(denied) + ["read"], result["stderr"])

    def test_the_profile_denies_reads_and_keeps_the_network(self):
        deny = (str(self.keys), str(self.root / "deny.txt"))
        if DARWIN and Path("/usr/bin/sandbox-exec").exists():
            for allow_devices in (False, True):
                prefix = rcf.isolation_prefix(allow_devices, None, deny)
                self.assertEqual(prefix[:2], ["/usr/bin/sandbox-exec", "-p"])
                self.assertIn('(deny file-read* (subpath "%s"))' % self.keys, prefix[2])
                self.assertIn('(deny file-read* (literal "%s"))' % (self.root / "deny.txt"), prefix[2])
                self.assertNotIn("network", prefix[2])
                self.assertEqual("/dev/" in prefix[2], not allow_devices)
        with patch.object(rcf.platform, "system", return_value="Linux"), patch.object(rcf.shutil, "which", return_value="/usr/bin/bwrap"), \
                patch.object(rcf, "bwrap_works", return_value=""):
            prefix = rcf.isolation_prefix(True, None, deny)
        self.assertEqual(prefix, ["/usr/bin/bwrap", "--bind", "/", "/", "--tmpfs", str(self.keys),
                                  "--ro-bind", "/dev/null", str(self.root / "deny.txt"), "--"])
        self.assertFalse([a for a in prefix if a.startswith("--unshare") or "net" in a])

    def test_secret_denial_without_a_sandbox_fails_closed(self):
        with patch.object(rcf.platform, "system", return_value="Windows"), self.assertRaisesRegex(ValueError, "No sandbox"):
            rcf.isolation_prefix(True, None, ("/somewhere",))
        self.assertEqual(rcf.isolation_prefix(True), [])  # nothing to hide: no sandbox needed

    def test_a_radio_check_keeps_its_own_port_variable_only(self):
        self.start_secret_policy()
        secrets = rcf.secrets_for(self.gates.policy(), "RCF_PORT_A")
        self.assertNotIn("RCF_PORT_A", secrets.env)
        self.assertIn("RCF_PORT_B", secrets.env)
        if not (ISOLATED and Path(RADIO_PORT).exists()):
            return
        run = rcf.run_radio_command([PY, "-c", self.ENV_PROBE], self.repo, 30, RADIO_PORT, (), secrets)
        names = run["stdout"].split()
        self.assertEqual(run["exit_code"], 0, run["stderr"])
        self.assertIn("RCF_PORT_A", names)
        for name in ("RCF_PORT_B", "FACTORY_SIGNING_CONFIG", "RCF_TEST_DENY", "GH_TOKEN"):
            self.assertNotIn(name, names)


class AlwaysAffectedTests(Repo):
    """Issue #194: path reviews for files that change with every order."""
    implement = RoundTests.implement
    qa_report = RoundTests.qa_report

    def test_the_specification_gets_the_always_affected_paths_without_counting_them(self):
        self.start(always_affected=["docs/version.txt"], approve_over_affected_paths=1)
        check = self.spec()
        self.assertEqual((check["status"], check["approval_required"]), ("READY", False))  # 1 own path, not 2
        self.assertEqual(self.gates.read("spec.json")["affected_paths"], ["src/channels.py", "docs/version.txt"])
        detail = (self.gates.artifacts / "00-specification.md").read_text()  # the owner is not asked: no ask
        self.assertIn("Always affected (policy `always_affected`): docs/version.txt", detail)
        self.assertIn("Affected: src/channels.py\n", detail)

    def test_a_round_that_changes_an_always_affected_file_needs_no_path_review(self):
        self.start(always_affected=["docs/version.txt"])
        self.gates.approve({"check": self.spec()})
        start = self.gates.round_start({})
        self.implement()
        self.write("docs/version.txt", "2\n")
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.assertTrue(point["qa"], point)
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_report()})
        verdict = self.gates.verdict({"start": start})
        self.assertTrue(verdict["ready"], verdict)
        self.assertIn("**Always-affected paths (project policy):** `docs/version.txt`",
                      self.gates.pr_body(self.gates.approved(), self.gates.read("rounds/1/verdict.json"), "main"))

    def test_without_the_key_the_same_round_asks_the_owner(self):
        self.approved()
        start = self.gates.round_start({})
        self.implement()
        self.write("docs/version.txt", "2\n")
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_report()})
        verdict = self.gates.verdict({"start": start})
        self.assertEqual((verdict["ready"], verdict["ask"]), (False, True))
        self.assertIn("docs/version.txt", self.gates.read("rounds/1/verdict.json")["ask_paths"])

def finding(line=2, severity="blocking", **fields):
    return {"file": "src/channels.py", "line": line, "severity": severity, "requirement": "", "prior": "",
            "text": "The width is not checked.", **fields}


def votes(real=True, belongs=True, voters=3, rid="R1"):
    return [[{"id": rid, "real": real, "belongs": belongs, "reason": "r"}]] * voters


class ReviewTests(Repo):
    """Issue #308: a validated round gets a code review of the run's own diff before the verdict can say READY."""
    implement = RoundTests.implement
    qa_report = RoundTests.qa_report
    TAIL = "".join("A%d = %d\n" % (i, i) for i in range(20))

    def setUp(self):
        super().setUp()
        self.gates = rcf.Gates(self.repo, self.gates.artifacts, "run1", self.gates.state)  # no automatic review

    def begin(self, **overrides):
        self.start(**overrides)
        self.assertEqual(self.gates.approve({"check": self.spec()})["status"], "PASS")

    def build(self, text=None, decision=None):
        """A round up to the QA gate. Without text the implementer changes nothing."""
        start = self.gates.round_start({"decision": decision} if decision else {})
        if text:
            self.write("src/channels.py", text)
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s", "notes": ["a note"]}})
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_report()})
        return start

    def judge(self, start, **outputs):
        """The review nodes, then the verdict."""
        reviewed, gate = run_review(self.gates, **outputs)
        return reviewed, gate, self.gates.verdict({"start": start})

    WIDE = "def width():\n    return 8\n"
    WIDE_AGAIN = "def width():\n    # checked\n    return 8\n"

    def findings_of(self, review):
        """The findings.json of the run's nth finished review."""
        return self.gates.read(self.gates.state.value["review"]["records"][review - 1])

    def test_a_review_without_a_blocking_finding_is_ready_and_its_notes_reach_the_pr_body(self):
        self.begin()
        start = self.build(self.WIDE)
        _, gate, verdict = self.judge(start, findings={"code": [
            finding(severity="note", text="The name could say the unit."),
            finding(severity="note", text="SecretVendorTool reads this too.")]})
        self.assertEqual((gate["kept"], gate["notes"]), (0, 2))
        self.assertTrue(verdict["ready"], verdict)
        body = self.gates.pr_body(self.gates.approved(), self.gates.state.value["verdict"], "main")
        self.assertRegex(body, r"note: R1 src/channels.py:2 at [0-9a-f]{12} \[code\] The name could say the unit\.")
        self.assertNotIn("SecretVendorTool", body)
        self.assertIn("1 review notes withheld by the outbound leak filter (deny_term)", body)
        self.assertEqual(self.gates.publish({})["status"], "PUSHED")

    def test_a_candidate_that_passed_without_agents_is_not_reported_as_reviewed(self):
        self.write("src/channels.py", self.WIDE)  # the requirement already holds at the base
        self.git("commit", "-q", "-am", "wide")
        self.git("push", "-q", "origin", "HEAD:main")
        self.begin()
        self.build()
        self.assertEqual(self.gates.review_start({})["reason"], "No change of the run's own to review")
        summary = "\n".join(self.gates.review_summary())
        self.assertIn("none ran", summary)
        self.assertNotIn("no blocking finding", summary)

    def test_the_pr_body_names_the_commit_the_agents_read_not_one_that_passed_without_them(self):
        self.begin()
        self.judge(self.build(self.WIDE))
        read = self.git("rev-parse", "HEAD")
        self.git("switch", "-q", "main")
        self.write("src/other.py", "OTHER = 1\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "target moved")
        self.git("push", "-q", "origin", "main")
        self.git("switch", "-q", "rcf-deliver-1")
        self.build()  # merges the target, and no change of the run's own
        self.assertEqual(self.gates.review_start({})["reason"], "Nothing changed since the reviewed commit")
        summary = "\n".join(self.gates.review_summary())
        self.assertIn(read[:12], summary)
        self.assertNotIn(self.git("rev-parse", "HEAD")[:12], summary)

    def test_a_kept_blocker_starts_a_repair_round_and_the_next_review_gets_the_prior_findings(self):
        self.begin(max_rounds=1)
        start = self.build(self.WIDE)
        _, _, verdict = self.judge(start, findings={"errors": [finding(requirement="REQ-1")]}, route=("errors",),
                                   votes=votes())
        self.assertEqual((verdict["ready"], verdict["stop"], verdict["ask"]), (False, False, False), verdict)
        again = self.gates.round_start({})
        self.assertEqual((again["allowed"], again["implement"]), (True, True), again)
        previous = json.loads(again["brief"])["previous"]
        self.assertEqual(previous["review_findings"], [{
            "id": "R1", "lens": "errors", "commit": self.findings_of(1)["commit"], "file": "src/channels.py", "line": 2,
            "requirement": "REQ-1", "text": "The width is not checked."}])
        self.assertEqual(self.gates.state.value["review_rounds"], 1)
        self.write("src/channels.py", self.WIDE_AGAIN)
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s", "notes": ["R1: fixed"]}})
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_report()})
        reviewed, gate, verdict = self.judge(again, resolved={"errors": [{"id": "R1", "reason": "checked now"}]})
        self.assertEqual((reviewed["continuation"], reviewed["code"], reviewed["errors"], reviewed["docs"]),
                         (True, True, True, False))
        self.assertEqual(conforms("review-start", reviewed), [])
        self.assertEqual(Path(reviewed["prior"]),
                         self.gates.artifacts / self.gates.state.value["review"]["records"][0])
        self.assertIn("R1: fixed", Path(reviewed["context"]).read_text(encoding="utf-8"))
        self.assertEqual((gate["kept"], gate["resolved"]), (0, 1))
        self.assertTrue(verdict["ready"], verdict)

    def test_an_unanswered_finding_stays_kept_and_the_code_lens_can_close_any(self):
        self.begin()
        self.judge(self.build(self.WIDE), findings={"errors": [finding()]}, route=("errors",))
        _, gate, verdict = self.judge(self.build(self.WIDE_AGAIN))
        self.assertEqual((gate["kept"], gate["carried"], verdict["ready"]), (1, 1, False))
        _, gate, verdict = self.judge(self.build(self.WIDE + "# done\n"),
                                      resolved={"code": [{"id": "R1", "reason": "checked now"}]})
        self.assertEqual((gate["kept"], verdict["ready"]), (0, True), verdict)

    def test_resolving_a_later_finding_does_not_close_an_earlier_one(self):
        self.begin()
        self.judge(self.build(self.WIDE), findings={"code": [finding()]})
        self.judge(self.build(self.WIDE_AGAIN), findings={"code": [finding(text="Another one.")]})
        later = self.findings_of(2)["findings"][0]["id"]
        _, gate, verdict = self.judge(self.build(self.WIDE + "# done\n"),
                                      resolved={"code": [{"id": later, "reason": "checked now"}]})
        self.assertEqual((gate["kept"], verdict["ready"]), (1, False), verdict)

    def test_a_demoted_blocker_costs_no_round_and_appears_as_a_note(self):
        upheld = [{"id": "R3", "real": False, "belongs": False, "reason": "r"}]
        self.begin()
        start = self.build(self.WIDE)
        _, gate, verdict = self.judge(start, findings={"code": [finding(), finding(text="Old."), finding(text="One.")]},
                                      votes=[votes(real=False)[0] + votes(belongs=False, rid="R2")[0] + upheld,
                                             votes(real=False)[0] + votes(belongs=False, rid="R2")[0],
                                             votes()[0]])
        self.assertEqual([f["status"] for f in self.findings_of(1)["findings"]], ["disproved", "pre_existing", "kept"])
        self.assertEqual((gate["kept"], gate["demoted"], verdict["ready"]), (1, 2, False))
        _, _, verdict = self.judge(self.build(self.WIDE_AGAIN), resolved={"code": [{"id": "R3", "reason": "r"}]})
        self.assertTrue(verdict["ready"], verdict)
        body = self.gates.pr_body(self.gates.approved(), self.gates.state.value["verdict"], "main")
        self.assertIn("disproved: R1 ", body)
        self.assertIn("pre_existing: R2 ", body)

    def test_a_round_that_changes_nothing_is_not_reviewed_again_and_stops(self):
        self.begin()
        self.judge(self.build(self.WIDE), findings={"code": [finding()]})
        reviewed, _, verdict = self.judge(self.build())
        self.assertFalse(reviewed["review"])
        self.assertEqual((verdict["ready"], verdict["stop"]), (False, True), verdict)

    def test_a_kept_finding_stays_in_the_brief_through_a_round_that_does_not_pass(self):
        self.begin()
        self.judge(self.build(self.WIDE), findings={"code": [finding()]})
        start = self.gates.round_start({})
        self.write("src/channels.py", "def width():\n    return 0\n")
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s", "notes": ["R1 is wrong: 8 is checked."]}})
        self.assertFalse(self.gates.verdict({"start": start})["stop"])
        previous = json.loads(self.gates.round_start({})["brief"])["previous"]
        self.assertEqual([f["id"] for f in previous["review_findings"]], ["R1"])
        self.write("src/channels.py", self.WIDE_AGAIN)
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_report()})
        context = Path(self.gates.review_start({})["context"]).read_text(encoding="utf-8")
        self.assertIn("R1 is wrong: 8 is checked.", context)  # from the round that did not pass

    def test_at_the_review_limit_the_run_waits_and_a_reject_publishes_nothing(self):
        self.begin(max_review_rounds=0)
        _, _, verdict = self.judge(self.build(self.WIDE), findings={"code": [finding()]})
        self.assertEqual((verdict["ready"], verdict["stop"], verdict["ask"]), (False, False, True), verdict)
        self.assertRegex(verdict["paths_review"],
                         r"R1 src/channels.py:2 at [0-9a-f]{12} \[code\] The width is not checked\.")
        self.assertEqual(self.gates.state.value["pending_paths"]["kind"], "review")
        stopped = self.gates.round_start({"decision": {"decision": "reject"}})
        self.assertFalse(stopped["allowed"])
        self.assertTrue(self.gates.verdict({"start": stopped})["stop"])
        self.assertFalse(self.gates.result({})["ready"])
        with self.assertRaisesRegex(ValueError, "No ready verdict"):
            self.gates.publish({})

    def test_the_owner_can_approve_repair_rounds_only_a_few_times(self):
        self.begin(max_review_rounds=0, max_rounds=1)
        _, _, verdict = self.judge(self.build(self.WIDE), findings={"code": [finding()]})
        self.assertTrue(verdict["ask"], verdict)
        approve = {"decision": "approve", "text": "Check it in width()."}
        start = self.build(self.WIDE_AGAIN, decision=approve)
        brief = json.loads(start["brief"])
        self.assertEqual((start["implement"], brief["owner_answer"]), (True, "Check it in width()."))
        self.assertEqual([f["id"] for f in brief["previous"]["review_findings"]], ["R1"])
        self.assertEqual(self.gates.state.value["path_rounds"], 1)
        _, _, verdict = self.judge(start)
        self.assertTrue(verdict["ask"], verdict)
        start = self.build(self.WIDE + "# again\n", decision={"decision": "approve"})  # no text is needed
        self.assertTrue(start["implement"], start)
        _, _, verdict = self.judge(start)
        self.assertEqual((verdict["ask"], verdict["stop"], verdict["ready"]), (False, True, False), verdict)

    def test_a_finding_without_a_line_of_the_diff_is_refused(self):
        self.begin()
        start = self.build(self.WIDE)
        missing = {k: v for k, v in finding().items() if k != "line"}
        bad = [finding(file="src/gate.py", text="Elsewhere."), finding(severity="note", line=40, text="Off by one."),
               missing, finding(text=" ")]
        reviewed, gate, verdict = self.judge(start, findings={"code": bad})
        refused = self.findings_of(1)["refused"]
        self.assertEqual([x["codes"] for x in refused], [["anchor"], ["anchor"], ["shape"], ["text"]])
        self.assertEqual((gate["refused"], gate["kept"], verdict["ready"]), (4, 0, True))
        self.assertEqual((refused[0]["file"], refused[0]["line"], refused[0]["text"]), ("src/gate.py", 2, "Elsewhere."))
        self.assertNotIn("text", refused[2])
        report = Path(self.gates.state.value["review"]["last"]["report"]).read_text(encoding="utf-8")
        self.assertIn("- code finding 1 (blocking): anchor at src/gate.py:2 Elsewhere.", report)
        self.assertIn("Off by one.", report)
        self.assertEqual([x["severity"] for x in refused], ["blocking", "note", "blocking", "blocking"])
        body = self.gates.pr_body(self.gates.approved(), self.gates.state.value["verdict"], "main")
        self.assertIn("3 of them blocking", body)
        self.assertNotIn("Elsewhere", body)

    def test_a_blocking_finding_with_a_wrong_line_in_a_changed_file_is_not_lost(self):
        self.begin()
        start = self.build(self.WIDE)
        _, gate, verdict = self.judge(start, findings={"code": [finding(line=40, text="Wrong width at the end.")]})
        record = self.findings_of(1)
        self.assertEqual(record["refused"], [])
        taken = record["findings"][0]
        self.assertEqual((taken["id"], taken["text"], taken["in_diff"]), ("R1", "Wrong width at the end.", False))
        path = self.gates.state.value["review"]["last"]["report"]
        report = Path(path).read_text(encoding="utf-8")
        self.assertIn("src/channels.py:40 (line not in the diff) at ", report)
        self.assertIn("Wrong width at the end.", report)
        self.assertEqual((gate["kept"], verdict["ready"]), (1, False))
        ask = self.gates.review_request(self.gates.state.value, rcf.kept_findings(record), path)
        self.assertIn("(line not in the diff)", ask["review"])

    def test_a_wrong_line_finding_that_two_verifiers_say_does_not_belong_is_pre_existing(self):
        self.begin()
        start = self.build(self.WIDE)
        _, gate, verdict = self.judge(start, findings={"code": [finding(line=40)]},
                                      votes=votes(belongs=False, voters=2))
        self.assertEqual(self.findings_of(1)["findings"][0]["status"], "pre_existing")
        self.assertEqual((gate["kept"], verdict["ready"]), (0, True))

    def test_a_wrong_line_finding_that_raises_an_open_one_replaces_it(self):
        self.begin()
        self.judge(self.build(self.WIDE), findings={"errors": [finding()]}, route=("errors",))
        _, gate, verdict = self.judge(self.build(self.WIDE_AGAIN), findings={"errors": [finding(line=40, prior="R1")]},
                                      resolved={"code": [{"id": "R1", "reason": "r"}]})
        record = self.findings_of(2)
        self.assertEqual((gate["kept"], verdict["ready"]), (1, False), verdict)
        self.assertNotIn("R1", [x["id"] for x in record["resolved"]])
        self.assertEqual([(f["prior"], f["in_diff"]) for f in record["findings"]], [("R1", False)])

    def test_a_slip_beside_the_location_does_not_drop_a_blocking_finding(self):
        self.begin()
        start = self.build(self.WIDE)
        _, gate, verdict = self.judge(start, findings={"code": [
            finding(requirement="REQ-1, REQ-2", prior="R7", text="Two\nlines.")]})
        self.assertEqual((gate["refused"], gate["kept"], verdict["ready"]), (0, 1, False))
        taken = self.findings_of(1)["findings"][0]
        self.assertEqual((taken["requirement"], taken["prior"], taken["text"]), ("", "", "Two lines."))

    def test_a_repair_round_that_fails_does_not_use_up_max_rounds(self):
        self.begin(max_rounds=2)
        self.judge(self.build(self.WIDE), findings={"code": [finding()]})
        start = self.gates.round_start({})
        self.write("src/channels.py", "def width():\n    return 0\n")
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        verdict = self.gates.verdict({"start": start})
        self.assertFalse(verdict["stop"], verdict)

    def test_a_round_opened_again_keeps_the_finding_through_a_review_that_did_not_finish(self):
        self.begin()
        self.build(self.WIDE)
        run_review(self.gates, findings={"code": [finding()]})  # the run stops before the verdict records it
        self.build(self.WIDE_AGAIN)  # the same round again
        reviewed = self.gates.review_start({})
        self.gates.review_findings({"route": {lens: False for lens in rcf.REVIEW_LENSES},
                                    "code": {"findings": [finding(line=3, prior="R1")], "resolved": []}})
        start = self.build(self.WIDE + "# again\n")  # a verifier failed, and the round is opened once more
        self.assertEqual(self.gates.state.value["round"], 1)
        _, gate, verdict = self.judge(start)
        self.assertEqual((gate["kept"], verdict["ready"]), (1, False), (reviewed, verdict))

    def test_only_the_code_lens_and_its_own_close_a_finding_and_raising_it_again_wins(self):
        self.begin()
        self.judge(self.build(self.WIDE), findings={"errors": [finding()]}, route=("errors",))
        closed = [{"id": "R1", "reason": "r"}]
        _, gate, _ = self.judge(self.build(self.WIDE_AGAIN), route=("docs",), resolved={"docs": closed})
        self.assertEqual(gate["kept"], 1)
        _, gate, verdict = self.judge(self.build(self.WIDE + "# done\n"),
                                      findings={"errors": [finding(prior="R1")]}, resolved={"code": closed})
        self.assertEqual((gate["kept"], verdict["ready"]), (1, False), verdict)

    def test_an_open_finding_is_reviewed_again_when_only_the_target_changed(self):
        self.begin()
        self.judge(self.build(self.WIDE), findings={"code": [finding()]})
        self.git("switch", "-q", "main")
        self.write("src/other.py", "OTHER = 1\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "target moved")
        self.git("push", "-q", "origin", "main")
        self.git("switch", "-q", "rcf-deliver-1")
        reviewed, gate, verdict = self.judge(self.build())  # a merge, and no change of the run's own
        self.assertTrue(reviewed["review"], reviewed)
        self.assertEqual((gate["kept"], verdict["ready"]), (1, False), verdict)

    def test_a_wrong_line_finding_is_checked_against_the_correction_unless_it_raises_an_open_one(self):
        self.begin()
        start = self.gates.round_start({})
        self.write("src/channels.py", self.WIDE)
        self.write("src/extra.py", "EXTRA = 1\n")  # a file that only the first round changes
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_report()})
        self.judge(start, findings={"errors": [finding()]}, route=("errors",))
        _, gate, verdict = self.judge(self.build(self.WIDE_AGAIN), findings={
            "code": [finding(file="src/extra.py", line=40, text="New.")],
            "errors": [finding(file="src/extra.py", line=40, prior="R1")]},
            resolved={"code": [{"id": "R1", "reason": "r"}]})
        record = self.findings_of(2)
        self.assertEqual([(x["lens"], x["codes"]) for x in record["refused"]], [("code", ["anchor"])])
        self.assertEqual([(f["prior"], f["in_diff"]) for f in record["findings"]], [("R1", False)])
        self.assertEqual(record["resolved"], [])
        self.assertEqual((gate["kept"], verdict["ready"]), (1, False), verdict)

    def test_a_later_review_takes_new_findings_only_in_the_correction(self):
        self.begin()
        first = self.WIDE + self.TAIL
        self.judge(self.build(first), findings={"code": [finding(line=22)]})
        start = self.build(first.replace("A0 = 0", "A0 = 100"))
        _, gate, _ = self.judge(start, findings={"code": [finding(line=22, severity="note", text="New."),
                                                          finding(line=22, prior="R1")]})
        record = self.findings_of(2)
        self.assertEqual([x["codes"] for x in record["refused"]], [["anchor"]])
        self.assertEqual([(f["prior"], f["status"]) for f in record["findings"]], [("R1", "kept")])
        self.assertEqual((gate["kept"], gate["carried"]), (1, 0))

    def test_the_reviewed_diff_is_the_runs_own_change_also_after_the_target_was_merged(self):
        self.begin()
        self.judge(self.build(self.WIDE), findings={"code": [finding()]})
        self.git("switch", "-q", "main")
        self.write("src/other.py", "OTHER = 1\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "target moved")
        self.git("push", "-q", "origin", "main")
        self.git("switch", "-q", "rcf-deliver-1")
        self.build(self.WIDE_AGAIN)
        self.assertTrue((self.repo / "src/other.py").exists())  # merged into the candidate
        reviewed = self.gates.review_start({})
        for patch_file in (reviewed["diff"], reviewed["delta"]):
            text = Path(patch_file).read_text(encoding="utf-8")
            self.assertIn("src/channels.py", text)
            self.assertNotIn("src/other.py", text)

    def test_file_names_with_spaces_or_other_letters_are_named_exactly(self):
        for name in ("src/two words.py", "src/Überblick.py"):
            self.write(name, "X = 1\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "names")
        ranges = rcf.diff_ranges(self.repo, "HEAD~1", "HEAD")[1]
        self.assertEqual(ranges, {"src/two words.py": [[1, 1]], "src/Überblick.py": [[1, 1]]})

    def test_a_round_that_does_not_pass_gets_no_review(self):
        self.begin()
        self.gates.round_start({})
        self.write("src/channels.py", "def width():\n    return 0\n")
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.assertFalse(self.gates.review_start({})["review"])

    def test_a_review_of_an_earlier_commit_does_not_cover_the_candidate(self):
        self.begin()
        self.build(self.WIDE)
        run_review(self.gates)
        start = self.build(self.WIDE_AGAIN)
        with self.assertRaisesRegex(ValueError, "no finished code review"):
            self.gates.verdict({"start": start})

    def test_the_review_fails_closed(self):
        self.begin()
        start = self.build(self.WIDE)
        with self.assertRaisesRegex(ValueError, "no finished code review"):
            self.gates.verdict({"start": start})
        self.gates.review_start({})
        with self.assertRaisesRegex(ValueError, "reached this step"):
            self.gates.review_gate({})
        with self.assertRaisesRegex(ValueError, "code lens gave no findings"):
            self.gates.review_findings({"route": {lens: False for lens in rcf.REVIEW_LENSES}, "code": ""})
        with self.assertRaisesRegex(ValueError, "no finished code review"):
            self.gates.verdict({"start": start})

    def test_the_review_posts_and_pushes_nothing(self):
        self.begin()
        self.build(self.WIDE)
        ran, execute = [], rcf.execute

        def record(argv, *args, **kwargs):
            ran.append(argv)
            return execute(argv, *args, **kwargs)
        with patch.object(rcf, "execute", record):
            run_review(self.gates, findings={"code": [finding()]})
        self.assertTrue(ran)
        self.assertEqual([a for a in ran if a[0] == "gh" or "push" in a or "forge" in a], [])


if __name__ == "__main__":
    unittest.main()


RADIO_SCRIPT = (
    "import os, sys\n"
    "port, out = sys.argv[1], sys.argv[2]\n"
    "os.close(os.open(port, os.O_RDWR | os.O_NONBLOCK))\n"
    "for other in (%r,):\n"
    "    try:\n"
    "        os.close(os.open(other, os.O_RDWR | os.O_NONBLOCK))\n"
    "        sys.exit('another device was open: ' + other)\n"
    "    except (PermissionError, FileNotFoundError):\n"
    "        pass\n"
    "import time\n"
    "time.sleep(float(os.environ.get('RCF_FAKE_RADIO_SLEEP', '0')))\n"
    "open(os.path.join(out, 'image.bin'), 'wb').write(b'x')\n"
    "sys.exit(int(os.environ.get('RCF_FAKE_RADIO_EXIT', '0')))\n")


@unittest.skipUnless(ISOLATED and Path(RADIO_PORT).exists(), "needs device isolation and a stand-in device")
class RadioTests(Repo):
    """The physical radio is planned with the operator and used only after the rounds validated the candidate
    against the project and the oracle, through one open port."""
    APPROVE = {"decision": "approve", "text": "connected"}

    def radio_policy(self, **overrides):
        radio = {"port_env": "RCF_TEST_PORT", "lock_wait_seconds": 0, "setup": "Connect the radio by USB and power it on.",
                 "checks": [{"id": "radio-read", "argv": [PY, "radio_check.py", "{port}", "{out}"], "timeout_seconds": 60,
                             "operator": "Press the transfer key when the display shows WAIT."},
                            {"id": "radio-write", "argv": [PY, "radio_check.py", "{port}", "{out}"], "writes": True}]}
        radio.update(overrides)
        return radio

    def setUp(self):
        super().setUp()
        self.write("radio_check.py", RADIO_SCRIPT % (SECOND_PORT,))
        self.git("add", "-A")
        self.git("commit", "-qm", "radio stand-in")
        env = patch.dict(os.environ, {"RCF_TEST_PORT": RADIO_PORT, "ARCHON_HOME": str(self.root / "archon-home")})
        env.start()
        self.addCleanup(env.stop)

    def approve_radio(self, check="radio-read"):
        self.start(radio=self.radio_policy(), allow_device_access=False)
        reqs = [{"id": "REQ-1", "spec_refs": ["R1"], "statement": "s", "acceptance": ["a"], "verification": "test"},
                {"id": "REQ-2", "spec_refs": ["R1"], "statement": "s", "acceptance": ["a"], "verification": "radio:" + check}]
        result = self.spec(requirements=reqs)
        self.assertEqual(result["status"], "READY", result)
        self.assertEqual(self.gates.approve({"check": result, "decision": self.APPROVE})["status"], "PASS")
        return result

    def validated_round(self, width=8, qa_expected=8):
        start = self.gates.round_start({})
        self.write("src/channels.py", "def width():\n    return %d\n" % width)
        point = self.gates.checkpoint({"report": {}})
        if point["qa"]:
            self.gates.qa_prepare({})
            self.write(".factory-qa/t.py", "import sys\nsys.path.insert(0, '.')\nfrom src.channels import width\n"
                       "assert width() == %d\n" % qa_expected)
            self.gates.qa({"report": {"status": "PASS", "defects": [], "tests": [
                {"id": "t", "argv": [PY, ".factory-qa/t.py"], "requirement_ids": ["REQ-1"]}]}})
        return self.gates.verdict({"start": start})

    def session(self, decision=APPROVE):
        plan = self.gates.radio_plan({})
        radio = self.gates.radio({"decision": decision if plan["ready"] else None})
        return plan, radio, self.gates.result({})

    def test_policy_rules(self):
        rcf.validate_policy(policy(radio=self.radio_policy()))
        with self.assertRaises(ValueError):  # radio without oracle checks
            rcf.validate_policy(policy(radio=self.radio_policy(), oracle_checks=[], oracle_fixtures=[]))
        with self.assertRaises(ValueError):  # the port must be an argument the gate fills in
            rcf.validate_policy(policy(radio=self.radio_policy(checks=[{"id": "r", "argv": [PY, "x.py"]}])))
        with self.assertRaises(ValueError):
            rcf.validate_policy(policy(radio=self.radio_policy(port_env="lower")))
        with self.assertRaises(ValueError):  # the operator must know how to set up the radio
            rcf.validate_policy(policy(radio=self.radio_policy(setup="")))

    def test_every_radio_order_is_planned_with_the_owner(self):
        result = self.approve_radio("radio-read")
        self.assertTrue(result["approval_required"])
        text = " ".join(result["reasons"])
        self.assertIn("radio session", text)
        self.assertIn("Press the transfer key", text)
        self.assertIn("read only", text)
        self.start(radio=self.radio_policy())
        bad = [{"id": "REQ-1", "spec_refs": ["R1"], "statement": "s", "acceptance": ["a"], "verification": "radio:nope"}]
        self.assertEqual(self.spec(requirements=bad)["status"], "STOP")

    def test_a_product_issue_gets_the_radio_session_as_a_comment(self):
        self.approve_radio()
        self.assertTrue(self.validated_round()["ready"])
        self.from_product_issue()
        posted = []
        with self.posting(posted):
            plan = self.gates.radio_plan({})
            again = self.gates.radio_plan({})  # the node runs again: same text, no second comment
        self.assertEqual(len(posted), 1)
        self.assertIn("the radio session for ", posted[0])
        self.assertIn("Setup: Connect the radio", posted[0])
        self.assertTrue(plan["session"].endswith("Radio checks: radio-read (read only). Full detail: " + COMMENT_URL))
        self.assertEqual(again["session"], plan["session"])

    def test_rounds_validate_first_then_the_operator_session_runs_the_radio(self):
        self.approve_radio()
        verdict = self.validated_round()
        self.assertTrue(verdict["stop"] and verdict["ready"], verdict)
        self.assertFalse(self.gates.result({})["ready"])  # validated, but the radio session is still pending
        plan, radio, result = self.session()
        self.assertTrue(plan["ready"])
        detail = (self.gates.artifacts / rcf.RADIO_SESSION).read_text(encoding="utf-8")
        self.assertIn("Setup: Connect the radio", detail)  # the full detail of the operator's ask
        self.assertIn("Radio checks: radio-read (read only). Full detail: run artifact radio-session.md", plan["session"])
        self.assertLessEqual(len(plan["session"]), 1500)
        self.assertEqual(radio["status"], "PASS", radio)
        self.assertTrue(result["ready"], result)
        self.assertTrue((self.gates.artifacts / "rounds/1/radio/radio-read/image.bin").exists())
        body = self.gates.pr_body(self.gates.approved(), self.gates.state.value["verdict"], "main")
        self.assertIn("PASS (radio)", body)
        self.assertIn("Physical radio", body)

    def test_the_specification_gate_stops_for_the_port_of_a_radio_the_order_uses(self):
        """Issue #63: only an order that verifies with a radio needs its port variable, before any code is written."""
        self.start(radio=self.radio_policy(), allow_device_access=False)
        reqs = [{"id": "REQ-1", "spec_refs": ["R1"], "statement": "s", "acceptance": ["a"], "verification": "radio:radio-read"}]
        with patch.dict(os.environ, {"RCF_TEST_PORT": "not-a-device"}):
            result = self.spec(requirements=reqs)
        self.assertEqual((result["status"], result["owner"]), ("STOP", True))  # the agent cannot fix it
        self.assertIn("RCF_TEST_PORT is not set to a serial device", " ".join(result["problems"]))

    def test_an_order_without_a_radio_check_needs_no_port(self):
        self.start(radio=self.radio_policy(), allow_device_access=False)
        with patch.dict(os.environ, {"RCF_TEST_PORT": "not-a-device"}):
            result = self.spec()
        self.assertEqual(result["status"], "READY", result)

    def test_the_radio_port_variable_is_checked_before_the_session(self):
        self.approve_radio()
        self.validated_round()
        with patch.dict(os.environ, {"RCF_TEST_PORT": "not-a-device"}):
            self.assertEqual(len(rcf.radio_port_problems(self.gates.policy())), 1)
            plan = self.gates.radio_plan({})
        self.assertFalse(plan["ready"])
        self.assertIn("RCF_TEST_PORT is not set to a serial device", plan["reason"])
        self.assertEqual(rcf.radio_port_problems(self.gates.policy()), [])  # the specification gate uses the same rule
        self.assertTrue(self.gates.radio_plan({})["ready"])

    def test_no_session_when_the_target_advanced(self):
        self.approve_radio()
        self.validated_round()
        RoundTests.advance_target(self)
        plan = self.gates.radio_plan({})
        self.assertFalse(plan["ready"])
        self.assertIn("the target advanced since the last round", plan["reason"])

    def test_a_held_lock_records_no_session(self):
        self.approve_radio()
        self.validated_round()
        with rcf.radio_lock(RADIO_PORT, 0) as held:
            self.assertTrue(held)
            _, radio, _ = self.session()
        self.assertEqual(radio["status"], "BLOCKED")
        self.assertFalse(self.gates.state.get()[1].get("radio_session"))  # the operator may try again

    def test_a_cancel_during_a_transfer_lets_it_finish_with_the_lock_held(self):
        import threading
        self.start(radio=self.radio_policy(), allow_device_access=False)
        reqs = [{"id": "REQ-1", "spec_refs": ["R1"], "statement": "s", "acceptance": ["a"], "verification": "test"},
                {"id": "REQ-2", "spec_refs": ["R1"], "statement": "s", "acceptance": ["a"], "verification": "radio:radio-read"},
                {"id": "REQ-3", "spec_refs": ["R1"], "statement": "s", "acceptance": ["a"], "verification": "radio:radio-write"}]
        self.gates.approve({"check": self.spec(requirements=reqs), "decision": self.APPROVE})
        self.validated_round()
        seen = {}

        def cancel():
            time.sleep(0.5)  # the first check is running
            probe = rcf.radio_lock(RADIO_PORT, 0)
            seen["locked_during_transfer"] = not probe.__enter__()
            probe.__exit__()
            os.kill(os.getpid(), signal.SIGTERM)

        with patch.dict(os.environ, {"RCF_FAKE_RADIO_SLEEP": "1.5"}):
            plan = self.gates.radio_plan({})
            threading.Thread(target=cancel).start()  # after the plan: the cancel comes during the transfer
            with self.assertRaises(ValueError) as caught:
                self.gates.radio({"decision": self.APPROVE if plan["ready"] else None})
        self.assertIn("cancelled during the radio session", str(caught.exception))
        self.assertTrue(seen["locked_during_transfer"])
        self.assertTrue((self.gates.artifacts / "rounds/1/radio/radio-read/image.bin").exists())  # it finished
        self.assertFalse((self.gates.artifacts / "rounds/1/radio/radio-write").exists())  # nothing after the cancel
        saved = json.loads((self.gates.artifacts / "rounds/1/radio.json").read_text())
        self.assertEqual((saved["status"], [c["id"] for c in saved["checks"]]), ("CANCELLED", ["radio-read"]))
        self.assertFalse(self.gates.result({})["ready"])

    def test_the_radio_command_holds_the_lock_descriptor(self):
        with rcf.radio_lock(RADIO_PORT, 0) as held:
            self.assertTrue(held)
            lock = rcf.radio_lock(RADIO_PORT, 0)
            lock.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(lock.path, os.O_RDONLY)
            self.addCleanup(os.close, fd)
            run = rcf.run_radio_command([PY, "-c", "import os, sys; os.fstat(int(sys.argv[1]))", str(fd)], self.repo, 30,
                                        RADIO_PORT, (fd,))
        self.assertEqual(run["exit_code"], 0, run["stderr"])

    def test_no_session_before_validation(self):
        self.approve_radio()
        verdict = self.validated_round(width=8, qa_expected=9)
        self.assertFalse(verdict["ready"])
        plan, radio, result = self.session()
        self.assertFalse(plan["ready"])
        self.assertEqual(radio["status"], "DECLINED")
        self.assertFalse((self.gates.artifacts / "rounds/1/radio/radio-read").exists())
        self.assertFalse(result["ready"])

    def test_gate_refuses_an_unvalidated_candidate_even_with_approval(self):
        self.approve_radio()
        self.validated_round(width=8, qa_expected=9)
        self.assertEqual(self.gates.radio({"decision": self.APPROVE})["status"], "REFUSED")
        self.assertFalse((self.gates.artifacts / "rounds/1/radio/radio-read").exists())

    def test_operator_can_decline(self):
        self.approve_radio()
        self.validated_round()
        _, radio, result = self.session({"decision": "reject", "text": "not today"})
        self.assertEqual(radio["status"], "DECLINED")
        self.assertFalse(result["ready"])
        self.assertIn("did not start the radio session", result["detail"])

    def test_radio_failure_escalates_with_its_log(self):
        self.approve_radio()
        self.validated_round()
        with patch.dict(os.environ, {"RCF_FAKE_RADIO_EXIT": "3"}):
            _, radio, result = self.session()
        self.assertEqual(radio["status"], "FAIL")
        self.assertFalse(result["ready"])
        self.assertIn("Failing radio checks: radio-read (log ", result["detail"])

    def test_missing_radio_blocks(self):
        self.approve_radio()
        self.validated_round()
        with patch.dict(os.environ, {"RCF_TEST_PORT": "/dev/cu.not-attached"}):
            _, radio, result = self.session()
        self.assertEqual(radio["status"], "BLOCKED")
        self.assertIn("not attached", result["detail"])

    def test_one_run_at_a_time_per_radio(self):
        self.approve_radio()
        self.validated_round()
        with rcf.radio_lock(RADIO_PORT, 0) as held:
            self.assertTrue(held)
            _, radio, _ = self.session()
        self.assertEqual((radio["status"], radio["reason"]), ("BLOCKED", "Another run holds the radio"))

    def test_one_session_per_run(self):
        self.approve_radio()
        self.validated_round()
        self.session()
        self.gates.state.value["verdict"]["radio_pending"] = True  # even if someone tried to reopen it
        self.assertEqual(self.gates.radio({"decision": self.APPROVE})["status"], "BLOCKED")

    def test_order_without_radio_requirement_never_touches_the_radio(self):
        self.start(radio=self.radio_policy())
        self.gates.approve({"check": self.spec()})
        start = self.gates.round_start({})
        self.assertFalse(start["radio"])
        self.assertFalse(self.gates.radio_plan({})["ready"])
        self.assertEqual(self.gates.radio({"decision": self.APPROVE})["status"], "SKIPPED")


PORT_CHECK = (
    "import os, sys\n"
    "port, other, out = sys.argv[1], sys.argv[2], sys.argv[3]\n"
    "os.close(os.open(port, os.O_RDWR | os.O_NONBLOCK))\n"
    "try:\n"
    "    os.close(os.open(other, os.O_RDWR | os.O_NONBLOCK))\n"
    "    sys.exit('the other radio port was open: ' + other)\n"
    "except (PermissionError, FileNotFoundError):\n"
    "    pass\n"
    "open(os.path.join(out, 'ok'), 'w').write(port)\n")


@unittest.skipUnless(ISOLATED and Path(RADIO_PORT).exists() and Path(SECOND_PORT).exists(), "needs two stand-in devices")
class SeveralRadiosTests(Repo):
    """One project, two radios on two ports: one session, each radio's checks see only that radio's port."""
    def setUp(self):
        super().setUp()
        self.write("port_check.py", PORT_CHECK)
        self.git("add", "-A")
        self.git("commit", "-qm", "port check")
        env = patch.dict(os.environ, {"RCF_PORT_A": RADIO_PORT, "RCF_PORT_B": SECOND_PORT,
                                      "ARCHON_HOME": str(self.root / "archon-home")})
        env.start()
        self.addCleanup(env.stop)

    def radios(self):
        return [
            {"id": "alpha", "port_env": "RCF_PORT_A", "setup": "Connect alpha by USB.", "lock_wait_seconds": 0,
             "checks": [{"id": "alpha-read", "argv": [PY, "port_check.py", "{port}", SECOND_PORT, "{out}"],
                         "operator": "Nothing to press."}]},
            {"id": "beta", "port_env": "RCF_PORT_B", "setup": "Connect beta by its cable.", "lock_wait_seconds": 0,
             "checks": [{"id": "beta-read", "argv": [PY, "port_check.py", "{port}", RADIO_PORT, "{out}"],
                         "operator": "Put beta into clone mode; press send when the tool waits."}]}]

    def test_policy_forms(self):
        rcf.validate_policy(policy(radios=self.radios()))
        with self.assertRaises(ValueError):
            rcf.validate_policy(policy(radios=self.radios(), radio=self.radios()[0]))
        dup = self.radios()
        dup[1]["id"] = "alpha"
        with self.assertRaises(ValueError):
            rcf.validate_policy(policy(radios=dup))
        clash = self.radios()
        clash[1]["checks"][0]["id"] = "alpha-read"
        with self.assertRaises(ValueError):
            rcf.validate_policy(policy(radios=clash))

    def run_both(self, env=None):
        self.start(radios=self.radios())
        reqs = [{"id": "REQ-1", "spec_refs": ["R1"], "statement": "s", "acceptance": ["a"], "verification": "test"},
                {"id": "REQ-2", "spec_refs": ["R1"], "statement": "s", "acceptance": ["a"], "verification": "radio:alpha-read"},
                {"id": "REQ-3", "spec_refs": ["R1"], "statement": "s", "acceptance": ["a"], "verification": "radio:beta-read"}]
        check = self.spec(requirements=reqs)
        self.assertTrue(check["approval_required"])
        self.assertIn("Radio `beta`. Setup: Connect beta", " ".join(check["reasons"]))
        self.gates.approve({"check": check, "decision": {"decision": "approve"}})
        start = self.gates.round_start({})
        self.write("src/channels.py", "def width():\n    return 8\n")
        self.gates.checkpoint({"report": {}})
        self.gates.qa_prepare({})
        self.write(".factory-qa/t.py", "import sys\nsys.path.insert(0, '.')\nfrom src.channels import width\nassert width() == 8\n")
        self.gates.qa({"report": {"status": "PASS", "defects": [], "tests": [
            {"id": "t", "argv": [PY, ".factory-qa/t.py"], "requirement_ids": ["REQ-1"]}]}})
        self.assertTrue(self.gates.verdict({"start": start})["ready"])
        plan = self.gates.radio_plan({})
        self.assertIn("Put beta into clone mode", (self.gates.artifacts / rcf.RADIO_SESSION).read_text(encoding="utf-8"))
        self.assertIn("beta-read (read only).", plan["session"])
        with patch.dict(os.environ, env or {}):
            radio = self.gates.radio({"decision": {"decision": "approve"}})
        return radio, self.gates.result({})

    def test_each_radio_sees_only_its_own_port(self):
        radio, result = self.run_both()
        self.assertEqual(radio["status"], "PASS", radio)
        self.assertTrue(result["ready"], result)
        record = json.loads((self.gates.artifacts / "rounds/1/radio.json").read_text())
        self.assertEqual([(c["radio"], c["id"], c["exit_code"]) for c in record["checks"]],
                         [("alpha", "alpha-read", 0), ("beta", "beta-read", 0)])

    def test_the_radio_loop_starts_each_local_check_niced_with_the_marker(self):
        with patch.object(rcf, "run_radio_command", wraps=rcf.run_radio_command) as started:
            radio, _ = self.run_both()
        self.assertEqual(radio["status"], "PASS", radio)
        self.assertEqual(started.call_count, 2)
        for call in started.call_args_list:
            self.assertEqual((call.args[-1]["nice"], call.args[-1]["env"]["RCF_GATE_CHECK"]), (rcf.CHECK_NICENESS_DEFAULT, "1"))

    def test_a_missing_second_radio_blocks_before_anything_runs(self):
        radio, result = self.run_both({"RCF_PORT_B": "/dev/cu.not-attached"})
        self.assertEqual(radio["status"], "BLOCKED")
        self.assertIn("`beta` is not attached", radio["reason"])
        self.assertFalse((self.gates.artifacts / "rounds/1/radio/alpha-read/ok").exists())

    def shared_port(self, second):
        radio, result = self.run_both({"RCF_PORT_B": second})
        self.assertEqual((radio["status"], radio["reason"]), ("BLOCKED", "Two radios share one port"))
        self.assertFalse(result["ready"], result)
        record = json.loads((self.gates.artifacts / "rounds/1/radio.json").read_text())
        self.assertEqual(record["checks"], [])  # no command ran on either radio
        self.assertFalse((self.gates.artifacts / "rounds/1/radio").exists())
        self.assertFalse(self.gates.state.value.get("radio_session"))  # the run's one session is not used up

    def test_two_radios_on_one_port_block_before_anything_runs(self):
        self.shared_port(RADIO_PORT)

    @unittest.skipUnless(DARWIN and Path(RADIO_PORT.replace("/dev/cu.", "/dev/tty.")).exists(), "needs the tty. name of the stand-in device")
    def test_two_names_of_one_port_count_as_one_port(self):
        self.shared_port(RADIO_PORT.replace("/dev/cu.", "/dev/tty."))


class LiveOracleCheckTests(Repo):
    """An oracle check runs against the pinned oracle clone; the clone's path never shows in records."""
    def make_oracle(self):
        src = self.root / "oracle-src"
        src.mkdir()
        for args in (("init", "-q", "-b", "main"), ("config", "user.name", "t"), ("config", "user.email", "t@localhost"),
                     ("config", "commit.gpgsign", "false")):
            subprocess.run(["git", *args], cwd=src, check=True)
        (src / "width.txt").write_text("8\n")
        (src / "decode.py").write_text(
            "import os, sys\nhere = os.path.dirname(__file__)\n"
            "print('width', open(os.path.join(here, 'width.txt')).read().strip(), 'args', sys.argv[1:], 'at', __file__)\n"
            "print('runner variable', 'seen' if 'RCF_LIVE_RUNNER' in os.environ else 'hidden')\n"
            "sys.stderr.write('from ' + os.path.abspath(here) + '\\n')\n")
        subprocess.run(["git", "add", "-A"], cwd=src, check=True)
        subprocess.run(["git", "commit", "-qm", "facts"], cwd=src, check=True)
        bare = self.root / "oracle.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(src), str(bare)], check=True)
        self.oracle_src = src
        return "file://" + str(bare)

    def setUp(self):
        super().setUp()
        self.write("conformance/live.py", "import sys\nsys.path.insert(0, '.')\nfrom src.channels import width\n"
                   "oracle = int(open(sys.argv[1] + '/width.txt').read())\nprint('oracle at', sys.argv[1])\n"
                   "sys.exit(0 if width() == oracle else 'tool %d, oracle %d' % (width(), oracle))\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "live oracle check")
        env = patch.dict(os.environ, {"RCF_LIVE_ORACLE": self.make_oracle(), "ARCHON_HOME": str(self.root / "home")})
        env.start()
        self.addCleanup(env.stop)

    def live_policy(self, **overrides):
        return policy(oracle={"enabled": True, "source_env": "RCF_LIVE_ORACLE"}, oracle_fixtures=[],
                      oracle_checks=[{"id": "oracle-live", "argv": [PY, "conformance/live.py", "{oracle}"]}], **overrides)

    def test_placeholder_only_in_oracle_checks(self):
        rcf.validate_policy(self.live_policy())
        with self.assertRaises(ValueError):
            rcf.validate_policy(self.live_policy(checks=[{"id": "unit", "argv": [PY, "x.py", "{oracle}"]}]))
        with self.assertRaises(ValueError):  # an oracle without a source has no clone to fill in
            rcf.validate_policy(policy(oracle_checks=[{"id": "o", "argv": [PY, "x.py", "{oracle}"]}]))

    def round(self, width):
        self.start(**{k: v for k, v in self.live_policy().items() if k in ("oracle", "oracle_fixtures", "oracle_checks")})
        self.gates.approve({"check": self.spec()})
        self.gates.round_start({})
        self.write("src/channels.py", "def width():\n    return %d\n" % width)
        point = self.gates.checkpoint({"report": {}})
        return point, self.gates.read("rounds/1/checkpoint.json")

    def test_agreeing_change_passes_and_the_clone_path_stays_hidden(self):
        point, record = self.round(8)
        self.assertNotIn("oracle-live", point["failing"])
        self.assertEqual({r["name"]: r["value"] for r in point["metrics"]},
                         {"rcf.oracle_checks_run": 1, "rcf.oracle_checks_passed": 1})
        live = next(c for c in record["checks"] if c["id"] == "oracle-live")
        log = Path(live["log"]).read_text()
        self.assertIn("oracle at {oracle}", log)
        self.assertNotIn(str(self.root / "home"), log)
        self.assertIn("{oracle}", log.splitlines()[0])  # the command line keeps the placeholder

    def test_disagreeing_change_fails_the_oracle_check(self):
        point, record = self.round(7)
        self.assertIn("oracle-live", point["failing"])
        self.assertFalse(point["qa"])
        self.assertEqual({r["name"]: r["value"] for r in point["metrics"]},
                         {"rcf.oracle_checks_run": 1, "rcf.oracle_checks_passed": 0})
        live = next(c for c in record["checks"] if c["id"] == "oracle-live")
        self.assertIn("tool 7, oracle 8", "\n".join(live["digest"]) + Path(live["log"]).read_text())

    def test_unavailable_oracle_fails_closed(self):
        with patch.dict(os.environ, {"RCF_LIVE_ORACLE": "file://" + str(self.root / "missing.git")}):
            point, _ = self.round(8)
        self.assertIn("oracle-live", point["failing"])

    RUNNER_CHECK = {"id": "oracle-decode", "argv": ["{oracle_runner}", "--channels", "16"]}

    def start_runner(self, runner, source_env="RCF_LIVE_ORACLE"):
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("RCF_LIVE_RUNNER", None)
        if runner is not None:
            os.environ["RCF_LIVE_RUNNER"] = runner
        self.start(oracle_checks=DROP, oracle_fixtures=DROP, oracles=[
            {"id": "fam", "runner_env": "RCF_LIVE_RUNNER", "fixtures": [], "checks": [self.RUNNER_CHECK],
             **({"source_env": source_env} if source_env else {})}])
        return self.gates.run_oracle_check({**self.RUNNER_CHECK, "oracle": "fam"})

    def test_oracle_runner_runs_the_command_from_its_variable_and_hides_it(self):
        for form, runner in (("argv", json.dumps([PY, "{oracle}/decode.py"])), ("command line", shlex.quote(PY) + " {oracle}/decode.py")):
            with self.subTest(form):
                result = self.start_runner(runner)
                output = result["stdout"] + result["stderr"]
                self.assertEqual(result["exit_code"], 0, output)
                self.assertIn("width 8 args ['--channels', '16'] at {oracle_runner}", result["stdout"])
                self.assertIn("runner variable hidden", result["stdout"])
                self.assertIn("from {oracle}", result["stderr"])
                self.assertEqual(result["argv"], self.RUNNER_CHECK["argv"])  # the record keeps the placeholder
                for value in ("decode.py", PY, str(self.root)):
                    self.assertNotIn(value, output)
        env = self.gates.run({"id": "env", "argv": [PY, "-c", "import os; print(sorted(os.environ))"]})
        self.assertNotIn("RCF_LIVE_RUNNER", env["stdout"])  # a command the implementer influences never sees it

    def test_oracle_runner_errors_name_the_variable_never_the_value(self):
        for runner in (None, " ", '["secret-decoder"', "[]", '["secret-decoder", 1]', 'secret-decoder "open',
                       "bash secret-decoder"):
            with self.subTest(runner):
                result = self.start_runner(runner)
                self.assertIsNone(result["exit_code"])
                self.assertIn("RCF_LIVE_RUNNER", result["stderr"])
                self.assertNotIn("secret-decoder", result["stderr"] + result["stdout"])

    def test_oracle_runner_output_masks_the_command_of_an_oracle_without_a_source(self):
        result = self.start_runner(json.dumps([PY, str(self.oracle_src / "decode.py")]), source_env=None)
        self.assertEqual(result["exit_code"], 0, result["stderr"])
        self.assertIn("at {oracle_runner}", result["stdout"])
        self.assertNotIn("decode.py", result["stdout"] + result["stderr"])

    def test_oracle_runner_output_masks_the_source_folder(self):
        decoder = str(self.oracle_src.resolve() / "decode.py")
        with patch.dict(os.environ, {"RCF_LIVE_ORACLE": str(self.oracle_src)}):
            result = self.start_runner(json.dumps([PY, decoder, "{oracle}"]))
            self.assertEqual(result["exit_code"], 0, result["stderr"])
        self.assertTrue(result["stderr"].startswith("from {oracle"), result["stderr"])
        for path in (str(self.root), str(self.root.resolve())):
            self.assertNotIn(path, result["stdout"] + result["stderr"])

    def test_oracle_runner_with_oracle_needs_a_source(self):
        result = self.start_runner(json.dumps([PY, "{oracle}/decode.py"]), source_env=None)
        self.assertIsNone(result["exit_code"])
        self.assertIn("RCF_LIVE_RUNNER uses {oracle}", result["stderr"])
        self.assertNotIn("decode.py", result["stderr"])

    def copies(self):
        folder = self.root / "home" / "radio-cps-factory" / "oracles" / "copies"
        return sorted(folder.iterdir()) if folder.exists() else []

    def test_a_check_writes_only_into_its_own_copy_of_the_oracle(self):
        writer = [PY, "-c", "import os, sys\nprint('git', os.path.exists(os.path.join(sys.argv[1], '.git')))\n"
                  "open(os.path.join(sys.argv[1], 'build.out'), 'w').write('x')\nos.remove(os.path.join(sys.argv[1], 'width.txt'))",
                  "{oracle}"]
        self.start(**{k: v for k, v in self.live_policy().items() if k in ("oracle", "oracle_fixtures", "oracle_checks")})
        for source in (os.environ["RCF_LIVE_ORACLE"], str(self.oracle_src)):
            with self.subTest(source.split(":")[0]), patch.dict(os.environ, {"RCF_LIVE_ORACLE": source}):
                result = self.gates.run_oracle_check({"id": "oracle-write", "oracle": "default", "argv": writer})
                self.assertEqual(result["exit_code"], 0, result["stderr"])
                self.assertIn("git False", result["stdout"])
                self.assertEqual(self.copies(), [])
        clones = [p for p in (self.root / "home" / "radio-cps-factory" / "oracles").iterdir() if (p / ".git").is_dir()]
        self.assertEqual(len(clones), 1)
        for tree in (clones[0], self.oracle_src):
            self.assertTrue((tree / "width.txt").is_file())
            self.assertFalse((tree / "build.out").exists())
            status = subprocess.run(["git", "status", "--porcelain", "--ignored"], cwd=tree, capture_output=True, text=True)
            self.assertEqual(status.stdout, "")

    def test_the_copy_is_removed_after_success_failure_and_timeout(self):
        self.start(**{k: v for k, v in self.live_policy().items() if k in ("oracle", "oracle_fixtures", "oracle_checks")})
        for case, code in (("success", "pass"), ("failure", "raise SystemExit(3)"), ("timeout", "import time; time.sleep(30)")):
            with self.subTest(case):
                argv = [PY, "-c", "import sys; open(sys.argv[1] + '/width.txt').read()\n" + code, "{oracle}"]
                result = self.gates.run_oracle_check({"id": "oracle-" + case, "oracle": "default", "argv": argv,
                                                      "timeout_seconds": 2})
                self.assertEqual((result["exit_code"], result["timed_out"]),
                                 {"success": (0, False), "failure": (3, False), "timeout": (None, True)}[case], result["stderr"])
                self.assertEqual(self.copies(), [])


    def test_the_copy_is_removed_when_the_check_made_a_folder_read_only(self):
        self.start(**{k: v for k, v in self.live_policy().items() if k in ("oracle", "oracle_fixtures", "oracle_checks")})
        argv = [PY, "-c", "import os, sys; os.makedirs(sys.argv[1] + '/out/deep'); os.chmod(sys.argv[1] + '/out/deep', 0o500)\n"
                "os.chmod(sys.argv[1] + '/out', 0o500)", "{oracle}"]
        result = self.gates.run_oracle_check({"id": "oracle-ro", "oracle": "default", "argv": argv})
        self.assertEqual(result["exit_code"], 0, result["stderr"])
        self.assertEqual(self.copies(), [])

    def test_a_copy_that_stays_fails_the_check_without_its_path(self):
        self.start(**{k: v for k, v in self.live_policy().items() if k in ("oracle", "oracle_fixtures", "oracle_checks")})
        argv = [PY, "-c", "pass", "{oracle}"]
        self.addCleanup(lambda: [shutil.rmtree(p) for p in self.copies()])
        with patch.object(rcf, "remove_tree", return_value=False):
            result = self.gates.run_oracle_check({"id": "oracle-stays", "oracle": "default", "argv": argv})
        self.assertIsNone(result["exit_code"])
        self.assertIn("could not be removed", result["stderr"])
        self.assertNotIn(str(self.root), result["stderr"])

    def drop_object(self, spec):
        """Delete one loose object of the oracle source, as a damaged repository would lack it."""
        name = subprocess.run(["git", "rev-parse", spec], cwd=self.oracle_src, capture_output=True, text=True,
                              check=True).stdout.strip()
        (self.oracle_src / ".git" / "objects" / name[:2] / name[2:]).unlink()

    def test_a_copy_that_fails_is_removed_and_fails_the_check(self):
        (self.oracle_src / "tables").mkdir()
        (self.oracle_src / "tables" / "width.txt").write_text("8\n")
        subprocess.run(["git", "add", "tables"], cwd=self.oracle_src, check=True)
        subprocess.run(["git", "commit", "-qm", "tables"], cwd=self.oracle_src, check=True)
        self.start(**{k: v for k, v in self.live_policy().items() if k in ("oracle", "oracle_fixtures", "oracle_checks")})
        check = {"id": "oracle-damaged", "oracle": "default", "argv": [PY, "-c", "pass", "{oracle}"]}
        (self.oracle_src / "draft.txt").write_text("uncommitted\n")
        unreadable_head = lambda: (self.oracle_src / ".git" / "refs" / "heads" / "main").write_text("not a commit\n")
        for case, damage, source in (("missing file", lambda: self.drop_object("HEAD:width.txt"), self.oracle_src),
                                     ("missing folder", lambda: self.drop_object("HEAD:tables"), self.oracle_src / "tables"),
                                     ("unreadable HEAD", unreadable_head, self.oracle_src)):
            with self.subTest(case), patch.dict(os.environ, {"RCF_LIVE_ORACLE": str(source)}):
                damage()
                result = self.gates.run_oracle_check(check)
                self.assertIsNone(result["exit_code"])
                self.assertIn("Copying the oracle default", result["stderr"])
                self.assertNotIn(str(self.root), result["stderr"])
                self.assertEqual(self.copies(), [])

    def test_a_copy_that_stays_is_reported_when_the_check_does_not_return(self):
        self.start(**{k: v for k, v in self.live_policy().items() if k in ("oracle", "oracle_fixtures", "oracle_checks")})
        self.addCleanup(lambda: [shutil.rmtree(p) for p in self.copies()])
        stderr = io.StringIO()
        with patch.object(rcf, "remove_tree", return_value=False), patch.object(self.gates, "run", side_effect=ValueError("x")), \
                contextlib.redirect_stderr(stderr), self.assertRaises(ValueError):
            self.gates.run_oracle_check({"id": "oracle-raises", "oracle": "default", "argv": [PY, "-c", "pass", "{oracle}"]})
        self.assertIn("could not be removed", stderr.getvalue())
        self.assertNotIn(str(self.root), stderr.getvalue())

    def test_removing_a_copy_does_not_follow_its_links(self):
        outside = self.root / "outside"
        (outside / "inner").mkdir(parents=True)
        os.chmod(outside, 0o500)
        self.addCleanup(os.chmod, outside, 0o700)
        copy = self.root / "copy"
        copy.mkdir()
        (copy / "link").symlink_to(outside, target_is_directory=True)
        self.assertTrue(rcf.remove_tree(copy))
        self.assertTrue((outside / "inner").is_dir())
        self.assertEqual(outside.stat().st_mode & 0o777, 0o500)

    def test_the_copy_is_removed_when_archon_signals_the_gate(self):
        """A signal ends the gate without its finally blocks; the gate removes the copy before it dies."""
        self.start(**{k: v for k, v in self.live_policy().items() if k in ("oracle", "oracle_fixtures", "oracle_checks")})
        run = self.gates.run

        def signalled(check):
            self.assertEqual(len(self.copies()), 1)  # the check is running in its copy
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
            return run(check)
        with patch.object(self.gates, "run", signalled), patch.object(rcf.os, "kill", side_effect=SystemExit("died")) as kill:
            with self.assertRaisesRegex(SystemExit, "died"):
                self.gates.run_oracle_check({"id": "oracle-sig", "oracle": "default", "argv": [PY, "-c", "pass", "{oracle}"]})
        kill.assert_called_once_with(os.getpid(), signal.SIGTERM)
        self.assertEqual(self.copies(), [])

    def test_a_local_source_is_copied_as_its_tracked_files(self):
        """Every tracked file, also one marked export-ignore; a folder git ignores is copied as it is."""
        (self.oracle_src / "kept.txt").write_text("kept\n")
        (self.oracle_src / ".gitattributes").write_text("kept.txt export-ignore\n")
        (self.oracle_src / "draft.txt").write_text("untracked\n")
        subprocess.run(["git", "add", "kept.txt", ".gitattributes"], cwd=self.oracle_src, check=True)
        subprocess.run(["git", "commit", "-qm", "kept"], cwd=self.oracle_src, check=True)
        (self.oracle_src / "tables").mkdir()
        (self.oracle_src / "tables" / "width.txt").write_text("8\n")
        subprocess.run(["git", "add", "tables"], cwd=self.oracle_src, check=True)
        subprocess.run(["git", "commit", "-qm", "tables"], cwd=self.oracle_src, check=True)
        (self.oracle_src / "tables" / "draft.txt").write_text("untracked\n")
        (self.oracle_src / "staged.txt").write_text("staged\n")
        subprocess.run(["git", "add", "staged.txt"], cwd=self.oracle_src, check=True)
        ignored = self.oracle_src / "local-oracle"
        ignored.mkdir()
        (ignored / "width.txt").write_text("8\n")
        (self.oracle_src / ".git" / "info" / "exclude").write_text("local-oracle/\n")
        self.start(**{k: v for k, v in self.live_policy().items() if k in ("oracle", "oracle_fixtures", "oracle_checks")})
        lister = [PY, "-c", "import os, sys; print(sorted(os.listdir(sys.argv[1])))", "{oracle}"]
        for source, listed in ((self.oracle_src, [".gitattributes", "decode.py", "kept.txt", "tables", "width.txt"]),
                               (self.oracle_src / "tables", ["width.txt"]), (ignored, ["width.txt"])):
            with self.subTest(source.name), patch.dict(os.environ, {"RCF_LIVE_ORACLE": str(source)}):
                result = self.gates.run_oracle_check({"id": "oracle-list", "oracle": "default", "argv": lister})
                self.assertEqual(result["exit_code"], 0, result["stderr"])
                self.assertEqual(result["stdout"].strip(), str(listed))
        status = subprocess.run(["git", "status", "--porcelain"], cwd=self.oracle_src, capture_output=True, text=True)
        self.assertEqual(status.stdout, "A  staged.txt\n?? draft.txt\n?? tables/draft.txt\n")  # the source's own index is unchanged


class PreflightTests(Repo):
    """Preflight stops a run before any agent starts. Each rule is tested alone: the saved problem list names
    that rule and nothing else. The Archon CLI is a stand-in command, so no installed Archon is needed."""
    def preflight(self, version="Archon CLI v0.21.0", exit_code=0, **overrides):
        if overrides:
            self.write(".archon/radio-cps-factory.json", json.dumps(policy(**overrides)))
            self.git("commit", "-q", "--allow-empty", "-am", "policy")
            self.git("push", "-q", "origin", "HEAD:main")  # the policy counts as it is on the target branch
        cli = [PY, "-c", "import sys; print(%r); sys.exit(%d)" % (version, exit_code)]
        with patch.dict(os.environ, {"ARCHON_CLI_COMMAND": json.dumps(cli)}):
            return self.gates.preflight({})

    def problems(self, **kwargs):
        with self.assertRaisesRegex(ValueError, "^Preflight failed: "):
            self.preflight(**kwargs)
        saved = json.loads((self.gates.artifacts / "preflight.json").read_text())
        self.assertFalse(saved["ready"])
        return saved["problems"]

    def one_problem(self, start, **kwargs):
        found = self.problems(**kwargs)
        self.assertEqual(len(found), 1, found)
        self.assertTrue(found[0].startswith(start), found)

    def identity_file(self, **changes):
        path = self.keys / "identity.json"
        identity = json.loads(path.read_text())
        identity.update(changes)
        path.write_text(json.dumps({k: v for k, v in identity.items() if v is not None}))

    def test_old_git_fails_preflight(self):
        real = rcf.execute

        def fake(argv, *args, **kwargs):
            if argv[:2] == ["git", "--version"]:
                return {"exit_code": 0, "stdout": "git version 2.39.5\n", "stderr": ""}
            return real(argv, *args, **kwargs)
        with patch.object(rcf, "execute", fake):
            self.one_problem("git 2.40 or newer is required")
        with patch.object(rcf, "execute", lambda argv, *a, **k: {**real(argv, *a, **k), "stdout": "git version 2.40.0\n"}
                          if argv[:2] == ["git", "--version"] else real(argv, *a, **k)):
            self.assertEqual(self.preflight()["problems"], [])

    def test_spec_files_that_match_nothing_or_leave_the_repository_fail_preflight(self):
        self.one_problem("Specification: spec_files matches no tracked file", spec_files=["openspec/specs/*/spec.md"])
        (self.root / "outside.md").write_text("R1\n", encoding="utf-8")
        (self.repo / "openspec/specs/alpha").mkdir(parents=True)
        (self.repo / "openspec/specs/alpha/spec.md").symlink_to(self.root / "outside.md")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "linked spec")
        self.one_problem("Specification: spec_files matches openspec/specs/alpha/spec.md, which is not a file inside the repository",
                         spec_files=["openspec/specs/*/spec.md"])

    def test_clean_project_is_ready_and_init_needs_a_ready_preflight(self):
        result = self.preflight()
        self.assertEqual((result["ready"], result["problems"]), (True, []))
        self.assertEqual(result["identity_public"]["email"], "auto@localhost")
        self.assertEqual(result["policy_digest"], rcf.sha(result["policy"]))
        self.assertTrue(json.loads((self.gates.artifacts / "preflight.json").read_text())["ready"])
        with self.assertRaisesRegex(ValueError, "Preflight must pass"):
            self.gates.init({"preflight": {**result, "ready": False}})
        self.assertEqual(self.gates.init({"preflight": result})["order_id"], "run1")

    def test_archon_version_rule(self):
        self.assertEqual(self.problems(version="Archon CLI v0.20.2"), ["Archon 0.21.x is required"])
        self.assertEqual(self.problems(version="Archon CLI v0.21.0", exit_code=3), ["Archon 0.21.x is required"])
        self.assertEqual(self.problems(version="Archon CLI v0.22.0"), ["Archon 0.21.x is required"])
        self.assertTrue(self.preflight(version="Archon CLI v0.21.0")["ready"])

    def test_dirty_checkout(self):
        self.write("notes.txt", "left behind\n")  # untracked
        self.assertEqual(self.problems(), ["The run checkout has uncommitted changes"])
        (self.repo / "notes.txt").unlink()
        self.write("src/channels.py", "def width():\n    return 5\n")  # tracked
        self.assertEqual(self.problems(), ["The run checkout has uncommitted changes"])
        self.git("checkout", "--", "src/channels.py")
        self.assertTrue(self.preflight()["ready"])

    def test_every_problem_is_reported_at_once(self):
        self.write(".archon/radio-cps-factory.json", json.dumps(policy(required_tools=["rcf-no-such-tool"])))
        self.git("commit", "-qam", "policy")
        self.git("push", "-q", "origin", "HEAD:main")
        self.write("src/dirty.py", "X = 1\n")
        self.assertEqual(self.problems(version="Archon CLI v0.13.9"),
                         ["Archon 0.21.x is required", "The run checkout has uncommitted changes",
                          "Required tool missing: rcf-no-such-tool"])

    def test_preflight_marks_only_a_green_draft_ready_and_never_stops_on_gh(self):
        """Issues #169, #203: a draft that passes the ready rule leaves draft state; gh trouble never stops a run."""
        draft = {"number": 5, "url": "https://example.invalid/pull/5", "isDraft": True, "isCrossRepository": False,
                 "headRefName": "archon/task-rcf-deliver-5", "baseRefName": "main"}
        view = {**draft, "headRefOid": "a" * 40, "mergeable": "MERGEABLE", "mergeStateStatus": "DRAFT", "labels": [],
                "statusCheckRollup": [{"name": "unit", "status": "COMPLETED", "conclusion": "SUCCESS"}]}
        red = {**view, "statusCheckRollup": [{"name": "unit", "status": "COMPLETED", "conclusion": "FAILURE"}]}
        listed_ok = json.dumps([draft])
        for listed, seen, ready_exit, ready, waiting, errors in (
                (listed_ok, view, 0, ["https://example.invalid/pull/5"], 0, 0), (listed_ok, red, 0, [], 1, 0),
                ("not json", view, 0, [], 0, 1), (listed_ok, view, 1, [], 0, 1)):
            with self.subTest(listed=listed[:8], seen=seen["statusCheckRollup"][0]["conclusion"], ready_exit=ready_exit):
                calls, real = [], rcf.execute

                def fake(argv, *args, **kwargs):
                    if argv[0] != "gh":
                        return real(argv, *args, **kwargs)
                    calls.append(argv)
                    out, code = {"list": (listed, 0), "view": (json.dumps(seen), 0)}.get(argv[2], ("", 0))
                    return {"argv": argv, "exit_code": code, "stdout": out, "stderr": "denied" if code else "",
                            "timed_out": False}
                rcf.FORGE_MEMO.clear()
                forge = F.Forge(fake, fail={"pr.ready"} if ready_exit else ())
                with patch.object(rcf, "execute", forge):
                    result = self.preflight(publication="pull-request")
                self.assertTrue(result["ready"], result["problems"])
                self.assertEqual(result["ready_drafts"]["ready"], ready)
                self.assertEqual(len(result["ready_drafts"]["waiting"]), waiting)
                self.assertEqual(len(result["ready_drafts"]["errors"]), errors)
                self.assertIn(["gh", "auth", "status"], calls)
        self.assertIsNone(self.preflight(publication="push")["ready_drafts"])  # no PRs, no gh call

    def test_preflight_needs_no_radio_port(self):
        """Issue #63: a project with a radio runs orders that use none while no radio is attached."""
        radio = {"port_env": "RCF_TEST_PORT", "setup": "Connect it.", "lock_wait_seconds": 0,
                 "checks": [{"id": "radio-read", "argv": ["tool", "{port}"], "timeout_seconds": 60}]}
        with patch.dict(os.environ, {"RCF_TEST_PORT": "not-a-device"}):
            self.assertTrue(self.preflight(radio=radio, allow_device_access=False)["ready"])

    def test_invalid_or_missing_policy(self):
        self.write(".archon/radio-cps-factory.json", json.dumps({**policy(), "schema_version": 2}))
        self.git("commit", "-qam", "policy")
        self.git("push", "-q", "origin", "HEAD:main")
        self.assertTrue(any(p.startswith("Project policy: ") for p in self.problems()))
        self.git("rm", "-q", ".archon/radio-cps-factory.json")
        self.git("commit", "-qm", "no policy")
        self.git("push", "-q", "origin", "HEAD:main")
        self.assertIn("Project policy: Neither .archon/factory.json nor .archon/radio-cps-factory.json is on main", self.problems())

    def test_an_old_checkout_cannot_bring_older_rules(self):
        """Issue #85: a run that adopted an old branch got that branch's policy, without a newer entry of main."""
        self.write(".archon/radio-cps-factory.json", json.dumps(policy(protected_paths=["src/gate.py", "conformance/oracle/**", "src/new/**"])))
        self.git("commit", "-qam", "policy on main")
        self.git("push", "-q", "origin", "HEAD:main")
        self.git("switch", "-q", "-c", "old-run", "HEAD~1")  # cut before the policy change
        result = self.preflight()
        self.assertEqual(result["policy"]["protected_paths"], ["src/gate.py", "conformance/oracle/**", "src/new/**"])  # main's rules
        self.assertEqual(result["policy_source"]["checkout_differs"], ["protected_paths"])
        self.assertEqual(result["policy_source"]["ref"], "refs/remotes/origin/main")
        self.gates.init({"preflight": result})
        self.spec()
        self.assertIn("This run uses the project policy of main at " + result["policy_source"]["commit"][:12]
                      + "; the run checkout's copy differs in: protected_paths",
                      (self.gates.artifacts / "00-specification.md").read_text())  # the full specification

    def test_the_target_policy_must_be_readable(self):
        self.git("remote", "set-url", "origin", str(self.root / "gone.git"))
        found = self.problems()
        self.assertTrue(any(p.startswith("Project policy: Fetching main from origin failed") for p in found), found)
        self.git("remote", "remove", "origin")  # a project without that remote: its local target branch counts
        self.assertEqual(self.preflight()["policy_source"]["ref"], "refs/heads/main")

    def test_signing_identity_variable_and_file(self):
        with patch.dict(os.environ):
            del os.environ["FACTORY_SIGNING_CONFIG"]
            self.assertEqual(self.problems(), ["Signing identity: FACTORY_SIGNING_CONFIG is not set"])
        with patch.dict(os.environ, {"FACTORY_SIGNING_CONFIG": str(self.keys / "no-identity.json")}):
            self.one_problem("Signing identity: ")
        (self.keys / "identity.json").write_text("not json")
        self.one_problem("Signing identity: ")

    def test_signing_identity_fields_and_files(self):
        key = self.keys / "automation"
        os.chmod(key, 0o644)
        self.assertEqual(self.problems(), ["Signing identity: The automation key must have mode 0600"])
        os.chmod(key, 0o600)
        self.assertTrue(self.preflight()["ready"])
        for name in ("public_key", "allowed_signers"):
            original = json.loads((self.keys / "identity.json").read_text())[name]
            self.identity_file(**{name: str(self.root / "gone")})
            self.assertEqual(self.problems(), ["Signing identity: " + name + " is missing"])
            self.identity_file(**{name: original})
        self.identity_file(private_key=str(self.root / "gone"))
        self.one_problem("Signing identity: ")
        self.identity_file(private_key=str(key), email=None)
        self.one_problem("Signing identity: ")

    def test_allowed_signers_must_accept_the_automation_key(self):
        """Issue #24: the files exist, but a signature made with the key does not verify against the allowed signers."""
        other = self.root / "other"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(other)], check=True)
        allowed = self.keys / "allowed_signers"
        good = allowed.read_text()
        objects = self.git("count-objects", "-v")
        allowed.write_text("auto@localhost " + other.with_suffix(".pub").read_text())
        self.one_problem("Signing identity: allowed_signers does not accept the automation key")
        allowed.write_text("")
        self.one_problem("Signing identity: allowed_signers does not accept the automation key")
        allowed.write_text(good)
        self.identity_file(public_key=str(other.with_suffix(".pub")))
        self.one_problem("Signing identity: public_key does not belong to the automation key")
        self.identity_file(public_key=str(self.keys / "automation.pub"))
        self.assertTrue(self.preflight()["ready"])
        (self.keys / "automation").write_text("not a key\n")
        os.chmod(self.keys / "automation", 0o600)
        self.one_problem("Signing identity: The automation key cannot be read")
        self.assertEqual((self.git("count-objects", "-v"), self.git("status", "--porcelain")), (objects, ""))  # nothing left behind

    def test_device_isolation(self):
        with patch.object(rcf.platform, "system", return_value="Windows"):
            self.one_problem("No device isolation on this platform", allow_device_access=False)
            self.one_problem("No sandbox on this platform to hide the signing folder", allow_device_access=True)  # fails closed
        with patch.object(rcf.platform, "system", return_value="Linux"), patch.object(rcf.shutil, "which", return_value=None):
            self.one_problem("Device isolation on Linux needs bubblewrap", allow_device_access=False)

    def test_deny_list_variable(self):
        with patch.dict(os.environ):
            del os.environ["RCF_TEST_DENY"]
            self.assertEqual(self.problems(), ["Deny list environment variable is not set: RCF_TEST_DENY"])
        with patch.dict(os.environ, {"RCF_TEST_DENY": "  "}):
            self.assertEqual(self.problems(), ["Deny list environment variable is not set: RCF_TEST_DENY"])
        with patch.dict(os.environ, {"RCF_TEST_DENY": "InventedTool|OtherInventedTool"}):  # patterns instead of a file
            self.assertTrue(self.preflight()["ready"])

    def test_missing_deny_list_file(self):
        with patch.dict(os.environ, {"RCF_TEST_DENY": str(self.root / "moved" / "deny.txt")}):
            self.assertTrue(self.problems())
            self.assertEqual(self.problems(), ["Deny list environment variable RCF_TEST_DENY names a file that "
                                               "does not exist or cannot be read"])  # the variable, never its value

    def test_oracle_source(self):
        oracle = {"enabled": True, "source_env": "RCF_TEST_ORACLE"}
        prefix = "Oracle default variable RCF_TEST_ORACLE: "
        with patch.dict(os.environ):
            os.environ.pop("RCF_TEST_ORACLE", None)
            self.assertEqual(self.problems(oracle=oracle), [prefix + "not set"])
        with patch.dict(os.environ, {"RCF_TEST_ORACLE": str(self.root / "no-oracle")}):
            self.assertEqual(self.problems(oracle=oracle), [prefix + "not a directory"])
        with patch.dict(os.environ, {"RCF_TEST_ORACLE": "not a source"}):
            self.assertEqual(self.problems(oracle=oracle), [prefix + "neither a directory nor owner/repo[@ref] nor a git URL[@ref]"])
        (self.root / "oracle").mkdir()
        for source in (str(self.root / "oracle"), "someone/some-oracle@v1"):  # a repository reference is not fetched here
            with patch.dict(os.environ, {"RCF_TEST_ORACLE": source}):
                self.assertTrue(self.preflight(oracle=oracle)["ready"])

    def test_oracle_runner(self):
        oracles = [{"id": "fam", "runner_env": "RCF_TEST_RUNNER", "fixtures": [],
                    "checks": [{"id": "decode", "argv": ["{oracle_runner}"]}]}]
        for runner in (None, '["secret-decoder"'):
            with self.subTest(runner), patch.dict(os.environ):
                os.environ.pop("RCF_TEST_RUNNER", None)
                if runner:
                    os.environ["RCF_TEST_RUNNER"] = runner
                found = self.problems(oracle_checks=DROP, oracle_fixtures=DROP, oracles=oracles)
                self.assertEqual(len(found), 1, found)
                self.assertTrue(found[0].startswith("Oracle fam runner variable RCF_TEST_RUNNER "), found)
                self.assertNotIn("secret-decoder", found[0])
        with patch.dict(os.environ, {"RCF_TEST_RUNNER": PY + " {oracle}/tool.py"}):  # the oracle has no source
            self.assertEqual(self.problems(oracle_checks=DROP, oracle_fixtures=DROP, oracles=oracles),
                             ["Oracle fam runner variable RCF_TEST_RUNNER uses {oracle}, but the oracle has no source_env"])
        with patch.dict(os.environ, {"RCF_TEST_RUNNER": PY + " tool.py"}):
            self.assertTrue(self.preflight(oracle_checks=DROP, oracle_fixtures=DROP, oracles=oracles)["ready"])

    def with_gh(self, exit_code, **overrides):
        calls, real = [], rcf.execute

        def fake(argv, *args, **kwargs):
            if argv[0] == "gh":
                calls.append(argv)
                return {"argv": argv, "exit_code": exit_code, "stdout": "", "stderr": "", "timed_out": False}
            return real(argv, *args, **kwargs)
        self.forge = F.Forge(fake)
        with patch.object(rcf, "execute", self.forge):
            try:
                self.preflight(**overrides)
                found = []
            except ValueError:
                found = json.loads((self.gates.artifacts / "preflight.json").read_text())["problems"]
        return found, calls

    def test_gh_is_needed_only_for_pull_requests(self):
        found, calls = self.with_gh(1, publication="pull-request")
        self.assertEqual(found, ["gh is not logged in; publication pull-request needs it"])
        self.assertEqual(calls, [["gh", "auth", "status"]])
        found, calls = self.with_gh(0, publication="pull-request")  # logged in: it also lists stacked drafts (#169)
        self.assertEqual((found, calls[0], calls[1][:3], len(calls)), ([], ["gh", "auth", "status"], ["gh", "pr", "list"], 2))
        self.assertEqual(self.with_gh(1, publication="push"), ([], []))
        self.assertEqual(self.with_gh(1, publication="none"), ([], []))

    def test_the_account_of_the_typed_calls_is_recorded_and_must_be_the_tokens(self):
        """Issue #201. Without the token the account is recorded and nothing stops."""
        draft = {"number": 5, "url": F.pr_url(5), "isDraft": True, "isCrossRepository": False,
                 "headRefName": "archon/task-rcf-deliver-5", "baseRefName": "main"}
        real = rcf.execute

        def gh(argv, *args, **kwargs):
            if argv[0] != "gh":
                return real(argv, *args, **kwargs)
            out = F.LOGIN if argv[1] == "api" else json.dumps([draft]) if argv[1:3] == ["pr", "list"] else ""
            return {"argv": argv, "exit_code": 0, "stdout": out, "stderr": "", "timed_out": False}
        for token, login, ready in (("tok-invented", F.LOGIN, True), ("", "owner", True), ("tok-invented", "owner", False)):
            with self.subTest(token=token, login=login):
                rcf.FORGE_MEMO.clear()
                forge = F.Forge(gh, login=login)
                with patch.dict(os.environ, {"FACTORY_GH_TOKEN": token}), patch.object(rcf, "execute", forge), \
                        patch.object(rcf, "forge_remote_problem", return_value=(None, None)):
                    try:
                        self.preflight(publication="pull-request")
                    except ValueError:
                        pass
                saved = json.loads((self.gates.artifacts / "preflight.json").read_text())
                self.assertEqual(saved["ready"], ready, saved["problems"])
                self.assertEqual(saved["forge_actor"], login if ready else None)
                if not ready:
                    self.assertEqual(len(saved["problems"]), 1, saved["problems"])
                    self.assertIn("acts as owner", saved["problems"][0])
                    self.assertEqual((saved["ready_drafts"], forge.writes()), (None, []))

    def test_required_tools(self):
        self.assertEqual(self.problems(required_tools=["git", "rcf-no-such-tool"]), ["Required tool missing: rcf-no-such-tool"])
        self.assertTrue(self.preflight(required_tools=["git"])["ready"])

    def test_capacity(self):
        found = self.problems(min_free_gb=10 ** 9)
        self.assertEqual(len(found), 1, found)
        self.assertRegex(found[0], r"^Only \d+ GB disk free; at least 1000000000 GB needed$")
        self.assertEqual(self.problems(min_free_gb=0, max_worktrees=0),
                         ["1 worktrees exist; clean up with tools/rcf_sweep.py before starting more runs"])


class RunBranchTests(Repo):
    """Issue #446: Archon cuts archon/task-web-worker-<n> for a run started through the serve API. Init puts the
    checkout on the run's branch, which publish, the ready rule and the refresh know."""
    API = "archon/task-web-worker-1"
    RUN = rcf.RUN_BRANCH_PREFIX + "0a1b2c3d"

    def setUp(self):
        super().setUp()
        self.gates.order_id = "0a1b2c3d-0000-4000-8000-000000000000"
        self.git("switch", "-q", "-c", self.API, "main")

    def branch(self):
        return self.git("rev-parse", "--abbrev-ref", "HEAD")

    def init(self, prs=(), view=None, **data):
        pol = rcf.validate_policy(policy(**{"publication": "pull-request", **data.pop("policy", {})}))
        pre = {"ready": True, "policy": pol, "policy_digest": "d", "pack_digest": "p",
               "identity_public": self.gates.identity()}
        real = rcf.execute

        def fake(argv, *args, **kwargs):
            if argv[0] == "gh":
                return {"argv": argv, "exit_code": 0, "stdout": json.dumps(list(prs)), "stderr": "", "timed_out": False}
            return real(argv, *args, **kwargs)
        self.forge = F.Forge(fake, view=view)
        with patch.object(rcf, "execute", self.forge):
            return self.gates.init({"preflight": pre, **data})

    def published_with_a_commit(self):
        self.write("src/pr.py", "X = 1\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "feat: the PR's work")
        self.git("push", "-q", "origin", self.API)

    def test_an_api_run_moves_to_the_runs_branch_at_head(self):
        start = self.git("rev-parse", "HEAD")
        context = self.init()
        self.assertEqual((self.branch(), self.gates.head(), context["base_sha"]), (self.RUN, start, start))
        self.assertEqual(self.git("rev-parse", self.API), start)  # Archon removes the branch it cut, not the gate
        self.assertEqual(self.forge.calls, [])  # a branch that is not on the remote has no PR: the forge is not asked

    def test_target_ref_moves_only_the_runs_branch(self):
        start = self.git("rev-parse", "HEAD")
        self.git("switch", "-q", "-c", "archon/task-earlier")
        self.write("src/earlier.py", "X = 1\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "feat: earlier run's work")
        self.git("switch", "-q", self.API)
        self.init(target_ref="refs/heads/archon/task-earlier")
        self.assertEqual((self.branch(), self.gates.head()), (self.RUN, self.git("rev-parse", "archon/task-earlier")))
        self.assertEqual(self.git("rev-parse", self.API), start)

    def test_a_run_on_a_run_branch_stays_there(self):
        named = rcf.RUN_BRANCH_PREFIX + "1700000000009"
        self.git("switch", "-q", "-c", named)
        self.init()
        self.assertEqual((self.branch(), self.git("branch", "--list", self.RUN)), (named, ""))

    def test_a_run_on_the_branch_of_its_open_pr_stays_there(self):
        self.published_with_a_commit()
        context = self.init([StackTests.pr(12, self.API)], F.open_pr(12), policy={"stack": True})
        self.assertEqual((self.branch(), context["stack_parent"]["status"]), (self.API, "CONTINUES"))
        self.assertEqual(self.forge.of("pr.view")[0]["selector"]["head"], self.API)

    def test_a_published_branch_without_an_open_pr_is_left(self):
        self.published_with_a_commit()
        start = self.gates.head()  # not main: the run's branch is cut at HEAD
        self.init()
        self.assertEqual((self.branch(), self.gates.head()), (self.RUN, start))

    def test_a_taken_name_stops_the_run_before_any_agent(self):
        self.git("branch", self.RUN, "main")
        with self.assertRaisesRegex(ValueError, "branch " + self.RUN + " could not be created: .*already exists"):
            self.init()
        self.assertEqual((self.branch(), self.gates.state.value), (self.API, {}))

    def test_other_publications_keep_the_branch(self):
        for publication in ("none", "push"):
            with self.subTest(publication):
                self.gates.state = MemoryState()
                self.init(policy={"publication": publication})
                self.assertEqual(self.branch(), self.API)

    def test_a_remote_that_cannot_be_asked_is_not_a_no(self):
        """A network failure must not move a run off the branch of its open PR."""
        self.assertTrue(self.gates.on_remote("origin", "main"))
        self.assertFalse(self.gates.on_remote("origin", self.API))
        self.git("remote", "set-url", "origin", str(self.root / "gone.git"))
        with self.assertRaisesRegex(ValueError, "remote origin could not be asked for the branch main"):
            self.gates.on_remote("origin", "main")
        with self.assertRaisesRegex(ValueError, "could not be asked"):
            self.init()
        self.assertEqual(self.branch(), self.API)


class StackTests(Repo):
    """Init stacks a run on the newest open PR of the same workflow, and says why when it does not."""
    RUN = "archon/task-rcf-deliver-1700000000009"

    def published(self, stamp, base="main"):
        """A run branch of this workflow on the remote, one commit ahead of base."""
        name = "archon/task-rcf-deliver-" + str(stamp)
        self.git("switch", "-q", "-c", name, base)
        self.write("docs/" + str(stamp) + ".md", "work\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "work " + str(stamp))
        self.git("push", "-q", "origin", name)
        return name, self.git("rev-parse", "HEAD")

    def stack(self, prs, exit_code=0, branch=RUN, from_issue=False, **overrides):
        if self.git("rev-parse", "--abbrev-ref", "HEAD") != branch:
            known = self.git("branch", "--list", branch)
            self.git("switch", "-q", branch) if known else self.git("switch", "-q", "-c", branch, "main")
        calls, real = [], rcf.execute

        def fake(argv, *args, **kwargs):
            if argv[0] == "gh":
                calls.append(argv)
                return {"argv": argv, "exit_code": exit_code, "stdout": prs if isinstance(prs, str) else json.dumps(prs),
                        "stderr": "", "timed_out": False}
            return real(argv, *args, **kwargs)
        before = self.git("rev-parse", "HEAD")
        try:
            with patch.object(rcf, "execute", F.Forge(fake)):
                result = self.gates.stack_parent(rcf.validate_policy(policy(**{"publication": "pull-request", "stack": True, **overrides})),
                                                 from_issue)
        finally:
            self.moved = self.git("rev-parse", "HEAD") != before
        self.assertEqual(self.moved, result["status"] == "STACKED")  # the checkout moves only when it stacks
        return result, calls

    @staticmethod
    def pr(number, head, base="main", day=1, **extra):
        return {"number": number, "url": "https://example.invalid/pull/" + str(number), "headRefName": head,
                "baseRefName": base, "createdAt": "2026-01-%02dT00:00:00Z" % day, "isCrossRepository": False,
                "body": "Summary\n\nradio-cps-factory run `run-%d`. Commits are signed." % number, **extra}

    def test_stacks_on_an_open_pr_of_this_workflow(self):
        parent, sha = self.published(1700000000001)
        result, calls = self.stack([self.pr(7, parent)])
        self.assertEqual(calls[0][calls[0].index("--repo") + 1], "example.invalid/owner/project")
        self.assertEqual(result, {"status": "STACKED", "number": 7, "url": "https://example.invalid/pull/7", "branch": parent,
                                  "ref": "refs/remotes/origin/" + parent, "sha": sha})
        self.assertEqual(self.git("rev-parse", "HEAD"), sha)
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "HEAD"), self.RUN)  # still the run's own branch

    def test_takes_the_tip_of_a_chain(self):
        first, _ = self.published(1700000000001)
        second, second_sha = self.published(1700000000002, base=first)
        result, _ = self.stack([self.pr(2, second, base=first, day=3), self.pr(1, first, day=1)])
        self.assertEqual((result["status"], result["number"], result["sha"]), ("STACKED", 2, second_sha))
        self.assertEqual(self.git("rev-parse", "HEAD"), second_sha)

    def test_several_stacks_fail_closed(self):
        """Two independent stacks: the newest is not necessarily the parent this order needs."""
        first, _ = self.published(1700000000001)
        second, _ = self.published(1700000000002, base=first)
        other, _ = self.published(1700000000003)
        prs = [self.pr(1, first, day=1), self.pr(3, other, day=2), self.pr(2, second, base=first, day=3)]
        with self.assertRaises(ValueError) as caught:
            self.stack(prs)
        self.assertFalse(self.moved)
        message = str(caught.exception)
        self.assertIn("PR #2 (" + second + "), PR #3 (" + other + ")", message)
        self.assertNotIn("PR #1 ", message)  # inside a chain, not a tip
        self.assertIn("target_ref", message)

    def test_prs_that_are_not_a_parent_are_ignored(self):
        a, b = "archon/task-rcf-deliver-1700000000001", "archon/task-rcf-deliver-1700000000002"
        cases = {
            "no open PR": [],
            "another workflow": [self.pr(1, "archon/task-other-flow-1700000000001", body="Another workflow's PR"),
                                 self.pr(2, "feature/tone", body=None)],
            "a fork": [self.pr(1, a, isCrossRepository=True)],
            "a base that is not the target": [self.pr(1, a, base="release")],
            "a cycle": [self.pr(1, a, base=b), self.pr(2, b, base=a)],
            "not PR objects": ["text", 3],
        }
        for name, prs in cases.items():
            with self.subTest(name):
                result, _ = self.stack(prs)
                self.assertEqual(result, {"status": "NONE", "reason": "No open radio-cps-factory PR for main"})

    def test_a_run_on_an_open_prs_branch_continues_that_pr_and_never_stacks(self):
        """Issue #131: an adopted run on PR #5's branch stacked on another open PR and reset its checkout to it."""
        own, own_sha = self.published(1700000000005)
        other, _ = self.published(1700000000006)
        result, _ = self.stack([self.pr(5, own), self.pr(6, other, day=2)], branch=own)
        self.assertEqual(result, {"status": "CONTINUES", "number": 5, "url": "https://example.invalid/pull/5", "branch": "main"})
        self.assertEqual(self.git("rev-parse", "HEAD"), own_sha)

    def test_a_run_from_an_issue_never_stacks(self):
        """Issue #255: a run from an issue stacked on an unrelated open PR and its baseline failed on that branch."""
        parent, _ = self.published(1700000000001)
        result, _ = self.stack([self.pr(7, parent)], from_issue=True)
        self.assertEqual(result, {"status": "SKIPPED", "reason": "A run from an issue builds on the target branch"})
        result, _ = self.stack([self.pr(7, parent)])
        self.assertEqual(result["status"], "STACKED")  # a run from a message still stacks

    def test_init_passes_the_issue_to_the_stacking_rule(self):
        parent, sha = self.published(1700000000001)
        pol = rcf.validate_policy(policy(publication="pull-request", stack=True))
        prs = json.dumps([self.pr(7, parent)])
        real = rcf.execute

        def fake(argv, *args, **kwargs):
            if argv[0] == "gh":
                return {"argv": argv, "exit_code": 0, "stdout": prs, "stderr": "", "timed_out": False}
            return real(argv, *args, **kwargs)
        for issue, status in (("48", "SKIPPED"), ("", "STACKED")):
            with self.subTest(issue=issue):
                self.git("switch", "-q", "-C", self.RUN, "main")
                self.gates.state = MemoryState()
                pre = {"ready": True, "policy": pol, "policy_digest": "d", "pack_digest": "p",
                       "identity_public": self.gates.identity()}
                with patch.object(rcf, "execute", F.Forge(fake)):
                    context = self.gates.init({"preflight": pre, "issue": issue})
                self.assertEqual(context["stack_parent"]["status"], status)
                self.assertEqual(self.git("rev-parse", "HEAD") == sha, status == "STACKED")

    def test_a_run_from_an_issue_on_an_open_prs_branch_continues_that_pr(self):
        own, own_sha = self.published(1700000000005)
        other, _ = self.published(1700000000006)
        result, _ = self.stack([self.pr(5, own), self.pr(6, other, day=2)], branch=own, from_issue=True)
        self.assertEqual(result["status"], "CONTINUES")
        self.assertEqual(self.git("rev-parse", "HEAD"), own_sha)

    def test_a_run_on_a_stacked_prs_branch_builds_against_its_parent_branch(self):
        parent, parent_sha = self.published(1700000000001)
        child, child_sha = self.published(1700000000002, base=parent)
        other, _ = self.published(1700000000003)
        result, _ = self.stack([self.pr(1, parent), self.pr(2, child, base=parent, day=2), self.pr(3, other, day=3)],
                               branch=child)
        self.assertEqual(result, {"status": "CONTINUES", "number": 2, "url": "https://example.invalid/pull/2",
                                  "branch": parent, "ref": "refs/remotes/origin/" + parent, "sha": parent_sha})
        self.assertEqual(self.git("rev-parse", "HEAD"), child_sha)

    def test_stacks_on_a_pr_whose_branch_archon_named_after_its_run_id(self):
        """Archon names run branches after the run id; stacking does not depend on the name."""
        parent, sha = self.published(1700000000001)
        result, _ = self.stack([self.pr(7, parent)], branch="archon/task-rcf-deliver-3f2a9c1e-77b0-4d2e-9a1b-5c6d7e8f9a0b")
        self.assertEqual((result["status"], result["number"], result["sha"]), ("STACKED", 7, sha))

    def test_reasons_not_to_stack(self):
        parent, _ = self.published(1700000000001)
        prs = [self.pr(7, parent)]
        for overrides in ({"stack": False}, {"publication": "push"}, {"publication": "none"}):
            result, calls = self.stack(prs, **overrides)
            self.assertEqual((result, calls), ({"status": "SKIPPED", "reason": "Stacking needs publication pull-request"}, []))
        for listing, exit_code in ((prs, 1), ("not json", 0), ({"prs": prs}, 0)):
            result, _ = self.stack(listing, exit_code=exit_code)
            self.assertEqual(result, {"status": "SKIPPED", "reason": "Open PRs unavailable"})
        self.git("switch", "-q", self.RUN)
        self.git("commit", "-q", "--allow-empty", "-m", "local only")
        result, calls = self.stack(prs)
        self.assertEqual((result, calls), ({"status": "SKIPPED", "reason": "The run started from a branch with unpublished commits"}, []))

    def test_parent_branch_missing_on_the_remote_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "git fetch failed"):
            self.stack([self.pr(7, "archon/task-rcf-deliver-1700000000001")])
        self.assertFalse(self.moved)
