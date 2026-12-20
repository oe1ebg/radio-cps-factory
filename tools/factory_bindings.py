#!/usr/bin/env python3
"""Bind the owner's repositories that have a factory descriptor, and retire the bindings of those that lost it.

    python3 tools/factory_bindings.py --owner <org-or-user> --run-as <user-id>            # print the plan, change nothing
    python3 tools/factory_bindings.py --owner <org-or-user> --run-as <user-id> --apply    # register and retire bindings

A plan needs --run-as: Archon refuses `--apply --dry-run` without it, and a plan must not create an Archon user, so
without it the tool stops before the first repository. `archon trigger whoami` prints the id.

A repository holds `.archon/factory.json` (docs/profiles.md). For each repository of the owner that has it on its
default branch, the tool binds the pack that runs the descriptor's profile: the rcf packs for `oracle` and `product`
(the refresh pack only where the merged policy has refresh_prs), the Archon Software Factory for `site`, `service` and
`pack`, with the profile's policy documents as absolute paths of the installed pack in the bindings' launch inputs. It
applies them with `archon pack bindings --apply`, never with `--force`: a file at a pack path without the pack's
provenance is hand-written, Archon refuses it, and the repository is refused with `archon_refused`. Whenever Archon
refuses a call for a repository, the line has `archon_refused`, and Archon's error text goes to stderr.

Two workflows of the delivery pack run only on a Software Factory repository, which gets nothing else of that pack.
Its item-title bindings (rcf-item-title, "Item titles" in docs/profiles.md) are bound for every Software Factory
repository. They are event bindings only, and Archon 0.19 refuses `--apply --only`, so the tool writes their binding
files and source entries itself. An rcf repository never gets them in its source entries.

The merge queue step (rcf-land-queue, docs/profiles.md) starts from one run-ended trigger: when the Software Factory's
land run on the repository ends `stop`, it starts rcf-land-queue with the pull request from the land result. The tool
writes that trigger itself, because a binding in .pack/pack.yaml cannot name another pack's workflow. It takes the
host, the run-as user, the checkout and the land workflow's name from Archon's rendering of the Software Factory pack's
own land trigger for the repository, installs the file with `archon trigger add`, and keeps it only when `archon
trigger check` reports no problem with it; otherwise it removes it again and reports `land_queue_refused`, as it does
when the rendering has no land trigger. It writes the trigger only where the descriptor has `merge_queue: true` and the
merged settings have `land_gate: policy`, with the App's bot login (from GITHUB_APP_SLUG), the profile and the
repository as launch inputs; without the slug the repository gets `app_login_unset`. When the switch goes off, or the
slug is unset, the trigger is retired (`land_queue_retired`). Binding files and source entries left by the step's
earlier event bindings go with the item-title subset, which is the delivery pack's whole set for the repository.

The tool changes only what it wrote. A file is the pack's only with the pack's provenance for the repository. The pairs
of repository and pack the tool manages, and the source entries it wrote, are in its own record, the install-scope state
document `rcf/factory-bindings`. A repository whose descriptor is gone loses the bindings of these packs when the
record lists them; bindings it did not record are reported as `kept` with `bindings_not_ours`. A source entry with a
wanted id that the tool did not write and that differs is hand-written: the repository is refused with
`binding_hand_written`, unless `--adopt` is given and Archon's binding file with the pack's provenance carries the same id.
FACTORY_ORDER_LOGINS (the environment, else <ARCHON_HOME>/.env) lists the accounts allowed to add an order label, comma
separated. When it is set, the tool passes it to `archon pack bindings --labellers`, so every label binding, its binding
file and its source entry, carries Archon's `label.actor.login` limit, and an existing entry with that same limit is not
hand-written; a malformed value stops the tool. The tool passes it only for a pack whose bindings, as Archon renders
them, have a label binding: Archon refuses the option for any other pack.
The deny-list variables a descriptor names are read from <ARCHON_HOME>/.env when the environment does not set them;
a descriptor that names a credential variable there is refused with `deny_list_credential`. A
Software Factory pack that is not installed refuses with `sf_pack_missing`. A repository the listing no longer shows is reported as `kept` with `repo_not_listed`, and
retired only with `--retire-missing`. A repository with only the old policy file (.archon/radio-cps-factory.json) is
left alone. A repository with both files, or an invalid descriptor, is refused, and nothing of it is bound. The tool
stops when `archon trigger check` fails, the record cannot be read or written, or a file cannot be written after Archon applied, and exits 1 when a repository was
refused, or when a pack's event bindings (label intake, CI waits) were skipped because no sources file is known
(`sources_not_set`; name it with `--sources` or `$ARCHON_WEBHOOK_SOURCES`). The binding files are still written then,
and the event-binding ids recorded before stay. A retire without the file removes the triggers and binding files and
reports `sources_not_set` while recorded event entries remain; the pair stays recorded until a run with the file removes them.
It prints one JSON line per repository with fixed words and reason codes, never a descriptor value. It needs `gh` and
`archon`; run it by hand or from a scheduler.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".shared"))
import rcf  # noqa: E402

RCF_PACK, REFRESH_PACK = "radio-cps-factory", "radio-cps-refresh"
LAND_QUEUE_WORKFLOW = "rcf-land-queue"  # the merge queue step; started by the trigger bind_land_queue writes
LAND_QUEUE_BINDING = "land-queue-after-land"  # the trigger's binding name in its pack provenance
LAND_ENDED = "stop"  # GitHub refuses the land run's merge with HTTP 405 under a merge queue rule, and land ends `stop`
LAND_PR = "/change"  # the land result's `change` is the pull request's URL
LAND_QUEUE_REFUSED = "land_queue_refused"
ITEM_TITLE_WORKFLOW = "rcf-item-title"  # its bindings in .pack/pack.yaml title the Software Factory's items
SF_PACK = "dynamous-community.archon-software-factory"
HOST = "github.com"
POLICY_INPUTS = {"triage_policy": "triage.md", "build_policy": "build.md", "test_policy": "tests.md",
                 "review_policy": "review.md", "land_policy": "land.md", "discoveries_policy": "discoveries.md"}
RECORD = "rcf/factory-bindings"
SOURCES_NOT_SET = "sources_not_set"
ORDER_LOGINS_ENV = "FACTORY_ORDER_LOGINS"  # the accounts allowed to add an order label, install-wide
LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}(?:\[bot\])?")
FAILING_CODES = frozenset({SOURCES_NOT_SET, "app_login_unset", LAND_QUEUE_REFUSED})  # codes that fail the run without refusing the repository
Run = Callable[..., dict[str, Any]]


CREDENTIAL_ENVS = frozenset({*rcf.SECRET_ENVS, *rcf.TOOL_FILE_ENVS, "WEBHOOK_SECRET"})


class Stop(Exception):
    """The tool cannot go on: `archon trigger check` failed, or a call that decides what is bound failed."""


class Refused(ValueError):
    """The repository is refused with a reason code of its own."""
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def run(argv: list[str], cwd: Path | None = None, input: str | None = None) -> dict[str, Any]:
    try:
        done = subprocess.run(argv, cwd=cwd, input=input, capture_output=True, text=True, encoding="utf-8", timeout=600)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"code": 127, "out": "", "err": str(exc)}
    return {"code": done.returncode, "out": done.stdout, "err": done.stderr}


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def atomic_write(path: Path, value: Any) -> None:
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8", suffix=".tmp") as handle:
            temporary = handle.name
            handle.write(json.dumps(value, indent=2) + "\n")
        os.replace(temporary, path)
    except OSError as exc:
        if temporary:
            Path(temporary).unlink(missing_ok=True)
        raise OSError(exc.errno, exc.strerror, str(path)) from None


def workflow_of(value: dict[str, Any]) -> Any:
    binding = value.get("binding")
    launch = binding.get("launch") if isinstance(binding, dict) else None
    return launch.get("workflowName") if isinstance(launch, dict) else None


def land_queue(value: dict[str, Any]) -> bool:
    """Whether a trigger file of the delivery pack is the merge queue step's."""
    return workflow_of(value) == LAND_QUEUE_WORKFLOW


def item_title(value: dict[str, Any]) -> bool:
    """Whether a binding file of the delivery pack is one of the item title's."""
    return workflow_of(value) == ITEM_TITLE_WORKFLOW


def not_sf_only(value: dict[str, Any]) -> bool:
    """The delivery pack's bindings of an rcf repository: all but those that run only on a Software Factory repository."""
    return not item_title(value)


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


class Binder:
    def __init__(self, owner: str, execute: Run = run, *, host: str | None = None, run_as: str | None = None,
                 sources: Path | None = None, pack_dir: Path | None = None, sf_pack: str = SF_PACK,
                 apply: bool = False, retire_missing: bool = False, adopt: bool = False, home: Path | None = None,
                 warn: Callable[[str], None] = lambda text: print(text, file=sys.stderr)):
        self.owner, self.run, self.host, self.run_as = owner, execute, host, run_as
        self.sources, self.sf_pack, self.apply, self.retire_missing = sources, sf_pack, apply, retire_missing
        self.adopt, self.warn = adopt, warn
        self.record: dict[str, Any] = {"repos": {}}
        self.revision = 0
        self.home = home or rcf.archon_home()
        self.pack_dir = pack_dir or self.home / "workflows" / RCF_PACK
        self.logins: list[str] | None = None  # FACTORY_ORDER_LOGINS, read by all() before anything else

    # -- Archon calls
    @staticmethod
    def refusal(what: str, got: dict[str, Any]) -> ValueError:
        """A failed Archon call as the ValueError that refuses the repository, with Archon's error text."""
        return ValueError(what + ": " + (got["err"].strip() or "exit " + str(got["code"])))

    def archon(self, *args: str, cwd: Path | None = None, input: str | None = None) -> dict[str, Any]:
        return self.run([*rcf.archon_command(), *args], cwd, input)

    def check(self, repo: str) -> None:
        if self.archon("trigger", "check")["code"] != 0:
            raise Stop("archon trigger check failed" + (" after " + repo if repo else ""))

    # -- the tool's own record of what it bound
    def record_load(self) -> None:
        got = self.archon("state", "get", RECORD, "--install", "--json")
        try:
            if got["code"] != 0:
                raise ValueError
            answer = json.loads(got["out"])
            value = answer["value"]
            revision = answer["revision"]
            if value is None:
                value = {"repos": {}}
            repos = value["repos"]
            if not (isinstance(revision, int) and isinstance(repos, dict) and all(
                    isinstance(repo, str) and isinstance(packs, dict) and all(
                        isinstance(pack, str) and isinstance(entry, dict) and isinstance(entry.get("sources"), list)
                        and all(isinstance(i, str) for i in entry["sources"]) for pack, entry in packs.items())
                    for repo, packs in repos.items())):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise Stop("The binding record cannot be read") from None
        self.record, self.revision = {"repos": repos}, revision

    def record_save(self) -> None:
        if not self.apply:
            return
        got = self.archon("state", "put", RECORD, "--install", "--if-revision", str(self.revision), "--json",
                          input=json.dumps(self.record))
        try:
            if got["code"] != 0:
                raise ValueError
            self.revision = int(json.loads(got["out"])["revision"])
        except (ValueError, KeyError, TypeError):
            raise Stop("The binding record could not be written") from None

    def recorded(self, repo: str, pack: str) -> list[str] | None:
        """The source ids the tool wrote for the pair; None when the pair is not the tool's."""
        entry = self.record["repos"].get(repo, {}).get(pack)
        return list(entry["sources"]) if entry else None

    def remember(self, repo: str, pack: str, sources: list[str]) -> None:
        self.record["repos"].setdefault(repo, {})[pack] = {"sources": sources}
        self.record_save()

    def forget(self, repo: str, pack: str) -> None:
        packs = self.record["repos"].get(repo, {})
        packs.pop(pack, None)
        if not packs:
            self.record["repos"].pop(repo, None)
        self.record_save()

    def pack_args(self, pack: str, repo: str, cwd: Path) -> list[str]:
        args = ["pack", "bindings", pack, "--repo", HOST + "/" + repo, "--cwd", str(cwd)]
        for flag, value in (("--host", self.host), ("--run-as", self.run_as)):
            if value:
                args += [flag, value]
        return args

    def limit_args(self, rendered: dict[str, dict[str, Any]]) -> list[str]:
        """The order-login limit for a pack, from Archon's rendering of it: empty when no binding starts on a label,
        because Archon then refuses the option and writes nothing."""
        if self.logins and any(v["binding"].get("selector", {}).get("kind") == "label.changed" for v in rendered.values()):
            return ["--labellers", ",".join(self.logins)]
        return []

    # -- the forge
    def listing(self) -> list[dict[str, str]]:
        got = self.run(["gh", "repo", "list", self.owner, "--no-archived", "--limit", "1000", "--json",
                        "nameWithOwner,defaultBranchRef"])
        try:
            if got["code"] != 0:
                raise ValueError
            return [{"repo": r["nameWithOwner"], "branch": r["defaultBranchRef"]["name"]}
                    for r in json.loads(got["out"]) if r.get("defaultBranchRef")]
        except (ValueError, KeyError, TypeError):
            raise Stop("gh could not list the repositories of the owner") from None

    def fetch(self, repo: str, branch: str, name: str) -> str | None:
        """The file on the default branch; None when it is absent. Any other failure raises ValueError."""
        got = self.run(["gh", "api", "-H", "Accept: application/vnd.github.raw", "repos/" + repo + "/contents/" + name
                        + "?ref=" + branch])
        if got["code"] == 0:
            return got["out"]
        if "404" in got["err"] or "Not Found" in got["err"]:
            return None
        raise ValueError("The forge answered no")

    def checkouts(self) -> dict[str, Path]:
        got = self.archon("project", "list", "--json")
        try:
            projects = json.loads(got["out"])["projects"] if got["code"] == 0 else []
            return {p["key"]: Path(p["default_cwd"]) for p in projects}
        except (ValueError, KeyError, TypeError):
            raise Stop("archon project list gave no readable answer") from None

    # -- the state of a repository
    @staticmethod
    def owned(value: Any, pack: str, repo: str) -> bool:
        """Only the pack's provenance proves that Archon wrote the file for this pack and repository."""
        named = value.get("pack") if isinstance(value, dict) else None
        return isinstance(named, dict) and named.get("key") == pack and named.get("repository") == HOST + "/" + repo

    def triggers(self, pack: str, repo: str) -> list[tuple[Path, dict[str, Any]]]:
        return self.files(self.home / "triggers", pack, repo)

    def files(self, folder: Path, pack: str, repo: str) -> list[tuple[Path, dict[str, Any]]]:
        found = []
        for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
            value = read_json(path)
            if self.owned(value, pack, repo):
                found.append((path, value))
        return found

    # -- the plugin config's event bindings
    def source_bindings(self, document: dict[str, Any]) -> list[dict[str, Any]]:
        found = [s["config"]["bindings"] for s in document.get("sources", [])
                 if isinstance(s, dict) and isinstance(s.get("config"), dict) and isinstance(s["config"].get("bindings"), list)]
        if len(found) != 1:
            raise Stop("The sources file needs exactly one source with a bindings list")
        return found[0]

    def plan_sources(self, pack: str, repo: str, wanted: list[dict[str, Any]]) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]] | None:
        """The sources file with the tool's entries of this pack and repository replaced by the wanted ones, by bindingId."""
        if self.sources is None:
            return None
        document = read_json(self.sources)
        if not isinstance(document, dict):
            raise Stop("The sources file cannot be read")
        bindings = self.source_bindings(document)
        recorded = self.recorded(repo, pack)
        ours = set(recorded or [])
        if self.adopt:
            ours |= {v["binding"].get("bindingId") for _, v in self.files(self.home / "bindings" / repo, pack, repo)}
        by_id = {b["bindingId"]: b for b in wanted}
        for entry in bindings:
            known = by_id.get(entry.get("bindingId"))
            if known is not None and entry.get("bindingId") not in ours and entry != known:
                raise Refused("binding_hand_written")
        merged: list[dict[str, Any]] = []
        for entry in bindings:  # in place, so another pack's entries never move
            if entry.get("bindingId") in by_id:
                merged.append(by_id[entry["bindingId"]])
            elif entry.get("bindingId") not in ours:
                merged.append(entry)
        merged += [b for b in wanted if b not in merged]
        return document, bindings, merged

    def write_sources(self, planned: tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]] | None) -> None:
        if planned is None or not self.apply:
            return
        document, bindings, merged = planned
        if merged == bindings:
            return
        bindings[:] = merged
        backup = self.sources.with_name(self.sources.name + ".bak")
        backup.write_text(self.sources.read_text(encoding="utf-8"), encoding="utf-8")
        atomic_write(self.sources, document)

    # -- binding one pack
    def render(self, pack: str, repo: str, cwd: Path) -> dict[str, dict[str, Any]]:
        """Archon's binding files of the pack for the repository, by file name, with the order-login limit where the
        pack has a label binding; nothing is applied."""
        rendered = self.render_with(pack, repo, cwd, [])
        limit = self.limit_args(rendered)
        return self.render_with(pack, repo, cwd, limit) if limit else rendered

    def render_with(self, pack: str, repo: str, cwd: Path, limit: list[str]) -> dict[str, dict[str, Any]]:
        with tempfile.TemporaryDirectory(prefix="rcf-bindings-") as scratch:
            wrote = self.archon(*self.pack_args(pack, repo, cwd), *limit, "--out", scratch)
            if wrote["code"] != 0:
                if pack == self.sf_pack and "No workflow pack" in wrote["err"]:
                    raise Refused("sf_pack_missing")
                raise self.refusal("archon pack bindings failed", wrote)
            found = {path.name: read_json(path) for path in sorted(Path(scratch).glob("*.json"))}
        return {name: value for name, value in found.items()
                if isinstance(value, dict) and isinstance(value.get("binding"), dict)}

    def bind_pack(self, pack: str, repo: str, cwd: Path, inputs: dict[str, Any] | None = None,
                  keep: Callable[[dict[str, Any]], bool] = lambda value: True,
                  subset: bool = False) -> tuple[bool, list[str]]:
        """(changed, codes): changed is True when it changed, or in a plan would change, something; codes holds
        sources_not_set when the pack has event bindings and no sources file is known, so they were skipped.
        Inputs go into every binding of the pack's launch (docs/profiles.md). Only the bindings `keep` accepts are
        compared and get source entries. Without `subset` Archon's `--apply` writes the pack's whole set; with it the
        tool writes the kept binding files itself, because Archon refuses `--apply --only`, and they must all be
        event bindings. The kept files are then the pack's whole set for the repository: the tool removes its other
        binding files, and its triggers but the merge queue step's (bind_land_queue)."""
        inputs = inputs or {}
        out = self.home / "bindings" / repo
        rendered = self.render(pack, repo, cwd)
        new = {}
        for name, value in rendered.items():
            if keep(value):
                value["binding"].setdefault("launch", {})["inputs"] = {**value["binding"]["launch"].get("inputs", {}), **inputs}
                new[name] = value
        if subset and any("selector" not in v["binding"] for v in new.values()):
            raise ValueError("only event bindings can be bound without archon pack bindings --apply")
        old = {p.name: v for p, v in self.files(out, pack, repo) if subset or keep(v)}
        stale = [t for t in self.triggers(pack, repo) if not land_queue(t[1])] if subset else []  # of a whole set bound before
        recorded = self.recorded(repo, pack)
        events = [dict(v["binding"]) for v in new.values() if "selector" in v["binding"]]
        codes = [SOURCES_NOT_SET] if events and self.sources is None else []
        sources = self.plan_sources(pack, repo, events)
        files_differ = new != old or bool(stale)
        if not files_differ and recorded is not None and (sources is None or sources[2] == sources[1]):
            return False, codes
        if files_differ and not subset:
            call = [*self.pack_args(pack, repo, cwd), *self.limit_args(rendered), "--apply"] + ([] if self.apply else ["--dry-run"])
            got = self.archon(*call)
            if got["code"] != 0:
                raise self.refusal("archon pack bindings --apply failed", got)
        if not self.apply:
            return True, codes
        what = "Archon applied the bindings of " + pack if files_differ else "Archon changed nothing of " + pack
        try:
            if files_differ and subset:
                for _, value in stale:
                    got = self.archon("trigger", "remove", value["binding"]["bindingId"])
                    if got["code"] != 0:
                        raise self.refusal("archon trigger remove failed", got)
                for name, value in new.items():
                    atomic_write(out / name, value)
                for name in set(old) - set(new):
                    (out / name).unlink()
            elif files_differ and inputs:
                for folder in (self.home / "triggers", out):  # out last: a failure leaves it differing, so the next run repeats
                    for path, value in self.files(folder, pack, repo):
                        launch = value["binding"].setdefault("launch", {})
                        launch["inputs"] = {**launch.get("inputs", {}), **inputs}
                        atomic_write(path, value)
            self.write_sources(sources)
        except OSError as exc:
            raise Stop(self.write_failed(what, repo, exc)) from None
        # without the sources file its entries cannot be seen or changed, so the ids recorded for them stay
        self.remember(repo, pack, [e["bindingId"] for e in events] if self.sources else (recorded or []))
        return True, codes

    def land_queue_trigger(self, repo: str, cwd: Path, inputs: dict[str, Any]) -> dict[str, Any] | None:
        """The run-ended trigger of the merge queue step, in the envelope of the Software Factory's land trigger for
        the repository; None when that rendering has no land trigger, or more than one land workflow."""
        lands = [v for v in self.render(self.sf_pack, repo, cwd).values()
                 if "on" in v and str(v["binding"].get("launch", {}).get("workflowName", "")).endswith(":land")]
        names = {v["binding"]["launch"]["workflowName"] for v in lands}
        if len(names) != 1:
            return None
        envelope = lands[0]["binding"]
        binding_id = RCF_PACK + "-" + slug(repo) + "-" + LAND_QUEUE_BINDING
        return {
            "version": 1,
            "sourceInstanceId": binding_id,
            "binding": {
                "bindingId": binding_id, "hostId": envelope.get("hostId"), "runAsUserId": envelope.get("runAsUserId"),
                "resource": RCF_PACK + ":" + HOST + "/" + repo + ":land-queue", "capacity": 1, "overlap": "queue",
                "launch": {"cwd": envelope["launch"].get("cwd"), "workflowName": LAND_QUEUE_WORKFLOW,
                           "inputs": {"repo": repo, **inputs}, "isolation": envelope["launch"].get("isolation")},
                "bindingRevision": None},
            "on": {"runEnded": {"workflowName": names.pop(), "outcome": LAND_ENDED, "inputs": {"pr": {"result": LAND_PR}}}},
            "pack": {"key": RCF_PACK, "repository": HOST + "/" + repo, "binding": LAND_QUEUE_BINDING},
        }

    def bind_land_queue(self, repo: str, cwd: Path, inputs: dict[str, Any]) -> tuple[bool, list[str]]:
        """Install the merge queue step's run-ended trigger for the repository. (changed, codes): codes holds
        land_queue_refused when there is no land trigger to follow or `archon trigger check` reports a problem with
        the trigger, which is then removed again. The pair is recorded by the item-title subset bound before."""
        value = self.land_queue_trigger(repo, cwd, inputs)
        if value is None:
            return False, [LAND_QUEUE_REFUSED]
        binding_id = value["binding"]["bindingId"]
        current = {path.name: old for path, old in self.triggers(RCF_PACK, repo)}.get(binding_id + ".json")
        if current == value:
            return False, []
        if not self.apply:
            return True, []
        with tempfile.TemporaryDirectory(prefix="rcf-bindings-") as scratch:
            path = Path(scratch) / (binding_id + ".json")
            atomic_write(path, value)
            added = self.archon("trigger", "add", str(path))["code"] == 0
        if added and self.trigger_problems(binding_id):
            got = self.archon("trigger", "remove", binding_id)
            if got["code"] != 0:
                raise self.refusal("archon trigger remove failed", got)
            added = False
        return True, [] if added else [LAND_QUEUE_REFUSED]

    def retire_land_queue(self, repo: str) -> bool:
        """Remove the merge queue step's trigger of the repository; True when there was one."""
        found = [value for _, value in self.triggers(RCF_PACK, repo) if land_queue(value)]
        for value in found if self.apply else []:
            got = self.archon("trigger", "remove", value["binding"]["bindingId"])
            if got["code"] != 0:
                raise self.refusal("archon trigger remove failed", got)
        return bool(found)

    def trigger_problems(self, binding_id: str) -> list[Any]:
        """The problems `archon trigger check` reports for a run-ended trigger; one when it does not list it."""
        got = self.archon("trigger", "check")
        try:
            entries = json.loads(got["out"])["runEnded"]
            found = [e for e in entries if e.get("bindingId") == binding_id]
        except (ValueError, KeyError, TypeError, AttributeError):
            raise Stop("archon trigger check gave no readable answer") from None
        return [p for e in found for p in e.get("problems") or []] if found else ["not_listed"]

    @staticmethod
    def write_failed(what: str, repo: str, exc: OSError) -> str:
        return (what + " for " + repo + ", but " + str(exc.filename) + " could not be written (" + str(exc.strerror)
                + "); fix it and run the tool again with --apply")

    def retire_pack(self, pack: str, repo: str) -> tuple[bool, list[str]]:
        """Remove what the tool bound for the pack and repository; nothing when the record does not list the pair.
        (changed, codes): codes holds sources_not_set when recorded source entries could not be removed because no
        sources file is known. The pair then stays recorded, so a later run with the file removes them."""
        recorded = self.recorded(repo, pack)
        if recorded is None:
            return False, []
        stranded = self.sources is None and bool(recorded)
        codes = [SOURCES_NOT_SET] if stranded else []
        present = bool(self.triggers(pack, repo) or self.files(self.home / "bindings" / repo, pack, repo))
        changed = present or not stranded
        if not self.apply:
            return changed, codes
        for _, value in self.triggers(pack, repo):
            got = self.archon("trigger", "remove", value["binding"]["bindingId"])
            if got["code"] != 0:
                raise self.refusal("archon trigger remove failed", got)
        try:
            for path, _ in self.files(self.home / "bindings" / repo, pack, repo):
                path.unlink()
            self.write_sources(self.plan_sources(pack, repo, []))
        except OSError as exc:
            raise Stop(self.write_failed("Archon removed the triggers of " + pack, repo, exc)) from None
        if not stranded:
            self.forget(repo, pack)
        return changed, codes

    def retire_all(self, repo: str) -> dict[str, Any]:
        result: dict[str, Any] = {"repo": repo, "profile": None, "action": "unchanged", "codes": []}
        packs = (RCF_PACK, REFRESH_PACK, self.sf_pack)
        foreign = any(self.recorded(repo, p) is None and (self.triggers(p, repo) or self.files(self.home / "bindings" / repo, p, repo))
                      for p in packs)
        try:
            retired = [self.retire_pack(p, repo) for p in packs]
        except ValueError as exc:
            self.warn(repo + ": " + str(exc))
            return {**result, "action": "refused", "codes": ["archon_refused"]}
        action = "retired" if any(changed for changed, _ in retired) else "kept" if foreign else "unchanged"
        codes = ["bindings_not_ours"] if foreign else []
        codes += [c for _, more in retired for c in more if c not in codes]
        return {**result, "action": action, "codes": codes}

    # -- one repository
    def sf_inputs(self, kind: str, descriptor: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
        folder = self.pack_dir / "profiles" / kind / "factory" / "policy"
        inputs: dict[str, Any] = {name: str(folder / file) for name, file in POLICY_INPUTS.items()}
        settings = {**profile, **{k: v for k, v in descriptor.items()
                                  if k not in ("profile", "schema_version", "merge_queue", "short_name")}}
        return {**inputs, **settings}

    def load_deny_lists(self, descriptor: Any, family: str) -> bool:
        """Take the deny-list variables the descriptor names from <ARCHON_HOME>/.env, as a run does; the environment wins.
        Returns False, reading nothing, when the descriptor names a credential as a deny list."""
        if not isinstance(descriptor, dict):
            return True
        kind = descriptor.get("profile")
        try:
            profile = rcf.read_profile(kind) if family == "rcf" else rcf.read_sf_profile(kind)[0]
        except (rcf.PolicyRefused, TypeError):
            return True  # read_descriptor refuses the profile right after
        names = rcf.scan_names(descriptor, profile)
        if CREDENTIAL_ENVS.intersection(names):
            return False
        try:
            rcf.take_archon_env(names, "the deny lists of the leak filter", self.home)
        except ValueError as exc:
            raise Stop(str(exc)) from None
        return True

    def one(self, repo: str, branch: str, checkouts: dict[str, Path]) -> dict[str, Any]:
        result: dict[str, Any] = {"repo": repo, "profile": None, "action": "unchanged", "codes": []}
        try:
            old, new = self.fetch(repo, branch, rcf.POLICY_FILE), self.fetch(repo, branch, rcf.DESCRIPTOR_FILE)
        except ValueError:
            return {**result, "action": "refused", "codes": ["forge_unreadable"]}
        if new is None:
            if old is None:
                return self.retire_all(repo)
            return result  # the old file only: bound by hand until the project moves
        if old is not None:
            return {**result, "action": "refused", "codes": ["policy_two_sources"]}
        try:
            whole = json.loads(new)
        except ValueError:
            return {**result, "action": "refused", "codes": ["descriptor_invalid"]}
        kind = whole.get("profile") if isinstance(whole, dict) else None
        family = "sf" if kind in rcf.SF_PROFILES else "rcf"
        if not self.load_deny_lists(whole, family):
            return {**result, "action": "refused", "codes": ["deny_list_credential"]}
        try:
            if family == "rcf":
                policy, _ = rcf.load_policy({rcf.DESCRIPTOR_FILE: new}.get)
            descriptor, profile = rcf.read_descriptor(new, family)
        except rcf.PolicyRefused as exc:
            if exc.code == "descriptor_unscannable":
                self.warn(repo + ": " + str(exc))
            return {**result, "profile": kind if kind in rcf.RCF_PROFILES + rcf.SF_PROFILES else None,
                    "action": "refused", "codes": [exc.code, *exc.reasons]}
        result["profile"] = kind
        cwd = checkouts.get(repo)
        if cwd is None:
            return {**result, "action": "refused", "codes": ["project_not_registered"]}
        try:
            if family == "rcf":
                changed, bind_codes = self.bind_pack(RCF_PACK, repo, cwd, keep=not_sf_only)
                retired, retire_codes = False, []
                if policy.get("refresh_prs") is True:
                    more_changed, more = self.bind_pack(REFRESH_PACK, repo, cwd)
                    changed = more_changed or changed
                    bind_codes += [c for c in more if c not in bind_codes]
                else:
                    retired, retire_codes = self.retire_pack(REFRESH_PACK, repo)
            else:
                settings = self.sf_inputs(kind, descriptor, profile)
                changed, bind_codes = self.bind_pack(self.sf_pack, repo, cwd, settings)
                retire_codes, login = [], None
                if descriptor.get("merge_queue") is True and {**profile, **descriptor}.get("land_gate") == "policy":
                    login = self.app_login()
                    if login is None:
                        bind_codes.append("app_login_unset")
                # one subset of the delivery pack: the item title; then the merge queue step's trigger when it is on
                more_changed, more = self.bind_pack(RCF_PACK, repo, cwd, keep=item_title, subset=True)
                changed = more_changed or changed
                bind_codes += [c for c in more if c not in bind_codes]
                if login is None:
                    retired = self.retire_land_queue(repo)
                else:
                    retired = False
                    more_changed, more = self.bind_land_queue(repo, cwd, {"app_login": login, "profile": kind})
                    changed = more_changed or changed
                    bind_codes += [c for c in more if c not in bind_codes]
        except Refused as exc:
            return {**result, "action": "refused", "codes": [exc.code]}
        except ValueError as exc:
            self.warn(repo + ": " + str(exc))
            return {**result, "action": "refused", "codes": ["archon_refused"]}
        retired_code = "refresh_pack_retired" if family == "rcf" else "land_queue_retired"
        codes = ([retired_code] if changed and retired else []) + bind_codes
        codes += [c for c in retire_codes if c not in codes]
        return {**result, "action": "bound" if changed else "retired" if retired else "unchanged", "codes": codes}

    def app_login(self) -> str | None:
        """The App's bot login for the merge queue step, from the environment or <ARCHON_HOME>/.env."""
        try:
            rcf.take_archon_env((rcf.APP_SLUG_ENV,), "the App login of the merge queue step", self.home)
        except ValueError as exc:
            raise Stop(str(exc)) from None
        return rcf.app_login()

    def order_logins(self) -> list[str] | None:
        """The accounts allowed to add an order label, from the environment or <ARCHON_HOME>/.env; None when unset."""
        try:
            rcf.take_archon_env((ORDER_LOGINS_ENV,), "the accounts allowed to add an order label", self.home)
        except ValueError as exc:
            raise Stop(str(exc)) from None
        value = os.environ.get(ORDER_LOGINS_ENV, "").strip()
        if not value:
            return None
        logins = [part.strip() for part in value.split(",")]
        if not all(LOGIN.fullmatch(login) for login in logins):
            raise Stop(ORDER_LOGINS_ENV + " is malformed: give GitHub logins separated by commas")
        return list(dict.fromkeys(logins))

    def worded(self, result: dict[str, Any]) -> dict[str, Any]:
        """A plan says `would_bind` and `would_retire`, so it never reads as a change that happened."""
        planned = {"bound": "would_bind", "retired": "would_retire"}
        if not self.apply and result["action"] in planned:
            return {**result, "action": planned[result["action"]]}
        return result

    def all(self, emit: Callable[[dict[str, Any]], None]) -> int:
        if not self.apply and not self.run_as:
            raise Stop("A plan needs --run-as <user-id>: Archon refuses --apply --dry-run without it, and a plan must "
                       "not create an Archon user. `archon trigger whoami` prints yours.")
        self.logins = self.order_logins()
        self.check("")
        self.record_load()
        listed = self.listing()
        checkouts = self.checkouts()
        failed = 0  # refused repositories, and lines with a code of FAILING_CODES
        names = {r["repo"] for r in listed}
        for item in listed:
            result = self.one(item["repo"], item["branch"], checkouts)
            emit(self.worded(result))
            failed += result["action"] == "refused" or bool(FAILING_CODES.intersection(result["codes"]))
            if result["action"] in ("bound", "retired") and self.apply:
                self.check(item["repo"])
        for repo in sorted(r for r in self.record["repos"] if r.startswith(self.owner + "/") and r not in names):
            if self.retire_missing:
                result = self.retire_all(repo)
            else:
                result = {"repo": repo, "profile": None, "action": "kept", "codes": ["repo_not_listed"]}
            emit(self.worded(result))
            failed += result["action"] == "refused" or bool(FAILING_CODES.intersection(result["codes"]))
            if result["action"] == "retired" and self.apply:
                self.check(repo)
        return 1 if failed else 0


def main(argv: list[str] | None = None, execute: Run = run) -> int:
    parser = argparse.ArgumentParser(description="Bind the owner's repositories that have .archon/factory.json.")
    parser.add_argument("--owner", required=True, help="the organization or user whose repositories are bound")
    parser.add_argument("--host", help="the Archon execution host (default: Archon's)")
    parser.add_argument("--run-as", help="the Archon user the runs act as; a plan needs it (with --apply the default is Archon's)")
    parser.add_argument("--sources", default=os.environ.get("ARCHON_WEBHOOK_SOURCES"),
                        help="the GitHub source plugin's config file (default: $ARCHON_WEBHOOK_SOURCES); "
                             "needed for label intake and CI waits")
    parser.add_argument("--pack-dir", help="the installed delivery pack (default: $ARCHON_HOME/workflows/radio-cps-factory)")
    parser.add_argument("--sf-pack", default=SF_PACK, help="the Software Factory pack's name")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="register and retire bindings; without it the tool only prints its plan")
    mode.add_argument("--dry-run", action="store_true", help="print the plan; this is the default")
    parser.add_argument("--retire-missing", action="store_true",
                        help="retire the recorded bindings of repositories missing from the listing")
    parser.add_argument("--adopt", action="store_true",
                        help="replace event bindings with a wanted id that the tool did not record, when Archon's binding "
                             "file with the pack's provenance carries the same id")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9-]+", args.owner):
        raise SystemExit("The owner must be a GitHub login.")
    binder = Binder(args.owner, execute, host=args.host, run_as=args.run_as,
                    sources=Path(args.sources).expanduser() if args.sources else None,
                    pack_dir=Path(args.pack_dir).expanduser() if args.pack_dir else None, sf_pack=args.sf_pack,
                    apply=args.apply, retire_missing=args.retire_missing, adopt=args.adopt)
    try:
        return binder.all(lambda line: print(json.dumps(line)))
    except Stop as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
