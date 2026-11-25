"""The leak filter fails closed: one hit withholds the whole answer, and findings never echo the content."""
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

MODULE = Path(__file__).resolve().parents[1] / ".shared/leakguard.py"
spec = importlib.util.spec_from_file_location("leakguard", MODULE)
leakguard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(leakguard)

QUESTIONS = [{"id": "Q1", "question": "Width of the squelch field?"}, {"id": "Q2", "question": "Tone table order?"}]


def answer(**overrides):
    base = {"question_id": "Q1", "status": "ANSWERED", "note": "",
            "facts": [{"subject": "squelch level", "property": "length", "value": "4 bits", "confidence": "C"}],
            "fixture_ids": []}
    base.update(overrides)
    return base


class FilterTests(unittest.TestCase):
    def test_clean_answer_passes(self):
        result = leakguard.filter_answers(QUESTIONS, [answer()], ["vendortool"])
        self.assertEqual(len(result["answers"]), 1)
        self.assertEqual(result["withheld"], [])
        self.assertEqual(result["unanswered"], ["Q2"])

    def withheld(self, item, terms=("vendortool",), fixtures=None):
        result = leakguard.filter_answers(QUESTIONS, [item], list(terms), fixtures)
        self.assertEqual(result["answers"], [], "answer should have been withheld")
        self.assertEqual(len(result["withheld"]), 1)
        return result["withheld"][0]["reasons"]

    def test_deny_term_anywhere_withholds(self):
        self.assertIn("deny_term", self.withheld(answer(note="as shown by VendorTool 3")))

    def test_raw_dump_withholds(self):
        fact = {"subject": "block", "property": "meaning", "value": "00 1A 2B 3C 4D 5E 6F 70 81 92 A3 B4 C5 D6 E7 F8 09 1A 2B 3C 4D 5E 6F 70 81", "confidence": "C"}
        self.assertIn("hex_dump", self.withheld(answer(facts=[fact])))

    def test_personal_data_withholds(self):
        fact = {"subject": "channel name", "property": "default", "value": "XX1XYZ home", "confidence": "C"}
        self.assertIn("callsign", self.withheld(answer(facts=[fact])))
        fact = {"subject": "radio id", "property": "default", "value": "2321234", "confidence": "C"}
        self.assertIn("long_number", self.withheld(answer(facts=[fact])))

    def test_method_withholds(self):
        self.assertIn("method", self.withheld(answer(note="seen in a USB capture")))

    def test_paths_and_files_withhold(self):
        self.assertIn("path", self.withheld(answer(note="/Users/someone/x")))
        self.assertIn("data_file", self.withheld(answer(note="see read3.bin")))

    def test_shape_violations_withhold(self):
        self.assertIn("shape", self.withheld(answer(extra="x")))
        self.assertIn("note_length", self.withheld(answer(note="x" * 201)))
        self.assertIn("unknown_fixture", self.withheld(answer(fixture_ids=["F9"]), fixtures={"F1"}))
        self.assertIn("unknown_question", self.withheld(answer(question_id="Q7")))

    def test_findings_never_contain_content(self):
        reasons = self.withheld(answer(note="VendorTool secret"))
        self.assertNotIn("VendorTool", json.dumps(reasons))

    def test_duplicate_answer_is_withheld(self):
        result = leakguard.filter_answers(QUESTIONS, [answer(), answer()], [])
        self.assertEqual(len(result["answers"]), 1)
        self.assertEqual(result["withheld"][0]["reasons"], ["duplicate"])

    def test_numbers_with_decimal_point_pass(self):
        fact = {"subject": "step", "property": "scale", "value": "0.0000125 MHz per unit", "confidence": "E"}
        self.assertEqual(len(leakguard.filter_answers(QUESTIONS, [answer(facts=[fact])], [])["answers"]), 1)


class OutboundTests(unittest.TestCase):
    DIFF = "\n".join(["diff --git a/src/a.rs b/src/a.rs", "--- a/src/a.rs", "+++ b/src/a.rs", "@@ -1 +1,2 @@",
                      " keep vendortool in context", "+let x = 1; // from VendorTool", "-old vendortool line"])

    def test_diff_scans_added_lines_only(self):
        findings = leakguard.scan_diff(self.DIFF, ["vendortool"])
        self.assertEqual(findings, [{"file": "src/a.rs", "reasons": ["deny_term"]}])
        self.assertEqual(leakguard.scan_diff(self.DIFF.replace("from VendorTool", "ok"), ["vendortool"]), [])

    def test_diff_allows_hex_fixtures_in_code(self):
        diff = "+++ b/tests/f.rs\n+const IMG: &str = \"" + "0A" * 40 + "\";"
        self.assertEqual(leakguard.scan_diff(diff, []), [])

    def test_pr_text_is_strict(self):
        found = leakguard.scan_outbound({"title": "feat(core): add squelch", "body": "dump " + "ab" * 30}, [])
        self.assertEqual([x["field"] for x in found], ["body"])
        self.assertIn("hex_run", found[0]["reasons"])

    def test_email_at_a_reserved_domain_passes_and_a_real_one_withholds(self):
        for address in ("t@example.invalid", "ci@example.com", "a@build.test", "x@sub.example.org", "u@localhost.localhost"):
            self.assertEqual(leakguard.scan_outbound({"body": "git config user.email " + address}, []), [], address)
        for address in ("jane@mailbox.org", "ci@example.community", "x@testing.net", "a@invalid.co"):
            found = leakguard.scan_outbound({"body": "contact " + address}, [])
            self.assertEqual(found, [{"field": "body", "reasons": ["email"]}], address)
        mixed = leakguard.scan_outbound({"body": "t@example.invalid and jane@mailbox.org"}, [])
        self.assertEqual(mixed, [{"field": "body", "reasons": ["email"]}])

    def test_package_versions_are_not_email_addresses(self):
        """A JavaScript workspace's manifest and lockfile write name@version; the filter withheld them every round."""
        for text in ('"packageManager": "pnpm@12.15.0"', "/inventedpkg@5.1.0:", "npx tool-x@0.13.1 build",
                     "inventedlib@1.2.3-rc.1", "inventedlib@1.2.3-rc.beta", "pkg@10.0.0-alpha.0+build.7"):
            self.assertEqual(leakguard.scan_outbound({"body": text}, []), [], text)
        diff = ("diff --git a/package.json b/package.json\n--- a/package.json\n+++ b/package.json\n@@ -0,0 +1 @@\n"
                '+  "packageManager": "pnpm@12.15.0"\n'
                "diff --git a/pnpm-lock.yaml b/pnpm-lock.yaml\n--- a/pnpm-lock.yaml\n+++ b/pnpm-lock.yaml\n@@ -0,0 +1 @@\n"
                "+  inventedpkg@5.1.0:\n")
        self.assertEqual(leakguard.scan_diff(diff, []), [])  # the diff scan withheld both files in a live run
        self.assertEqual(leakguard.scan_diff(diff.replace("inventedpkg@5.1.0", "jane@mailbox.org"), []),
                         [{"file": "pnpm-lock.yaml", "reasons": ["email"]}])
        for address in ("jane@mailbox.org", "ops@123mail.com", "a@mail.co.uk", "b@xn--bcher-kva.example-shop.de",
                        "c@xn--mnchen-3ya.xn--p1ai"):
            found = leakguard.scan_outbound({"body": "contact " + address}, [])
            self.assertEqual(found, [{"field": "body", "reasons": ["email"]}], address)

    def test_requirement_ids_are_not_callsigns(self):
        self.assertEqual(leakguard.scan_outbound({"body": "Implements R10, R22 and REQ-3 for FT3185 and FTX1"}, []), [])


class DenyListTests(unittest.TestCase):
    def test_reads_files_and_requires_variables(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "deny.txt"
            path.write_text("# comment\nSecretTool\nab\n", encoding="utf-8")
            with patch.dict(os.environ, {"TEST_DENY": str(path)}):
                self.assertEqual(leakguard.deny_terms(["TEST_DENY"]), ["SecretTool"])
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(ValueError):
                    leakguard.deny_terms(["TEST_DENY"])

    def test_value_that_looks_like_a_path_must_be_a_readable_file(self):
        """Issue #40: the path of a missing file is not a pattern."""
        with tempfile.TemporaryDirectory() as tmp:
            for value in (str(Path(tmp) / "moved" / "deny.txt"), "~/rcf-no-such-dir/deny.txt", "./rcf-no-such-deny.txt",
                          ".rcf-no-such-deny", "lists/rcf-no-such-deny.txt", "InventedTool|lists/rcf-no-such-deny.txt"):
                with self.subTest(value=value), patch.dict(os.environ, {"TEST_DENY": value}):
                    with self.assertRaises(ValueError) as caught:
                        leakguard.deny_terms(["TEST_DENY"])
                    self.assertIn("TEST_DENY", str(caught.exception))
                    self.assertNotIn(value, str(caught.exception))
                    self.assertNotIn("deny.txt", str(caught.exception))
            with patch.dict(os.environ, {"TEST_DENY": tmp}):  # a directory is not a file
                with self.assertRaisesRegex(ValueError, "TEST_DENY"):
                    leakguard.deny_terms(["TEST_DENY"])
            path = Path(tmp) / "deny.txt"
            path.write_bytes(b"\xff\xfe not text\n")
            with patch.dict(os.environ, {"TEST_DENY": str(path)}):
                with self.assertRaisesRegex(ValueError, "TEST_DENY"):
                    leakguard.deny_terms(["TEST_DENY"])
            path.write_text("SecretTool\n", encoding="utf-8")
            path.chmod(0)
            if not os.access(path, os.R_OK):  # root reads every file
                with patch.dict(os.environ, {"TEST_DENY": str(path)}):
                    with self.assertRaisesRegex(ValueError, "TEST_DENY"):
                        leakguard.deny_terms(["TEST_DENY"])
            path.chmod(0o600)

    def test_file_named_without_a_separator_is_still_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "deny-list").write_text("SecretTool\n", encoding="utf-8")
            before = os.getcwd()
            os.chdir(tmp)
            try:
                with patch.dict(os.environ, {"TEST_DENY": "deny-list"}):
                    self.assertEqual(leakguard.deny_terms(["TEST_DENY"]), ["SecretTool"])
            finally:
                os.chdir(before)

    def test_inline_patterns_separated_by_bar_or_newline(self):
        with patch.dict(os.environ, {"TEST_DENY": "Alpha[- ]?Tool|beta\ngamma(\n"}):
            terms = leakguard.deny_terms(["TEST_DENY"])
        self.assertEqual(leakguard.scan_text("made with alpha tool", terms, ("deny_term",)), ["deny_term"])
        self.assertEqual(leakguard.scan_text("BETA", terms, ("deny_term",)), ["deny_term"])
        self.assertEqual(leakguard.scan_text("gamma(", terms, ("deny_term",)), ["deny_term"])
        self.assertEqual(leakguard.scan_text("nothing here", terms, ("deny_term",)), [])


if __name__ == "__main__":
    unittest.main()
