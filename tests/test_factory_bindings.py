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
        self.event_fail = None  # Archon's error text for an `event add` it refuses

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
        for value in files.values():  # as Archon's --labellers does: a setting beside the binding
            if labellers and value["binding"].get("selector", {}).get("kind") == "label.changed":
                value["settings"] = {"labellers": labellers}
        return files

    def written(self, pack, repo, inputs, out, labellers=None):
        files = self.built(pack, repo, labellers)
        for name, value in files.items():
            (out / name).parent.mkdir(parents=True, exist_ok=True)
            (out / name).write_text(json.dumps(value))
        return files

    def events(self):
        """The registered event binding files, by path."""
        return {p: json.loads(p.read_text()) for p in sorted((self.home / "events" / "bindings").glob("*.json"))}

    def event(self, args):
        if args[1] == "add":
            if self.event_fail:
                return {"code": 1, "out": "", "err": self.event_fail}
            given = json.loads(Path(args[2]).read_text())
            held = {v["binding"]["bindingId"]: (p, v) for p, v in self.events().items()}
            path, before = held.get(given["binding"]["bindingId"],
                                    (self.home / "events" / "bindings" / (given["binding"]["bindingId"] + ".json"), {}))
            settings = {**before.get("settings", {}), **given.get("settings", {})}  # Archon keeps the settings it holds
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({**{k: v for k, v in given.items() if k != "settings"}, "version": 1,
                                        "sourceInstanceId": "github", **({"settings": settings} if settings else {})}))
            return {"code": 0, "out": "", "err": ""}
        found = [p for p, v in self.events().items() if v["binding"]["bindingId"] == args[2]]
        for path in found:
            path.unlink()
        return {"code": 0 if found else 1, "out": "", "err": "" if found else "Error: No event binding"}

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
        if args[0] == "event":
            return self.event(args)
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
            if self.render_fail:
                return {"code": 1, "out": "", "err": self.render_fail}
            assert "--apply" not in args and "--force" not in args, args
            self.written(pack, repo, {}, Path(args[args.index("--out") + 1]), labellers)
            return {"code": 0, "out": "", "err": ""}
        raise AssertionError(args)

    def applied(self, pack=None):
        """The event bindings the tool registered, in order: one per label binding of a repository."""
        return [c for c in self.calls if c[1:3] == ["event", "add"] and (pack is None or Path(c[3]).name.startswith(pack + "-"))]


class BindingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="rcf-bindings-test-")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.host = Host(self.home)
        env = patch.dict("os.environ", {"ARCHON_CLI_COMMAND": json.dumps(["archon"])})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(fb.ORDER_LOGINS_ENV, None)

    def binder(self, apply=True, **kwargs):
        kwargs.setdefault("run_as", "example-user")  # a plan needs it
        return fb.Binder("org", self.host, pack_dir=Path("/pack"), home=self.home, apply=apply, **kwargs)

    def entries(self):
        """The bindings of the registered event files."""
        return [v["binding"] for v in self.host.events().values()]

    def carried(self, change=None, settings=None):
        """Replace the label event of org/prod by one as `archon event move` carries it over: without provenance."""
        path, value = next((p, v) for p, v in self.host.events().items() if v["binding"]["bindingId"].endswith("-prod-label"))
        value = {"version": 1, "sourceInstanceId": "github", "binding": {**value["binding"], **(change or {})},
                 **({"settings": settings} if settings else {})}
        path.write_text(json.dumps(value))
        return path

    def run_all(self, **kwargs):
        lines = []
        code = self.binder(**kwargs).all(lines.append)
        return code, {line["repo"]: line for line in lines}

    def recorded_sources(self, repo, pack="radio-cps-factory"):
        entry = (self.host.state or {}).get("repos", {}).get(repo, {}).get(pack)
        return None if entry is None else entry["sources"]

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
        events = self.entries()
        self.assertEqual([b["bindingId"] for b in events], ["radio-cps-factory-org-prod-label"])
        before = len(self.host.applied())
        self.assertEqual(self.run_all()[1]["org/prod"]["action"], "unchanged")
        self.assertEqual(len(self.host.applied()), before)

    def test_the_refresh_pack_follows_refresh_prs(self):
        self.host.add("prod", descriptor=PRODUCT_REFRESH)
        self.run_all()
        self.assertEqual(len(self.host.applied("radio-cps-refresh")), 1)
        self.assertIn("radio-cps-refresh-org-prod-after-merge", [b["bindingId"] for b in self.entries()])
        self.host.repos["org/prod".split("/")[1]]["files"][".archon/factory.json"] = PRODUCT
        code, lines = self.run_all()
        self.assertEqual(lines["org/prod"]["action"], "retired")
        self.assertFalse(list((self.home / "triggers").glob("radio-cps-refresh-*")))
        self.assertNotIn("radio-cps-refresh-org-prod-after-merge", [b["bindingId"] for b in self.entries()])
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
        self.assertEqual(self.entries(), [])

    def test_a_repository_with_an_underscore_is_bound_and_retired(self):
        self.host.add("my_repo", descriptor=PRODUCT)
        self.run_all()
        self.assertEqual(len(self.entries()), 1)
        self.run_all()
        self.assertEqual(len(self.entries()), 1)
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
        events = self.entries()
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
        self.assertEqual(len(self.entries()), 1)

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
            self.assertEqual((code, lines["org/prod"]["action"], lines["org/prod"]["codes"]), (1, "refused", ["binding_hand_written"]))
        self.assertEqual(json.loads(mine.read_text()), {"binding": {"bindingId": "hand"}})
        self.assertEqual(self.entries(), [])
        self.assertFalse(list((self.home / "bindings").rglob("*.json")))
        self.assertTrue(all("--force" not in c for c in self.host.calls))

    def test_a_hand_written_event_binding_with_a_wanted_id_refuses_and_other_ones_survive(self):
        self.host.add("prod", descriptor=PRODUCT)
        self.run_all()
        mine = self.carried({"resource": "other"})
        other = mine.with_name("other.json")
        other.write_text(json.dumps({"version": 1, "sourceInstanceId": "github", "binding": {
            "bindingId": "hand-other", "selector": {"repository": {"host": "github.com", "path": "org/prod"}}}}))
        before = mine.read_text()
        self.host.state, self.host.revision = None, 0
        self.host.calls.clear()
        code, lines = self.run_all()
        self.assertEqual((code, lines["org/prod"]["codes"]), (1, ["binding_hand_written"]))
        self.assertEqual((mine.read_text(), self.host.applied(), self.host.state), (before, [], None))
        code, lines = self.run_all(adopt=True)  # the binding file with the pack's provenance has its id
        self.assertEqual((code, lines["org/prod"]["action"]), (0, "bound"))
        self.assertNotIn("other", [b.get("resource") for b in self.entries()])
        del self.host.repos["prod"]["files"][".archon/factory.json"]
        self.assertEqual(self.run_all()[1]["org/prod"]["action"], "retired")
        self.assertEqual([b["bindingId"] for b in self.entries()], ["hand-other"])

    def test_adopt_needs_a_binding_file_with_the_packs_provenance(self):
        self.host.add("prod", descriptor=PRODUCT)
        self.run_all()
        self.carried({"resource": "other"})
        self.host.state, self.host.revision = None, 0
        for path in (self.home / "bindings" / "org/prod").glob("*label.json"):
            path.unlink()
        self.assertEqual(self.run_all(adopt=True)[1]["org/prod"]["codes"], ["binding_hand_written"])

    def test_event_bindings_that_event_move_carried_over_get_their_provenance_and_the_wanted_content(self):
        """`archon event move` writes no provenance; Archon's own --apply refuses such a binding with launch inputs."""
        self.host.add("prod", descriptor=PRODUCT)
        self.run_all()
        for change, state in ((None, None), ({"variant": "older"}, self.host.state)):
            with self.subTest(change=change):
                path = self.carried(change)
                self.host.state = state
                self.assertEqual(self.run_all()[1]["org/prod"]["action"], "bound")
                value = json.loads(path.read_text())
                self.assertEqual((value["pack"]["key"], value["binding"]["variant"]), ("radio-cps-factory", 0))
                self.assertEqual(self.run_all()[1]["org/prod"]["action"], "unchanged")

    def test_a_pack_update_reaches_files_with_launch_inputs_and_a_lost_registration_is_repaired(self):
        self.host.add("web", descriptor=SITE)
        self.run_all()
        self.host.variant = 1
        self.assertEqual(self.run_all()[1]["org/web"]["action"], "bound")
        label = next(b for b in self.entries() if b["bindingId"].endswith("-web-label"))
        self.assertEqual((label["variant"], bool(label["launch"]["inputs"]["land_policy"])), (1, True))
        trigger = next((self.home / "triggers").glob("*run-ended.json"))
        before = trigger.read_text()
        trigger.unlink()
        next(p for p in self.host.events() if p.name.endswith("-web-label.json")).unlink()
        self.assertEqual(self.run_all()[1]["org/web"]["action"], "bound")
        self.assertEqual(json.loads(trigger.read_text()), json.loads(before))
        self.assertIn(label, self.entries())

    def test_a_timer_binding_is_written_but_never_registered(self):
        self.host.add("prod", descriptor=PRODUCT)
        built = self.host.built

        def with_timer(pack, repo, labellers=None):
            return {**built(pack, repo, labellers), "timer.json": {
                "schedule": {"intervalSeconds": 1800}, "binding": {"bindingId": "timer", "launch": {"inputs": {}}},
                "pack": {"key": pack, "repository": "github.com/" + repo, "binding": "timer"}}}
        self.host.built = with_timer
        self.run_all()
        self.assertTrue((self.home / "bindings" / "org/prod" / "timer.json").exists())
        self.assertFalse((self.home / "triggers" / "timer.json").exists())

    def test_the_default_source_is_named_only_on_an_install_without_one(self):
        self.host.add("prod", descriptor=PRODUCT)
        self.run_all()
        self.assertEqual(self.host.applied()[0][-2:], ["--source", "github"])
        (self.home / "events" / "sources").mkdir()
        (self.home / "events" / "sources" / "mine.json").write_text("{}")
        self.host.variant = 1
        self.host.calls.clear()
        self.run_all()
        self.assertTrue(self.host.applied() and "--source" not in self.host.applied()[0])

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
            self.assertEqual(fb.main(["--owner", "org", "--run-as", "example-user",
                                      "--pack-dir", "/pack"], self.host), 0)
        self.assertFalse(list(self.home.glob("triggers")) or list(self.home.glob("bindings")))
        self.assertEqual(self.host.applied(), [])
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
            code = fb.main(["--owner", "org", "--pack-dir", "/pack"], self.host)
        self.assertEqual((code, out.getvalue()), (1, ""))
        self.assertIn("--run-as", err.getvalue())

    def refused_with_reason(self, reason, **kwargs):
        """Run with a warn sink: the refused line keeps its code, Archon's reason goes only to the sink, and no
        refused apply or remove is tried again."""
        warned, lines = [], []
        self.host.calls.clear()
        code = self.binder(warn=warned.append, **kwargs).all(lines.append)
        tries = [tuple(c) for c in self.host.calls if c[1:3] in (["event", "add"], ["trigger", "remove"])]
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

    def test_archons_reason_reaches_stderr_for_a_refused_event_add_and_the_next_run_finishes(self):
        self.host.add("prod", descriptor=PRODUCT)
        self.host.event_fail = "Error: example event refusal"
        self.assertIn("archon event add failed", " ".join(self.refused_with_reason("example event refusal")))
        self.assertFalse(list((self.home / "triggers").glob("*.json")) if (self.home / "triggers").exists() else [])
        self.host.event_fail = None
        self.assertEqual(self.run_all()[1]["org/prod"]["action"], "bound")
        self.assertEqual([b["bindingId"] for b in self.entries()], ["radio-cps-factory-org-prod-label"])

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
        self.assertEqual(self.host.applied(), [])
        self.assertFalse(list((self.home / "triggers").glob("*.json")) if (self.home / "triggers").exists() else [])
        self.assertEqual(self.entries(), [])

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
            fb.Binder("org", self.host, pack_dir=Path("/pack"), home=self.home, apply=True,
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
            fb.Binder("org", self.host, pack_dir=Path("/pack"), home=self.home, apply=True,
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

    LIMIT = {"labellers": ["alice-example", "bob-example"]}

    def test_the_order_logins_limit_every_label_binding_and_other_settings_stay(self):
        self.host.add("prod", descriptor=PRODUCT)
        self.host.add("site", descriptor=SITE)
        self.run_all()
        self.assertFalse([v for v in self.host.events().values() if "settings" in v])
        self.assertFalse([c for c in self.host.calls if "--labellers" in c])
        path = next(p for p in self.host.events() if p.name == "radio-cps-factory-org-prod-label.json")
        path.write_text(json.dumps({**json.loads(path.read_text()), "settings": {"label": "mine"}}))  # archon event set --label
        self.assertEqual(self.run_all()[1]["org/prod"]["action"], "unchanged")
        with patch.dict("os.environ", {fb.ORDER_LOGINS_ENV: "alice-example, bob-example,alice-example"}):
            code, lines = self.run_all()
            self.assertEqual((code, lines["org/prod"]["action"], lines["org/site"]["action"]), (0, "bound", "bound"))
            self.assertEqual(self.run_all()[1]["org/prod"]["action"], "unchanged")
        self.assertEqual(json.loads(path.read_text())["settings"], {"label": "mine", **self.LIMIT})
        for pack in (fb.RCF_PACK, fb.SF_PACK):
            limited = [v for v in self.host.events().values() if v["pack"]["key"] == pack and v["binding"]["selector"]["kind"] == "label.changed"]
            self.assertTrue(limited and all(v["settings"]["labellers"] == self.LIMIT["labellers"] for v in limited), pack)
        self.assertFalse([v for v in self.host.events().values() if "settings" in v and v["binding"]["selector"]["kind"] != "label.changed"])
        self.run_all()  # unset again: nothing widens who may start work
        self.assertEqual(json.loads(path.read_text())["settings"], {"label": "mine", **self.LIMIT})

    def test_the_order_logins_do_not_refuse_a_pack_without_a_label_binding(self):
        self.host.add("prod", descriptor=PRODUCT_REFRESH)
        with patch.dict("os.environ", {fb.ORDER_LOGINS_ENV: "alice-example,bob-example"}):
            code, lines = self.run_all(apply=False)
            self.assertEqual((code, lines["org/prod"]["codes"], lines["org/prod"]["action"]), (0, [], "would_bind"))
            code, lines = self.run_all()
            self.assertEqual((code, lines["org/prod"]["codes"], lines["org/prod"]["action"]), (0, [], "bound"))
            self.assertEqual(self.run_all()[1]["org/prod"]["action"], "unchanged")
        labels = [v for v in self.host.events().values() if v["binding"]["selector"]["kind"] == "label.changed"]
        self.assertTrue(labels)
        self.assertTrue(all(v["settings"] == self.LIMIT for v in labels))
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
        self.assertIn(self.LIMIT, [v.get("settings") for v in self.host.events().values()])

    def test_a_malformed_order_logins_value_stops_before_anything_is_written(self):
        self.host.add("prod", descriptor=PRODUCT)
        for value in (",", "zqx yzq", " , zqx-example", "zqx-example,,bob-example", "-zqx"):
            with self.subTest(value=value), patch.dict("os.environ", {fb.ORDER_LOGINS_ENV: value}):
                with self.assertRaises(fb.Stop) as stop:
                    self.run_all()
                self.assertIn(fb.ORDER_LOGINS_ENV, str(stop.exception))
                self.assertNotIn("zqx", str(stop.exception))
        self.assertEqual((self.host.calls, self.host.state), ([], None))

    def test_a_write_error_stops_with_the_file_and_nothing_is_recorded(self):
        self.host.add("prod", descriptor=PRODUCT)
        with patch.object(fb, "atomic_write", side_effect=OSError(13, "Permission denied", "/example/file")):
            with self.assertRaises(fb.Stop) as caught:
                self.run_all()
            self.assertIn("/example/file", str(caught.exception))
            with patch("builtins.print"):
                self.assertEqual(fb.main(["--owner", "org", "--apply", "--pack-dir", "/pack"], self.host), 1)
        self.assertIsNone(self.host.state)
        self.assertEqual(self.run_all()[1]["org/prod"]["action"], "bound")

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
        self.assertIn("Archon removed the triggers and event bindings", str(caught.exception))
        self.assertIn("org/prod", self.host.state["repos"])
        self.assertEqual(self.run_all()[1]["org/prod"]["action"], "retired")

    def sources_of(self, repo):
        return [b for b in self.entries() if b["selector"]["repository"]["path"] == repo]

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
            self.assertEqual(len(self.host.applied("radio-cps-factory")), 3)  # the item title only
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
        events = self.home / "events" / "bindings"
        events.mkdir(parents=True)
        (events / "old.json").write_text(json.dumps({"version": 1, "sourceInstanceId": "github", "binding": entry}))
        folder = self.home / "bindings" / "org" / "factory"
        folder.mkdir(parents=True)
        (folder / (old + ".json")).write_text(json.dumps({"binding": entry, "pack": {
            "key": "radio-cps-factory", "repository": "github.com/org/factory", "binding": "land-queue-from-review"}}))
        self.host.state = {"repos": {"org/factory": {"radio-cps-factory": {"sources": [old]}}}}
        with patch.dict("os.environ", {"GITHUB_APP_SLUG": "example-factory"}):
            code, lines = self.run_all()
            self.assertEqual((code, lines["org/factory"]["action"], lines["org/factory"]["codes"]), (0, "bound", []))
        self.assertFalse((folder / (old + ".json")).exists())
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
