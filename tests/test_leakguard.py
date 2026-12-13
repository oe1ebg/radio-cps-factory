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

    def fact(self, value):
        return answer(facts=[{"subject": "block", "property": "meaning", "value": value, "confidence": "C"}])

    def test_answers_catch_lowercase_callsigns_volumes_paths_and_byte_runs(self):
        self.assertIn("callsign_any", self.withheld(self.fact("home xx1xyz")))
        self.assertIn("callsign_any", self.withheld(answer(note="call zz9abc/p now")))
        self.assertIn("volumes_path", self.withheld(answer(note="/Volumes/Stick/x")))
        self.assertIn("hex_bytes", self.withheld(self.fact(" ".join("0x%02x" % (i * 7 % 256) for i in range(16)))))
        self.assertIn("hex_bytes", self.withheld(self.fact(",".join("0X%02X" % (i * 7 % 256) for i in range(20)))))
        self.assertIn("decimal_bytes", self.withheld(self.fact(" ".join(str(i * 7 % 256) for i in range(24)))))
        self.assertIn("decimal_bytes", self.withheld(self.fact(", ".join(str(i * 13 % 200) for i in range(30)))))

    def test_answers_with_ordinary_text_still_pass(self):
        for text in ("see R10 and REQ-3, version 1.2.3", "uses i2c at 8 MHz", "enum 0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, "
                     "13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23", "bytes 0x10 0x20 0x30", "range 12 to 255, step 5",
                     "values 1 2 3 5 8 13 21", "ftx1 and utf8 fields", "volumes of 3 channels"):
            result = leakguard.filter_answers(QUESTIONS, [self.fact(text)], [])
            self.assertEqual(result["withheld"], [], text)

    def test_new_answer_detectors_stay_out_of_diffs_and_outbound_text(self):
        text = "x1y z9abc " + " ".join("0x%02x" % i for i in range(20)) + " /Volumes/data " + ", ".join(str(i * 7 % 256) for i in range(30))
        self.assertEqual(leakguard.scan_diff([("a.py", text, False)], []), [])
        self.assertEqual(leakguard.scan_outbound({"body": text}, []), [])

    def test_method_withholds(self):
        self.assertIn("method", self.withheld(answer(note="seen in a USB capture")))

    def test_paths_and_files_withhold(self):
        self.assertIn("path", self.withheld(answer(note="/Users/someone/x")))
        self.assertIn("data_file", self.withheld(answer(note="see read3.bin")))

    def test_windows_paths_need_a_drive_and_a_directory(self):
        """Issue #110: a regex class or an escape after a colon in source code is no Windows path."""
        for text in (r"C:\Users\someone\x", r"C:\\Users\\someone", r"see d:\Program Files\Tool\x"):
            self.assertEqual(leakguard.scan_text(text, [], ("path",)), ["path"], text)
        for text in (r"re.findall(r'contents:\s*write', text)", "'fix first:\\n  ' + bad",
                     r"r'^\s*-?\s*uses:\s*(.+?)\s*$'", r"'x:\n  \n'", r"C:\x"):
            self.assertEqual(leakguard.scan_text(text, [], ("path",)), [], text)

    def test_a_long_lowercase_path_is_no_base64(self):
        """Issue #141: an owner's answer that named a test file by its path was refused as base64."""
        text = ("Owner approves products/testkit/py/tests/integration/test_conformance_protocol.py and "
                "packages/toolkit-js/tests/integration/write.test.ts")
        self.assertEqual(leakguard.scan_text(text, [], leakguard.OUTBOUND_CODES), [])
        self.assertEqual(leakguard.scan_text("crates/somecrate/tests/integration/longername/x9", [], ("base64",)), [])
        self.assertEqual(leakguard.scan_text("U29tZSBiaW5hcnkgZGF0YSBlbmNvZGVkIGFzIGJhc2U2NA==", [], ("base64",)),
                         ["base64"])

    def test_a_commit_sha_is_no_base64(self):
        """Issue #112: a full git commit SHA passes; base64 and long hex runs are still caught."""
        sha = "1df81059fafb14d079321215ec78ec01d3772761"
        self.assertEqual(leakguard.scan_text("seed commit " + sha, [], leakguard.OUTBOUND_CODES), [])
        self.assertEqual(leakguard.scan_text("sha256 " + "ab" * 32, [], ("base64", "hex_run")), ["hex_run"])
        self.assertEqual(leakguard.scan_text("QmFzZTY0IHJ1bnMgYXJlIHN0aWxsIGNhdWdodCBoZXJl", [], ("base64",)), ["base64"])
        self.assertEqual(leakguard.scan_text(sha + "Zz", [], ("base64",)), ["base64"])  # one non-hex character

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
    def test_diff_scans_added_lines_only(self):
        old = b"keep vendortool in context\nold vendortool line\n"
        new = b"keep vendortool in context\nlet x = 1; // from VendorTool\n"
        added = leakguard.added_text(old, new)
        self.assertEqual(leakguard.scan_diff([("src/a.rs", added, False)], ["vendortool"]),
                         [{"file": "src/a.rs", "reasons": ["deny_term"]}])
        added = leakguard.added_text(old, new.replace(b"from VendorTool", b"ok"))
        self.assertEqual(leakguard.scan_diff([("src/a.rs", added, False)], ["vendortool"]), [])

    def test_diff_allows_hex_fixtures_in_code(self):
        changes = [("tests/f.rs", "const IMG: &str = \"" + "0A" * 40 + "\";", True)]
        self.assertEqual(leakguard.scan_diff(changes, []), [])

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
        changes = [("package.json", '  "packageManager": "pnpm@12.15.0"', True),
                   ("pnpm-lock.yaml", "  inventedpkg@5.1.0:", True)]
        self.assertEqual(leakguard.scan_diff(changes, []), [])  # the diff scan withheld both files in a live run
        changes[1] = ("pnpm-lock.yaml", "  jane@mailbox.org:", True)
        self.assertEqual(leakguard.scan_diff(changes, []), [{"file": "pnpm-lock.yaml", "reasons": ["email"]}])
        for address in ("jane@mailbox.org", "ops@123mail.com", "a@mail.co.uk", "b@xn--bcher-kva.example-shop.de",
                        "c@xn--mnchen-3ya.xn--p1ai"):
            found = leakguard.scan_outbound({"body": "contact " + address}, [])
            self.assertEqual(found, [{"field": "body", "reasons": ["email"]}], address)

    def test_requirement_ids_are_not_callsigns(self):
        self.assertEqual(leakguard.scan_outbound({"body": "Implements R10, R22 and REQ-3 for FT3185 and FTX1"}, []), [])


class LeakAllowTests(unittest.TestCase):
    CODES = leakguard.OUTBOUND_CODES

    def test_an_allowed_token_passes_in_outbound_text(self):
        self.assertEqual(leakguard.scan_text("Use T3ST here", [], self.CODES), ["callsign"])
        self.assertEqual(leakguard.scan_text("Use T3ST here", [], self.CODES, ["T3ST"]), [])
        self.assertEqual(leakguard.scan_outbound({"body": "Use T3ST here"}, [], ["T3ST"]), [])

    def test_another_callsign_next_to_it_still_fails(self):
        self.assertEqual(leakguard.scan_text("T3ST and Q9XYZ", [], self.CODES, ["T3ST"]), ["callsign"])
        self.assertEqual(leakguard.scan_text("T3ST and T3STA", [], self.CODES, ["T3ST"]), ["callsign"])

    def test_other_detectors_and_deny_terms_still_apply(self):
        self.assertEqual(leakguard.scan_text("T3ST /Users/x/a", [], self.CODES, ["T3ST"]), ["path"])
        self.assertEqual(leakguard.scan_text("T3ST", ["T3ST"], self.CODES, ["T3ST"]), ["deny_term"])

    def test_the_callsign_match_is_case_sensitive_and_callsign_any_is_not(self):
        self.assertEqual(leakguard.scan_text("t3st", [], ("callsign_any",), ["T3ST"]), [])
        self.assertEqual(leakguard.scan_text("t3st q9xyz", [], ("callsign_any",), ["T3ST"]), ["callsign_any"])
        self.assertEqual(leakguard.scan_text("T3ST", [], ("callsign",), ["t3st"]), ["callsign"])

    def test_oracle_answers_do_not_honour_the_list(self):
        answer = {"question_id": QUESTIONS[0]["id"], "status": "answered", "facts": ["Use T3ST here"],
                  "fixture_ids": [], "note": ""}
        self.assertTrue(leakguard.filter_answers(QUESTIONS, [answer], [])["withheld"])


class LeakAllowLiteralTests(unittest.TestCase):
    """Policy leak_allow_literals: exact strings that the scans mask, also when they hold a deny term."""
    TERMS = ["SecretVendor"]
    URL = "git.example.org/SecretVendor/kit"

    def test_an_allowed_literal_passes_and_the_term_elsewhere_is_still_found(self):
        line = 'kit = { git = "https://' + self.URL + '" }'
        self.assertEqual(leakguard.scan_text(line, self.TERMS, leakguard.DIFF_CODES), ["deny_term"])
        self.assertEqual(leakguard.scan_text(line, self.TERMS, leakguard.DIFF_CODES, literals=[self.URL]), [])
        self.assertEqual(leakguard.scan_text(line + " # SecretVendor", self.TERMS, leakguard.DIFF_CODES,
                                             literals=[self.URL]), ["deny_term"])
        self.assertEqual(leakguard.scan_text("git.example.org/SecretVendor/other", self.TERMS, leakguard.DIFF_CODES,
                                             literals=[self.URL]), ["deny_term"])

    def test_the_match_is_exact_and_case_sensitive(self):
        self.assertEqual(leakguard.scan_text(self.URL.lower(), self.TERMS, ("deny_term",), literals=[self.URL]),
                         ["deny_term"])

    def test_diffs_names_bytes_outbound_and_finding_lines_honour_the_literals(self):
        added = "source = \"git+https://" + self.URL + "#abc\"\n"
        changes = [("Cargo.lock", added, False), ("vendor/" + self.URL + ".txt", "x", True),
                   ("blob.bin", b"\0" + self.URL.encode() + b"\0", False)]
        self.assertEqual(len(leakguard.scan_diff(changes, self.TERMS)), 3)
        self.assertEqual(leakguard.scan_diff(changes, self.TERMS, literals=[self.URL]), [])
        self.assertEqual(leakguard.scan_outbound({"body": "Pins " + self.URL}, self.TERMS, literals=[self.URL]), [])
        self.assertEqual(leakguard.finding_lines(b"", added.encode(), self.TERMS, literals=[self.URL]), [])
        self.assertTrue(leakguard.finding_lines(b"", added.encode(), self.TERMS))

    def test_oracle_answers_do_not_honour_the_literals(self):
        answer = {"question_id": QUESTIONS[0]["id"], "status": "answered", "facts": ["See " + self.URL],
                  "fixture_ids": [], "note": ""}
        self.assertTrue(leakguard.filter_answers(QUESTIONS, [answer], self.TERMS)["withheld"])


class DenyListTests(unittest.TestCase):
    def test_reads_files_and_requires_variables(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "deny.txt"
            path.write_text("# comment\nSecretTool\n\n", encoding="utf-8")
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


class OutboundAllowlistTests(unittest.TestCase):
    """The outbound allowlist builds text only from fixed templates and allowlisted values. All names are invented."""
    ID = __import__("re").compile(r"OB-\d{4}")
    # Every kind of text that must never leave as a value: free text, a vendor name, a screen title, a field label,
    # an evidence path, raw evidence, a long number.
    REFUSED = ("the operator presses read", "Zentrolix", "Fetch Data From Radio", "Squelch Lvl", "ui/screens/x.png",
               "ab" * 30, 1234567, "OB-0001 and more", "", None, 1.5, True, {"id": "OB-0001"})

    def template(self):
        return leakguard.Template("Run {count}: {code} {ids}", {
            "count": leakguard.count(), "code": leakguard.code(("C", "E", "?")),
            "ids": leakguard.ident(self.ID, many=True, empty="-")})

    def withheld(self, parts, codes, **scan):
        with self.assertRaises(leakguard.Withheld) as caught:
            leakguard.compose(parts, **scan)
        self.assertEqual(caught.exception.codes, codes)
        return str(caught.exception)

    def test_each_slot_kind_admits_its_values(self):
        template = self.template()
        self.assertEqual(leakguard.build(template, {"count": 0, "code": "?", "ids": []}), "Run 0: ? -")
        self.assertEqual(leakguard.build(template, {"count": leakguard.COUNT_MAX, "code": "C",
                                                    "ids": ["OB-0001", "OB-0002"]}), "Run 999999: C OB-0001, OB-0002")
        two = leakguard.compose([(template, {"count": 1, "code": "E", "ids": ("OB-0003",)}),
                                 (leakguard.Template("Fixed words."), {})])
        self.assertEqual(two, "Run 1: E OB-0003\nFixed words.")
        self.assertEqual(leakguard.build(leakguard.Template("{n}", {"n": leakguard.count(empty="-")}), {"n": None}), "-")

    def test_a_value_outside_the_allowlist_withholds_in_every_field(self):
        good = {"count": 1, "code": "C", "ids": ["OB-0001"]}
        for name in good:
            for value in self.REFUSED:
                if name == "ids" and value in ("", None):
                    continue  # the empty rendering of the list
                for given in (value, [value]) if name == "ids" else (value,):
                    with self.subTest(field=name, value=repr(given)):
                        message = self.withheld([(self.template(), {**good, name: given})], ("allow_value",))
                        self.assertEqual(message, "Withheld by the outbound allowlist: allow_value")  # no value

    def test_counts_bounds_and_lists_are_bounded(self):
        good = {"count": 1, "code": "C", "ids": ["OB-0001"]}
        for name, value in (("count", -1), ("count", leakguard.COUNT_MAX + 1), ("count", False),
                            ("ids", ["OB-0001"] * (leakguard.LIST_MAX + 1)), ("ids", "OB-0001")):
            with self.subTest(name=name, value=repr(value)[:20]):
                self.withheld([(self.template(), {**good, name: value})], ("allow_value",))

    def test_missing_or_extra_keys_and_a_non_template_withhold(self):
        template = self.template()
        self.withheld([(template, {"count": 1, "code": "C"})], ("allow_slot",))
        self.withheld([(template, {"count": 1, "code": "C", "ids": [], "note": "Zentrolix"})], ("allow_slot",))
        self.withheld([("Run {count}", {"count": 1})], ("allow_template",))
        self.withheld([(template, {"count": "x", "code": "C", "ids": []}), ("free text", {})],
                      ("allow_template", "allow_value"))

    def test_a_template_whose_fields_are_not_its_slots_cannot_be_made(self):
        for text, slots in (("{a}", {}), ("x", {"a": leakguard.count()}), ("{a} {a}", {"a": leakguard.count()}),
                            ("{a!r}", {"a": leakguard.count()}), ("{a:>9}", {"a": leakguard.count()}),
                            ("{a.b}", {"a.b": leakguard.count()}), ("{{literal}}", {})):
            with self.subTest(text), self.assertRaises(ValueError):
                leakguard.Template(text, slots)
        with self.assertRaises(ValueError):
            leakguard.Slot("text")

    def test_the_deny_list_scan_checks_the_built_text(self):
        literal = leakguard.Template("The Zentrolix result")
        self.assertEqual(leakguard.build(literal, {}), "The Zentrolix result")
        self.withheld([(literal, {})], ("deny_term",), terms=["zentrolix"])
        self.withheld([(leakguard.Template("See /home/someone/x"), {})], ("path",))
        self.assertEqual(leakguard.build(literal, {}, terms=["zentrolix"], literals=["Zentrolix"]), "The Zentrolix result")


if __name__ == "__main__":
    unittest.main()
