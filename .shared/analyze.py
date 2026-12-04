"""Analysis rules: the analyze policy, the hypothesis format, the data folder manifest and the open questions
(docs/analyze.md).

Pure functions on dicts and local folders. The gates of rcf-analyze are in analyze_gates.py.

Hypothesis format (what the static and the compare lane return, and what lane_hypotheses checks):

    {"subject": "<the field, block or command, in the repository's own words>",
     "property": "<one of PROPERTIES, the names rcf-oracle uses>",
     "value": "<short, exact>",
     "grade": "C" | "E" | "?",
     "evidence": [{"file": "<path relative to the data folder>", "sha256": "<its hash in the manifest>"}]}

Evidence names files of the manifest by relative path and hash, never their content. C (confirmed) and E (evidence,
not confirmed) need at least one evidence file; ? (open) may have none.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Any

ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]*")
# The rea-container image, pinned by digest. A tag alone can change under the same name.
REA_IMAGE = re.compile(r"ghcr\.io/[a-z0-9](?:[a-z0-9._-]{0,98}[a-z0-9])?/[a-z0-9](?:[a-z0-9._/-]{0,198}[a-z0-9])?"
                       r"@sha256:[0-9a-f]{64}")
ANALYZE_KEYS = {"data_env", "checks", "coverage", "rea_image", "max_hypotheses", "docs_paths", "test_paths", "bench",
                "max_loops"}
COVERAGE_KEYS = {"argv", "timeout_seconds"}
# (default, lowest, highest) of the whole-number settings.
LIMITS = {"max_hypotheses": (50, 1, 200), "max_loops": (2, 1, 5)}
PATHS_MAX = 20
# The variables a data folder variable must never be: the factory's own secrets and the bench variables.
RESERVED_ENVS = {"FACTORY_SIGNING_CONFIG", "FACTORY_GH_TOKEN", "GH_TOKEN", "GITHUB_TOKEN", "ANTHROPIC_API_KEY",
                 "SSH_AUTH_SOCK", "HOME", "PATH"}
# Files the result commit may never touch, whatever docs_paths and test_paths say.
NEVER_IN_RESULT = (".archon/radio-cps-factory.json", ".claude/settings.json", ".rcf-analyze/rea-mcp.json")

# The property names and grades of rcf-oracle (rcf-oracle.yaml, answer.facts).
PROPERTIES = ("offset", "length", "size", "type", "encoding", "enum_values", "range", "scale", "unit", "default",
              "condition", "meaning", "bit", "count", "order", "checksum", "alignment")
GRADES = ("C", "E", "?")
HYPOTHESIS_KEYS = {"subject", "property", "value", "grade", "evidence"}
SUBJECT_MAX, VALUE_MAX, EVIDENCE_MAX, EVIDENCE_PATH_MAX = 80, 200, 10, 1000
SHA256 = re.compile(r"[0-9a-f]{64}")
CONTROL = re.compile(r"[\x00-\x1f\x7f]")

MANIFEST_MAX_FILES = 50000


def setting(analyze: dict[str, Any], key: str) -> int:
    """A whole-number analyze setting, or its default."""
    return analyze.get(key, LIMITS[key][0])


def bench_on(analyze: dict[str, Any]) -> bool:
    return analyze.get("bench") is True


# ---------------------------------------------------------------- policy

def validate_globs(value: Any, label: str) -> None:
    if (not isinstance(value, list) or not value or len(value) > PATHS_MAX
            or any(not isinstance(g, str) or not g or g.startswith("/") or "\\" in g or ".." in g.split("/")
                   or CONTROL.search(g) for g in value)):
        raise ValueError("Policy analyze " + label + " must be a list of 1.." + str(PATHS_MAX)
                         + " globs inside the repository")


def validate_analyze(policy: Any, matches: Any = None, validate_commands: Any = None, safe_argv: Any = None) -> None:
    """The analyze key of a policy (the whole policy is given: bench: true needs its bench key). Raises ValueError
    with the first problem. matches, validate_commands and safe_argv are rcf.py's (given by the caller, so this
    module does not import rcf.py)."""
    if matches is None or validate_commands is None or safe_argv is None:
        import rcf  # noqa: PLC0415 - only when called without the helpers
        matches, validate_commands, safe_argv = rcf.matches, rcf.validate_commands, rcf.safe_argv
    if not isinstance(policy, dict) or "analyze" not in policy:
        raise ValueError("The policy has no analyze key")
    analyze = policy["analyze"]
    if not isinstance(analyze, dict):
        raise ValueError("Policy analyze must be an object")
    unknown = sorted(set(analyze) - ANALYZE_KEYS)
    if unknown:
        raise ValueError("Unknown analyze key: " + ", ".join(unknown) + ". Analyze is {" + ", ".join(sorted(ANALYZE_KEYS)) + "}")
    name = analyze.get("data_env")
    if not isinstance(name, str) or not ENV_NAME.fullmatch(name) or name in RESERVED_ENVS:
        raise ValueError("Policy analyze data_env must name an environment variable (A-Z, 0-9, _) that holds the "
                         "data folder")
    validate_commands(analyze.get("checks"), "analyze checks", True)
    coverage = analyze.get("coverage")
    if not isinstance(coverage, dict) or set(coverage) - COVERAGE_KEYS or "argv" not in coverage:
        raise ValueError("Policy analyze coverage must be {argv, timeout_seconds}")
    safe_argv(coverage["argv"])
    timeout = coverage.get("timeout_seconds", 300)
    if type(timeout) is not int or not 1 <= timeout <= 7200:
        raise ValueError("Policy analyze coverage timeout_seconds must be 1..7200")
    image = analyze.get("rea_image")
    if not isinstance(image, str) or not REA_IMAGE.fullmatch(image):
        raise ValueError("Policy analyze rea_image must be the rea-container image pinned by digest: "
                         "ghcr.io/<owner>/<name>@sha256:<64 hex digits>. A tag alone is refused")
    for key, (_, low, high) in LIMITS.items():
        if key in analyze and (type(analyze[key]) is not int or not low <= analyze[key] <= high):
            raise ValueError("Policy analyze " + key + " must be a whole number, " + str(low) + ".." + str(high))
    for key in ("docs_paths", "test_paths"):
        validate_globs(analyze.get(key), key)
        hit = [path for path in NEVER_IN_RESULT if matches(path, analyze[key])]
        if hit:
            raise ValueError("Policy analyze " + key + " must not cover " + ", ".join(hit))
    if "bench" in analyze:
        if type(analyze["bench"]) is not bool:
            raise ValueError("Policy analyze bench must be true or false")
        if analyze["bench"] and not isinstance(policy.get("bench"), dict):
            raise ValueError("Policy analyze bench is true, but the policy has no bench key (docs/bench.md)")
        if analyze["bench"]:
            import bench  # noqa: PLC0415
            bench.validate_bench(policy["bench"])
    if "allow_device_access" in policy and type(policy["allow_device_access"]) is not bool:
        raise ValueError("Policy allow_device_access must be true or false")


def command_seconds(analyze: dict[str, Any]) -> int:
    """What the checks and the coverage check may take together, each for its full timeout."""
    return (sum(c.get("timeout_seconds", 300) for c in analyze["checks"])
            + analyze["coverage"].get("timeout_seconds", 300))


# ---------------------------------------------------------------- data folder manifest

def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def relative_name(path: Path, root: Path) -> str:
    name = path.relative_to(root).as_posix()
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("A file in the data folder has a name that is not UTF-8") from None
    return name


def build_manifest(root: Path, max_files: int = MANIFEST_MAX_FILES) -> dict[str, Any]:
    """Every file in the data folder as {path, sha256, bytes}, sorted by path. A symbolic link that leaves the folder,
    a broken link and a special file (device, socket, pipe) are refused; a link inside the folder is hashed as its
    target and marked. A linked folder is not entered: its files are hashed under their real path. Errors name the
    rule, never a file name."""
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("The data folder is not a folder")
    root = root.resolve()
    files: list[dict[str, Any]] = []
    for folder, dirs, names in os.walk(root, followlinks=False):
        here = Path(folder)
        for name in list(dirs):
            path = here / name
            if path.is_symlink():
                target = path.resolve()
                if not inside(target, root):
                    raise ValueError("A symbolic link in the data folder leaves the folder")
                dirs.remove(name)  # its files are hashed under their real path
        for name in names:
            path = here / name
            link = path.is_symlink()
            target = path.resolve() if link else path
            if link and not inside(target, root):
                raise ValueError("A symbolic link in the data folder leaves the folder")
            try:
                mode = target.stat().st_mode
            except OSError:
                raise ValueError("A symbolic link in the data folder is broken") from None
            if stat.S_ISDIR(mode):
                continue  # a link to a folder inside: its files are hashed under their real path
            if not stat.S_ISREG(mode):
                raise ValueError("The data folder holds a special file (device, socket or pipe)")
            entry = {"path": relative_name(path, root), "sha256": file_sha256(target), "bytes": target.stat().st_size}
            if link:
                entry["link"] = True
            files.append(entry)
            if len(files) > max_files:
                raise ValueError("The data folder holds more than " + str(max_files) + " files")
    files.sort(key=lambda f: f["path"])
    return {"schema_version": 1, "files": files, "count": len(files), "bytes": sum(f["bytes"] for f in files),
            "digest": hashlib.sha256(json.dumps(files, sort_keys=True).encode("utf-8")).hexdigest()}


def manifest_index(manifest: dict[str, Any]) -> dict[str, str]:
    return {f["path"]: f["sha256"] for f in manifest.get("files", [])}


# ---------------------------------------------------------------- hypotheses

def one_line(value: Any, longest: int, empty: bool = False) -> bool:
    return (isinstance(value, str) and (empty or bool(value.strip())) and len(value) <= longest
            and not CONTROL.search(value))


def hypothesis_problems(item: Any, files: dict[str, str]) -> list[str]:
    """Every problem of one hypothesis against the format and the manifest (files: path -> sha256). Messages name
    fields and rules, never values."""
    if not isinstance(item, dict):
        return ["is not an object"]
    problems = []
    if set(item) != HYPOTHESIS_KEYS:
        problems.append("must have exactly the fields " + ", ".join(sorted(HYPOTHESIS_KEYS)))
    if not one_line(item.get("subject"), SUBJECT_MAX):
        problems.append("subject must be one line of 1.." + str(SUBJECT_MAX) + " characters")
    if item.get("property") not in PROPERTIES:
        problems.append("property must be one of the rcf-oracle names: " + ", ".join(PROPERTIES))
    if not one_line(item.get("value"), VALUE_MAX, empty=item.get("grade") == "?"):
        problems.append("value must be one line of at most " + str(VALUE_MAX) + " characters")
    grade = item.get("grade")
    if grade not in GRADES:
        problems.append("grade must be C, E or ?")
    evidence = item.get("evidence")
    if not isinstance(evidence, list) or len(evidence) > EVIDENCE_MAX:
        problems.append("evidence must be a list of at most " + str(EVIDENCE_MAX) + " files")
        return problems
    if grade in ("C", "E") and not evidence:
        problems.append("a hypothesis graded " + str(grade) + " needs at least one evidence file")
    seen = set()
    for n, entry in enumerate(evidence, 1):
        label = "evidence " + str(n)
        if not isinstance(entry, dict) or set(entry) != {"file", "sha256"}:
            problems.append(label + " must be {file, sha256}")
        elif not isinstance(entry["file"], str) or entry["file"] not in files:
            problems.append(label + " names no file of the manifest")
        elif entry["sha256"] != files[entry["file"]]:
            problems.append(label + " does not match the file's hash in the manifest")
        elif entry["file"] in seen:
            problems.append(label + " names a file twice")
        else:
            seen.add(entry["file"])
    return problems


def lane_hypotheses(output: Any, files: dict[str, str], limit: int) -> tuple[list[dict[str, Any]], list[str]]:
    """The valid hypotheses of one lane's output {hypotheses: [...]}, at most limit, and the problems of the rest. A
    hypothesis with a problem is left out as a whole; the problem names its number."""
    if not isinstance(output, dict) or not isinstance(output.get("hypotheses"), list):
        return [], ["the output is not {hypotheses: [...]}"]
    valid, problems = [], []
    for n, item in enumerate(output["hypotheses"], 1):
        found = hypothesis_problems(item, files)
        if found:
            problems += ["hypothesis " + str(n) + ": " + p for p in found]
        elif len(valid) >= limit:
            problems.append("hypothesis " + str(n) + ": more than max_hypotheses (" + str(limit) + ")")
        else:
            valid.append({k: item[k] for k in sorted(HYPOTHESIS_KEYS)})
    return valid, problems


def key_of(item: dict[str, Any]) -> tuple[str, str]:
    return (" ".join(item["subject"].split()).casefold(), item["property"])


RANK = {"C": 2, "E": 1, "?": 0}


def merge(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One entry per (subject, property), in the order first seen. The strongest grade wins; on equal grades the later
    one wins. Two confirmed values that differ are a conflict: the entry is open. Every entry gets its status:
    candidate (graded C, no conflict) or open."""
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for item in items:
        key = key_of(item)
        earlier = merged.get(key)
        conflict = bool(earlier and earlier.get("conflict"))
        if earlier and earlier["grade"] == "C" and item["grade"] == "C" and earlier["value"].strip() != item["value"].strip():
            conflict = True
        if earlier is None or RANK[item["grade"]] >= RANK[earlier["grade"]]:
            entry = dict(item)
        else:
            entry = dict(earlier)
        sources = list((earlier or {}).get("sources", [])) + [{k: item[k] for k in ("lane", "loop") if k in item}]
        entry.pop("lane", None)
        entry.pop("loop", None)
        entry.update(sources=sources, conflict=conflict)
        merged[key] = entry
    for entry in merged.values():
        entry["status"] = "candidate" if entry["grade"] == "C" and not entry["conflict"] else "open"
    return list(merged.values())


def open_question(entry: dict[str, Any]) -> dict[str, str]:
    """What stays unknown about one open entry, and an observation that could settle it, in plain words."""
    subject, prop = entry["subject"], entry["property"].replace("_", " ")
    if entry.get("conflict"):
        unknown = "The analysis found different values for the " + prop + "."
    elif entry["grade"] == "E":
        unknown = "The " + prop + " is estimated as " + entry["value"].strip() + ", but no check confirmed it."
    else:
        unknown = "The " + prop + " is not known."
    observation = ("In the vendor software, change only " + subject + ", save the radio's data before and after the "
                   "change, and compare both files for the " + prop + ".")
    return {"subject": subject, "property": entry["property"], "unknown": unknown, "observation": observation}


def open_questions(entries: list[dict[str, Any]]) -> list[dict[str, str]]:
    return [open_question(e) for e in entries if e.get("status") == "open"]


# ---------------------------------------------------------------- coverage

def parse_coverage(stdout: str) -> dict[str, int]:
    """The coverage check prints one JSON object {"covered": int, "total": int} on stdout, 0 <= covered <= total."""
    try:
        value = json.loads(stdout.strip())
    except ValueError:
        raise ValueError("The coverage check did not print one JSON object") from None
    if (not isinstance(value, dict) or set(value) != {"covered", "total"}
            or any(type(value[k]) is not int for k in value) or not 0 <= value["covered"] <= value["total"]):
        raise ValueError("The coverage check must print {\"covered\": int, \"total\": int} with 0 <= covered <= total")
    return {"covered": value["covered"], "total": value["total"]}
