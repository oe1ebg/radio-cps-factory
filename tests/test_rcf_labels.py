"""rcf_labels creates the palette labels of the repository's family (from the profile kind in its descriptor),
recolours the shared palette labels where they exist, reports the other family's labels without touching them, creates
nothing without a known kind, never touches a label outside the palette, writes nothing under --check and --dry-run,
and fails clearly when gh fails. The gh command is a stub on PATH: it answers `label list` and the descriptor fetch
from files and logs every call."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "rcf_labels.py"
PALETTE = json.loads((ROOT / "tools" / "labels.json").read_text(encoding="utf-8"))
sys.path.insert(0, str(ROOT / ".shared"))
import rcf  # noqa: E402

# The labels Archon 0.19 declares, except the retired archon-triage (#337). Archon creates a missing label with its own colour and never recolours one,
# so the palette must carry all of them to set the colours first.
ARCHON_LABELS = {
    "archon-ready", "archon-plan", "archon-investigate", "archon-split", "archon-prd", "archon-needs-contract",
    "archon-blocked", "archon-close", "archon-type-bug", "archon-type-feature", "archon-type-refactor",
    "archon-type-maintenance", "archon-type-docs", "archon-type-question", "archon-size-s", "archon-size-m",
    "archon-size-l", "archon-needs-maintainer",
}
# The pack labels. .shared/intake.py does not exist on this branch yet; when it does, compare with its LABELS.
PACK_LABELS = {"factory:triage", "factory:deliver", "factory:bench", "factory:analyze", "factory:conflict"}
# The Software Factory's start labels; test_sf_labels_match_installed_pack checks them against the pack's bindings.
SF_LABELS = {"factory", "factory-review"}

STUB = r"""
import os, sys
from pathlib import Path
home = Path(os.environ["GH_STUB_HOME"])
args = sys.argv[1:]
with open(home / "calls.log", "a", encoding="utf-8") as log:
    log.write("\t".join(args) + "\n")
if (home / "fail").exists() and args[:1] == ["label"]:
    sys.stderr.write("HTTP 403: no access\n")
    sys.exit(1)
if args[:1] == ["api"] and args[-1] == "repos/owner/repo/contents/.archon/factory.json":
    if (home / "api-fail").exists():
        sys.stderr.write("HTTP 500: server error\n")
        sys.exit(1)
    if not (home / "descriptor.json").exists():
        sys.stderr.write("gh: Not Found (HTTP 404)\n")
        sys.exit(1)
    sys.stdout.write((home / "descriptor.json").read_text(encoding="utf-8"))
elif args[:2] == ["label", "list"]:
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
        self.kind("oracle")

    def kind(self, profile):
        self.descriptor(json.dumps({"schema_version": 1, "profile": profile}))

    def descriptor(self, text):
        (self.home / "descriptor.json").write_text(text, encoding="utf-8")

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

    def created(self, family="rcf"):
        """The labels the family gets created."""
        return [p for p in PALETTE if family in p["create_for"]]

    def test_empty_repository_gets_every_label_of_its_family(self):
        done = self.run_tool()
        self.assertEqual(done.returncode, 0, done.stderr)
        names = [call[2] for call in self.writes()]
        self.assertEqual(sorted(names), sorted(p["name"] for p in self.created()))
        sample = next(call for call in self.writes() if call[2] == "archon-ready")
        self.assertEqual(sample[3:], ["-R", "owner/repo", "--color", "1A7F37", "--description",
                                      "Triage: ready to deliver", "--force"])
        self.assertIn("%d created, 0 recoloured" % len(self.created()), done.stdout)
        self.assertIn("profile oracle: labels of the rcf family", done.stdout)
        self.assertEqual(len(done.stdout.strip().splitlines()), len(self.created()) + 2)

    def test_some_labels_exist(self):
        self.have([
            {"name": "archon-ready", "color": "0e8a16", "description": "old"},      # recolour
            {"name": "bug", "color": "d73a4a", "description": "Something isn't working"},  # recolour, not everywhere
            {"name": "archon-plan", "color": "0969da", "description": "Triage: ready; a plan comes before delivery"},
            {"name": "my-own-label", "color": "123456", "description": ""},          # outside the palette
        ])
        done = self.run_tool()
        self.assertEqual(done.returncode, 0, done.stderr)
        names = [call[2] for call in self.writes()]
        self.assertIn("archon-ready", names)
        self.assertIn("bug", names)
        self.assertNotIn("archon-plan", names)
        self.assertNotIn("my-own-label", names)
        self.assertNotIn("rust", names)  # not everywhere and absent: not created
        self.assertEqual([c for c in self.calls() if c[:2] not in (["label", "list"], ["label", "create"])
                          and c[0] != "api"], [])
        self.assertIn("%d created, 2 recoloured" % (len(self.created()) - 2), done.stdout)

    def test_all_labels_match(self):
        self.have(self.exact(p["name"] for p in PALETTE if p["create_for"] != ["sf"]))
        done = self.run_tool()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.writes(), [])
        self.assertIn("0 created, 0 recoloured, %d unchanged, 2 absent (not created here), 0 of the other family"
                      % (len(PALETTE) - len(SF_LABELS)), done.stdout)

    def test_case_of_names_and_colours_is_ignored(self):
        self.have([{"name": "Archon-Ready", "color": "1a7f37", "description": "Triage: ready to deliver"}])
        self.run_tool()
        self.assertNotIn("archon-ready", [call[2] for call in self.writes()])

    def test_description_drift_is_recoloured(self):
        self.have([{"name": "archon-ready", "color": "1A7F37", "description": None}])
        self.run_tool()
        self.assertIn("archon-ready", [call[2] for call in self.writes()])

    def test_check_passes_without_drift(self):
        self.have(self.exact(p["name"] for p in self.created()))
        done = self.run_tool("--check")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.writes(), [])

    def test_check_reports_missing_label(self):
        self.have(self.exact(p["name"] for p in self.created() if p["name"] != "archon-prd"))
        done = self.run_tool("--check")
        self.assertEqual(done.returncode, 1)
        self.assertIn("drift: create archon-prd", done.stdout)
        self.assertEqual(self.writes(), [])

    def test_check_reports_wrong_colour_and_description(self):
        labels = self.exact(p["name"] for p in self.created())
        labels.append({"name": "bug", "color": "ffffff", "description": "Something isn't working"})
        labels[0]["description"] = "changed"
        self.have(labels)
        done = self.run_tool("--check")
        self.assertEqual(done.returncode, 1)
        self.assertIn("drift: recolour bug", done.stdout)
        self.assertIn("drift: recolour " + labels[0]["name"], done.stdout)
        self.assertEqual(self.writes(), [])

    def test_check_ignores_absent_optional_label(self):
        self.have(self.exact(p["name"] for p in self.created()))  # no bug, no rust
        self.assertEqual(self.run_tool("--check").returncode, 0)

    def test_dry_run_makes_no_write_call(self):
        done = self.run_tool("--dry-run")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.writes(), [])
        self.assertIn("would create archon-ready #1A7F37", done.stdout)
        self.assertIn("%d to create" % len(self.created()), done.stdout)

    def test_check_and_dry_run_exclude_each_other(self):
        self.assertNotEqual(self.run_tool("--check", "--dry-run").returncode, 0)

    def test_software_factory_kinds_get_their_labels(self):
        for profile in rcf.SF_PROFILES:
            with self.subTest(profile=profile):
                (self.home / "calls.log").unlink(missing_ok=True)
                self.kind(profile)
                done = self.run_tool("--dry-run")
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn("profile %s: labels of the sf family" % profile, done.stdout)
                planned = set(re.findall(r"^would create (\S+) #", done.stdout, re.M))
                self.assertEqual(planned, {p["name"] for p in self.created("sf")})
                self.assertTrue(SF_LABELS <= planned)
                self.assertEqual({n for n in planned if n.startswith("factory:")}, set())
                self.assertEqual(self.writes(), [])

    def test_rcf_kinds_get_no_software_factory_label(self):
        for profile in rcf.RCF_PROFILES:
            with self.subTest(profile=profile):
                self.kind(profile)
                done = self.run_tool("--dry-run")
                planned = set(re.findall(r"^would create (\S+) #", done.stdout, re.M))
                self.assertEqual(planned, {p["name"] for p in self.created("rcf")})
                self.assertEqual(planned & SF_LABELS, set())

    def assert_creates_nothing(self, reason):
        for args, code in (((), 0), (("--check",), 1)):
            (self.home / "calls.log").unlink(missing_ok=True)
            done = self.run_tool(*args)
            self.assertEqual(done.returncode, code, done.stdout + done.stderr)
            self.assertEqual(done.stdout.strip(), "create nothing: " + reason)
            self.assertEqual([c[0] for c in self.calls()], ["api"])
        return done

    def test_no_descriptor_creates_nothing(self):
        (self.home / "descriptor.json").unlink()
        self.assert_creates_nothing("no .archon/factory.json on the default branch")

    def test_unknown_kind_creates_nothing_and_is_not_echoed(self):
        self.kind("zebra-kiosk")
        done = self.assert_creates_nothing(".archon/factory.json names no known profile")
        self.assertNotIn("zebra-kiosk", done.stdout + done.stderr)

    def test_invalid_descriptor_creates_nothing(self):
        self.descriptor("not json")
        self.assert_creates_nothing(".archon/factory.json is not a JSON object")
        self.descriptor("[]")
        self.assert_creates_nothing(".archon/factory.json is not a JSON object")

    def test_other_family_is_reported_and_left_alone(self):
        self.kind("site")
        sf = self.exact(p["name"] for p in self.created("sf"))
        self.have(sf + [{"name": "factory:deliver", "color": "ffffff", "description": "old"}])
        done = self.run_tool("--check")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("other family: factory:deliver (delete it by hand if no binding uses it)", done.stdout)
        self.assertIn("1 of the other family", done.stdout)
        self.assertNotIn("recolour factory:deliver", done.stdout)
        self.have([{"name": "factory:deliver", "color": "ffffff", "description": "old"}])
        done = self.run_tool()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("factory:deliver", [call[2] for call in self.writes()])
        self.assertIn("other family: factory:deliver", done.stdout)

    def test_descriptor_fetch_failure_is_reported(self):
        (self.home / "api-fail").write_text("x")
        done = self.run_tool()
        self.assertEqual(done.returncode, 1)
        self.assertIn("gh api failed", done.stderr)
        self.assertIn("server error", done.stderr)
        self.assertEqual([c[0] for c in self.calls()], ["api"])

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
    def test_palette_covers_every_archon_label_in_both_families(self):
        by_name = {p["name"]: p for p in PALETTE}
        for name in ARCHON_LABELS:
            self.assertIn(name, by_name)
            self.assertEqual(by_name[name]["create_for"], ["rcf", "sf"], name)

    def test_palette_covers_every_pack_label_for_rcf(self):
        by_name = {p["name"]: p for p in PALETTE}
        for name in PACK_LABELS:
            self.assertEqual(by_name[name]["create_for"], ["rcf"], name)
        self.assertEqual({p["name"] for p in PALETTE if p["source"] == "Pack"}, PACK_LABELS)

    def test_software_factory_labels_are_for_sf(self):
        self.assertEqual({p["name"] for p in PALETTE if p["create_for"] == ["sf"]}, SF_LABELS)
        self.assertEqual({p["name"] for p in PALETTE if p["source"] == "Software Factory"}, SF_LABELS)

    def test_only_archon_pack_and_factory_labels_are_created(self):
        self.assertEqual({p["name"] for p in PALETTE if p["create_for"]}, ARCHON_LABELS | PACK_LABELS | SF_LABELS)
        for p in PALETTE:
            if p["source"] in ("Repo", "GitHub", "Dependabot"):
                self.assertEqual(p["create_for"], [], p["name"])

    def test_sf_labels_match_installed_pack(self):
        """The label names the installed Software Factory pack's start bindings listen to are the palette's sf
        start labels. Skips on a machine without the pack (CI)."""
        packs = sorted((rcf.archon_home() / "plugins" / "packs" / "dynamous-community" / "archon-software-factory")
                       .glob("*/.pack/pack.yaml"))
        if not packs:
            self.skipTest("no installed Software Factory pack")
        palette = {p["name"] for p in PALETTE if p["family"] == "Start" and p["create_for"] == ["sf"]}
        for path in packs:
            text = path.read_text(encoding="utf-8")
            names = set()
            for binding in ("order-on-label", "inspect-on-label"):
                body = re.search(r"^(\s+)" + binding + r":\n((?:\1\s.*\n|\s*\n)*)", text, re.M)
                self.assertIsNotNone(body, binding)
                names |= set(re.findall(r"\{\s*field:\s*label\.name\s*,\s*equals:\s*([^\s,}]+)\s*\}",
                                        body.group(2)))
            self.assertEqual(names, palette, path)

    def test_entries_are_well_formed(self):
        names = [p["name"].lower() for p in PALETTE]
        self.assertEqual(len(names), len(set(names)))
        for p in PALETTE:
            self.assertRegex(p["color"], r"^[0-9A-F]{6}$")
            self.assertTrue(p["description"] and len(p["description"]) <= 100, p["name"])
            self.assertTrue(p["family"])
            self.assertNotIn("everywhere", p)
            self.assertIsInstance(p["create_for"], list, p["name"])
            self.assertLessEqual(set(p["create_for"]), {"rcf", "sf"}, p["name"])


if __name__ == "__main__":
    unittest.main()
