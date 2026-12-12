#!/usr/bin/env python3
"""Bind the owner's repositories that have a factory descriptor, and retire the bindings of those that lost it.

    python3 tools/factory_bindings.py --owner <org-or-user> --dry-run
    python3 tools/factory_bindings.py --owner <org-or-user>

A repository holds `.archon/factory.json` (docs/profiles.md). For each repository of the owner that has it on its
default branch, the tool binds the pack that runs the descriptor's profile: the rcf packs for `oracle` and `product`
(the refresh pack only where the merged policy has refresh_prs), the Archon Software Factory for `site`, `service` and
`pack`, with the profile's policy documents as absolute paths of the installed pack in the bindings' launch inputs. It
applies them with `archon pack bindings --apply`. A repository whose descriptor is gone loses the bindings of these
packs. A repository with only the old policy file (.archon/radio-cps-factory.json) is left alone. A repository with
both files, or an invalid descriptor, is refused, and nothing of it is bound. The tool stops when `archon trigger
check` fails, and exits 1 when a repository was refused. It prints one JSON line per repository with fixed words and
reason codes, never a descriptor value. It needs `gh` and `archon`; run it by hand or from a scheduler.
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
SF_PACK = "dynamous-community.archon-software-factory"
HOST = "github.com"
POLICY_INPUTS = {"triage_policy": "triage.md", "build_policy": "build.md", "test_policy": "tests.md",
                 "review_policy": "review.md", "land_policy": "land.md"}
Run = Callable[..., dict[str, Any]]


class Stop(Exception):
    """The tool cannot go on: `archon trigger check` failed, or a call that decides what is bound failed."""


def run(argv: list[str], cwd: Path | None = None) -> dict[str, Any]:
    try:
        done = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, encoding="utf-8", timeout=600)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"code": 127, "out": "", "err": str(exc)}
    return {"code": done.returncode, "out": done.stdout, "err": done.stderr}


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def atomic_write(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8", suffix=".tmp") as handle:
        handle.write(json.dumps(value, indent=2) + "\n")
    os.replace(handle.name, path)


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


class Binder:
    def __init__(self, owner: str, execute: Run = run, *, host: str | None = None, run_as: str | None = None,
                 sources: Path | None = None, pack_dir: Path | None = None, sf_pack: str = SF_PACK,
                 dry_run: bool = False, home: Path | None = None):
        self.owner, self.run, self.host, self.run_as = owner, execute, host, run_as
        self.sources, self.sf_pack, self.dry_run = sources, sf_pack, dry_run
        self.home = home or rcf.archon_home()
        self.pack_dir = pack_dir or self.home / "workflows" / RCF_PACK

    # -- Archon calls
    def archon(self, *args: str, cwd: Path | None = None) -> dict[str, Any]:
        return self.run([*rcf.archon_command(), *args], cwd)

    def check(self, repo: str) -> None:
        if self.archon("trigger", "check")["code"] != 0:
            raise Stop("archon trigger check failed" + (" after " + repo if repo else ""))

    def pack_args(self, pack: str, repo: str, cwd: Path) -> list[str]:
        args = ["pack", "bindings", pack, "--repo", HOST + "/" + repo, "--cwd", str(cwd)]
        for flag, value in (("--host", self.host), ("--run-as", self.run_as)):
            if value:
                args += [flag, value]
        return args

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
        """Archon names the pack and the repository in each binding file; its ids are not derived from them."""
        if not isinstance(value, dict):
            return False
        named = value.get("pack")
        if isinstance(named, dict):
            return named.get("key") == pack and named.get("repository") == HOST + "/" + repo
        binding = value.get("binding")
        resource = binding.get("resource") if isinstance(binding, dict) else None
        return isinstance(resource, str) and resource.startswith(pack + ":" + HOST + "/" + repo + ":")

    def triggers(self, pack: str, repo: str) -> list[tuple[Path, dict[str, Any]]]:
        return self.files(self.home / "triggers", pack, repo)

    def files(self, folder: Path, pack: str, repo: str) -> list[tuple[Path, dict[str, Any]]]:
        found = []
        for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
            value = read_json(path)
            if self.owned(value, pack, repo):
                found.append((path, value))
        return found

    def bound_repos(self) -> set[str]:
        """Repositories of the owner that hold trigger files of the three packs."""
        repos = set()
        for path in (self.home / "triggers").glob("*.json") if (self.home / "triggers").is_dir() else []:
            pack = (read_json(path) or {}).get("pack") if isinstance(read_json(path), dict) else None
            if isinstance(pack, dict) and slug(str(pack.get("key", ""))) in {slug(p) for p in (RCF_PACK, REFRESH_PACK, self.sf_pack)}:
                repository = str(pack.get("repository", ""))
                if repository.startswith(HOST + "/" + self.owner + "/"):
                    repos.add(repository[len(HOST) + 1:])
        return repos

    # -- the plugin config's event bindings
    def source_bindings(self, document: dict[str, Any]) -> list[dict[str, Any]]:
        found = [s["config"]["bindings"] for s in document.get("sources", [])
                 if isinstance(s, dict) and isinstance(s.get("config"), dict) and isinstance(s["config"].get("bindings"), list)]
        if len(found) != 1:
            raise Stop("The sources file needs exactly one source with a bindings list")
        return found[0]

    def sync_sources(self, pack: str, repo: str, wanted: list[dict[str, Any]]) -> None:
        """Make the sources file's event bindings of this pack and repository the wanted ones, by bindingId."""
        if self.sources is None:
            return
        document = read_json(self.sources)
        if not isinstance(document, dict):
            raise Stop("The sources file cannot be read")
        bindings = self.source_bindings(document)
        ids = {b["bindingId"] for b in wanted}
        keep = [b for b in bindings if not (str(b.get("resource", "")).startswith(pack + ":" + HOST + "/" + repo + ":")
                                            and (b.get("selector") or {}).get("repository") == {"host": HOST, "path": repo})]
        merged = [*keep, *wanted]
        if merged == bindings and not ids - {b.get("bindingId") for b in bindings}:
            return
        if self.dry_run:
            return
        bindings[:] = merged
        backup = self.sources.with_name(self.sources.name + ".bak")
        backup.write_text(self.sources.read_text(encoding="utf-8"), encoding="utf-8")
        atomic_write(self.sources, document)

    # -- binding one pack
    def bind_pack(self, pack: str, repo: str, cwd: Path, inputs: dict[str, Any] | None = None) -> bool:
        """True when it changed something. Inputs go into every binding of the pack's launch (docs/profiles.md)."""
        inputs = inputs or {}
        out = self.home / "bindings" / repo
        with tempfile.TemporaryDirectory(prefix="rcf-bindings-") as scratch:
            plan = Path(scratch)
            wrote = self.archon(*self.pack_args(pack, repo, cwd), "--out", str(plan))
            if wrote["code"] != 0:
                raise ValueError("archon pack bindings failed")
            new = {}
            for path in sorted(plan.glob("*.json")):
                value = read_json(path)
                if isinstance(value, dict) and isinstance(value.get("binding"), dict):
                    value["binding"].setdefault("launch", {})["inputs"] = {**value["binding"]["launch"].get("inputs", {}), **inputs}
                    new[path.name] = value
            old = {p.name: v for p, v in self.files(out, pack, repo)}
            if new == old:
                return False
            if self.dry_run:
                self.archon(*self.pack_args(pack, repo, cwd), "--apply", "--force", "--dry-run")
                return True
            applied = self.archon(*self.pack_args(pack, repo, cwd), "--apply", "--force")
            if applied["code"] != 0:
                raise ValueError("archon pack bindings --apply failed")
            if inputs:
                for folder in (out, self.home / "triggers"):
                    for path, value in self.files(folder, pack, repo):
                        launch = value["binding"].setdefault("launch", {})
                        launch["inputs"] = {**launch.get("inputs", {}), **inputs}
                        atomic_write(path, value)
            events = [dict(v["binding"]) for v in new.values() if "selector" in v["binding"]]
            self.sync_sources(pack, repo, events)
        return True

    def retire_pack(self, pack: str, repo: str) -> bool:
        files = self.triggers(pack, repo) + [(p, v) for p, v in self.files(self.home / "bindings" / repo, pack, repo)]
        if not files:
            return False
        if self.dry_run:
            return True
        for _, value in self.triggers(pack, repo):
            if self.archon("trigger", "remove", value["binding"]["bindingId"])["code"] != 0:
                raise ValueError("archon trigger remove failed")
        for path, _ in self.files(self.home / "bindings" / repo, pack, repo):
            path.unlink()
        self.sync_sources(pack, repo, [])
        return True

    def retire_all(self, repo: str) -> dict[str, Any]:
        result: dict[str, Any] = {"repo": repo, "profile": None, "action": "unchanged", "codes": []}
        try:
            retired = [self.retire_pack(p, repo) for p in (RCF_PACK, REFRESH_PACK, self.sf_pack)]
        except ValueError:
            return {**result, "action": "refused", "codes": ["archon_refused"]}
        return {**result, "action": "retired" if any(retired) else "unchanged"}

    # -- one repository
    def sf_inputs(self, kind: str, descriptor: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
        folder = self.pack_dir / "profiles" / kind / "factory" / "policy"
        inputs: dict[str, Any] = {name: str(folder / file) for name, file in POLICY_INPUTS.items()}
        settings = {**profile, **{k: v for k, v in descriptor.items() if k not in ("profile", "schema_version")}}
        return {**inputs, **settings}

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
        try:
            if family == "rcf":
                policy, _ = rcf.load_policy({rcf.DESCRIPTOR_FILE: new}.get)
            descriptor, profile = rcf.read_descriptor(new, family)
        except rcf.PolicyRefused as exc:
            return {**result, "profile": kind if kind in rcf.RCF_PROFILES + rcf.SF_PROFILES else None,
                    "action": "refused", "codes": [exc.code, *exc.reasons]}
        result["profile"] = kind
        cwd = checkouts.get(repo)
        if cwd is None:
            return {**result, "action": "refused", "codes": ["project_not_registered"]}
        try:
            if family == "rcf":
                changed = self.bind_pack(RCF_PACK, repo, cwd)
                if policy.get("refresh_prs") is True:
                    changed = self.bind_pack(REFRESH_PACK, repo, cwd) or changed
                else:
                    changed = self.retire_pack(REFRESH_PACK, repo) or changed
            else:
                changed = self.bind_pack(self.sf_pack, repo, cwd, self.sf_inputs(kind, descriptor, profile))
        except ValueError:
            return {**result, "action": "refused", "codes": ["archon_refused"]}
        return {**result, "action": "bound" if changed else "unchanged"}

    def all(self, emit: Callable[[dict[str, Any]], None]) -> int:
        self.check("")
        listed = self.listing()
        checkouts = self.checkouts()
        refused = 0
        names = {r["repo"] for r in listed}
        for item in listed:
            result = self.one(item["repo"], item["branch"], checkouts)
            emit(result)
            refused += result["action"] == "refused"
            if result["action"] == "bound" and not self.dry_run:
                self.check(item["repo"])
        for repo in sorted(self.bound_repos() - names):
            result = self.retire_all(repo)
            emit(result)
            refused += result["action"] == "refused"
            if result["action"] == "retired" and not self.dry_run:
                self.check(repo)
        return 1 if refused else 0


def main(argv: list[str] | None = None, execute: Run = run) -> int:
    parser = argparse.ArgumentParser(description="Bind the owner's repositories that have .archon/factory.json.")
    parser.add_argument("--owner", required=True, help="the organization or user whose repositories are bound")
    parser.add_argument("--host", help="the Archon execution host (default: Archon's)")
    parser.add_argument("--run-as", help="the Archon user the runs act as (default: Archon's)")
    parser.add_argument("--sources", default=os.environ.get("ARCHON_WEBHOOK_SOURCES"),
                        help="the GitHub source plugin's config file (default: $ARCHON_WEBHOOK_SOURCES)")
    parser.add_argument("--pack-dir", help="the installed delivery pack (default: $ARCHON_HOME/workflows/radio-cps-factory)")
    parser.add_argument("--sf-pack", default=SF_PACK, help="the Software Factory pack's name")
    parser.add_argument("--dry-run", action="store_true", help="print the plan; change nothing")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9-]+", args.owner):
        raise SystemExit("The owner must be a GitHub login.")
    binder = Binder(args.owner, execute, host=args.host, run_as=args.run_as,
                    sources=Path(args.sources).expanduser() if args.sources else None,
                    pack_dir=Path(args.pack_dir).expanduser() if args.pack_dir else None, sf_pack=args.sf_pack,
                    dry_run=args.dry_run)
    try:
        return binder.all(lambda line: print(json.dumps(line)))
    except Stop as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
