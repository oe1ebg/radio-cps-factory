"""tools/factory_bindings.py with a stand-in for gh and archon: which repositories get bindings, and which lose them."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / ".shared"))
import factory_bindings as fb  # noqa: E402
import rcf  # noqa: E402

CHECKS = [{"id": "unit", "argv": ["tools/ci.sh"], "timeout_seconds": 60}]
PRODUCT = json.dumps({"schema_version": 1, "profile": "product", "checks": CHECKS, "qa_allowed_executables": ["python3"]})
PRODUCT_REFRESH = json.dumps({"schema_version": 1, "profile": "product", "refresh_prs": True})
SITE = json.dumps({"schema_version": 1, "profile": "site"})


class Host:
    """gh and archon, as far as the tool uses them. Binding files are written where archon writes them."""
    def __init__(self, home: Path):
        self.home, self.repos, self.calls, self.check_ok = home, {}, [], True
        self.projects, self.remove_ok = {}, True

    def add(self, name, descriptor=None, old=None):
        files = {".archon/factory.json": descriptor, ".archon/radio-cps-factory.json": old}
        self.repos[name] = {"branch": "main", "files": {k: v for k, v in files.items() if v is not None}}
        self.projects["org/" + name] = "/checkouts/" + name

    def __call__(self, argv, cwd=None):
        self.calls.append(argv)
        if argv[0] == "gh":
            return self.gh(argv)
        return self.archon(argv[1:])

    def gh(self, argv):
        if argv[1:3] == ["repo", "list"]:
            return {"code": 0, "err": "", "out": json.dumps([{"nameWithOwner": "org/" + n, "defaultBranchRef": {"name": r["branch"]}}
                                                            for n, r in self.repos.items()])}
        path = argv[-1].split("/contents/")[1].split("?")[0]
        name = argv[-1].split("repos/org/")[1].split("/")[0]
        text = self.repos[name]["files"].get(path)
        return {"code": 0, "out": text, "err": ""} if text is not None else {"code": 1, "out": "", "err": "gh: Not Found (HTTP 404)"}

    def written(self, pack, repo, inputs, out):
        base = pack + "-" + repo.replace("/", "-") + "-"
        resource = pack + ":github.com/" + repo + ":x"
        files = {base + "run-ended.json": {"binding": {"bindingId": base + "run-ended", "resource": resource, "launch": {"inputs": {}}},
                                          "pack": {"key": pack, "repository": "github.com/" + repo, "binding": "a"}},
                 base + "label.json": {"binding": {"bindingId": base + "label", "resource": resource, "launch": {"inputs": {}},
                                                  "selector": {"repository": {"host": "github.com", "path": repo}}}}}
        for name, value in files.items():
            (out / name).parent.mkdir(parents=True, exist_ok=True)
            (out / name).write_text(json.dumps(value))
        return files

    def archon(self, args):
        if args[:2] == ["trigger", "check"]:
            return {"code": 0 if self.check_ok else 1, "out": "", "err": ""}
        if args[:2] == ["project", "list"]:
            return {"code": 0, "err": "", "out": json.dumps({"projects": [{"key": k, "default_cwd": v} for k, v in self.projects.items()]})}
        if args[:2] == ["trigger", "remove"]:
            if not self.remove_ok:
                return {"code": 1, "out": "", "err": "no"}
            for path in (self.home / "triggers").glob("*.json"):
                if json.loads(path.read_text())["binding"]["bindingId"] == args[2]:
                    path.unlink()
            return {"code": 0, "out": "", "err": ""}
        if args[:2] == ["pack", "bindings"]:
            pack, repo = args[2], args[args.index("--repo") + 1].split("/", 1)[1]
            if "--dry-run" in args:
                return {"code": 0, "out": "", "err": ""}  # Archon prints the plan and writes nothing
            if "--apply" in args:
                files = self.written(pack, repo, {}, self.home / "bindings" / repo)
                for name, value in files.items():
                    if "pack" in value:
                        (self.home / "triggers").mkdir(parents=True, exist_ok=True)
                        (self.home / "triggers" / name).write_text(json.dumps(value))
            else:
                self.written(pack, repo, {}, Path(args[args.index("--out") + 1]))
            return {"code": 0, "out": "", "err": ""}
        raise AssertionError(args)

    def applied(self, pack=None):
        return [c for c in self.calls if "--apply" in c and (pack is None or pack in c)]


class BindingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="rcf-bindings-test-")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.host = Host(self.home)
        self.sources = self.home / "sources.json"
        self.sources.write_text(json.dumps({"sources": [{"config": {"bindings": []}}]}))
        env = patch.dict("os.environ", {"ARCHON_CLI_COMMAND": json.dumps(["archon"])})
        env.start()
        self.addCleanup(env.stop)

    def binder(self, **kwargs):
        return fb.Binder("org", self.host, sources=self.sources, pack_dir=Path("/pack"), home=self.home, **kwargs)

    def run_all(self, **kwargs):
        lines = []
        code = self.binder(**kwargs).all(lines.append)
        return code, {line["repo"]: line for line in lines}

    def test_a_repository_without_the_descriptor_gets_no_bindings(self):
        self.host.add("plain")
        self.host.add("moving", old=PRODUCT)  # the old file only
        code, lines = self.run_all()
        self.assertEqual((code, self.host.applied()), (0, []))
        self.assertEqual(lines["org/plain"]["action"], "unchanged")
        self.assertEqual(lines["org/moving"]["action"], "unchanged")

    def test_an_rcf_descriptor_binds_the_delivery_pack_and_a_second_run_changes_nothing(self):
        self.host.add("prod", descriptor=PRODUCT)
        code, lines = self.run_all()
        self.assertEqual((code, lines["org/prod"]["action"], lines["org/prod"]["profile"]), (0, "bound", "product"))
        self.assertEqual(len(self.host.applied("radio-cps-factory")), 1)
        self.assertFalse(self.host.applied("radio-cps-refresh"))
        events = json.loads(self.sources.read_text())["sources"][0]["config"]["bindings"]
        self.assertEqual([b["bindingId"] for b in events], ["radio-cps-factory-org-prod-label"])
        self.assertTrue(self.sources.with_name("sources.json.bak").exists())
        before = len(self.host.applied())
        self.assertEqual(self.run_all()[1]["org/prod"]["action"], "unchanged")
        self.assertEqual(len(self.host.applied()), before)

    def test_the_refresh_pack_follows_refresh_prs(self):
        self.host.add("prod", descriptor=PRODUCT_REFRESH)
        self.run_all()
        self.assertEqual(len(self.host.applied("radio-cps-refresh")), 1)
        self.host.repos["org/prod".split("/")[1]]["files"][".archon/factory.json"] = PRODUCT
        code, lines = self.run_all()
        self.assertEqual(lines["org/prod"]["action"], "bound")
        self.assertFalse(list((self.home / "triggers").glob("radio-cps-refresh-*")))

    def test_a_software_factory_descriptor_binds_with_absolute_policy_paths(self):
        self.host.add("web", descriptor=json.dumps({"schema_version": 1, "profile": "site", "land_gate": "shadow"}))
        code, lines = self.run_all()
        self.assertEqual(lines["org/web"]["action"], "bound")
        written = [json.loads(p.read_text()) for p in (self.home / "triggers").glob("*.json")]
        inputs = written[0]["binding"]["launch"]["inputs"]
        self.assertEqual(inputs["triage_policy"], "/pack/profiles/site/factory/policy/triage.md")
        self.assertEqual(inputs["test_policy"], "/pack/profiles/site/factory/policy/tests.md")
        self.assertEqual(inputs["land_gate"], "shadow")  # the descriptor wins over the profile's policy
        self.assertEqual(self.run_all()[1]["org/web"]["action"], "unchanged")

    def test_a_removed_descriptor_retires_the_bindings(self):
        self.host.add("prod", descriptor=PRODUCT)
        self.run_all()
        self.assertTrue(list((self.home / "triggers").glob("*.json")))
        del self.host.repos["prod"]["files"][".archon/factory.json"]
        code, lines = self.run_all()
        self.assertEqual(lines["org/prod"]["action"], "retired")
        self.assertFalse(list((self.home / "triggers").glob("*.json")))
        self.assertFalse(list((self.home / "bindings").rglob("*.json")))
        self.assertEqual(json.loads(self.sources.read_text())["sources"][0]["config"]["bindings"], [])

    def test_a_repository_with_an_underscore_is_bound_and_retired(self):
        self.host.add("my_repo", descriptor=PRODUCT)
        self.run_all()
        self.assertEqual(len(json.loads(self.sources.read_text())["sources"][0]["config"]["bindings"]), 1)
        self.run_all()
        self.assertEqual(len(json.loads(self.sources.read_text())["sources"][0]["config"]["bindings"]), 1)
        del self.host.repos["my_repo"]["files"][".archon/factory.json"]
        self.assertEqual(self.run_all()[1]["org/my_repo"]["action"], "retired")
        self.assertFalse(list((self.home / "triggers").glob("*.json")))

    def test_a_failed_trigger_remove_is_refused_and_other_repositories_go_on(self):
        self.host.add("prod", descriptor=PRODUCT)
        self.run_all()
        del self.host.repos["prod"]["files"][".archon/factory.json"]
        self.host.add("other", descriptor=PRODUCT)
        self.host.remove_ok = False
        code, lines = self.run_all()
        self.assertEqual((code, lines["org/prod"]["action"], lines["org/prod"]["codes"]), (1, "refused", ["archon_refused"]))
        self.assertIn("org/other", lines)
        self.assertTrue(list((self.home / "triggers").glob("*prod-*.json")))
        self.assertTrue(list((self.home / "bindings").rglob("*.json")))

    def test_retiring_a_repository_leaves_a_similarly_named_one_alone(self):
        self.host.add("prod", descriptor=PRODUCT)
        self.host.add("prod-2", descriptor=PRODUCT)
        self.run_all()
        del self.host.repos["prod"]["files"][".archon/factory.json"]
        self.assertEqual(self.run_all()[1]["org/prod"]["action"], "retired")
        left = [json.loads(p.read_text())["pack"]["repository"] for p in (self.home / "triggers").glob("*.json")]
        self.assertEqual(set(left), {"github.com/org/prod-2"})
        self.assertTrue(list((self.home / "bindings" / "org/prod-2").rglob("*.json")))
        events = json.loads(self.sources.read_text())["sources"][0]["config"]["bindings"]
        self.assertEqual(len(events), 1)
        self.assertIn("prod-2", events[0]["bindingId"])

    def test_a_repository_that_left_the_listing_is_retired_too(self):
        self.host.add("prod", descriptor=PRODUCT)
        self.run_all()
        del self.host.repos["prod"]
        code, lines = self.run_all()
        self.assertEqual(lines["org/prod"]["action"], "retired")

    def test_both_files_are_refused_and_nothing_is_bound(self):
        self.host.add("both", descriptor=PRODUCT, old=PRODUCT)
        code, lines = self.run_all()
        self.assertEqual((code, lines["org/both"]["action"], lines["org/both"]["codes"]), (1, "refused", ["policy_two_sources"]))
        self.assertEqual(self.host.applied(), [])

    def test_a_leaky_descriptor_is_refused_with_codes_only(self):
        leaky = json.dumps({"schema_version": 1, "profile": "product", "spec_file": "/Users/someone/x"})
        self.host.add("leaky", descriptor=leaky)
        code, lines = self.run_all()
        self.assertEqual((code, lines["org/leaky"]["action"]), (1, "refused"))
        self.assertEqual(lines["org/leaky"]["codes"], ["descriptor_leak", "path"])
        self.assertNotIn("someone", json.dumps(lines))
        self.assertEqual(self.host.applied(), [])

    def test_a_descriptor_with_an_unknown_profile_or_an_unregistered_project_is_refused(self):
        self.host.add("odd", descriptor=json.dumps({"schema_version": 1, "profile": "nonesuch"}))
        self.host.add("lost", descriptor=PRODUCT)
        del self.host.projects["org/lost"]
        code, lines = self.run_all()
        self.assertEqual(lines["org/odd"]["codes"], ["profile_unknown"])
        self.assertEqual(lines["org/lost"]["codes"], ["project_not_registered"])
        self.assertEqual(code, 1)

    def test_a_failing_trigger_check_stops_the_tool(self):
        self.host.add("prod", descriptor=PRODUCT)
        self.host.check_ok = False
        with self.assertRaises(fb.Stop):
            self.run_all()
        self.assertEqual(self.host.applied(), [])
        self.host.check_ok = True
        calls = []
        original = self.host.archon

        def archon(args):
            calls.append(args)
            ok = not (args[:2] == ["trigger", "check"] and len([c for c in calls if c[:2] == ["trigger", "check"]]) > 1)
            return original(args) if ok else {"code": 1, "out": "", "err": ""}
        self.host.archon = archon
        self.host.add("second", descriptor=PRODUCT)
        with self.assertRaises(fb.Stop):
            self.run_all()
        self.assertEqual(len(self.host.applied()), 1)  # the second repository was not bound

    def test_a_dry_run_changes_nothing(self):
        self.host.add("prod", descriptor=PRODUCT)
        code, lines = self.run_all(dry_run=True)
        self.assertEqual(lines["org/prod"]["action"], "bound")
        self.assertTrue(all("--dry-run" in c for c in self.host.applied()))
        self.assertFalse(list((self.home / "triggers").glob("*.json")) if (self.home / "triggers").exists() else [])
        self.assertEqual(json.loads(self.sources.read_text())["sources"][0]["config"]["bindings"], [])


if __name__ == "__main__":
    unittest.main()
