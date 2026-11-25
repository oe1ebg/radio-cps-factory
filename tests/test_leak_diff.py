"""Issue #70: the leak scan of a round covers every changed file by its real name, and no withheld file is committed.

Each case goes through the real checkpoint on a temporary repository. The deny term is the invented name
SecretVendorTool from the fixture deny list.
"""
import json
import os
import subprocess
import unittest
from unittest.mock import patch

import test_rcf
from test_rcf import rcf

leakguard = rcf.leakguard


def codes(leaks):
    """Findings without the line numbers and the local copy the gate adds, which other tests check."""
    return [{"file": x["file"], "reasons": x["reasons"]} for x in leaks]
TERM = "SecretVendorTool"
CLEAN = "def width():\n    return 8\n"


class LeakDiffTests(test_rcf.Repo):
    def write_bytes(self, name, content):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    def checkpoint(self, files):
        """One round in which the implementer writes `files` (name: text or bytes). Returns the stored findings."""
        self.approved()
        self.gates.round_start({})
        for name, content in files.items():
            self.write_bytes(name, content if isinstance(content, bytes) else content.encode("utf-8"))
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        saved = json.loads((self.gates.artifacts / "rounds/1/checkpoint.json").read_text())
        self.assertEqual(point["leaks"], len(saved["leaks"]))
        self.assertFalse(point["qa"] and saved["leaks"])
        return codes(saved["leaks"])

    def head_names(self):
        out = subprocess.run(["git", "ls-tree", "-r", "-z", "--name-only", "HEAD"], cwd=self.repo, check=True,
                             capture_output=True).stdout
        return [os.fsdecode(name) for name in out.split(b"\0") if name]

    def assert_term_not_in_head(self):
        """The term is in no file content and in no file name of HEAD, binary files and -diff paths included."""
        found = subprocess.run(["git", "grep", "-a", "-i", "-l", TERM, "HEAD"], cwd=self.repo, capture_output=True, text=True)
        self.assertEqual((found.returncode, found.stdout), (1, ""))
        self.assertEqual([n for n in self.head_names() if TERM.lower() in n.lower()], [])
        self.assertEqual(self.git("status", "--porcelain"), "")  # and nothing of it is left in the checkout

    def test_added_line_that_starts_with_two_plus_signs_is_scanned(self):
        leaks = self.checkpoint({"src/notes.txt": "table\n++ " + TERM + " layout\n"})
        self.assertEqual(leaks, [{"file": "src/notes.txt", "reasons": ["deny_term"]}])
        self.assert_term_not_in_head()

    def test_deny_term_in_a_file_with_a_nul_byte_withholds_the_file(self):
        leaks = self.checkpoint({"src/table.py": b"T = '\0" + TERM.encode() + b"'\n", "src/channels.py": CLEAN,
                                 "src/wide.txt": ("from " + TERM).encode("utf-16"),
                                 "src/image.img": b"\0\1 /home/someone/radio \2"})
        self.assertEqual(leaks, [{"file": "src/image.img", "reasons": ["path"]},
                                 {"file": "src/table.py", "reasons": ["deny_term"]},
                                 {"file": "src/wide.txt", "reasons": ["deny_term"]}])
        self.assert_term_not_in_head()
        self.assertNotIn("src/table.py", self.head_names())
        self.assertIn("return 8", self.git("show", "HEAD:src/channels.py"))  # the clean file of the round is committed

    def test_clean_binary_file_is_committed(self):
        content = bytes(range(256)) * 64 + b"name@host.org ~/x C:\\"  # no email and no short path form in bytes
        leaks = self.checkpoint({"tests/data/image.bin": content, "src/channels.py": CLEAN})
        self.assertEqual(leaks, [])
        head = subprocess.run(["git", "cat-file", "blob", "HEAD:tests/data/image.bin"], cwd=self.repo, check=True,
                              capture_output=True).stdout
        self.assertEqual(head, content)

    def test_new_file_below_a_directory_named_like_a_home_path_is_committed(self):
        leaks = self.checkpoint({"src/home/notes.py": CLEAN, "tests/tmp/a.py": CLEAN})
        self.assertEqual(leaks, [])
        self.assertIn("src/home/notes.py", self.head_names())
        self.assertIn("tests/tmp/a.py", self.head_names())

    def test_nested_repository_is_withheld_as_unscannable(self):
        self.approved()
        self.gates.round_start({})
        (self.repo / "src/vendored").mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo / "src/vendored", check=True)
        self.write("src/vendored/a.py", CLEAN)
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        saved = json.loads((self.gates.artifacts / "rounds/1/checkpoint.json").read_text())
        self.assertEqual(codes(saved["leaks"]), [{"file": "src/vendored", "reasons": ["unscannable"]}])
        self.assertFalse((self.repo / "src/vendored").exists())
        self.assertEqual([n for n in self.head_names() if n.startswith("src/vendored")], [])

    def test_path_with_the_no_diff_attribute_is_scanned(self):
        leaks = self.checkpoint({".gitattributes": "*.tbl -diff\nsrc/all.txt binary\n",
                                 "src/map.tbl": "from " + TERM + "\n", "src/all.txt": "from " + TERM + "\n",
                                 "src/clean.tbl": "width 8\n"})
        self.assertEqual(leaks, [{"file": "src/all.txt", "reasons": ["deny_term"]},
                                 {"file": "src/map.tbl", "reasons": ["deny_term"]}])
        self.assert_term_not_in_head()
        self.assertIn("src/clean.tbl", self.head_names())  # a -diff path with clean text is not withheld

    def test_deny_term_in_a_file_name_withholds_the_file(self):
        name = "src/" + TERM.lower() + "_map.py"
        leaks = self.checkpoint({name: CLEAN})
        self.assertEqual(leaks, [{"file": name, "reasons": ["deny_term"]}])
        self.assert_term_not_in_head()

    def test_file_names_with_special_characters_are_restored_by_their_real_name(self):
        names = ["src/chan nels.py", "src/kanäle.py", 'src/a"b.py', "src/a\tb.py", "src/a*b.py", "src/[ab].py"]
        files = {name: "# values from " + TERM + "\n" for name in names}
        leaks = self.checkpoint({**files, "src/a.py": CLEAN, "src/b.py": CLEAN, "src/clean file.py": CLEAN})
        self.assertEqual(leaks, [{"file": name, "reasons": ["deny_term"]} for name in sorted(names)])
        self.assert_term_not_in_head()
        for name in names:
            self.assertNotIn(name, self.head_names())
            self.assertFalse((self.repo / name).exists(), name)
        for name in ("src/a.py", "src/b.py", "src/clean file.py"):  # a glob character in a withheld name restores no other file
            self.assertIn(name, self.head_names())

    def test_changed_tracked_file_with_a_space_in_its_name_goes_back_to_head(self):
        self.write("src/chan nels.py", "def width():\n    return 4\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "fixture file")
        leaks = self.checkpoint({"src/chan nels.py": "# values from " + TERM + "\n"})
        self.assertEqual(leaks, [{"file": "src/chan nels.py", "reasons": ["deny_term"]}])
        self.assert_term_not_in_head()
        self.assertIn("return 4", self.git("show", "HEAD:src/chan nels.py"))

    def test_next_round_does_not_become_ready_with_the_withheld_file(self):
        """The issue's last case: the file stayed in the checkout, and git add -A committed it."""
        self.checkpoint({"src/chan nels.py": "# values from " + TERM + "\n"})
        self.gates.verdict({"start": {"allowed": True}})
        brief = json.loads(self.gates.round_start({})["brief"])
        self.assertEqual(codes(brief["previous"]["leaks"]), [{"file": "src/chan nels.py", "reasons": ["deny_term"]}])
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.assert_term_not_in_head()

    def test_a_withheld_file_that_cannot_be_restored_stops_the_checkpoint(self):
        self.approved()
        self.gates.round_start({})
        self.write("src/channels.py", "# values from " + TERM + "\n")
        head = self.git("rev-parse", "HEAD")
        with patch.object(self.gates, "restore", lambda name: None):
            with self.assertRaisesRegex(ValueError, "could not restore") as caught:
                self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.assertNotIn(TERM, str(caught.exception))
        self.assertEqual(self.git("rev-parse", "HEAD"), head)

    def test_symbolic_link_target_is_scanned(self):
        self.approved()
        self.gates.round_start({})
        os.symlink(TERM + "/data.py", self.repo / "src/link.py")
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.assertEqual(point["leaks"], 1)
        self.assertNotIn("src/link.py", self.head_names())

    def test_binary_files_in_an_open_merge(self):
        """The target's clean binary file stays in the merge; a binary file with a deny term is withheld."""
        self.approved()
        self.git("switch", "-q", "main")
        self.write("src/channels.py", "def width():\n    return 6\n")
        self.write_bytes("docs/logo.png", b"\x89PNG\0\0target")
        self.git("add", "-A")
        self.git("commit", "-qm", "upstream change")
        self.git("push", "-q", "origin", "main")
        self.git("switch", "-q", "rcf-deliver-1")
        self.write("src/channels.py", CLEAN)
        self.git("commit", "-qam", "local work")
        self.gates.round_start({})
        self.write("src/channels.py", CLEAN)  # resolves the conflict
        self.write_bytes("docs/own.png", b"\x89PNG\0\0" + TERM.encode())
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        saved = json.loads((self.gates.artifacts / "rounds/1/checkpoint.json").read_text())
        self.assertEqual(codes(saved["leaks"]), [{"file": "docs/own.png", "reasons": ["deny_term"]}], point)
        self.assertEqual(len(self.git("log", "-1", "--format=%P").split()), 2)
        self.assertIn("docs/logo.png", self.head_names())
        self.assert_term_not_in_head()

    def test_short_deny_term_stops_the_gate(self):
        self.approved()
        self.gates.round_start({})
        self.write("src/channels.py", CLEAN)
        head = self.git("rev-parse", "HEAD")
        (self.root / "deny.txt").write_text(TERM + "\nK5\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "too short") as caught:
            self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.assertNotIn("K5", str(caught.exception))
        self.assertEqual(self.git("rev-parse", "HEAD"), head)


class ScanTests(unittest.TestCase):
    def test_added_text_is_what_the_old_content_does_not_have(self):
        old = b"keep vendortool\nsame\nsame\n"
        self.assertEqual(leakguard.added_text(old, b"same\nkeep vendortool\nsame\n"), "")  # moved, not added
        self.assertEqual(leakguard.added_text(old, old + b"same\n+++ b/x\r\n"), "same\n+++ b/x")
        self.assertEqual(leakguard.added_text(b"old", b"a\0b"), b"a\0b")  # a NUL byte: the whole content, as bytes

    def test_only_a_new_name_is_scanned(self):
        name = "docs/vendortool notes.md"
        self.assertEqual(leakguard.scan_diff([(name, "ok", True)], ["vendortool"]), [{"file": name, "reasons": ["deny_term"]}])
        self.assertEqual(leakguard.scan_diff([(name, "ok", False)], ["vendortool"]), [])
        for clean in ("src/home/notes.py", "tests/tmp/a.py", "jane@mailbox.org.txt"):  # a name gets no other detector
            self.assertEqual(leakguard.scan_diff([(clean, "ok", True)], ["vendortool"]), [])

    def test_bytes_are_scanned_for_deny_terms_and_paths_only(self):
        scan = lambda content: leakguard.scan_diff([("a.img", content, False)], ["vendortool"])
        self.assertEqual(scan(b"\0jane@mailbox.org ~/x C:\\ " + bytes(range(256))), [])
        self.assertEqual(scan(b"\0 VendorTool /tmp/x"), [{"file": "a.img", "reasons": ["deny_term", "path"]}])
        self.assertEqual(scan("VendorTool".encode("utf-16")), [{"file": "a.img", "reasons": ["deny_term"]}])

    def test_exempt_name_is_not_scanned(self):
        changes = [("tests/data/a.img", None, True), ("src/a.img", None, True)]
        self.assertEqual(leakguard.scan_diff(changes, [], ["tests/data/*"]), [{"file": "src/a.img", "reasons": ["unscannable"]}])

    def test_deny_term_shorter_than_three_characters_is_an_error(self):
        self.assertEqual(leakguard.deny_terms(extra=["abc"]), ["abc"])
        for value in ("K5", "LongEnough|K5", "LongEnough\nx"):
            with patch.dict(os.environ, {"TEST_DENY": value}):
                with self.assertRaisesRegex(ValueError, "too short") as caught:
                    leakguard.deny_terms(["TEST_DENY"])
            self.assertNotIn("K5", str(caught.exception))
        with self.assertRaisesRegex(ValueError, "too short"):
            leakguard.deny_terms(extra=["ab"])


if __name__ == "__main__":
    unittest.main()


class FindingLinesTests(unittest.TestCase):
    def test_line_numbers_of_added_lines_with_findings_never_text(self):
        old = b"keep /tmp/old\nplain\n"
        new = b"keep /tmp/old\nplain\nbase = '/tmp/x'\nok\nmail jane@mailbox.org\n"
        found = leakguard.finding_lines(old, new, [])
        self.assertEqual(found, [{"line": 3, "reasons": ["path"]}, {"line": 5, "reasons": ["email"]}])
        self.assertNotIn("/tmp", json.dumps(found))

    def test_binary_content_has_no_lines_and_the_list_is_capped(self):
        self.assertEqual(leakguard.finding_lines(b"", b"/tmp/\0", []), [])
        self.assertEqual(len(leakguard.finding_lines(b"", b"/tmp/a\n" * 80, [])), 50)

