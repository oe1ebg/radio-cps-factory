"""Analysis rules: the analyze policy, the hypothesis format, the search notes, the canonical subjects, the data folder
manifest and the open questions (docs/analyze.md).

Pure functions on dicts and local folders. The gates of rcf-analyze are in analyze_gates.py.

Hypothesis format (what the static and the compare lane return, and what lane_hypotheses checks):

    {"subject": "<the field, block or command, in the repository's own words>",
     "property": "<one of PROPERTIES, the names rcf-oracle uses>",
     "value": "<short, exact>",
     "grade": "C" | "E" | "?",
     "evidence": [{"file": "<path relative to the data folder>", "sha256": "<its hash in the manifest>"}],
     "location": "<optional: where in the evidence, one line: tool, symbol or offset>",
     "observation": {"kind": "<one of OBSERVATION_KINDS>", "text": "<one line>"}}  (optional: what could settle it)

Beside its hypotheses a lane returns notes: [{"subject", "text"}], what it looked at and ruled out (lane_notes). A note
is not a finding: it is never merged.

Evidence names files of the manifest by relative path and hash, never their content. C (confirmed) and E (evidence,
not confirmed) need at least one evidence file; ? (open) may have none. The static lane's C and E need a location.
The policy's grading rules (analyze.grading) can ask more of C and E; verify downgrades a hypothesis that misses them.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Any, Callable

ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]*")
# The rea-container image, pinned by digest. A tag alone can change under the same name.
REA_IMAGE = re.compile(r"ghcr\.io/[a-z0-9](?:[a-z0-9._-]{0,98}[a-z0-9])?/[a-z0-9](?:[a-z0-9._/-]{0,198}[a-z0-9])?"
                       r"@sha256:[0-9a-f]{64}")
ANALYZE_KEYS = {"data_env", "checks", "coverage", "rea_image", "rea_image_env", "max_hypotheses", "docs_paths", "test_paths", "bench",
                "max_loops", "grading", "commit_grades", "notes_path", "notes_dir",
                "max_open_questions", "publication", "publication_ready", "generated_paths", "new_id", "lock",
                "ui_workflow"}
UI_WORKFLOW_KEYS = {"evidence_env", "result_path"}  # analyze.ui_workflow: the evidence folder and the result file
COVERAGE_KEYS = {"argv", "timeout_seconds"}
# (default, lowest, highest) of the whole-number settings.
LIMITS = {"max_hypotheses": (50, 1, 200), "max_loops": (2, 1, 5), "max_open_questions": (3, 0, 20)}
PATHS_MAX = 20
# Where a committed result goes (analyze.publication): it stays on the run's local branch, or the publish gate pushes
# the branch and opens a draft PR to the target branch.
PUBLICATIONS = ("local", "pull-request")
# What one analysis excludes while it runs (analyze.lock, publication pull-request): every other analysis of the
# repository, or only those of an overlapping scope or the same question.
LOCKS = ("repository", "topic")
# The variables a data folder variable must never be: the factory's own secrets and the bench variables.
RESERVED_ENVS = {"FACTORY_SIGNING_CONFIG", "FACTORY_GH_TOKEN", "GH_TOKEN", "GITHUB_TOKEN", "ANTHROPIC_API_KEY",
                 "SSH_AUTH_SOCK", "HOME", "PATH", "GITHUB_APP_PRIVATE_KEY", "GITHUB_APP_PRIVATE_KEY_PATH",
                 "ARCHON_GITHUB_APP_REPO", "ARCHON_GIT_CREDENTIAL", "ARCHON_GIT_CREDENTIAL_PORT",
                 "ARCHON_PORT"}

def rea_image(analyze: dict[str, Any]) -> str:
    """The rea-container image: the policy's rea_image, or the value of the variable rea_image_env names. It must be
    pinned by digest. An error names the variable, never its value."""
    where = "Policy analyze rea_image"
    image = analyze.get("rea_image")
    if "rea_image_env" in analyze:
        where = "Variable " + str(analyze["rea_image_env"]) + " (analyze rea_image_env)"
        image = os.environ.get(analyze["rea_image_env"])
    if not isinstance(image, str) or not REA_IMAGE.fullmatch(image):
        raise ValueError(where + " must be the rea-container image pinned by digest: "
                         "ghcr.io/<owner>/<name>@sha256:<64 hex digits>. A tag alone is refused")
    return image


# Files the result commit may never touch, whatever docs_paths and test_paths say.
NEVER_IN_RESULT = (".archon/factory.json", ".archon/radio-cps-factory.json", ".claude/settings.json", ".rcf-analyze/rea-mcp.json")

# The property names and grades of rcf-oracle (rcf-oracle.yaml, answer.facts).
PROPERTIES = ("offset", "length", "size", "type", "encoding", "enum_values", "range", "scale", "unit", "default",
              "condition", "meaning", "bit", "count", "order", "checksum", "alignment")
GRADES = ("C", "E", "?")
HYPOTHESIS_KEYS = {"subject", "property", "value", "grade", "evidence"}
OPTIONAL_KEYS = {"location", "observation"}
OBSERVATION_KINDS = ("static", "capture", "bench_change", "review")
BENCH_KINDS = ("capture", "bench_change")  # the observations a bench session can make
NOTE_KEYS = {"subject", "text"}
OBSERVATION_MAX, NOTES_MAX, NOTE_MAX, SUBJECTS_MAX = 300, 50, 200, 100
SUBJECT_MAX, VALUE_MAX, EVIDENCE_MAX, EVIDENCE_PATH_MAX, LOCATION_MAX = 80, 200, 10, 1000, 200
# Grading rules (analyze.grading): per grade C and E, {min_files, kinds}. A downgrade goes one step: C to E, E to ?.
GRADED = ("C", "E")
DOWNGRADE = {"C": "E", "E": "?"}
RULE_KEYS = {"min_files", "kinds"}
KINDS_MAX = 5
# The grades a result may commit (analyze.commit_grades).
COMMIT_GRADES = (["C"], ["C", "E"])
# The marker a committed fact carries in the docs, next to the fact: [C] or [E]. OPEN_MARKER marks a docs line that
# says something is not known yet; it asserts nothing, so it satisfies the marker rule for any subject.
OPEN_MARKER = "[?]"
MARKER = re.compile(r"\[(C|E)\]")
NOTES_PATH_MAX = 200
GLOB_CHARS = re.compile(r"[*?\[\]{}]")
SHA256 = re.compile(r"[0-9a-f]{64}")
CONTROL = re.compile(r"[\x00-\x1f\x7f]")

MANIFEST_MAX_FILES = 50000

# analyze.new_id: <letters><separator>{issue}<separator>{suffix}. The fixed letters are what makes an item ID
# detectable in a heading or a file name. No "." before {suffix}: a file extension would count as the suffix.
SEPARATOR = "[-_.]?"
NEW_ID = re.compile(r"([A-Za-z]{1,8})" + SEPARATOR + r"\{issue\}([-_]?)\{suffix\}")
# The question key of a run without an issue: the mark, then this many hex digits.
KEY_MARK, KEY_DIGITS = "q", 8
SUFFIX = "[a-z]{1,2}"
HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+(.*)$", re.M)


def setting(analyze: dict[str, Any], key: str) -> int:
    """A whole-number analyze setting, or its default."""
    return analyze.get(key, LIMITS[key][0])


def bench_on(analyze: dict[str, Any]) -> bool:
    return analyze.get("bench") is True


def publication(analyze: dict[str, Any]) -> str:
    """local (default): the result commit stays on the run's branch. pull-request: publish pushes it as a draft PR."""
    return analyze.get("publication", PUBLICATIONS[0])


def publication_ready(analyze: dict[str, Any]) -> bool:
    """false (default): the result PR stays a draft. true: the run applies the ready rule to it after publish."""
    return analyze.get("publication_ready", False) is True


def lock_mode(analyze: dict[str, Any]) -> str:
    return analyze.get("lock", LOCKS[0])


def commit_grades(analyze: dict[str, Any]) -> list[str]:
    """The grades whose hypotheses are candidates for the result: C, or C and E."""
    return sorted(analyze.get("commit_grades") or ["C"])


# ---------------------------------------------------------------- policy

def validate_globs(value: Any, label: str) -> None:
    if (not isinstance(value, list) or not value or len(value) > PATHS_MAX
            or any(not isinstance(g, str) or not g or g.startswith("/") or "\\" in g or ".." in g.split("/")
                   or CONTROL.search(g) for g in value)):
        raise ValueError("Policy analyze " + label + " must be a list of 1.." + str(PATHS_MAX)
                         + " globs inside the repository")


def validate_grading(grading: Any) -> None:
    """analyze.grading: {"C": {min_files, kinds}, "E": {...}}, each grade optional. min_files is 1..10 distinct evidence
    files (default 1); kinds is 0..5 groups of globs, and each group needs one evidence file that matches one of its
    globs (paths relative to the data folder)."""
    if not isinstance(grading, dict) or not grading or set(grading) - set(GRADED):
        raise ValueError("Policy analyze grading must be an object with a rule for C, E or both")
    for grade, rule in grading.items():
        label = "Policy analyze grading " + grade
        if not isinstance(rule, dict) or not rule or set(rule) - RULE_KEYS:
            raise ValueError(label + " must be {min_files, kinds} with at least one of them")
        if "min_files" in rule and (type(rule["min_files"]) is not int or not 1 <= rule["min_files"] <= EVIDENCE_MAX):
            raise ValueError(label + " min_files must be a whole number, 1.." + str(EVIDENCE_MAX))
        kinds = rule.get("kinds", [])
        if not isinstance(kinds, list) or len(kinds) > KINDS_MAX:
            raise ValueError(label + " kinds must be a list of at most " + str(KINDS_MAX) + " glob groups")
        for n, group in enumerate(kinds, 1):
            validate_globs(group, "grading " + grade + " kinds group " + str(n))


def validate_notes_path(value: Any, docs_paths: list[str], matches: Any) -> None:
    if (not isinstance(value, str) or not value or len(value) > NOTES_PATH_MAX or value.startswith("/") or "\\" in value
            or ".." in value.split("/") or GLOB_CHARS.search(value) or CONTROL.search(value) or value.endswith("/")):
        raise ValueError("Policy analyze notes_path must be one file path inside the repository, no glob, at most "
                         + str(NOTES_PATH_MAX) + " characters")
    if not matches(value, docs_paths):
        raise ValueError("Policy analyze notes_path must be inside docs_paths")
    if value in NEVER_IN_RESULT:
        raise ValueError("Policy analyze notes_path must not be " + value)


def validate_notes_dir(value: Any, docs_paths: list[str], matches: Any) -> None:
    if (not isinstance(value, str) or len(value) > NOTES_PATH_MAX or {"", ".", ".."} & set(value.split("/"))
            or "\\" in value or GLOB_CHARS.search(value) or CONTROL.search(value)):
        raise ValueError("Policy analyze notes_dir must be one folder inside the repository, no glob, no trailing /, "
                         "at most " + str(NOTES_PATH_MAX) + " characters")
    # One file name of each key form (question_key): the result's scope rule must accept the notes file.
    if not all(matches(notes_file({"notes_dir": value}, key, "00000000"), docs_paths) for key in (question_key(1, ""), question_key(0, ""))):
        raise ValueError("Policy analyze notes_dir must be a folder whose files are inside docs_paths")
    if value.split("/")[0] in {path.split("/")[0] for path in NEVER_IN_RESULT}:
        raise ValueError("Policy analyze notes_dir must not be " + value)


def validate_ui_workflow(analyze: dict[str, Any], matches: Any) -> None:
    """analyze.ui_workflow: {evidence_env, result_path}. evidence_env names the variable of the second data folder
    (manuals, screenshots, captures of the software's UI); result_path is the one JSON file a UI-workflow result
    commits, outside the paths the protocol result writes and the files the run itself owns."""
    value = analyze["ui_workflow"]
    if not isinstance(value, dict) or set(value) != UI_WORKFLOW_KEYS:
        raise ValueError("Policy analyze ui_workflow must be {evidence_env, result_path}")
    name = value["evidence_env"]
    if (not isinstance(name, str) or not ENV_NAME.fullmatch(name) or name in RESERVED_ENVS
            or name == analyze.get("data_env")):
        raise ValueError("Policy analyze ui_workflow evidence_env must name an environment variable (A-Z, 0-9, _) "
                         "other than data_env that holds the UI evidence folder")
    path = value["result_path"]
    if (not isinstance(path, str) or not path or len(path) > NOTES_PATH_MAX or path.startswith("/") or "\\" in path
            or {"", ".", ".."} & set(path.split("/")) or GLOB_CHARS.search(path) or CONTROL.search(path)
            or not path.endswith(".json")):
        raise ValueError("Policy analyze ui_workflow result_path must be one .json file path inside the repository, "
                         "no glob, at most " + str(NOTES_PATH_MAX) + " characters")
    if (path in NEVER_IN_RESULT or path.split("/")[0] in {p.split("/")[0] for p in NEVER_IN_RESULT}
            or any(matches(path, analyze.get(k) or []) for k in ("docs_paths", "test_paths", "generated_paths"))):
        raise ValueError("Policy analyze ui_workflow result_path must be outside docs_paths, test_paths, "
                         "generated_paths, .archon, .claude and .rcf-analyze")


def notes_file(analyze: dict[str, Any], key: str, run_id: str) -> str:
    """The notes file of one run: notes_path, or the run's own new file in notes_dir."""
    if "notes_dir" in analyze:
        return analyze["notes_dir"] + "/" + key + "-" + run_id[:8] + ".md"
    return analyze["notes_path"]


def validate_analyze(policy: Any, matches: Any = None, validate_commands: Any = None, safe_argv: Any = None,
                     plain_relative: Any = None) -> None:
    """The analyze key of a policy (the whole policy is given: bench: true needs its bench key). Raises ValueError
    with the first problem. matches, validate_commands, safe_argv and plain_relative are rcf.py's (given by the caller,
    so this module does not import rcf.py)."""
    if matches is None or validate_commands is None or safe_argv is None or plain_relative is None:
        import rcf  # noqa: PLC0415 - only when called without the helpers
        matches, validate_commands, safe_argv = rcf.matches, rcf.validate_commands, rcf.safe_argv
        plain_relative = rcf.plain_relative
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
    if any(p in a for c in [*analyze["checks"], coverage] for a in c["argv"] for p in ("{oracle}", "{oracle_runner}")):
        raise ValueError("Policy analyze commands must not use {oracle} or {oracle_runner}: they may appear only in an "
                         "oracle's own checks")
    timeout = coverage.get("timeout_seconds", 300)
    if type(timeout) is not int or not 1 <= timeout <= 7200:
        raise ValueError("Policy analyze coverage timeout_seconds must be 1..7200")
    if ("rea_image" in analyze) == ("rea_image_env" in analyze):
        raise ValueError("Policy analyze must set exactly one of rea_image and rea_image_env")
    if "rea_image_env" in analyze:
        if not isinstance(analyze["rea_image_env"], str) or not ENV_NAME.fullmatch(analyze["rea_image_env"]):
            raise ValueError("Policy analyze rea_image_env must name an environment variable (A-Z, 0-9, _)")
    else:
        rea_image(analyze)
    for key, (_, low, high) in LIMITS.items():
        if key in analyze and (type(analyze[key]) is not int or not low <= analyze[key] <= high):
            raise ValueError("Policy analyze " + key + " must be a whole number, " + str(low) + ".." + str(high))
    for key in ("docs_paths", "test_paths"):
        validate_globs(analyze.get(key), key)
        hit = [path for path in NEVER_IN_RESULT if matches(path, analyze[key])]
        if hit:
            raise ValueError("Policy analyze " + key + " must not cover " + ", ".join(hit))
    if ("notes_path" in analyze) == ("notes_dir" in analyze):
        raise ValueError("Policy analyze must set exactly one of notes_path and notes_dir")
    if "notes_dir" in analyze:
        validate_notes_dir(analyze["notes_dir"], analyze["docs_paths"], matches)
    else:
        validate_notes_path(analyze["notes_path"], analyze["docs_paths"], matches)
    if "generated_paths" in analyze and analyze["generated_paths"] != []:
        validate_globs(analyze["generated_paths"], "generated_paths")
        # Such an entry matches no path, and the rule would be off without a word.
        if not all(plain_relative(g) for g in analyze["generated_paths"]):
            raise ValueError("Policy analyze generated_paths must have no empty or . segment; for a folder write "
                             "<folder>/**")
        if "notes_dir" in analyze:
            # One file name of each key form, as validate_notes_dir checks against docs_paths.
            if any(matches(notes_file(analyze, key, "00000000"), analyze["generated_paths"])
                   for key in (question_key(1, ""), question_key(0, ""))):
                raise ValueError("Policy analyze generated_paths must not cover the files of notes_dir")
        elif matches(analyze["notes_path"], analyze["generated_paths"]):
            raise ValueError("Policy analyze generated_paths must not cover notes_path")
    if "new_id" in analyze and (not isinstance(analyze["new_id"], str) or not NEW_ID.fullmatch(analyze["new_id"])):
        raise ValueError("Policy analyze new_id must be <letters><optional - _ .>{issue}<optional - _>{suffix}, "
                         "for example U-{issue}{suffix}")
    if "grading" in analyze:
        validate_grading(analyze["grading"])
    if "commit_grades" in analyze and (not isinstance(analyze["commit_grades"], list)
                                       or analyze["commit_grades"] not in COMMIT_GRADES):
        raise ValueError("Policy analyze commit_grades must be [\"C\"] or [\"C\", \"E\"]")
    if "publication" in analyze and analyze["publication"] not in PUBLICATIONS:
        raise ValueError("Policy analyze publication must be \"local\" or \"pull-request\"")
    if "publication_ready" in analyze and type(analyze["publication_ready"]) is not bool:
        raise ValueError("Policy analyze publication_ready must be true or false")
    if publication_ready(analyze) and publication(analyze) != "pull-request":
        raise ValueError("Policy analyze publication_ready needs publication \"pull-request\"")
    if "lock" in analyze and analyze["lock"] not in LOCKS:
        raise ValueError("Policy analyze lock must be \"repository\" or \"topic\"")
    if lock_mode(analyze) == "topic":
        # Analyses in parallel must not write one notes file or choose one item ID.
        if publication(analyze) != "pull-request":
            raise ValueError("Policy analyze lock \"topic\" needs publication \"pull-request\"")
        for key in ("notes_dir", "new_id"):
            if key not in analyze:
                raise ValueError("Policy analyze lock \"topic\" needs " + key)
    for key in ("target_remote", "target_branch"):
        if key in policy and (not isinstance(policy[key], str) or not re.fullmatch(r"[A-Za-z0-9._/-]+", policy[key])
                              or ".." in policy[key] or policy[key].startswith("-")):
            raise ValueError("Invalid " + key)
    if "ui_workflow" in analyze:
        validate_ui_workflow(analyze, matches)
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


VCS_DIRS = frozenset({".git", ".hg", ".svn"})
PATH_TOKEN = re.compile(r"[\w.\-/]+")


def data_file_names(manifest: dict[str, Any]) -> tuple[set[str], set[str]]:
    """The names a test must not use. Paths: every manifest path in a folder, found anywhere in the text. Names: a
    basename of 6 or more characters with an extension, found only as a whole path-like token or one of its
    segments. A basename without an extension (a word such as "config") and a file in a version-control folder
    (.git, .hg, .svn) give no name; their full paths still count."""
    paths: set[str] = set()
    names: set[str] = set()
    for f in manifest.get("files", []):
        parts = f["path"].split("/")
        if len(parts) > 1:
            paths.add(f["path"])
        base = parts[-1]
        if len(base) >= 6 and "." in base.strip(".") and not VCS_DIRS & set(parts[:-1]):
            names.add(base)
    return paths, names


def names_data_file(text: str, paths: set[str], names: set[str]) -> bool:
    """True when the text holds a manifest path, or a manifest basename as a whole token or path segment. A name
    inside an identifier or a longer file name does not count."""
    if any(p in text for p in paths):
        return True
    for token in PATH_TOKEN.findall(text):
        if any(segment.rstrip(".") in names for segment in token.split("/")):
            return True
    return False


# ---------------------------------------------------------------- hypotheses

def one_line(value: Any, longest: int, empty: bool = False) -> bool:
    return (isinstance(value, str) and (empty or bool(value.strip())) and len(value) <= longest
            and not CONTROL.search(value))


def hypothesis_problems(item: Any, files: dict[str, str], need_location: bool = False) -> list[str]:
    """Every problem of one hypothesis against the format and the manifest (files: path -> sha256). need_location: a
    C or E needs a location (the static lane). Messages name fields and rules, never values."""
    if not isinstance(item, dict):
        return ["is not an object"]
    problems = []
    if not HYPOTHESIS_KEYS <= set(item) <= HYPOTHESIS_KEYS | OPTIONAL_KEYS:
        problems.append("must have the fields " + ", ".join(sorted(HYPOTHESIS_KEYS)) + " and may have "
                        + ", ".join(sorted(OPTIONAL_KEYS)))
    location = item.get("location", "")
    blank = isinstance(location, str) and not location.strip()
    if not blank and not one_line(location, LOCATION_MAX):
        problems.append("location must be one line of at most " + str(LOCATION_MAX) + " characters")
    elif need_location and item.get("grade") in GRADED and blank:
        problems.append("location is required for grade C and E from the static lane")
    if "observation" in item:
        proposed = item["observation"]
        if not (isinstance(proposed, dict) and set(proposed) == {"kind", "text"}
                and proposed["kind"] in OBSERVATION_KINDS and one_line(proposed["text"], OBSERVATION_MAX, empty=True)):
            problems.append("observation must be {kind, text}: kind one of " + ", ".join(OBSERVATION_KINDS)
                            + "; text one line of at most " + str(OBSERVATION_MAX) + " characters")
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


def lane_hypotheses(output: Any, files: dict[str, str], limit: int,
                    need_location: bool = False) -> tuple[list[dict[str, Any]], list[str]]:
    """The valid hypotheses of one lane's output {hypotheses: [...]}, at most limit, and the problems of the rest. A
    hypothesis with a problem is left out as a whole; the problem names its number."""
    valid, problems, _, _ = lane_results(output, files, limit, need_location)
    return valid, problems


def lane_results(output: Any, files: dict[str, str], limit: int, need_location: bool = False,
                 grading: dict[str, Any] | None = None, matches: Any = None,
                 scan: Callable[[str], list[str]] | None = None
                 ) -> tuple[list[dict[str, Any]], list[str], list[dict[str, Any]], list[dict[str, Any]]]:
    """lane_hypotheses, then the grading rules on each valid hypothesis: the valid ones (downgraded where a rule is
    not met), the problems, one record per downgrade {hypothesis, from, to, rules}, and one per observation that scan
    (the leak filter: reason codes for a text) found something in {hypothesis, item, codes}. Such an observation keeps
    its kind (a closed list) and loses its text; its hypothesis stays. The records hold numbers, rule names and codes,
    never values."""
    if not isinstance(output, dict) or not isinstance(output.get("hypotheses"), list):
        return [], ["the output is not {hypotheses: [...]}"], [], []
    valid, problems, downgrades, dropped = [], [], [], []
    for n, item in enumerate(output["hypotheses"], 1):
        found = hypothesis_problems(item, files, need_location)
        if found:
            problems += ["hypothesis " + str(n) + ": " + p for p in found]
        elif len(valid) >= limit:
            problems.append("hypothesis " + str(n) + ": more than max_hypotheses (" + str(limit) + ")")
        else:
            kept = {k: item[k] for k in sorted(HYPOTHESIS_KEYS)}
            if str(item.get("location", "")).strip():
                kept["location"] = item["location"].strip()
            proposed = item.get("observation")
            if proposed and proposed["text"].strip():
                codes = scan(proposed["text"]) if scan else []
                if codes:
                    dropped.append({"hypothesis": n, "item": "observation", "codes": codes})
                    kept["observation"] = {"kind": proposed["kind"]}
                else:
                    kept["observation"] = {"kind": proposed["kind"], "text": proposed["text"].strip()}
            if grading:
                kept, missed = apply_grading(kept, grading, matches)
                if missed:
                    downgrades.append({"hypothesis": n, "from": item["grade"], "to": kept["grade"], "rules": missed})
            valid.append(kept)
    return valid, problems, downgrades, dropped


def lane_notes(output: Any, scan: Callable[[str], list[str]] | None = None
               ) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    """The search notes of one lane's output {notes: [{subject, text}]}, at most NOTES_MAX, and one record per note
    left out: {note, rules} for the format, {note, codes} for what scan found. A missing notes key is no notes."""
    raw = output.get("notes", []) if isinstance(output, dict) else []
    if not isinstance(raw, list):
        return [], [{"item": "notes", "rules": ["notes must be a list"]}]
    notes: list[dict[str, str]] = []
    dropped: list[dict[str, Any]] = []
    for n, note in enumerate(raw, 1):
        if not (isinstance(note, dict) and set(note) == NOTE_KEYS and one_line(note["subject"], SUBJECT_MAX)
                and one_line(note["text"], NOTE_MAX)):
            dropped.append({"note": n, "rules": ["a note is {subject, text}, one line each, of at most "
                                                 + str(SUBJECT_MAX) + " and " + str(NOTE_MAX) + " characters"]})
            continue
        codes = sorted({c for key in NOTE_KEYS for c in scan(note[key])}) if scan else []
        if codes:
            dropped.append({"note": n, "codes": codes})
        elif len(notes) >= NOTES_MAX:
            dropped.append({"note": n, "rules": ["more than " + str(NOTES_MAX) + " notes"]})
        else:
            notes.append({"subject": note["subject"].strip(), "text": note["text"].strip()})
    return notes, dropped


# ---------------------------------------------------------------- grading rules

def rule_misses(item: dict[str, Any], grade: str, rule: dict[str, Any], matches: Any) -> list[str]:
    """The names of the parts of one grade's rule that the hypothesis's evidence does not meet."""
    names = [e["file"] for e in item["evidence"]]
    missed = []
    if len(set(names)) < rule.get("min_files", 1):
        missed.append("grading " + grade + " min_files")
    for n, group in enumerate(rule.get("kinds", []), 1):
        if not any(matches(name, group) for name in names):
            missed.append("grading " + grade + " kinds group " + str(n))
    return missed


def apply_grading(item: dict[str, Any], grading: dict[str, Any], matches: Any = None) -> tuple[dict[str, Any], list[str]]:
    """The hypothesis graded by the policy's rules: a C that misses C's rule becomes E, an E that misses E's rule
    becomes ? (a C can go down twice). The names of the rules it missed."""
    if matches is None:
        import rcf  # noqa: PLC0415
        matches = rcf.matches
    item = dict(item)
    missed: list[str] = []
    while item["grade"] in grading:
        found = rule_misses(item, item["grade"], grading[item["grade"]], matches)
        if not found:
            break
        missed += found
        item["grade"] = DOWNGRADE[item["grade"]]
    return item, missed


def grading_text(analyze: dict[str, Any]) -> str:
    """The policy's grading rules in plain words, for the lanes' prompts."""
    grading = analyze.get("grading") or {}
    parts = []
    for grade in GRADED:
        rule = grading.get(grade)
        if not rule:
            parts.append(grade + " needs at least one evidence file.")
            continue
        text = grade + " needs at least " + str(rule.get("min_files", 1)) + " different evidence files"
        kinds = rule.get("kinds") or []
        if kinds:
            text += (", and at least one evidence file in each of these groups: "
                     + "; ".join("(" + " or ".join(group) + ")" for group in kinds))
        parts.append(text + ".")
    parts.append("The gate downgrades a hypothesis that does not meet its grade's rule: C to E, E to ?.")
    parts.append("The result commits grade " + " and ".join(commit_grades(analyze)) + ".")
    return " ".join(parts)


def subject_key(subject: str) -> str:
    """A subject as it compares: any case, any run of white space."""
    return " ".join(subject.split()).casefold()


def key_of(item: dict[str, Any]) -> tuple[str, str]:
    return (subject_key(item["subject"]), item["property"])


RANK = {"C": 2, "E": 1, "?": 0}


def merge(items: list[dict[str, Any]], grades: list[str] | tuple[str, ...] = ("C",)) -> list[dict[str, Any]]:
    """One entry per (subject, property), in the order first seen. The strongest grade wins; on equal grades the later
    one wins. The entry keeps the winner's observation, also a withheld one, or the other one's when the winner has
    none. Two values of the same committable grade (grades: C, or C and E) that differ in more than white space are a
    conflict (case counts: a protocol's R and r are different bytes): the entry is open, and conflict_with names the
    lanes and loops that reported that grade. An item is a lane's hypothesis (with lane and loop) or an entry of an
    earlier merge, whose sources and conflict stay. Every entry gets its status: candidate (its grade is in grades, no
    conflict) or open."""
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for item in items:
        key = key_of(item)
        earlier = merged.get(key) or {}
        own = item.get("sources") or [{k: item[k] for k in ("lane", "loop", "grade") if k in item}]
        sources = earlier.get("sources", []) + own
        parties = earlier.get("conflict_with", []) + item.get("conflict_with", [])
        if (earlier and earlier["grade"] == item["grade"] and item["grade"] in grades
                and earlier["value"].split() != item["value"].split()):
            parties += [{k: s[k] for k in ("lane", "loop") if k in s}
                        for s in sources if s.get("grade") == item["grade"]]
        wins = not earlier or RANK[item["grade"]] >= RANK[earlier["grade"]]
        winner, other = (item, earlier) if wins else (earlier, item)
        entry = {k: v for k, v in winner.items() if k not in ("lane", "loop")}
        entry.update(sources=sources, conflict=bool(parties))
        proposal = other.get("observation")
        if proposal and "observation" not in entry:
            entry["observation"] = proposal
        if parties:
            entry["conflict_with"] = [p for n, p in enumerate(parties) if p not in parties[:n]]
        merged[key] = entry
    for entry in merged.values():
        entry["status"] = "candidate" if entry["grade"] in grades and not entry["conflict"] else "open"
    return list(merged.values())


def open_question(entry: dict[str, Any]) -> dict[str, str]:
    """What stays unknown about one open entry, and the observation that could settle it with its kind. A conflict is
    for a review: the gate names the lanes that disagree. Otherwise the observation is the one a lane proposed, with
    the gate's sentence in place of a withheld text; without one, a person decides how to settle the point."""
    subject, prop = entry["subject"], entry["property"].replace("_", " ")
    point = "the " + prop + " of " + subject
    if entry.get("conflict"):
        unknown = "The analysis found different values for the " + prop + "."
        parties = ["the " + p["lane"] + " lane (loop " + str(p["loop"]) + ")" for p in entry["conflict_with"]]
        who = " and ".join(filter(None, [", ".join(parties[:-1]), parties[-1]]))
        kind, text = "review", "Compare the evidence of " + who + " for " + point + ", and decide which value holds."
    else:
        unknown = ("The " + prop + " is estimated as " + entry["value"].strip() + ", but no check confirmed it."
                   if entry["grade"] == "E" else "The " + prop + " is not known.")
        proposed = entry.get("observation")
        if proposed is None:
            kind, text = "review", "No lane proposed an observation. A person decides how to settle " + point + "."
        else:
            kind = proposed["kind"]
            text = proposed.get("text") or ("The leak filter withheld the text of the observation a lane proposed to "
                                            "settle " + point + ".")
    return {"subject": subject, "property": entry["property"], "unknown": unknown, "kind": kind, "observation": text}


def open_questions(entries: list[dict[str, Any]], limit: int | None = None,
                   named: set[str] | frozenset[str] = frozenset(), first: tuple[str, ...] = ()) -> list[dict[str, str]]:
    """The open questions of the open entries (one per entry, so one per subject and property), at most limit (None:
    all). Ranked, so the same entries give the same list: the kinds in first before all others, then subjects that
    named (the survey's subjects, normalized as key_of does) holds, then conflicts, then the stronger grade, then the
    entries more lanes touched, then the order first seen."""
    ranked = []
    for n, entry in enumerate(e for e in entries if e.get("status") == "open"):
        question = open_question(entry)
        lanes = {s.get("lane") for s in entry.get("sources") or [] if isinstance(s, dict)}
        ranked.append(((question["kind"] not in first, key_of(entry)[0] not in named, not entry.get("conflict"),
                        -RANK[entry["grade"]], -len(lanes), n), question))
    ranked.sort(key=lambda r: r[0])
    return [question for _, question in ranked][:limit]


# ---------------------------------------------------------------- canonical subjects

def canonical_subjects(survey: Any) -> tuple[list[str], list[str]]:
    """The names both lanes use, from the survey's subjects and then its hypotheses' subjects: each in its first
    spelling, once per subject_key, at most SUBJECTS_MAX. The problems name entry numbers and rules, never names."""
    if not isinstance(survey, dict):
        return [], []
    problems: list[str] = []
    listed = survey.get("subjects", [])
    if not isinstance(listed, list):
        problems.append("subjects must be a list")
        listed = []
    hypotheses = survey.get("hypotheses")
    named = [("subject " + str(n), name) for n, name in enumerate(listed, 1)]
    named += [("hypothesis " + str(n) + " subject", h.get("subject") if isinstance(h, dict) else None)
              for n, h in enumerate(hypotheses if isinstance(hypotheses, list) else [], 1)]
    found: dict[str, str] = {}
    for label, name in named:
        if not one_line(name, SUBJECT_MAX):
            problems.append(label + " must be one line of 1.." + str(SUBJECT_MAX) + " characters")
        else:
            found.setdefault(subject_key(name), name.strip())
    if len(found) > SUBJECTS_MAX:
        problems.append("more than " + str(SUBJECTS_MAX) + " subjects")
    return list(found.values())[:SUBJECTS_MAX], problems


# ---------------------------------------------------------------- scope of the question

SCOPE_MAX, SCOPE_NOTE_MAX = 200, 500


def scope_of(survey: Any, files: dict[str, str]) -> dict[str, Any]:
    """The data files the question applies to, from the survey's scope: each entry a file of the manifest or a folder
    (ending in /) that holds files of the manifest. An empty scope, or one with an entry the manifest does not hold,
    means every file; the problems name entry numbers and rules, never paths."""
    problems: list[str] = []
    entries: list[str] = []
    note = ""
    if not isinstance(survey, dict):
        problems.append("the survey output is not an object")
    else:
        raw = survey.get("scope")
        note_value = survey.get("scope_note", "")
        if isinstance(note_value, str) and len(note_value) <= SCOPE_NOTE_MAX:
            note = " ".join(note_value.split())
        if not isinstance(raw, list) or len(raw) > SCOPE_MAX:
            problems.append("scope must be a list of at most " + str(SCOPE_MAX) + " paths")
            raw = []
        for n, entry in enumerate(raw, 1):
            if not isinstance(entry, str) or not entry or CONTROL.search(entry):
                problems.append("scope entry " + str(n) + " is not a path")
            elif entry.endswith("/") and any(f.startswith(entry) for f in files):
                entries.append(entry)
            elif entry in files:
                entries.append(entry)
            else:
                problems.append("scope entry " + str(n) + " names no file or folder of the manifest")
    if problems or not entries:
        covered = len(files)
        return {"schema_version": 1, "all": True, "entries": [], "files": covered, "note": note, "problems": problems}
    entries = sorted(set(entries))
    covered = sum(1 for f in files if scopes_overlap(entries, [f]))
    return {"schema_version": 1, "all": False, "entries": entries, "files": covered, "note": note, "problems": []}


def scopes_overlap(a: list[str], b: list[str]) -> bool:
    """Whether two lists of scope entries can name one file: an equal entry, or an entry inside a folder of the other
    list. Folders end in /."""
    return any(x == y or (x.endswith("/") and y.startswith(x)) or (y.endswith("/") and x.startswith(y))
               for x in a for y in b)


# ---------------------------------------------------------------- the result's docs and test

def subject_pattern(subject: str) -> re.Pattern[str]:
    """A subject (or a value) in a text: whole words, any case, any run of white space."""
    words = [re.escape(w) for w in subject.split()]
    return re.compile(r"(?<!\w)" + r"\s+".join(words) + r"(?!\w)", re.I)


# A line that starts a new block: a list item (its wrapped lines follow it), and the one-line blocks below.
BLOCK_START = re.compile(r"^\s*(?:[-*+]\s|\d+[.)]\s)")
# A line that is a block of its own: a table row, a quote line, a code fence.
ONE_LINE_BLOCK = re.compile(r"^\s*(?:\||>|```|~~~)")
# A reference names a subject without stating a fact about it: the text of a Markdown link with a target, and a
# quoted name after the word "section" or a section sign.
REFERENCE = re.compile(r"\[[^\]\n]*\]\([^)\n]*\)|(?:\bsection|§)\s*(?:\"[^\"]*\"|“[^”]*”)", re.I)


def fact_blocks(old: str, new: str) -> list[list[str]]:
    """The Markdown blocks of the new content that hold an added line: paragraphs (lines up to a blank line), list
    items, table rows, quotes and fence lines. A heading is not a block. Added lines are counted as the leak
    filter counts them (leakguard.added_text): a line the old content has once and the new content twice is added
    once."""
    had: dict[str, int] = {}
    for line in old.splitlines():
        had[line] = had.get(line, 0) + 1
    blocks: list[tuple[list[str], bool]] = []
    current: list[str] = []
    added = False
    for line in new.splitlines():
        is_added = not had.get(line)
        if not is_added:
            had[line] -= 1
        heading = line.lstrip().startswith("#")
        if current and (not line.strip() or heading or BLOCK_START.match(line) or ONE_LINE_BLOCK.match(line)
                        or ONE_LINE_BLOCK.match(current[0])):
            blocks.append((current, added))
            current, added = [], False
        if line.strip() and not heading:
            current.append(line)
            added = added or is_added
    if current:
        blocks.append((current, added))
    return [lines for lines, has_added in blocks if has_added]


def fact_problems(candidates: list[dict[str, Any]], added_docs: dict[str, list[list[str]]], notes: str | None,
                  notes_name: str) -> list[str]:
    """What the result's docs miss. Every added docs block (fact_blocks) that records a finding carries the
    candidate's grade marker ([C] or [E]) anywhere in the block, or [?] on the line that names the subject when
    that line says it is not known yet. A block records a finding when it names the candidate's subject outside a
    reference and states its value (both whole words, any case, any white space); a block that names the subject
    without the value (a heading, a status line, a lead-in) states no finding. The notes file holds, for every
    candidate, one line with its marker, its subject, its location (when it has one) and each of its evidence
    files. Problems name candidate numbers, files of the repository and rules, never values."""
    problems = []
    patterns = [(subject_pattern(c["subject"]), "[" + c["grade"] + "]") for c in candidates]
    values = [subject_pattern(str(c.get("value", ""))) if str(c.get("value", "")).strip() else None
              for c in candidates]
    unmarked: dict[str, int] = {}
    for name, blocks in sorted(added_docs.items()):
        for block in blocks:
            text = "\n".join(block)
            plain = REFERENCE.sub(lambda m: re.sub(r"[^\n]", " ", m.group()), text)
            starts = [0]
            for line in block:
                starts.append(starts[-1] + len(line) + 1)
            for (pattern, marker), value in zip(patterns, values):
                if marker in text or value is not None and not value.search(plain):
                    continue
                for match in pattern.finditer(plain):
                    line = block[max(i for i, s in enumerate(starts[:-1]) if s <= match.start())]
                    if OPEN_MARKER not in line:
                        unmarked[name] = unmarked.get(name, 0) + 1
                        break
                else:
                    continue
                break
    for name, count in unmarked.items():
        problems.append(name + ": " + str(count) + " added paragraphs name a finding without its grade marker")
    lines = (notes or "").splitlines()
    if notes is None:
        problems.append("The notes file " + notes_name + " does not exist")
    for n, candidate in enumerate(candidates, 1):
        pattern, marker = patterns[n - 1]
        needed = [candidate.get("location") or ""] + [e["file"] for e in candidate["evidence"]]
        if notes is not None and not any(marker in line and pattern.search(line) and all(x in line for x in needed)
                                         for line in lines):
            problems.append("candidate " + str(n) + ": no line of the notes file holds its grade marker, subject, "
                            "location and evidence files")
    return problems


def docs_heads(globs: list[str]) -> list[str]:
    """The fixed leading folders of each glob ("docs/**" gives "docs"); a glob that starts with a wildcard gives none."""
    heads = []
    for glob in globs:
        fixed = []
        for segment in glob.split("/")[:-1]:
            if GLOB_CHARS.search(segment):
                break
            fixed.append(segment)
        if fixed:
            heads.append("/".join(fixed))
    return sorted(set(heads))


def reads_docs(source: str, docs_paths: list[str], notes_path: str = "", notes_dir: str = "") -> bool:
    """A static look at a test's source: does it name a docs path or a Markdown file? It finds a docs folder named
    as a string or followed by /, the notes path, the notes folder, and a string that ends in .md. It cannot see a
    path built at run time from pieces, or a docs file read by code outside the test."""
    # (folder followed by /, folder as a string): never a bare word, a folder name such as "notes" is also one.
    folders = [(head, head.split("/")[0]) for head in docs_heads(docs_paths)]
    if notes_dir:
        folders.append((notes_dir, notes_dir))
    for path, quoted in folders:
        if re.search(r"(?<![\w.-])" + re.escape(path) + r"/|[\"']" + re.escape(quoted) + r"[\"'/]", source):
            return True
    return bool(notes_path) and notes_path in source or bool(re.search(r"\.md[\"']", source, re.I))


# ---------------------------------------------------------------- new item IDs

def question_key(issue: Any, request: str) -> str:
    """The issue or question key: the issue number, or for a run without an issue the key mark and hex digits of the
    request text. It names the question, not the run."""
    if type(issue) is int and issue > 0:
        return str(issue)
    return KEY_MARK + hashlib.sha256(request.strip().encode("utf-8")).hexdigest()[:KEY_DIGITS]


def item_id_pattern(template: str) -> re.Pattern[str]:
    """What looks like an item ID of the template's scheme: its letters, then a number or a question key, then
    optionally letters, directly or after the template's separator."""
    prefix, separator = NEW_ID.fullmatch(template).groups()
    key = "(?:[0-9]+|%s[0-9a-f]{%d})" % (KEY_MARK, KEY_DIGITS)
    return re.compile(re.escape(prefix) + SEPARATOR + key + "(?:[a-z]+|" + re.escape(separator) + SUFFIX
                      + r")?(?![A-Za-z0-9])")


def item_ids(pattern: re.Pattern[str], name: str, content: str) -> set[str]:
    """The item IDs that start the file's name or a line that reads as an ATX heading, wherever that line is."""
    texts = [name.rsplit("/", 1)[-1], *HEADING.findall(content)]
    return {found.group() for found in (pattern.match(text.lstrip("`*[(")) for text in texts) if found}


def valid_new_id(template: str, key: str, item_id: str) -> bool:
    stem = template.replace("{issue}", key).replace("{suffix}", "")
    return bool(re.fullmatch(re.escape(stem) + SUFFIX, item_id))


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


# ---------------------------------------------------------------- review of the written result

LENSES = ("evidence", "completeness", "consistency", "code")
LENS_KINDS = {"evidence": ("overclaim", "unsupported"), "completeness": ("missing",),
              "consistency": ("contradiction",), "code": ("code",)}
NEEDS_HYPOTHESIS = ("overclaim", "missing")  # kinds about a hypothesis, so they always name one
SEVERITIES = ("blocking", "note")
FINDING_KEYS = {"file", "line", "kind", "hypothesis", "severity", "text"}
FINDINGS_MAX, FINDING_TEXT_MAX = 30, 300
HUNK = re.compile(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def hypothesis_ids(merged: list[dict[str, Any]], questions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The merged hypotheses with the IDs the review names: H<n> in the order of hypotheses.json, which merge never
    changes. expected says what the result owes the entry: "fact" (a candidate), "open" (one of the selected open
    questions) or "none"."""
    asked = {key_of(q): q for q in questions}
    records = []
    for number, entry in enumerate(merged, 1):
        record = {k: entry[k] for k in ("subject", "property", "value", "grade", "status", "conflict", "location",
                                        "evidence") if k in entry}
        question = asked.get(key_of(entry))
        expected = "fact" if entry["status"] == "candidate" else "open" if question else "none"
        if expected == "open":
            record["unknown"] = question["unknown"]
        records.append({"id": "H" + str(number), **record, "expected": expected})
    return records


def text_lines(content: bytes) -> list[str]:
    """The lines of a file as an editor numbers them."""
    lines = content.decode("utf-8", errors="replace").split("\n")
    return lines[:-1] if lines[-1] == "" else lines


def diff_hunks(name: str, old: bytes, new: bytes) -> tuple[str, list[list[int]]]:
    """The unified diff of one text file and the [first, last] lines of each hunk in the new file. A file with no
    content left has no lines to name."""
    diff = list(difflib.unified_diff(text_lines(old), text_lines(new), "a/" + name, "b/" + name, lineterm=""))
    ranges = []
    for line in diff:
        found = HUNK.match(line)
        if found:
            first, count = int(found[1]), int(found[2] if found[2] is not None else 1)
            if count:
                ranges.append([first, first + count - 1])
    return "".join(line + "\n" for line in diff), ranges


def finding_problems(lens: str, item: Any, anchors: dict[str, list[list[int]]], ids: set[str]) -> list[str]:
    """The codes of one lens finding the gate refuses: it must name a line of a hunk of the reviewed diff, only
    hypothesis IDs that exist and a kind of its lens."""
    if not isinstance(item, dict) or set(item) != FINDING_KEYS or item["severity"] not in SEVERITIES:
        return ["shape"]
    codes = []
    line = item["line"]
    ranges = anchors.get(item["file"]) if isinstance(item["file"], str) else None
    if type(line) is not int or not any(first <= line <= last for first, last in ranges or []):
        codes.append("anchor")
    if item["kind"] not in LENS_KINDS[lens]:
        codes.append("kind")
    if item["hypothesis"] == "":
        if item["kind"] in NEEDS_HYPOTHESIS:
            codes.append("needs_hypothesis")
    elif not isinstance(item["hypothesis"], str) or item["hypothesis"] not in ids:
        codes.append("hypothesis")
    if not one_line(item["text"], FINDING_TEXT_MAX):
        codes.append("text")
    return codes


def check_findings(lens: str, findings: list[Any], anchors: dict[str, list[list[int]]],
                   ids: set[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """One lens's findings: the valid ones, and for each refused one its number and codes, never its text."""
    valid, refused = [], []
    for number, item in enumerate(findings, 1):
        codes = ["shape"] if number > FINDINGS_MAX else finding_problems(lens, item, anchors, ids)
        if codes:
            refused.append({"lens": lens, "finding": number, "codes": codes})
        else:
            valid.append({"lens": lens, **item})
    return valid, refused


def apply_votes(findings: list[dict[str, Any]], voters: list[Any]) -> list[dict[str, Any]]:
    """The findings with their status: a blocking finding that two or more of the verifiers reject is demoted to a
    note. Only a voter's first vote on a finding counts, and a missing vote upholds it."""
    rejections: dict[str, int] = {}
    for votes in voters:
        first: dict[str, Any] = {}
        for vote in votes if isinstance(votes, list) else []:
            if isinstance(vote, dict) and isinstance(vote.get("id"), str):
                first.setdefault(vote["id"], vote.get("real"))
        for finding_id, real in first.items():
            rejections[finding_id] = rejections.get(finding_id, 0) + (real is False)
    return [{**f, "status": ("note" if f["severity"] == "note"
                             else "demoted" if rejections.get(f["id"], 0) >= 2 else "kept")} for f in findings]
