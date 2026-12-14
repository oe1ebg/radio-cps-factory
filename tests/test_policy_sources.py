"""The project policy from its two possible sources: the descriptor and its profile, or the old policy file."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".shared"))
import rcf  # noqa: E402
import test_rcf as base  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
CHECKS = [{"id": "unit", "argv": ["tools/ci.sh"], "timeout_seconds": 60}]


def reader(**files):
    """A policy reader over file contents; keys are the file names with `_` for `/` and `.` removed."""
    table = {rcf.DESCRIPTOR_FILE: files.get("descriptor"), rcf.POLICY_FILE: files.get("old")}
    return lambda name: table.get(name)


def descriptor(**keys):
    return json.dumps({"schema_version": 1, "profile": "product", "checks": CHECKS, "qa_allowed_executables": ["python3"], **keys})


class MergeTests(unittest.TestCase):
    def test_the_descriptor_wins_and_the_profile_fills_the_rest(self):
        policy, source = rcf.load_policy(reader(descriptor=descriptor(max_rounds=2)))
        profile = json.loads((ROOT / "profiles" / "product" / "rcf.json").read_text())
        self.assertEqual(policy["max_rounds"], 2)
        self.assertEqual(policy["min_free_gb"], profile["min_free_gb"])
        self.assertNotIn("profile", policy)
        self.assertEqual(source["profile"], "product")
        self.assertEqual(source["policy_digest"], rcf.sha(policy))
        self.assertEqual(source["profile_digest"], rcf.sha(profile))

    def test_the_descriptor_file_is_always_protected(self):
        policy, _ = rcf.load_policy(reader(descriptor=descriptor()))
        self.assertTrue(rcf.matches(rcf.DESCRIPTOR_FILE, policy["protected_paths"]))
        policy, _ = rcf.load_policy(reader(descriptor=descriptor(protected_paths=["docs/**"])))
        self.assertEqual(policy["protected_paths"], ["docs/**", rcf.DESCRIPTOR_FILE])
        policy, _ = rcf.load_policy(reader(descriptor=descriptor(protected_paths=[".archon/**"])))
        self.assertEqual(policy["protected_paths"], [".archon/**"])

    def test_the_merged_policy_validates(self):
        policy, _ = rcf.load_policy(reader(descriptor=descriptor()))
        self.assertEqual(rcf.validate_policy(policy)["checks"], CHECKS)

    def test_only_the_old_file_works_as_before(self):
        text = json.dumps({"schema_version": 1, "checks": CHECKS})
        policy, source = rcf.load_policy(reader(old=text))
        self.assertEqual(policy, json.loads(text))
        self.assertEqual(source, {"file": rcf.POLICY_FILE, "policy_digest": rcf.sha(policy)})

    def refused(self, code, **files):
        with self.assertRaises(rcf.PolicyRefused) as caught:
            rcf.load_policy(reader(**files))
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def test_both_files_or_none_are_refused(self):
        self.refused("policy_two_sources", old="{}", descriptor=descriptor())
        message = str(self.refused("policy_missing"))
        self.assertIn(rcf.DESCRIPTOR_FILE, message)
        self.assertIn(rcf.POLICY_FILE, message)

    def test_unknown_profile_key_or_version_is_refused(self):
        self.refused("profile_unknown", descriptor=json.dumps({"schema_version": 1, "profile": "nonesuch"}))
        self.refused("profile_unknown", descriptor=json.dumps({"schema_version": 1}))
        self.refused("descriptor_invalid", descriptor=descriptor(no_such_key=1))
        self.refused("descriptor_invalid", descriptor=json.dumps({"schema_version": 2, "profile": "product"}))
        self.refused("descriptor_invalid", descriptor="[]")
        self.refused("descriptor_invalid", descriptor=descriptor(oracles=5))
        self.refused("descriptor_invalid", descriptor="not json")

    def test_a_software_factory_profile_does_not_run_on_rcf(self):
        error = self.refused("profile_unknown", descriptor=json.dumps({"schema_version": 1, "profile": "site"}))
        self.assertIn("Software Factory", str(error))

    def test_a_software_factory_descriptor_takes_its_own_keys(self):
        text = json.dumps({"schema_version": 1, "profile": "service", "land_gate": "shadow", "validate_command": "tools/ci.sh"})
        found, profile = rcf.read_descriptor(text, "sf")
        self.assertEqual((found["land_gate"], profile["land_gate"]), ("shadow", "policy"))
        for bad in ({"checks": CHECKS}, {"land_gate": "always"}):
            with self.assertRaises(rcf.PolicyRefused) as caught:
                rcf.read_descriptor(json.dumps({"schema_version": 1, "profile": "service", **bad}), "sf")
            self.assertEqual(caught.exception.code, "descriptor_invalid")

    def test_the_short_name_is_a_key_of_both_families(self):
        found, _ = rcf.read_descriptor(json.dumps({"schema_version": 1, "profile": "site", "short_name": "web2"}), "sf")
        self.assertEqual(found["short_name"], "web2")
        policy, _ = rcf.load_policy(reader(descriptor=descriptor(short_name="acme")))
        self.assertEqual(rcf.validate_policy(policy)["short_name"], "acme")
        for bad in ("", "Acme", "ac-me", "a" * 25, 7, None):
            with self.subTest(value=bad):
                with self.assertRaises(rcf.PolicyRefused) as caught:
                    rcf.read_descriptor(json.dumps({"schema_version": 1, "profile": "site", "short_name": bad}), "sf")
                self.assertEqual(caught.exception.code, "descriptor_invalid")
                self.assertIn("short_name must be", str(caught.exception))
                policy, _ = rcf.load_policy(reader(descriptor=descriptor(short_name=bad)))
                with self.assertRaisesRegex(ValueError, "short_name must be"):
                    rcf.validate_policy(policy)

    def test_every_profile_of_the_pack_passes_its_own_leak_filter(self):
        for kind in rcf.SF_PROFILES:
            rcf.read_descriptor(json.dumps({"schema_version": 1, "profile": kind}), "sf")
        for kind in rcf.RCF_PROFILES:
            rcf.read_descriptor(descriptor().replace('"product"', '"' + kind + '"'), "rcf")


class ValueTests(unittest.TestCase):
    def problems(self, **keys):
        with self.assertRaises(rcf.PolicyRefused) as caught:
            rcf.read_descriptor(descriptor(**keys), "rcf")
        self.assertEqual(caught.exception.code, "descriptor_invalid")
        return str(caught.exception)

    def test_a_path_a_repository_or_a_url_is_refused_with_the_key_path_only(self):
        for value in ("/abs/dir", "../up", "a/../b", "https://x.example/y", "git@host.example:o/r.git", "o/r@main",
                      "host.example/o/r", "C:\\dir", "\\\\share\\x"):
            with self.subTest(value=value):
                message = self.problems(spec_file=value)
                self.assertIn("spec_file is ", message)
                self.assertNotIn(value, message)

    def test_a_spec_files_glob_outside_the_project_is_refused(self):
        for value in ("/abs/*.md", "../up/*.md"):
            with self.subTest(value=value):
                message = self.problems(spec_files=["openspec/specs/*/spec.md", value])
                self.assertIn("spec_files.1 is a path outside the project", message)
                self.assertNotIn(value, message)

    def test_a_nested_value_and_a_key_are_checked(self):
        self.assertIn("analyze.notes_path is a path", self.problems(analyze={"notes_path": "/etc/x"}))
        self.assertIn("(key)", self.problems(analyze={"../x": 1}))

    def test_seed_sources_are_names_alone(self):
        self.assertIn("seed_sources.0", self.problems(seed_sources=["o/r"]))
        rcf.read_descriptor(descriptor(seed_sources=["other"]), "rcf")

    def test_repository_relative_paths_and_globs_pass(self):
        rcf.read_descriptor(descriptor(protected_paths=["tools/ci.sh", ".archon/**", "docs/**"]), "rcf")


class LeakTests(unittest.TestCase):
    def test_a_deny_term_stops_the_run_with_reason_codes_only(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"RCF_TEST_DENY": "Quiet-Vendor"}):
            text = descriptor(deny_list_env=["RCF_TEST_DENY"], spec_file="Quiet-Vendor.md")
            with self.assertRaises(rcf.PolicyRefused) as caught:
                rcf.read_descriptor(text, "rcf")
            self.assertEqual((caught.exception.code, caught.exception.reasons), ("descriptor_leak", ["deny_term"]))
            self.assertNotIn("Quiet-Vendor", str(caught.exception))

    def test_a_deny_term_in_a_spec_files_glob_stops_the_run(self):
        with patch.dict(os.environ, {"RCF_TEST_DENY": "Quiet-Vendor"}):
            text = descriptor(deny_list_env=["RCF_TEST_DENY"], spec_files=["Quiet-Vendor/*.md"])
            with self.assertRaises(rcf.PolicyRefused) as caught:
                rcf.read_descriptor(text, "rcf")
            self.assertEqual((caught.exception.code, caught.exception.reasons), ("descriptor_leak", ["deny_term"]))
            self.assertNotIn("Quiet-Vendor", str(caught.exception))

    def test_a_leaky_key_name_stops_before_the_key_check(self):
        with patch.dict(os.environ, {"RCF_TEST_DENY": "Quiet-Vendor"}):
            text = descriptor(deny_list_env=["RCF_TEST_DENY"], **{"Quiet-Vendor": 1})
            with self.assertRaises(rcf.PolicyRefused) as caught:
                rcf.read_descriptor(text, "rcf")
            self.assertEqual(caught.exception.code, "descriptor_leak")
            self.assertNotIn("Quiet-Vendor", str(caught.exception))

    def test_an_unreadable_deny_variable_fails_closed(self):
        os.environ.pop("RCF_TEST_UNSET", None)
        with self.assertRaises(rcf.PolicyRefused) as caught:
            rcf.read_descriptor(descriptor(deny_list_env=["RCF_TEST_UNSET"]), "rcf")
        self.assertEqual(caught.exception.code, "descriptor_unscannable")


class SourceTests(base.Repo):
    """The gates read the descriptor from the target branch, bind evidence to the merged digest, and stop on two sources."""
    def setUp(self):
        super().setUp()
        pack = self.root / "pack"
        shutil.copytree(ROOT / "profiles", pack / "profiles")
        shutil.copytree(ROOT / "rcf-deliver", pack / "rcf-deliver")
        self.pack = pack
        patcher = patch.dict(os.environ, {"PACK_DIR": str(pack)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.profile("product", publication="push", stack=False, min_free_gb=0, max_rounds=3,
                     allow_device_access=not base.ISOLATED)

    def profile(self, kind, **keys):
        path = self.pack / "profiles" / kind / "rcf.json"
        path.write_text(json.dumps({"schema_version": 1, **keys}), encoding="utf-8")

    def publish(self, **files):
        for name, text in files.items():
            if text is None:
                self.git("rm", "-q", "--ignore-unmatch", name)
            else:
                self.write(name, text)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "policy")
        self.git("push", "-q", "origin", "HEAD:main")

    def preflight(self):
        cli = [base.PY, "-c", "import sys; print('Archon CLI v0.19.0')"]
        with patch.dict(os.environ, {"ARCHON_CLI_COMMAND": json.dumps(cli)}):
            return self.gates.preflight({})

    def move_to_descriptor(self, **keys):
        old = json.loads((self.repo / rcf.POLICY_FILE).read_text())
        body = {k: v for k, v in old.items() if k in ("oracle_fixtures", "safety_paths", "safety_requirements",
                                                      "deny_list_env", "protected_paths")}
        body["checks"] = [{**c, "argv": [os.path.basename(c["argv"][0]), *c["argv"][1:]]} for c in old["checks"]]
        body["oracle_checks"] = [{**c, "argv": [os.path.basename(c["argv"][0]), *c["argv"][1:]]} for c in old["oracle_checks"]]
        body["qa_allowed_executables"] = [os.path.basename(base.PY)]
        self.publish(**{rcf.POLICY_FILE: None, rcf.DESCRIPTOR_FILE: json.dumps(
            {"schema_version": 1, "profile": "product", **body, **keys})})

    def test_a_descriptor_run_records_both_digests_and_the_merged_policy(self):
        self.move_to_descriptor(protected_paths=["src/gate.py", "conformance/oracle/**"])
        result = self.preflight()
        source = result["policy_source"]
        self.assertTrue(result["ready"], result["problems"])
        self.assertEqual(source["file"], rcf.DESCRIPTOR_FILE)
        self.assertEqual(result["policy_digest"], source["policy_digest"])
        self.assertEqual(result["policy"]["max_rounds"], 3)  # from the profile
        self.assertIn(rcf.DESCRIPTOR_FILE, result["policy"]["protected_paths"])
        self.assertEqual(json.loads((self.gates.artifacts / "policy.json").read_text()), result["policy"])

    def test_a_changed_profile_changes_the_digest_that_evidence_binds_to(self):
        self.move_to_descriptor()
        before = self.preflight()
        self.profile("product", publication="push", stack=False, min_free_gb=0, max_rounds=2,
                     allow_device_access=not base.ISOLATED)
        after = self.preflight()
        self.assertNotEqual(before["policy_digest"], after["policy_digest"])
        self.assertNotEqual(before["policy_source"]["profile_digest"], after["policy_source"]["profile_digest"])
        self.assertEqual(before["policy_source"]["descriptor_digest"], after["policy_source"]["descriptor_digest"])

    def test_the_descriptor_on_the_target_branch_counts(self):
        self.move_to_descriptor(max_rounds=3)
        self.git("switch", "-q", "-c", "old-run", "HEAD~1")
        self.write(rcf.DESCRIPTOR_FILE, descriptor(max_rounds=1))  # the checkout's own copy
        self.git("rm", "-q", "--cached", "-r", ".", "--ignore-unmatch")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "local")
        result = self.preflight()
        self.assertEqual(result["policy"]["max_rounds"], 3)
        self.assertIn("max_rounds", result["policy_source"]["checkout_differs"])

    def test_two_sources_stop_the_run(self):
        self.publish(**{rcf.DESCRIPTOR_FILE: descriptor()})
        with self.assertRaisesRegex(ValueError, "^Preflight failed: "):
            self.preflight()
        problems = json.loads((self.gates.artifacts / "preflight.json").read_text())["problems"]
        self.assertTrue(any("policy_two_sources" in p for p in problems), problems)

    def test_a_leaky_descriptor_stops_the_run_and_the_saved_report_holds_no_value(self):
        self.move_to_descriptor(spec_file="SecretVendorTool.md")
        with self.assertRaises(ValueError):
            self.preflight()
        saved = (self.gates.artifacts / "preflight.json").read_text()
        self.assertIn("descriptor_leak", saved)
        self.assertNotIn("SecretVendorTool", saved)


if __name__ == "__main__":
    unittest.main()
