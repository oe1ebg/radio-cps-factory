"""rcf_labels creates the "everywhere" palette labels, recolours the other palette labels where they exist, never
touches a label outside the palette, writes nothing under --check and --dry-run, and fails clearly when gh fails.
The gh command is a stub on PATH: it answers `label list` from a file and logs every call."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "rcf_labels.py"
PALETTE = json.loads((ROOT / "tools" / "labels.json").read_text(encoding="utf-8"))

BY_NAME = {p["name"]: p for p in PALETTE}
# The pack labels. .shared/intake.py does not exist on this branch yet; when it does, compare with its LABELS.
PACK_LABELS = {"factory:triage", "factory:deliver", "factory:bench", "factory:analyze", "factory:conflict"}

STUB = r"""
import os, sys
from pathlib import Path
home = Path(os.environ["GH_STUB_HOME"])
args = sys.argv[1:]
with open(home / "calls.log", "a", encoding="utf-8") as log:
    log.write("\t".join(args) + "\n")
if (home / "fail").exists():
    sys.stderr.write("HTTP 403: no access\n")
    sys.exit(1)
if args[:2] == ["label", "list"]:
    sys.stdout.write((home / "labels.json").read_text(encoding="utf-8"))
elif args[:2] == ["label", "create"]:
    pass
else:
    sys.exit(2)
"""


class LabelsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="rcf-labels-")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        (self.home / "stub.py").write_text(STUB, encoding="utf-8")
        (bin_dir / "gh").write_text('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, self.home / "stub.py"))
        (bin_dir / "gh").chmod(0o755)
        self.env = {**os.environ, "GH_STUB_HOME": str(self.home),
                    "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"]}
        self.have([])

    def have(self, labels):
        (self.home / "labels.json").write_text(json.dumps(labels), encoding="utf-8")

    def exact(self, names=None):
        """Existing labels that already match the palette."""
        names = None if names is None else set(names)
        return [{"name": p["name"], "color": p["color"].lower(), "description": p["description"]}
                for p in PALETTE if names is None or p["name"] in names]

    def run_tool(self, *args):
        return subprocess.run([sys.executable, str(TOOL), "owner/repo", *args], env=self.env,
                              capture_output=True, text=True, encoding="utf-8")

    def calls(self):
        path = self.home / "calls.log"
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        return [line.split("\t") for line in lines]

    def writes(self):
        return [call for call in self.calls() if call[:2] == ["label", "create"]]

    def everywhere(self):
        return [p for p in PALETTE if p["everywhere"]]

    def test_empty_repository_gets_every_everywhere_label(self):
        done = self.run_tool()
        self.assertEqual(done.returncode, 0, done.stderr)
        names = [call[2] for call in self.writes()]
        self.assertEqual(sorted(names), sorted(p["name"] for p in self.everywhere()))
        sample = next(call for call in self.writes() if call[2] == "factory:triage")
        self.assertEqual(sample[3:], ["-R", "owner/repo", "--color", BY_NAME["factory:triage"]["color"],
                                      "--description", BY_NAME["factory:triage"]["description"], "--force"])
        self.assertIn("%d created, 0 recoloured" % len(self.everywhere()), done.stdout)
        self.assertEqual(len(done.stdout.strip().splitlines()), len(self.everywhere()) + 1)

    def test_some_labels_exist(self):
        self.have([
            {"name": "factory:triage", "color": "000000", "description": "old"},    # recolour
            {"name": "bug", "color": "d73a4a", "description": "Something isn't working"},  # recolour, not everywhere
            {"name": "factory:deliver", "color": BY_NAME["factory:deliver"]["color"].lower(),
             "description": BY_NAME["factory:deliver"]["description"]},              # matches
            {"name": "my-own-label", "color": "123456", "description": ""},          # outside the palette
        ])
        done = self.run_tool()
        self.assertEqual(done.returncode, 0, done.stderr)
        names = [call[2] for call in self.writes()]
        self.assertIn("factory:triage", names)
        self.assertIn("bug", names)
        self.assertNotIn("factory:deliver", names)
        self.assertNotIn("my-own-label", names)
        self.assertNotIn("rust", names)  # not everywhere and absent: not created
        self.assertEqual([c for c in self.calls() if c[:2] not in (["label", "list"], ["label", "create"])], [])
        self.assertIn("%d created, 2 recoloured" % (len(self.everywhere()) - 2), done.stdout)

    def test_all_labels_match(self):
        self.have(self.exact())
        done = self.run_tool()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.writes(), [])
        self.assertIn("0 created, 0 recoloured, %d unchanged, 0 absent" % len(PALETTE), done.stdout)

    def test_case_of_names_and_colours_is_ignored(self):
        triage = BY_NAME["factory:triage"]
        self.have([{"name": "Factory:Triage", "color": triage["color"].lower(), "description": triage["description"]}])
        self.run_tool()
        self.assertNotIn("factory:triage", [call[2].lower() for call in self.writes()])

    def test_description_drift_is_recoloured(self):
        self.have([{"name": "factory:triage", "color": BY_NAME["factory:triage"]["color"], "description": None}])
        self.run_tool()
        self.assertIn("factory:triage", [call[2] for call in self.writes()])

    def test_check_passes_without_drift(self):
        self.have(self.exact(p["name"] for p in self.everywhere()))
        done = self.run_tool("--check")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.writes(), [])

    def test_check_reports_missing_label(self):
        self.have(self.exact(p["name"] for p in self.everywhere() if p["name"] != "factory:conflict"))
        done = self.run_tool("--check")
        self.assertEqual(done.returncode, 1)
        self.assertIn("drift: create factory:conflict", done.stdout)
        self.assertEqual(self.writes(), [])

    def test_check_reports_wrong_colour_and_description(self):
        labels = self.exact(p["name"] for p in self.everywhere())
        labels.append({"name": "bug", "color": "ffffff", "description": "Something isn't working"})
        labels[0]["description"] = "changed"
        self.have(labels)
        done = self.run_tool("--check")
        self.assertEqual(done.returncode, 1)
        self.assertIn("drift: recolour bug", done.stdout)
        self.assertIn("drift: recolour " + labels[0]["name"], done.stdout)
        self.assertEqual(self.writes(), [])

    def test_check_ignores_absent_optional_label(self):
        self.have(self.exact(p["name"] for p in self.everywhere()))  # no bug, no rust
        self.assertEqual(self.run_tool("--check").returncode, 0)

    def test_dry_run_makes_no_write_call(self):
        done = self.run_tool("--dry-run")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.writes(), [])
        self.assertIn("would create factory:triage #" + BY_NAME["factory:triage"]["color"], done.stdout)
        self.assertIn("%d to create" % len(self.everywhere()), done.stdout)

    def test_archon_labels_are_neither_created_nor_recoloured(self):
        # The retired SDLC pack's archon-* labels are outside the palette: a dry run plans none of them,
        # and a real run leaves the ones a repository still has alone.
        done = self.run_tool("--dry-run")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("archon-", done.stdout)
        self.have([{"name": "archon-ready", "color": "ffffff", "description": "stale"},
                   {"name": "archon-blocked", "color": "cf222e", "description": ""}])
        done = self.run_tool()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([c for c in self.writes() if c[2].lower().startswith("archon-")], [])
        self.assertNotIn("archon-", done.stdout)
        self.assertIn("%d created, 0 recoloured" % len(self.everywhere()), done.stdout)

    def test_check_and_dry_run_exclude_each_other(self):
        self.assertNotEqual(self.run_tool("--check", "--dry-run").returncode, 0)

    def test_gh_failure_is_reported(self):
        (self.home / "fail").write_text("x")
        done = self.run_tool()
        self.assertEqual(done.returncode, 1)
        self.assertIn("gh label list failed", done.stderr)
        self.assertIn("no access", done.stderr)
        self.assertEqual(self.writes(), [])

    def test_bad_repository_argument(self):
        done = subprocess.run([sys.executable, str(TOOL), "not a repo"], env=self.env, capture_output=True,
                              text=True, encoding="utf-8")
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self.calls(), [])


class PaletteTests(unittest.TestCase):
    def test_palette_holds_no_archon_label(self):
        # The SDLC pack is retired (#361); its archon-* labels must not be created again.
        self.assertEqual([p["name"] for p in PALETTE if p["name"].lower().startswith("archon-")], [])

    def test_palette_covers_every_pack_label_everywhere(self):
        for name in PACK_LABELS:
            self.assertTrue(BY_NAME[name]["everywhere"], name)
        self.assertEqual({p["name"] for p in PALETTE if p["source"] == "Pack"}, PACK_LABELS)

    def test_only_pack_labels_are_everywhere(self):
        self.assertEqual({p["name"] for p in PALETTE if p["everywhere"]}, PACK_LABELS)

    def test_entries_are_well_formed(self):
        names = [p["name"].lower() for p in PALETTE]
        self.assertEqual(len(names), len(set(names)))
        for p in PALETTE:
            self.assertRegex(p["color"], r"^[0-9A-F]{6}$")
            self.assertTrue(p["description"] and len(p["description"]) <= 100, p["name"])
            self.assertTrue(p["family"])


if __name__ == "__main__":
    unittest.main()
