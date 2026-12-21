"""tools/factory_bindings.py with a stand-in for gh and archon: which repositories get bindings, and which lose them."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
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
PACK_QUEUE = json.dumps({"schema_version": 1, "profile": "pack", "merge_queue": True})
LAND = "example/factory:land"  # the Software Factory's land workflow, as Archon names it
LAND_QUEUE_TRIGGER = "radio-cps-factory-org-factory-land-queue-after-land"
ITEM_TITLE = ["item-title-from-issue-label", "item-title-from-pr-label", "item-title-from-member-issue"]


class Host:
    """gh and archon, as far as the tool uses them. Binding files are written where archon writes them."""
    def __init__(self, home: Path):
        self.home, self.repos, self.calls, self.check_ok = home, {}, [], True
        self.projects, self.remove_ok = {}, True
        self.project_list = None  # the raw output of `archon project list --json`, in place of self.projects
        self.state, self.revision, self.state_ok = None, 0, True
        self.missing = set()
        self.no_events = set()  # packs whose bindings have no event binding
        self.variant = 0  # written into the label binding, so a change of it changes the wanted event binding
        self.land = True  # the Software Factory's rendering has a land trigger
        self.problem = None  # a problem trigger check reports for the merge queue step's trigger
        self.render_fail = None  # Archon's error text for a rendering (`pack bindings --out`) it refuses

    def add(self, name, descriptor=None, old=None, archived=False):
        files = {".archon/factory.json": descriptor, ".archon/radio-cps-factory.json": old}
        self.repos[name] = {"branch": "main", "archived": archived, "files": {k: v for k, v in files.items() if v is not None}}
        self.projects["org/" + name] = "/checkouts/" + name

    def __call__(self, argv, cwd=None, input=None):
        self.calls.append(argv)
        self.input = input
        if argv[0] == "gh":
            return self.gh(argv)
        return self.archon(argv[1:])

    def gh(self, argv):
        if argv[1:3] == ["repo", "list"]:
            return {"code": 0, "err": "", "out": json.dumps([{"nameWithOwner": "org/" + n, "defaultBranchRef": {"name": r["branch"]}}
                                                            for n, r in self.repos.items() if not r["archived"]])}
        path = argv[-1].split("/contents/")[1].split("?")[0]
        name = argv[-1].split("repos/org/")[1].split("/")[0]
        text = self.repos[name]["files"].get(path)
        return {"code": 0, "out": text, "err": ""} if text is not None else {"code": 1, "out": "", "err": "gh: Not Found (HTTP 404)"}

    def built(self, pack, repo, labellers=None):
        """The pack's binding files for the repository, by file name."""
        base = pack + "-" + repo.replace("/", "-") + "-"
        resource = pack + ":github.com/" + repo + ":x"
        files = {base + "run-ended.json": {"binding": {"bindingId": base + "run-ended", "resource": resource, "launch": {"inputs": {}}},
                                          "pack": {"key": pack, "repository": "github.com/" + repo, "binding": "a"}},
                 base + "label.json": {"binding": {"bindingId": base + "label", "resource": resource, "launch": {"inputs": {}},
                                                  "selector": {"kind": "label.changed", "repository": {"host": "github.com", "path": repo},
                                                               "predicates": [{"field": "label.name", "equals": "factory:triage"}]},
                                                  "variant": self.variant},
                                       "pack": {"key": pack, "repository": "github.com/" + repo, "binding": "b"}}}
        if pack == fb.REFRESH_PACK:  # its event binding starts on a merged pull request; no label starts this pack
            del files[base + "label.json"]
            files[base + "after-merge.json"] = {
                "binding": {"bindingId": base + "after-merge", "resource": resource, "launch": {"inputs": {}},
                            "selector": {"kind": "pr.lifecycle", "actions": ["merged"],
                                         "repository": {"host": "github.com", "path": repo}}},
                "pack": {"key": pack, "repository": "github.com/" + repo, "binding": "b"}}
        if pack == fb.SF_PACK and self.land:  # a run-ended trigger that starts the land workflow
            files[base + "land-after-landgate.json"] = {
                "version": 1, "sourceInstanceId": base + "land-after-landgate",
                "binding": {"bindingId": base + "land-after-landgate", "hostId": "example-host", "runAsUserId": "example-user",
                            "resource": pack + ":github.com/" + repo + ":land", "capacity": 1, "overlap": "queue",
                            "launch": {"cwd": "/checkouts/x", "workflowName": LAND, "inputs": {},
                                       "isolation": {"kind": "default"}}, "bindingRevision": None},
                "on": {"runEnded": {"workflowName": "example/factory:landgate", "outcome": "land"}},
                "pack": {"key": pack, "repository": "github.com/" + repo, "binding": "land-after-landgate"}}
        if pack == "radio-cps-factory":  # the item title's event bindings (.pack/pack.yaml)
            for name in ITEM_TITLE:
                files[base + name + ".json"] = {
                    "binding": {"bindingId": base + name, "resource": pack + ":github.com/" + repo + ":item-title",
                                "capacity": 1, "launch": {"workflowName": "rcf-item-title", "inputs": {}},
                                "selector": {"kind": name, "repository": {"host": "github.com", "path": repo}}},
                    "pack": {"key": pack, "repository": "github.com/" + repo, "binding": name}}
        if pack in self.no_events:
            files = {k: v for k, v in files.items() if "selector" not in v["binding"]}
        for value in files.values():  # as Archon's --labellers does: the limit goes last, beside the binding's own predicates
            selector = value["binding"].get("selector", {})
            if labellers and selector.get("kind") == "label.changed":
                selector["predicates"].append({"field": "label.actor.login", "in": labellers})
        return files

    def written(self, pack, repo, inputs, out, labellers=None):
        files = self.built(pack, repo, labellers)
        for name, value in files.items():
            (out / name).parent.mkdir(parents=True, exist_ok=True)
            (out / name).write_text(json.dumps(value))
        return files

    def hand_written(self, pack, repo):
        """A file at a path of the pack that has no provenance."""
        base = pack + "-" + repo.replace("/", "-") + "-"
        paths = [self.home / "triggers" / (base + "run-ended.json"), self.home / "bindings" / repo / (base + "label.json"),
                 self.home / "bindings" / repo / (base + "run-ended.json")]
        return any(p.exists() and "pack" not in json.loads(p.read_text()) for p in paths)

    def archon(self, args):
        if args[:2] == ["state", "get"]:
            return {"code": 0 if self.state_ok else 1, "err": "", "out": json.dumps({"revision": self.revision, "value": self.state})}
        if args[:2] == ["state", "put"]:
            if not self.state_ok or int(args[args.index("--if-revision") + 1]) != self.revision:
                return {"code": 3, "out": "", "err": "revision_moved"}
            self.state, self.revision = json.loads(self.input), self.revision + 1
            return {"code": 0, "err": "", "out": json.dumps({"revision": self.revision})}
        if args[:2] == ["trigger", "check"]:
            entries = []
            for path in sorted((self.home / "triggers").glob("*.json")):
                value = json.loads(path.read_text())
                if "on" in value:
                    bid = value["binding"]["bindingId"]
                    entries.append({"bindingId": bid, "problems": [self.problem] if self.problem and "land-queue" in bid else []})
            ok = self.check_ok and not any(e["problems"] for e in entries)
            return {"code": 0 if ok else 1, "out": json.dumps({"runEnded": entries}), "err": ""}
        if args[:2] == ["trigger", "add"]:
            source = Path(args[2])
            (self.home / "triggers").mkdir(parents=True, exist_ok=True)
            (self.home / "triggers" / source.name).write_text(source.read_text())
            return {"code": 0, "out": "", "err": ""}
        if args[:2] == ["project", "list"]:
            if self.project_list is not None:
                return {"code": 0, "err": "", "out": self.project_list}
            return {"code": 0, "err": "", "out": json.dumps({"ok": True, "projects": [  # Archon 0.20's fields
                {"id": "0" * 32, "name": k, "kind": "repo", "key": k, "path": v, "baseBranch": None} for k, v in self.projects.items()]})}
        if args[:2] == ["trigger", "remove"]:
            if not self.remove_ok:
                return {"code": 1, "out": "", "err": "Error: trigger example-remove-refused is locked"}
            for path in (self.home / "triggers").glob("*.json"):
                if json.loads(path.read_text())["binding"]["bindingId"] == args[2]:
                    path.unlink()
            return {"code": 0, "out": "", "err": ""}
        if args[:2] == ["pack", "bindings"]:
            pack, repo = args[2], args[args.index("--repo") + 1].split("/", 1)[1]
            labellers = args[args.index("--labellers") + 1].split(",") if "--labellers" in args else None
            if pack in self.missing:
                return {"code": 1, "out": "", "err": "Error: No workflow pack '" + pack + "' was found from /x."}
            built = [v["binding"] for v in self.built(pack, repo).values()]
            if labellers and not any(b.get("selector", {}).get("kind") == "label.changed" for b in built):
                return {"code": 1, "out": "", "err": "Error: --labellers limits who may start a binding by adding a label, but none "
                        "of the bindings written (" + ", ".join(b["bindingId"] for b in built) + ") is started by a label. "
                        "Nothing was written."}
            if "--apply" in args and "--dry-run" in args and "--run-as" not in args:  # Archon 0.19.0's text
                return {"code": 1, "out": "", "err": "Error: --dry-run writes nothing, and choosing your user for --run-as can "
                        "create it. Pass --run-as <user-id>: `archon trigger whoami` prints yours."}
            if "--out" in args and self.render_fail:
                return {"code": 1, "out": "", "err": self.render_fail}
            if "--apply" in args and "--force" not in args and self.hand_written(pack, repo):
                return {"code": 1, "out": "", "err": "counts as written by hand"}  # Archon writes nothing
            if "--dry-run" in args:
                return {"code": 0, "out": "", "err": ""}  # Archon prints the plan and writes nothing
            if "--apply" in args:
                files = self.written(pack, repo, {}, self.home / "bindings" / repo, labellers)
                for name, value in files.items():
                    if "selector" not in value["binding"]:
                        (self.home / "triggers").mkdir(parents=True, exist_ok=True)
                        (self.home / "triggers" / name).write_text(json.dumps(value))
            else:
                self.written(pack, repo, {}, Path(args[args.index("--out") + 1]), labellers)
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
        os.environ.pop(fb.ORDER_LOGINS_ENV, None)

    def binder(self, apply=True, sources=True, **kwargs):
        kwargs.setdefault("run_as", "example-user")  # a plan needs it
        return fb.Binder("org", self.host, sources=self.sources if sources else None, pack_dir=Path("/pack"), home=self.home, apply=apply, **kwargs)

    def run_all(self, **kwargs):
        lines = []
        code = self.binder(**kwargs).all(lines.append)
        return code, {line["repo"]: line for line in lines}

    def test_event_bindings_without_a_sources_file_are_reported_and_fail_the_run(self):
        self.host.add("prod", descriptor=PRODUCT)
        self.host.add("site", descriptor=SITE)
        before = self.sources.read_text()
        code, lines = self.run_all(apply=False, sources=False)
        self.assertEqual(code, 1)
        self.assertEqual([(lines[r]["action"], lines[r]["codes"]) for r in ("org/prod", "org/site")],
                         [("would_bind", ["sources_not_set"])] * 2)
        code, lines = self.run_all(sources=False)
        self.assertEqual(code, 1)
        self.assertEqual([(lines[r]["action"], lines[r]["codes"]) for r in ("org/prod", "org/site")],
                         [("bound", ["sources_not_set"])] * 2)
        self.assertTrue((self.home / "triggers" / "radio-cps-factory-org-prod-run-ended.json").exists())
        self.assertTrue((self.home / "bindings" / "org" / "prod" / "radio-cps-factory-org-prod-label.json").exists())
        self.assertEqual(self.sources.read_text(), before)
        code, lines = self.run_all(sources=False)  # a repeat run does not hide it
        self.assertEqual((code, lines["org/prod"]["action"], lines["org/prod"]["codes"]), (1, "unchanged", ["sources_not_set"]))
        code, lines = self.run_all()
        self.assertEqual((code, lines["org/prod"]["codes"], lines["org/site"]["codes"]), (0, [], []))
        events = json.loads(self.sources.read_text())["sources"][0]["config"]["bindings"]
        self.assertIn("radio-cps-factory-org-prod-label", [b["bindingId"] for b in events])

    def test_a_pack_without_event_bindings_needs_no_sources_file(self):
        self.host.no_events = {"radio-cps-factory"}
        self.host.add("prod", descriptor=PRODUCT)
        code, lines = self.run_all(sources=False)
        self.assertEqual((code, lines["org/prod"]["action"], lines["org/prod"]["codes"]), (0, "bound", []))

    def recorded_sources(self, repo, pack="radio-cps-factory"):
        entry = (self.host.state or {}).get("repos", {}).get(repo, {}).get(pack)
        return None if entry is None else entry["sources"]

    def test_a_retire_without_a_sources_file_keeps_the_event_entries_recorded_and_fails_the_run(self):
        self.host.add("prod", descriptor=PRODUCT)
        self.run_all()
        self.host.repos["prod"]["files"] = {}
        before = self.sources.read_text()
        code, lines = self.run_all(apply=False, sources=False)
        self.assertEqual((code, lines["org/prod"]["action"], lines["org/prod"]["codes"]), (1, "would_retire", ["sources_not_set"]))
        code, lines = self.run_all(sources=False)
        self.assertEqual((code, lines["org/prod"]["action"], lines["org/prod"]["codes"]), (1, "retired", ["sources_not_set"]))
        self.assertFalse(list((self.home / "triggers").glob("*.json")))
        self.assertFalse(list((self.home / "bindings").rglob("*.json")))
        self.assertEqual(self.sources.read_text(), before)
        self.assertEqual(self.recorded_sources("org/prod"), ["radio-cps-factory-org-prod-label"])
        code, lines = self.run_all(sources=False)  # a repeat run does not hide it
        self.assertEqual((code, lines["org/prod"]["action"], lines["org/prod"]["codes"]), (1, "unchanged", ["sources_not_set"]))
        code, lines = self.run_all()
        self.assertEqual((code, lines["org/prod"]["action"], lines["org/prod"]["codes"]), (0, "retired", []))
        self.assertEqual(json.loads(self.sources.read_text())["sources"][0]["config"]["bindings"], [])
        self.assertNotIn("org/prod", self.host.state["repos"])

    def test_a_retire_without_a_sources_file_and_no_event_bindings_has_no_code(self):
        self.host.no_events = {"radio-cps-factory"}
        self.host.add("prod", descriptor=PRODUCT)
        self.run_all(sources=False)
        self.host.repos["prod"]["files"] = {}
        code, lines = self.run_all(sources=False)
        self.assertEqual((code, lines["org/prod"]["action"], lines["org/prod"]["codes"]), (0, "retired", []))
        self.assertNotIn("org/prod", self.host.state["repos"])

    def test_a_run_without_a_sources_file_keeps_the_recorded_event_ids(self):
        self.host.add("prod", descriptor=PRODUCT)
        self.run_all()
        self.host.variant = 1  # the binding files and the wanted event binding change
        code, lines = self.run_all(sources=False)
        self.assertEqual((code, lines["org/prod"]["action"], lines["org/prod"]["codes"]), (1, "bound", ["sources_not_set"]))
        self.assertEqual(self.recorded_sources("org/prod"), ["radio-cps-factory-org-prod-label"])
        code, lines = self.run_all()
        self.assertEqual((code, lines["org/prod"]["action"], lines["org/prod"]["codes"]), (0, "bound", []))
        events = json.loads(self.sources.read_text())["sources"][0]["config"]["bindings"]
        self.assertEqual([(b["bindingId"], b["variant"]) for b in events], [("radio-cps-factory-org-prod-label", 1)])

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
        self.assertEqual(lines["org/prod"]["action"], "retired")
        self.assertFalse(list((self.home / "triggers").glob("radio-cps-refresh-*")))
        self.host.repos["prod"]["files"][".archon/factory.json"] = PRODUCT_REFRESH
        self.run_all()
        self.host.repos["prod"]["files"][".archon/factory.json"] = PRODUCT
        lines = self.run_all(apply=False)[1]
        self.assertEqual(lines["org/prod"]["action"], "would_retire")
        self.assertTrue(list((self.home / "triggers").glob("radio-cps-refresh-*")))
        self.assertFalse([c for c in self.host.calls if c[1:3] == ["trigger", "remove"]][1:])

    def test_a_plan_shows_the_refresh_retirement_when_the_delivery_pack_changes_too(self):
        self.host.add("prod", descriptor=PRODUCT_REFRESH)
        self.run_all()
        for path in (self.home / "bindings" / "org/prod").glob("*label.json"):
            if "refresh" not in path.name:
                path.write_text(path.read_text().replace('"inputs": {}', '"inputs": {"x": "y"}'))
        self.host.repos["prod"]["files"][".archon/factory.json"] = PRODUCT
        for apply, action in ((False, "would_bind"), (True, "bound")):
            lines = self.run_all(apply=apply)[1]
            self.assertEqual((lines["org/prod"]["action"], lines["org/prod"]["codes"]), (action, ["refresh_pack_retired"]))
        self.assertFalse(list((self.home / "triggers").glob("radio-cps-refresh-*")))

    def test_a_software_factory_descriptor_binds_with_absolute_policy_paths(self):
        self.host.add("web", descriptor=json.dumps({"schema_version": 1, "profile": "site", "land_gate": "shadow"}))
        code, lines = self.run_all()
        self.assertEqual(lines["org/web"]["action"], "bound")
        written = [json.loads(p.read_text()) for p in (self.home / "triggers").glob("*.json")]
        inputs = written[0]["binding"]["launch"]["inputs"]
        self.assertEqual(inputs["triage_policy"], "/pack/profiles/site/factory/policy/triage.md")
        self.assertEqual(inputs["test_policy"], "/pack/profiles/site/factory/policy/tests.md")
        self.assertEqual(inputs["discoveries_policy"], "/pack/profiles/site/factory/policy/discoveries.md")
        self.assertEqual(inputs["land_gate"], "shadow")  # the descriptor wins over the profile's policy
        self.assertEqual(self.run_all()[1]["org/web"]["action"], "unchanged")

    def test_every_software_factory_profile_holds_every_policy_document_a_binding_names(self):
        self.assertIn("discoveries_policy", fb.POLICY_INPUTS)
        for kind in sorted(fb.rcf.SF_PROFILES):
            folder = Path(fb.__file__).resolve().parents[1] / "profiles" / kind / "factory" / "policy"
            for name, file in fb.POLICY_INPUTS.items():
                with self.subTest(kind=kind, input=name):
                    self.assertTrue((folder / file).read_text(encoding="utf-8").strip())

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

    def test_a_repository_that_left_the_listing_is_kept_unless_asked(self):
        self.host.add("prod", descriptor=PRODUCT)
        self.run_all()
        del self.host.repos["prod"]
        code, lines = self.run_all()
        self.assertEqual((code, lines["org/prod"]["action"], lines["org/prod"]["codes"]), (0, "kept", ["repo_not_listed"]))
        self.assertTrue(list((self.home / "triggers").glob("*.json")))
        self.assertEqual(lines["org/prod"]["profile"], None)
        self.assertEqual(self.run_all(retire_missing=True)[1]["org/prod"]["action"], "retired")
        self.assertFalse(list((self.home / "triggers").glob("*.json")))

    def test_an_archived_repository_keeps_its_bindings(self):
        self.host.add("old", descriptor=PRODUCT)
        self.run_all()
        self.host.repos["old"]["archived"] = True
        code, lines = self.run_all()
        self.assertEqual((lines["org/old"]["action"], lines["org/old"]["codes"]), ("kept", ["repo_not_listed"]))
        self.assertTrue(list((self.home / "triggers").glob("*.json")))
        self.assertEqual(len(json.loads(self.sources.read_text())["sources"][0]["config"]["bindings"]), 1)

    def test_bindings_the_tool_did_not_record_are_kept(self):
        self.host.add("web", descriptor=json.dumps({"schema_version": 1, "profile": "site"}))
        self.run_all()
        self.host.state, self.host.revision = None, 0  # bound by hand: the same files, no record
        del self.host.repos["web"]["files"][".archon/factory.json"]
        code, lines = self.run_all()
        self.assertEqual((lines["org/web"]["action"], lines["org/web"]["codes"]), ("kept", ["bindings_not_ours"]))
        self.assertTrue(list((self.home / "triggers").glob("*.json")))
        self.assertFalse([c for c in self.host.calls if c[1:3] == ["trigger", "remove"]])

    def test_a_hand_written_trigger_file_is_not_the_packs_and_is_never_removed(self):
        self.host.add("prod", descriptor=PRODUCT)
        self.run_all()
        path = next((self.home / "triggers").glob("*.json"))
        value = json.loads(path.read_text())
        del value["pack"]
        path.write_text(json.dumps(value))
        del self.host.repos["prod"]["files"][".archon/factory.json"]
        self.run_all()
        self.assertTrue(path.exists())
        self.assertFalse([c for c in self.host.calls if c[1:3] == ["trigger", "remove"] and value["binding"]["bindingId"] in c])

    def test_a_hand_written_file_at_a_pack_path_refuses_the_repository_without_force(self):
        self.host.add("prod", descriptor=PRODUCT)
        base = "radio-cps-factory-org-prod-"
        mine = self.home / "triggers" / (base + "run-ended.json")
        mine.parent.mkdir(parents=True)
        mine.write_text(json.dumps({"binding": {"bindingId": "hand"}}))
        for apply in (False, True):
            code, lines = self.run_all(apply=apply)
            self.assertEqual((code, lines["org/prod"]["action"], lines["org/prod"]["codes"]), (1, "refused", ["archon_refused"]))
        self.assertEqual(json.loads(mine.read_text()), {"binding": {"bindingId": "hand"}})
        self.assertFalse(list((self.home / "bindings").rglob("*.json")))
        self.assertTrue(all("--force" not in c for c in self.host.calls))

    def test_a_hand_written_event_binding_with_a_wanted_id_refuses_and_other_ones_survive(self):
        self.host.add("prod", descriptor=PRODUCT)
        mine = {"bindingId": "radio-cps-factory-org-prod-label", "resource": "other"}
        other = {"bindingId": "hand-other", "resource": "radio-cps-factory:github.com/org/prod:x",
                 "selector": {"repository": {"host": "github.com", "path": "org/prod"}}}
        self.sources.write_text(json.dumps({"sources": [{"config": {"bindings": [mine, other]}}]}))
        before = self.sources.read_text()
        code, lines = self.run_all()
        self.assertEqual((code, lines["org/prod"]["codes"]), (1, ["binding_hand_written"]))
        self.assertEqual((self.sources.read_text(), self.host.applied(), self.host.state), (before, [], None))
        self.sources.write_text(json.dumps({"sources": [{"config": {"bindings": [other]}}]}))
        self.run_all()
        del self.host.repos["prod"]["files"][".archon/factory.json"]
        self.assertEqual(self.run_all()[1]["org/prod"]["action"], "retired")
        self.assertEqual(json.loads(self.sources.read_text())["sources"][0]["config"]["bindings"], [other])

    def test_provenance_files_that_match_the_plan_are_adopted_and_later_retired(self):
        self.host.add("prod", descriptor=PRODUCT)
        self.run_all()
        self.host.state, self.host.revision = None, 0  # bound by an earlier version of the tool
        before = len(self.host.applied())
        code, lines = self.run_all()
        self.assertEqual(lines["org/prod"]["action"], "bound")
        self.assertEqual(len(self.host.applied()), before)
        self.assertIn("org/prod", self.host.state["repos"])
        del self.host.repos["prod"]["files"][".archon/factory.json"]
        self.assertEqual(self.run_all()[1]["org/prod"]["action"], "retired")
        self.assertEqual(self.host.state, {"repos": {}})

    def test_a_refresh_pack_bound_by_hand_is_kept_when_refresh_prs_is_off(self):
        self.host.add("prod", descriptor=PRODUCT)
        self.host.written("radio-cps-refresh", "org/prod", {}, self.home / "bindings" / "org/prod")
        self.run_all()
        self.assertEqual(self.run_all()[1]["org/prod"]["action"], "unchanged")
        self.assertTrue(list((self.home / "bindings" / "org/prod").glob("radio-cps-refresh-*")))

    def test_an_unreadable_or_unwritable_record_stops_the_tool(self):
        self.host.add("prod", descriptor=PRODUCT)
        self.host.state_ok = False
        with self.assertRaises(fb.Stop):
            self.run_all()
        self.assertEqual(self.host.applied(), [])
        self.host.state_ok = True
        self.host.state = {"repos": {"org/x": "wrong"}}
        with self.assertRaises(fb.Stop):
            self.run_all()
        self.host.state = None
        binder = self.binder()
        binder.record_load()
        self.host.revision += 1  # another process wrote it first
        with self.assertRaises(fb.Stop):
            binder.remember("org/prod", "p", [])

    def test_no_archon_call_uses_force(self):
        self.host.add("prod", descriptor=PRODUCT_REFRESH)
        self.run_all()
        self.host.repos["prod"]["files"][".archon/factory.json"] = PRODUCT
        self.run_all()
        del self.host.repos["prod"]["files"][".archon/factory.json"]
        self.run_all()
        self.assertTrue(all("--force" not in c for c in self.host.calls))

    def test_the_command_line_only_plans_unless_apply_is_given(self):
        self.host.add("prod", descriptor=PRODUCT)
        with patch("builtins.print"):
            self.assertEqual(fb.main(["--owner", "org", "--run-as", "example-user", "--sources", str(self.sources),
                                      "--pack-dir", "/pack"], self.host), 0)
        self.assertFalse(list(self.home.glob("triggers")) or list(self.home.glob("bindings")))
        self.assertTrue(all("--dry-run" in c for c in self.host.applied()))
        self.assertFalse([c for c in self.host.calls if c[1:3] == ["state", "put"]])
        with self.assertRaises(SystemExit):
            fb.main(["--owner", "org", "--apply", "--dry-run"], self.host)

    def test_a_plan_without_run_as_stops_before_the_first_repository(self):
        self.host.add("prod", descriptor=PRODUCT)
        self.host.add("site", descriptor=SITE)
        lines = []
        with self.assertRaises(fb.Stop) as stop:
            self.binder(apply=False, run_as=None).all(lines.append)
        self.assertIn("--run-as", str(stop.exception))
        self.assertIn("whoami", str(stop.exception))
        self.assertEqual(lines, [])
        self.assertFalse([c for c in self.host.calls if c[1:3] == ["pack", "bindings"]])
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = fb.main(["--owner", "org", "--sources", str(self.sources), "--pack-dir", "/pack"], self.host)
        self.assertEqual((code, out.getvalue()), (1, ""))
        self.assertIn("--run-as", err.getvalue())

    def refused_with_reason(self, reason, **kwargs):
        """Run with a warn sink: the refused line keeps its code, Archon's reason goes only to the sink, and no
        refused apply or remove is tried again."""
        warned, lines = [], []
        self.host.calls.clear()
        code = self.binder(warn=warned.append, **kwargs).all(lines.append)
        tries = [tuple(c) for c in self.host.calls if c[1:3] in (["pack", "bindings"], ["trigger", "remove"]) and "--out" not in c]
        self.assertEqual(len(tries), len(set(tries)), "a refused call was tried again")
        refused = [line for line in lines if line["action"] == "refused"]
        self.assertEqual((code, [line["codes"] for line in refused]), (1, [["archon_refused"]]))
        self.assertTrue([w for w in warned if w.startswith(refused[0]["repo"] + ": ") and reason in w], warned)
        self.assertNotIn(reason, json.dumps(lines))
        return warned

    def test_archons_reason_reaches_stderr_for_a_refused_render(self):
        self.host.add("prod", descriptor=PRODUCT)
        self.host.render_fail = "Error: example render refusal"
        warned = self.refused_with_reason("Error: example render refusal")
        self.assertIn("org/prod: archon pack bindings failed: Error: example render refusal", warned)

    def test_archons_reason_reaches_stderr_for_a_refused_apply(self):
        self.host.add("prod", descriptor=PRODUCT)
        mine = self.home / "triggers" / "radio-cps-factory-org-prod-run-ended.json"
        mine.parent.mkdir(parents=True)
        mine.write_text(json.dumps({"binding": {"bindingId": "hand"}}))
        for apply in (False, True):
            warned = self.refused_with_reason("counts as written by hand", apply=apply)
            self.assertIn("--apply failed", " ".join(warned))

    def test_archons_reason_reaches_stderr_for_a_failed_trigger_remove(self):
        self.host.add("prod", descriptor=PRODUCT)
        self.run_all()
        del self.host.repos["prod"]["files"][".archon/factory.json"]
        self.host.remove_ok = False
        warned = self.refused_with_reason("example-remove-refused is locked")
        self.assertIn("archon trigger remove failed", " ".join(warned))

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

    def test_archon_0_20s_project_list_gives_the_checkouts(self):
        """Archon 0.20 names the checkout `path`, not `default_cwd`."""
        self.host.project_list = (Path(__file__).parent / "fixtures" / "archon-0.20.2-project-list.json").read_text()
        self.assertEqual(self.binder().checkouts(), {"example/other": Path("/checkouts/other"),
                                                     "example/seedsrc": Path("/checkouts/seedsrc"),
                                                     "example/tools": Path("/checkouts/tools")})
        self.host.project_list = json.dumps({"ok": False})
        with self.assertRaisesRegex(fb.Stop, "archon project list gave no readable answer"):
            self.binder().checkouts()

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

    def test_a_plan_changes_nothing(self):
        self.host.add("prod", descriptor=PRODUCT)
        code, lines = self.run_all(apply=False)
        self.assertEqual(lines["org/prod"]["action"], "would_bind")
        self.assertIsNone(self.host.state)
        self.assertTrue(all("--dry-run" in c for c in self.host.applied()))
        self.assertFalse(list((self.home / "triggers").glob("*.json")) if (self.home / "triggers").exists() else [])
        self.assertEqual(json.loads(self.sources.read_text())["sources"][0]["config"]["bindings"], [])

    def test_a_plan_keeps_bindings_it_would_retire(self):
        self.host.add("prod", descriptor=PRODUCT)
        self.run_all()
        del self.host.repos["prod"]["files"][".archon/factory.json"]
        code, lines = self.run_all(apply=False)
        self.assertEqual(lines["org/prod"]["action"], "would_retire")
        self.assertTrue(list((self.home / "triggers").glob("*.json")))
        self.assertTrue(list((self.home / "bindings").rglob("*.json")))
        self.assertFalse([c for c in self.host.calls if c[1:3] == ["trigger", "remove"]])
        del self.host.repos["prod"]
        self.assertEqual(self.run_all(apply=False, retire_missing=True)[1]["org/prod"]["action"], "would_retire")
        self.assertTrue(list((self.home / "triggers").glob("*.json")))

    def test_deny_list_variables_come_from_the_archon_env_file_and_the_environment_wins(self):
        deny = json.dumps({"schema_version": 1, "profile": "product", "deny_list_env": ["RCF_TEST_DENY"], "spec_file": "inventedterm.md"})
        self.host.add("prod", descriptor=deny)
        warned = []
        with patch.dict("os.environ"):
            os.environ.pop("RCF_TEST_DENY", None)
            lines = []
            fb.Binder("org", self.host, sources=self.sources, pack_dir=Path("/pack"), home=self.home, apply=True,
                      warn=warned.append).all(lines.append)
            self.assertEqual((lines[0]["action"], lines[0]["codes"]), ("refused", ["descriptor_unscannable"]))
            self.assertIn("RCF_TEST_DENY", " ".join(warned))
            (self.home / ".env").write_text("RCF_TEST_DENY=zzqqxx\n")
            self.assertEqual(self.run_all()[1]["org/prod"]["action"], "bound")
        with patch.dict("os.environ"):
            os.environ.pop("RCF_TEST_DENY", None)
            (self.home / ".env").write_text("export RCF_TEST_DENY='inventedterm'\n")
            warned.clear()
            lines = []
            fb.Binder("org", self.host, sources=self.sources, pack_dir=Path("/pack"), home=self.home, apply=True,
                      warn=warned.append).all(lines.append)
            self.assertEqual(lines[0]["codes"][0], "descriptor_leak")
            self.assertNotIn("inventedterm", json.dumps(lines) + " ".join(warned))
        with patch.dict("os.environ", {"RCF_TEST_DENY": "zzqqxx"}):
            self.assertEqual(self.run_all()[1]["org/prod"]["action"], "unchanged")

    def test_a_credential_named_as_a_deny_list_is_refused_and_never_read(self):
        for name in ("GH_TOKEN", "GITHUB_TOKEN", "FACTORY_GH_TOKEN", "GITHUB_APP_PRIVATE_KEY_PATH", "ANTHROPIC_API_KEY", "SSH_AUTH_SOCK", "WEBHOOK_SECRET"):
            self.host.repos.clear()
            self.host.add("prod", descriptor=json.dumps({"schema_version": 1, "profile": "product", "deny_list_env": [name]}))
            (self.home / ".env").write_text(name + "=sekritvalue\n")
            with patch.dict("os.environ"):
                os.environ.pop(name, None)
                code, lines = self.run_all()
                self.assertEqual((code, lines["org/prod"]["codes"]), (1, ["deny_list_credential"]))
                self.assertNotIn(name, os.environ)
                self.assertNotIn("sekritvalue", json.dumps(lines))

    def test_a_descriptor_with_a_malformed_oracles_value_is_refused_without_a_traceback(self):
        self.host.add("prod", descriptor=json.dumps({"schema_version": 1, "profile": "product", "oracles": 5}))
        code, lines = self.run_all()
        self.assertEqual((code, lines["org/prod"]["codes"]), (1, ["descriptor_invalid"]))

    def test_an_unreadable_archon_env_file_stops_the_tool(self):
        deny = json.dumps({"schema_version": 1, "profile": "product", "deny_list_env": ["RCF_TEST_DENY"]})
        self.host.add("prod", descriptor=deny)
        (self.home / ".env").write_bytes(b"\xff\xfe=\x80")
        with patch.dict("os.environ"):
            os.environ.pop("RCF_TEST_DENY", None)
            with self.assertRaises(fb.Stop):
                self.run_all()

    def test_a_missing_software_factory_pack_has_its_own_code(self):
        self.host.add("web", descriptor=SITE)
        self.host.missing.add(fb.SF_PACK)
        code, lines = self.run_all()
        self.assertEqual((code, lines["org/web"]["codes"]), (1, ["sf_pack_missing"]))
        self.assertEqual(self.host.applied(), [])

    def test_adopt_replaces_a_differing_entry_only_where_a_provenance_file_has_its_id(self):
        self.host.add("prod", descriptor=PRODUCT)
        self.run_all()
        events = json.loads(self.sources.read_text())["sources"][0]["config"]["bindings"]
        planned = events[0]
        edited = {**planned, "extra": True}
        self.sources.write_text(json.dumps({"sources": [{"config": {"bindings": [edited]}}]}))
        self.host.state, self.host.revision = None, 0  # written before the record existed
        code, lines = self.run_all()
        self.assertEqual((code, lines["org/prod"]["codes"]), (1, ["binding_hand_written"]))
        code, lines = self.run_all(adopt=True)
        self.assertEqual((code, lines["org/prod"]["action"]), (0, "bound"))
        self.assertEqual(json.loads(self.sources.read_text())["sources"][0]["config"]["bindings"], [planned])
        self.assertIn("org/prod", self.host.state["repos"])
        self.assertEqual(json.loads(self.sources.with_name("sources.json.bak").read_text())["sources"][0]["config"]["bindings"], [edited])
        # a pair recorded with an empty list is adopted the same way
        self.sources.write_text(json.dumps({"sources": [{"config": {"bindings": [edited]}}]}))
        self.host.state = {**self.host.state, "repos": {"org/prod": {p: {"sources": []} for p in self.host.state["repos"]["org/prod"]}}}
        code, lines = self.run_all(adopt=True)
        self.assertEqual((code, lines["org/prod"]["action"]), (0, "bound"))
        # without the provenance file the entry stays hand-written
        self.sources.write_text(json.dumps({"sources": [{"config": {"bindings": [edited]}}]}))
        self.host.state, self.host.revision = None, 0
        for path in (self.home / "bindings" / "org/prod").glob("*label.json"):
            path.unlink()
        code, lines = self.run_all(adopt=True)
        self.assertEqual(lines["org/prod"]["codes"], ["binding_hand_written"])

    def entries(self):
        return json.loads(self.sources.read_text())["sources"][0]["config"]["bindings"]

    LIMIT = {"field": "label.actor.login", "in": ["alice-example", "bob-example"]}

    def test_the_order_logins_limit_every_label_entry_and_only_when_set(self):
        self.host.add("prod", descriptor=PRODUCT)
        self.host.add("site", descriptor=SITE)
        self.run_all()
        self.assertFalse([e for e in self.entries() if self.LIMIT["field"] in json.dumps(e)])
        self.assertFalse([c for c in self.host.calls if "--labellers" in c])
        with patch.dict("os.environ", {fb.ORDER_LOGINS_ENV: "alice-example, bob-example,alice-example"}):
            code, lines = self.run_all()
        self.assertEqual((code, lines["org/prod"]["action"], lines["org/site"]["action"]), (0, "bound", "bound"))
        labels = [e for e in self.entries() if e["selector"].get("kind") == "label.changed"]
        self.assertTrue(labels)
        self.assertTrue(all(e["selector"]["predicates"][-1] == self.LIMIT for e in labels))
        for pack in (fb.RCF_PACK, fb.SF_PACK):
            self.assertTrue([e for e in labels if e["bindingId"].startswith(pack + "-")], pack)
        self.assertFalse([e for e in self.entries() if e not in labels and self.LIMIT["field"] in json.dumps(e)])
        files = [b for b in (json.loads(p.read_text())["binding"] for p in (self.home / "bindings").rglob("*.json"))
                 if b.get("selector", {}).get("kind") == "label.changed"]
        self.assertTrue(files)
        self.assertTrue(all(b["selector"]["predicates"][-1] == self.LIMIT for b in files))
        self.run_all()  # unset again: the entries the tool owns lose the limit
        self.assertFalse([e for e in self.entries() if self.LIMIT["field"] in json.dumps(e)])

    def test_the_order_logins_do_not_refuse_a_pack_without_a_label_binding(self):
        self.host.add("prod", descriptor=PRODUCT_REFRESH)
        with patch.dict("os.environ", {fb.ORDER_LOGINS_ENV: "alice-example,bob-example"}):
            code, lines = self.run_all(apply=False)
            self.assertEqual((code, lines["org/prod"]["codes"], lines["org/prod"]["action"]), (0, [], "would_bind"))
            code, lines = self.run_all()
            self.assertEqual((code, lines["org/prod"]["codes"], lines["org/prod"]["action"]), (0, [], "bound"))
            self.assertEqual(self.run_all()[1]["org/prod"]["action"], "unchanged")
        labels = [e for e in self.entries() if e["selector"]["kind"] == "label.changed"]
        self.assertTrue(labels)
        self.assertTrue(all(e["selector"]["predicates"][-1] == self.LIMIT for e in labels))
        self.assertIn("radio-cps-refresh-org-prod-after-merge", [e["bindingId"] for e in self.entries()])
        for folder, names in (("bindings/org/prod", ["after-merge", "run-ended"]), ("triggers", ["run-ended"])):
            self.assertEqual(sorted(p.name for p in (self.home / folder).glob("radio-cps-refresh-*")),
                             ["radio-cps-refresh-org-prod-" + n + ".json" for n in names])
        self.assertFalse([c for c in self.host.calls if fb.REFRESH_PACK in c and "--labellers" in c])

    def test_another_refusal_by_archon_stays_a_refusal_with_the_order_logins(self):
        self.host.add("prod", descriptor=PRODUCT_REFRESH)
        self.host.missing.add(fb.REFRESH_PACK)
        with patch.dict("os.environ", {fb.ORDER_LOGINS_ENV: "alice-example,bob-example"}):
            code, lines = self.run_all()
        self.assertEqual((code, lines["org/prod"]["codes"], lines["org/prod"]["action"]), (1, ["archon_refused"], "refused"))

    def test_the_order_logins_come_from_the_archon_env_file(self):
        self.host.add("prod", descriptor=PRODUCT)
        (self.home / ".env").write_text(fb.ORDER_LOGINS_ENV + "=alice-example,bob-example\n")
        with patch.dict("os.environ"):
            self.run_all()
        self.assertIn(self.LIMIT, [p for e in self.entries() for p in e["selector"].get("predicates", [])])

    def limited_by_hand(self, change=None):
        """The repository's label entry, limited by hand and not recorded by the tool."""
        self.host.add("prod", descriptor=PRODUCT)
        self.run_all()
        entries = self.entries()
        for e in entries:
            if e["bindingId"].endswith("-label"):
                e["selector"]["predicates"].append(dict(self.LIMIT))
                e.update(change or {})
        self.sources.write_text(json.dumps({"sources": [{"config": {"bindings": entries}}]}))
        self.host.state, self.host.revision = None, 0
        return self.sources.read_text()

    def test_an_entry_with_the_same_order_limit_is_bound_and_keeps_the_limit(self):
        before = self.limited_by_hand()
        with patch.dict("os.environ", {fb.ORDER_LOGINS_ENV: "alice-example,bob-example"}):
            code, lines = self.run_all(apply=False)
            self.assertEqual((code, lines["org/prod"]["action"], lines["org/prod"]["codes"]), (0, "would_bind", []))
            self.assertEqual(self.sources.read_text(), before)
            code, lines = self.run_all()
        self.assertEqual((code, lines["org/prod"]["action"], lines["org/prod"]["codes"]), (0, "bound", []))
        self.assertEqual(json.loads(self.sources.read_text()), json.loads(before))
        self.assertIn("radio-cps-factory-org-prod-label", self.recorded_sources("org/prod"))

    def test_an_entry_that_differs_from_the_limited_one_is_still_hand_written(self):
        limit = {"field": "label.actor.login", "in": ["bob-example"]}
        for setting, change in (("alice-example,bob-example", {"resource": "other"}),
                                ("alice-example,bob-example", "limit"),
                                ("", None)):
            with self.subTest(setting=setting, change=change):
                self.setUp()
                if change == "limit":
                    self.limited_by_hand()
                    entries = self.entries()
                    for e in entries:
                        if e["bindingId"].endswith("-label"):
                            e["selector"]["predicates"][-1] = limit
                    self.sources.write_text(json.dumps({"sources": [{"config": {"bindings": entries}}]}))
                else:
                    self.limited_by_hand(change)
                before = self.sources.read_text()
                with patch.dict("os.environ", {fb.ORDER_LOGINS_ENV: setting}):
                    code, lines = self.run_all()
                self.assertEqual((code, lines["org/prod"]["codes"]), (1, ["binding_hand_written"]))
                self.assertEqual(self.sources.read_text(), before)

    def test_a_malformed_order_logins_value_stops_before_anything_is_written(self):
        self.host.add("prod", descriptor=PRODUCT)
        before = self.sources.read_text()
        for value in (",", "zqx yzq", " , zqx-example", "zqx-example,,bob-example", "-zqx"):
            with self.subTest(value=value), patch.dict("os.environ", {fb.ORDER_LOGINS_ENV: value}):
                with self.assertRaises(fb.Stop) as stop:
                    self.run_all()
                self.assertIn(fb.ORDER_LOGINS_ENV, str(stop.exception))
                self.assertNotIn("zqx", str(stop.exception))
        self.assertEqual((self.sources.read_text(), self.host.calls, self.host.state), (before, [], None))

    def test_a_write_error_after_apply_stops_with_the_file_and_what_was_applied(self):
        self.host.add("prod", descriptor=PRODUCT)
        original = fb.atomic_write

        def failing(path, value):
            if path == self.sources:
                raise OSError(13, "Permission denied", str(path))
            original(path, value)
        with patch.object(fb, "atomic_write", failing):
            with self.assertRaises(fb.Stop) as caught:
                self.run_all()
            self.assertIn(str(self.sources), str(caught.exception))
            self.assertIn("Archon applied", str(caught.exception))
            with patch("builtins.print"):
                self.assertEqual(fb.main(["--owner", "org", "--apply", "--sources", str(self.sources), "--pack-dir", "/pack"], self.host), 1)
        self.assertIsNone(self.host.state)
        self.assertEqual(self.run_all()[1]["org/prod"]["action"], "bound")
        self.assertIn("org/prod", self.host.state["repos"])

    def test_a_failed_trigger_file_write_is_repaired_by_the_next_apply(self):
        self.host.add("prod", descriptor=SITE)
        original = fb.atomic_write

        def failing(path, value):
            if path.parent == self.home / "triggers":
                raise OSError(13, "Permission denied", str(path))
            original(path, value)
        with patch.object(fb, "atomic_write", failing):
            with self.assertRaises(fb.Stop):
                self.run_all()
        self.assertEqual(self.run_all()[1]["org/prod"]["action"], "bound")
        written = [json.loads(p.read_text()) for p in (self.home / "triggers").glob("*.json")]
        self.assertTrue(written and all(v["binding"]["launch"]["inputs"] for v in written))
        self.assertEqual(self.run_all()[1]["org/prod"]["action"], "unchanged")

    def test_a_write_error_while_retiring_stops_and_keeps_the_pair_recorded(self):
        self.host.add("prod", descriptor=PRODUCT)
        self.run_all()
        del self.host.repos["prod"]["files"][".archon/factory.json"]
        unlink = Path.unlink

        def failing(path, *args, **kwargs):
            if self.home / "bindings" in path.parents:
                raise OSError(13, "Permission denied", str(path))
            unlink(path, *args, **kwargs)
        with patch.object(Path, "unlink", failing):
            with self.assertRaises(fb.Stop) as caught:
                self.run_all()
        self.assertIn(str(self.home / "bindings"), str(caught.exception))
        self.assertIn("Archon removed the triggers", str(caught.exception))
        self.assertIn("org/prod", self.host.state["repos"])
        self.assertEqual(self.run_all()[1]["org/prod"]["action"], "retired")

    def sources_of(self, repo):
        return [b for b in json.loads(self.sources.read_text())["sources"][0]["config"]["bindings"]
                if b["selector"]["repository"]["path"] == repo]

    def land_queue_trigger(self):
        path = self.home / "triggers" / (LAND_QUEUE_TRIGGER + ".json")
        return json.loads(path.read_text()) if path.exists() else None

    def test_merge_queue_installs_the_run_ended_trigger_after_the_land_run(self):
        self.host.add("factory", descriptor=PACK_QUEUE)
        with patch.dict("os.environ"):
            os.environ.pop("GITHUB_APP_SLUG", None)
            (self.home / ".env").write_text("GITHUB_APP_SLUG=example-factory\n")
            code, lines = self.run_all(apply=False)
            self.assertEqual((code, lines["org/factory"]["action"]), (0, "would_bind"))
            self.assertIsNone(self.land_queue_trigger())
            code, lines = self.run_all()
            self.assertEqual((code, lines["org/factory"]["action"], lines["org/factory"]["codes"]), (0, "bound", []))
            self.assertFalse(self.host.applied("radio-cps-factory"))
            trigger = self.land_queue_trigger()
            self.assertEqual(trigger["on"], {"runEnded": {"workflowName": LAND, "outcome": "stop",
                                                          "inputs": {"pr": {"result": "/change"}}}})
            binding = trigger["binding"]
            self.assertEqual((binding["bindingId"], trigger["sourceInstanceId"]), (LAND_QUEUE_TRIGGER, LAND_QUEUE_TRIGGER))
            self.assertEqual(binding["launch"], {"cwd": "/checkouts/x", "workflowName": "rcf-land-queue",
                                                 "inputs": {"repo": "org/factory", "app_login": "example-factory[bot]",
                                                            "profile": "pack"},
                                                 "isolation": {"kind": "default"}})
            self.assertEqual((binding["hostId"], binding["runAsUserId"]), ("example-host", "example-user"))
            self.assertEqual((binding["resource"], binding["capacity"], binding["overlap"]),
                             ("radio-cps-factory:github.com/org/factory:land-queue", 1, "queue"))
            self.assertEqual(trigger["pack"], {"key": "radio-cps-factory", "repository": "github.com/org/factory",
                                               "binding": "land-queue-after-land"})
            self.assertEqual(self.workflows_of("org/factory"), ["rcf-item-title"] * 3)  # no source entry of the step
            files = sorted(p.name for p in (self.home / "bindings" / "org/factory").glob("radio-cps-factory-*"))
            self.assertEqual(files, sorted("radio-cps-factory-org-factory-" + n + ".json" for n in ITEM_TITLE))
            sf_inputs = [json.loads(p.read_text())["binding"]["launch"]["inputs"]
                         for p in (self.home / "triggers").glob(fb.SF_PACK + "-*.json")]
            self.assertTrue(sf_inputs and all("merge_queue" not in i for i in sf_inputs))
            self.assertEqual(self.run_all()[1]["org/factory"]["action"], "unchanged")
            self.host.repos["factory"]["files"][".archon/factory.json"] = json.dumps({"schema_version": 1, "profile": "pack"})
            code, lines = self.run_all()
            self.assertEqual((code, lines["org/factory"]["action"], lines["org/factory"]["codes"]), (0, "retired", []))
            self.assertIsNone(self.land_queue_trigger())
            self.assertIn(["archon", "trigger", "remove", LAND_QUEUE_TRIGGER], self.host.calls)
            self.assertEqual(self.workflows_of("org/factory"), ["rcf-item-title"] * 3)  # the item title stays

    def test_a_trigger_archon_refuses_is_removed_and_fails_the_run(self):
        self.host.add("factory", descriptor=PACK_QUEUE)
        self.host.problem = "outcome 'stop' is not one the land workflow completes with"
        with patch.dict("os.environ", {"GITHUB_APP_SLUG": "example-factory"}):
            code, lines = self.run_all()
            self.assertEqual((code, lines["org/factory"]["action"], lines["org/factory"]["codes"]),
                             (1, "bound", ["land_queue_refused"]))
            self.assertIsNone(self.land_queue_trigger())
            self.assertNotIn("outcome", json.dumps(lines))
            self.host.problem = None  # a later run tries again
            code, lines = self.run_all()
            self.assertEqual((code, lines["org/factory"]["action"], lines["org/factory"]["codes"]), (0, "bound", []))
            self.assertIsNotNone(self.land_queue_trigger())

    def test_without_a_land_trigger_to_follow_nothing_is_written_and_the_run_fails(self):
        self.host.add("factory", descriptor=PACK_QUEUE)
        self.host.land = False
        with patch.dict("os.environ", {"GITHUB_APP_SLUG": "example-factory"}):
            code, lines = self.run_all()
        self.assertEqual((code, lines["org/factory"]["codes"]), (1, ["land_queue_refused"]))
        self.assertIsNone(self.land_queue_trigger())
        self.assertFalse([c for c in self.host.calls if c[1:3] == ["trigger", "add"]])

    def test_the_old_land_queue_event_bindings_are_removed(self):
        self.host.add("factory", descriptor=PACK_QUEUE)
        old = "radio-cps-factory-org-factory-land-queue-from-review"
        entry = {"bindingId": old, "selector": {"repository": {"host": "github.com", "path": "org/factory"}}}
        self.sources.write_text(json.dumps({"sources": [{"config": {"bindings": [entry]}}]}))
        folder = self.home / "bindings" / "org" / "factory"
        folder.mkdir(parents=True)
        (folder / (old + ".json")).write_text(json.dumps({"binding": entry, "pack": {
            "key": "radio-cps-factory", "repository": "github.com/org/factory", "binding": "land-queue-from-review"}}))
        self.host.state = {"repos": {"org/factory": {"radio-cps-factory": {"sources": [old]}}}}
        with patch.dict("os.environ", {"GITHUB_APP_SLUG": "example-factory"}):
            code, lines = self.run_all(sources=False)  # without the sources file the recorded entry stays
            self.assertEqual((code, lines["org/factory"]["codes"]), (1, ["sources_not_set"]))
            self.assertFalse((folder / (old + ".json")).exists())
            self.assertEqual(self.recorded_sources("org/factory"), [old])
            code, lines = self.run_all()
            self.assertEqual((code, lines["org/factory"]["action"], lines["org/factory"]["codes"]), (0, "bound", []))
        self.assertNotIn(old, [b["bindingId"] for b in self.sources_of("org/factory")])
        self.assertEqual(sorted(self.recorded_sources("org/factory")), sorted("radio-cps-factory-org-factory-" + n for n in ITEM_TITLE))
        self.assertIsNotNone(self.land_queue_trigger())

    def test_a_retired_land_queue_has_its_code_when_the_factory_pack_changes_too(self):
        self.host.add("factory", descriptor=PACK_QUEUE)
        with patch.dict("os.environ", {"GITHUB_APP_SLUG": "example-factory"}):
            self.run_all()
            self.host.repos["factory"]["files"][".archon/factory.json"] = json.dumps(
                {"schema_version": 1, "profile": "pack", "merge_queue": False, "shadows": "on"})
            lines = self.run_all()[1]
        self.assertEqual((lines["org/factory"]["action"], lines["org/factory"]["codes"]), ("bound", ["land_queue_retired"]))
        self.assertIsNone(self.land_queue_trigger())

    def test_merge_queue_needs_land_gate_policy(self):
        self.host.add("factory", descriptor=json.dumps({"schema_version": 1, "profile": "pack", "merge_queue": True,
                                                        "land_gate": "shadow"}))
        with patch.dict("os.environ", {"GITHUB_APP_SLUG": "example-factory"}):
            code, lines = self.run_all()
        self.assertEqual((code, lines["org/factory"]["codes"]), (0, []))
        self.assertEqual(self.workflows_of("org/factory"), ["rcf-item-title"] * 3)
        self.assertIsNone(self.land_queue_trigger())

    def test_merge_queue_without_the_app_slug_binds_the_factory_and_fails_the_run(self):
        self.host.add("factory", descriptor=PACK_QUEUE)
        with patch.dict("os.environ"):
            os.environ.pop("GITHUB_APP_SLUG", None)
            code, lines = self.run_all()
        self.assertEqual((code, lines["org/factory"]["action"], lines["org/factory"]["codes"]),
                         (1, "bound", ["app_login_unset"]))
        self.assertEqual(self.workflows_of("org/factory"), ["rcf-item-title"] * 3)
        self.assertIsNone(self.land_queue_trigger())

    def test_an_rcf_repository_never_gets_the_land_queue_or_the_item_title(self):
        self.host.add("prod", descriptor=PRODUCT)
        self.assertEqual(self.run_all()[1]["org/prod"]["action"], "bound")
        self.assertEqual([b["bindingId"] for b in self.sources_of("org/prod")], ["radio-cps-factory-org-prod-label"])
        self.assertFalse(list((self.home / "triggers").glob("*land-queue*")))
        self.assertFalse([c for c in self.host.calls if c[1:3] == ["trigger", "add"]])

    def workflows_of(self, repo):
        """The delivery pack's workflows in the repository's source entries."""
        return sorted(b["launch"]["workflowName"] for b in self.sources_of(repo) if b["bindingId"].startswith("radio-cps-factory-"))

    def test_every_software_factory_repository_gets_the_item_title_bindings_and_nothing_else_of_the_pack(self):
        for name in ("web", "api", "tools"):
            self.host.add(name, descriptor=json.dumps({"schema_version": 1, "profile": {"web": "site", "api": "service",
                                                                                        "tools": "pack"}[name]}))
        code, lines = self.run_all()
        self.assertEqual(code, 0)
        for name in ("web", "api", "tools"):
            repo = "org/" + name
            self.assertEqual(lines[repo]["action"], "bound")
            titles = [b for b in self.sources_of(repo) if b["launch"].get("workflowName") == "rcf-item-title"]
            self.assertEqual(sorted(b["bindingId"] for b in titles),
                             sorted("radio-cps-factory-org-" + name + "-" + n for n in ITEM_TITLE))
            for binding in titles:
                self.assertEqual(binding["launch"]["inputs"], {})  # no land-queue input, no Software Factory setting
                self.assertEqual((binding["resource"], binding["capacity"]),
                                 ("radio-cps-factory:github.com/" + repo + ":item-title", 1))
            self.assertEqual(self.workflows_of(repo), ["rcf-item-title"] * 3)
            self.assertFalse(list((self.home / "triggers").glob("radio-cps-factory-*")))
        self.assertEqual(self.run_all()[1]["org/web"]["action"], "unchanged")

    def test_the_short_name_is_no_launch_input_of_the_software_factory(self):
        self.host.add("web", descriptor=json.dumps({"schema_version": 1, "profile": "site", "short_name": "web"}))
        self.assertEqual(self.run_all()[1]["org/web"]["action"], "bound")
        inputs = [json.loads(p.read_text())["binding"]["launch"]["inputs"] for p in (self.home / "triggers").glob("*.json")]
        self.assertTrue(inputs and all("short_name" not in i for i in inputs))

    def test_a_software_factory_repository_that_loses_its_descriptor_loses_the_item_title(self):
        self.host.add("web", descriptor=SITE)
        self.run_all()
        del self.host.repos["web"]["files"][".archon/factory.json"]
        self.assertEqual(self.run_all()[1]["org/web"]["action"], "retired")
        self.assertEqual(self.sources_of("org/web"), [])
        self.assertFalse(list((self.home / "bindings" / "org/web").glob("radio-cps-factory-*")))

    def test_a_repository_that_moves_to_a_software_factory_profile_keeps_only_the_item_title(self):
        self.host.add("web", descriptor=PRODUCT)
        self.run_all()
        self.assertTrue(list((self.home / "triggers").glob("radio-cps-factory-org-web-*")))
        self.host.repos["web"]["files"][".archon/factory.json"] = SITE
        self.assertEqual(self.run_all()[1]["org/web"]["action"], "bound")
        self.assertFalse(list((self.home / "triggers").glob("radio-cps-factory-org-web-*")))
        files = sorted(p.name for p in (self.home / "bindings" / "org/web").glob("radio-cps-factory-*"))
        self.assertEqual(files, sorted("radio-cps-factory-org-web-" + n + ".json" for n in ITEM_TITLE))
        self.assertEqual(self.workflows_of("org/web"), ["rcf-item-title"] * 3)

    def test_merge_queue_must_be_a_boolean(self):
        self.host.add("factory", descriptor=json.dumps({"schema_version": 1, "profile": "pack", "merge_queue": "yes"}))
        code, lines = self.run_all()
        self.assertEqual((code, lines["org/factory"]["action"], lines["org/factory"]["codes"]),
                         (1, "refused", ["descriptor_invalid"]))
        self.assertEqual(self.host.applied(), [])

    def test_a_failed_atomic_write_leaves_no_temporary_file_and_names_the_target(self):
        target = self.home / "out" / "x.json"
        with patch.object(os, "replace", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(OSError) as caught:
                fb.atomic_write(target, {})
        self.assertEqual(caught.exception.filename, str(target))
        self.assertEqual(list(target.parent.glob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
