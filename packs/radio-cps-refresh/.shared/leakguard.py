"""Deterministic leak filter: confidential oracle knowledge must never reach a project repository.

Confidential: names of vendor tools, raw captures, personal data from radio memories, and how something
was found. The filter fails closed: one hit withholds the whole item. It never redacts or rewrites.
Findings carry reason codes and locations only, never the matched text.

Outbound allowlist: text built only from fixed templates and allowlisted values, with the deny-list scan as a second
check over the built text (docs/analyze.md, Outbound allowlist).
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import string
from typing import Any, Iterable, Mapping

# Raw data: byte dumps and encoded blobs.
HEX_DUMP = re.compile(r"(?:\b[0-9A-Fa-f]{2}[\s:,.-]?){24,}")
HEX_RUN = re.compile(r"\b(?:0x)?[0-9A-Fa-f]{48,}\b")
# A run of hex digits only (a git commit SHA) is left to HEX_RUN: base64 needs one character outside hex.
# Base64 of 30 or more bytes has both letter cases; a lowercase path or a hex run (a commit SHA) has not.
BASE64_RUN = re.compile(r"(?<![A-Za-z0-9+/])(?=[A-Za-z0-9+/]*[A-Z])(?=[A-Za-z0-9+/]*[a-z])[A-Za-z0-9+/]{40,}={0,2}")
# Machine and file references.
# A Windows path needs a lone drive letter and a whole directory name: `C:\Users\`, also escaped as `C:\\Users\\`.
# A regex class or an escape after a word (`contents:\s*`, `first:\n  `) is no path.
HOME_PATH = re.compile(r"(?:/Users/|/home/|/private/|/tmp/|~/|(?<![A-Za-z0-9_\\])[A-Za-z]:\\{1,2}"
                       r"[A-Za-z0-9_$.~-][A-Za-z0-9_ $.~-]*[A-Za-z0-9_$.~-]\\)")
DATA_FILE = re.compile(r"\b[\w.-]+\.(?:pcapng|pcap|bin|dat|img|dmp|log|csv|exe|dll|sys|hex|raw|rdt|icf|cap)\b", re.I)
# Personal data.
EMAIL_ADDRESS = re.compile(r"\b[\w.+-]+@([\w-]+\.[\w.-]+)\b")
# Reserved names (RFC 2606, RFC 6761) belong to no one, so tests may use them for an invented identity.
RESERVED_DOMAIN = re.compile(r"(?:^|\.)(?:example\.(?:com|net|org)|example|invalid|test|localhost)\.?$", re.I)
# A mail domain ends in a top-level domain of letters (or an IDN label). name@1.2.3 and name@1.2.3-rc.beta are
# package versions (package manifests, lockfiles, install commands), not addresses.
MAIL_TLD = re.compile(r"\.(?:[A-Za-z]{2,63}|xn--[A-Za-z0-9-]{1,59})\.?$")
VERSION = re.compile(r"\d+\.\d+(?:[.-]|$)")


class _Email:
    """Finds an email address, except one at a reserved domain or a package version written as name@version."""

    @staticmethod
    def search(text: str) -> bool:
        return any(MAIL_TLD.search(m.group(1)) and not VERSION.match(m.group(1)) and not RESERVED_DOMAIN.search(m.group(1))
                   for m in EMAIL_ADDRESS.finditer(text))


EMAIL = _Email()
CALLSIGN = re.compile(r"\b(?:[A-Z]{1,2}|[0-9][A-Z]|[A-Z][0-9])[0-9][A-Z]{1,4}(?:/[A-Z0-9]{1,4})?\b")
# Oracle answers only (a diff or a commit message may hold a lowercase identifier, an enum list or a mount path in
# ordinary text): lowercase callsigns, /Volumes/ paths, and byte dumps written as 0x.. or as decimal numbers.
CALLSIGN_ANY = re.compile(CALLSIGN.pattern, re.I)
# Ordinary lowercase terms of the shape of a callsign.
NOT_CALLSIGN = {"i2c", "i2s", "e2e", "b2b", "p2p", "k8s", "s3a", "a4b"}
VOLUMES_PATH = re.compile(r"/Volumes/")
HEX_BYTES = re.compile(r"(?<![\w])(?:0x[0-9A-Fa-f]{2}\b[\s,;:.-]*){16,}", re.I)
DECIMAL_BYTES = re.compile(r"(?<![\w.])\d{1,3}(?:[\s,;:]+\d{1,3}(?![\w.])){23,}")


class _Callsign:
    """Finds a callsign in any case, except a known ordinary term."""

    @staticmethod
    def search(text: str) -> bool:
        return any(m.group(0).lower() not in NOT_CALLSIGN for m in CALLSIGN_ANY.finditer(text))


class _DecimalBytes:
    """Finds a run of 24 or more byte values written as decimal numbers, except a counting sequence
    (0, 1, 2, ... is an enum list, not a dump)."""

    @staticmethod
    def search(text: str) -> bool:
        for m in DECIMAL_BYTES.finditer(text):
            numbers = [int(n) for n in re.findall(r"\d+", m.group(0))]
            if max(numbers) <= 255 and any(b - a != 1 for a, b in zip(numbers, numbers[1:])):
                return True
        return False


class _HexBytes:
    @staticmethod
    def search(text: str) -> bool:
        return bool(HEX_BYTES.search(text))


LONG_NUMBER = re.compile(r"(?<![\d.])\d{7,}(?![\d.])")
MAC = re.compile(r"\b(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}\b")
# How something was found.
METHOD = re.compile(r"\b(?:captur\w*|sniff\w*|wireshark|usbpcap|pcap\w*|decompil\w*|disassembl\w*|ghidra|frida|"
                    r"debugg\w*|breakpoint\w*|dissect\w*|hook(?:ed|ing)|dump(?:ed|ing|s)?|trac(?:ed|ing)|"
                    r"reverse[- ]engineer\w*|probe[ds]?|probing|experiment\w*|observ(?:ed|ation)|"
                    r"we (?:found|saw|noticed|tried)|i (?:found|saw|noticed|tried)|cps|oracle)\b", re.I)

ORACLE_CODES = ("deny_term", "hex_dump", "hex_run", "base64", "path", "data_file", "email", "callsign",
                "long_number", "mac", "method", "callsign_any", "volumes_path", "hex_bytes", "decimal_bytes")
# Code diffs: test fixtures legitimately hold hex data; the project's own hooks judge raw radio data in code.
DIFF_CODES = ("deny_term", "path", "email")
# A file with a NUL byte is scanned as bytes, for deny terms and paths only: random bytes look like an email
# address too often. For the same reason its path detector knows only the long directory prefixes.
BINARY_PATH = re.compile(r"/Users/|/home/|/private/|/tmp/")
# A changed entry that cannot be read at all (a nested repository). scan_diff reports it; no detector has this code.
UNSCANNABLE = "unscannable"
OUTBOUND_CODES = ("deny_term", "hex_dump", "hex_run", "base64", "path", "email", "callsign", "data_file")
DETECTORS = {"hex_dump": HEX_DUMP, "hex_run": HEX_RUN, "base64": BASE64_RUN, "path": HOME_PATH,
             "data_file": DATA_FILE, "email": EMAIL, "callsign": CALLSIGN, "long_number": LONG_NUMBER,
             "mac": MAC, "method": METHOD, "callsign_any": _Callsign(), "volumes_path": VOLUMES_PATH,
             "hex_bytes": _HexBytes(), "decimal_bytes": _DecimalBytes()}


def deny_terms(env_names: list[str] | None = None, extra: list[str] | None = None) -> list[str]:
    """Deny-list patterns from environment variables. A variable holds either the path of a file with one
    pattern per line (# comments allowed), or the patterns themselves, separated by newlines or |.
    Patterns are regular expressions, matched case-insensitively; an invalid one is matched literally.
    A pattern shorter than 3 characters is an error: it would match almost every text, and to drop it would
    leave its term unprotected. The error never shows the pattern.
    A value that contains / or starts with ~ or . is a path: it must name a readable file. A deny list that
    moved must stop the run, not become a pattern. Errors name the variable, never its value."""
    terms: list[str] = list(extra or [])
    for name in env_names or []:
        value = os.environ.get(name)
        if not value or not value.strip():
            raise ValueError("Deny list environment variable is not set: " + name)
        path = Path(value.strip()).expanduser()
        try:
            is_file = len(value) < 1024 and path.is_file()
        except (OSError, ValueError):
            is_file = False
        if is_file:
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                raise ValueError("Deny list environment variable " + name + " names a file that cannot be read") from None
            entries = [line for line in text.splitlines() if not line.strip().startswith("#")]
        elif "/" in value or value.strip().startswith(("~", ".")):
            raise ValueError("Deny list environment variable " + name + " names a file that does not exist or cannot be read")
        else:
            entries = re.split(r"[\n|]", value)
        found = [e.strip() for e in entries if e.strip()]
        short = sum(len(e) < 3 for e in found)
        if short:
            raise ValueError("Deny list environment variable " + name + " has " + str(short) + " term"
                             + ("s" if short > 1 else "") + " that are too short: every term needs at least 3 characters")
        terms += found
    patterns = []
    for term in terms:
        if len(term) < 3:
            raise ValueError("A deny list term is too short: every term needs at least 3 characters")
        try:
            re.compile(term)
            patterns.append(term)
        except re.error:
            patterns.append(re.escape(term))
    return sorted(set(patterns))


def callsign_found(text: str, allow: Iterable[str] = (), fold: bool = False) -> bool:
    """True when text has a callsign-shaped word that is not in the allow list (compared without case when fold)."""
    allowed = {a.lower() for a in allow} if fold else set(allow)
    for m in (CALLSIGN_ANY if fold else CALLSIGN).finditer(text):
        word = m.group(0)
        if (word.lower() if fold else word) in allowed or (fold and word.lower() in NOT_CALLSIGN):
            continue
        return True
    return False


def mask_literals(text: str, literals: Iterable[str] = ()) -> str:
    """The text with every exact, case-sensitive occurrence of an allowed literal (policy leak_allow_literals)
    replaced by a space, so that no detector and no deny term sees it. The rest of the text is scanned as before."""
    for literal in literals:
        text = text.replace(literal, " ")
    return text


def scan_text(text: str, terms: list[str], codes: tuple[str, ...], allow: Iterable[str] = (),
              literals: Iterable[str] = ()) -> list[str]:
    """Reason codes for one text. Never returns the matched content. The allow list (policy leak_allow) lets a
    whole-word match of the callsign detectors pass; every other detector and the deny terms still apply. The
    literals (policy leak_allow_literals) are masked before any detector runs."""
    found = []
    allow = tuple(allow)
    text = mask_literals(text, literals)
    if "deny_term" in codes and any(re.search(term, text, re.I) for term in terms):
        found.append("deny_term")
    for code in codes:
        if code == "deny_term":
            continue
        if allow and code in ("callsign", "callsign_any"):
            if callsign_found(text, allow, fold=code == "callsign_any"):
                found.append(code)
        elif DETECTORS[code].search(text):
            found.append(code)
    return found


def strings(value: Any, path: str = "") -> list[tuple[str, str]]:
    if isinstance(value, str):
        return [(path, value)]
    if isinstance(value, dict):
        return [x for k, v in value.items() for x in strings(str(k), path + "/" + str(k) + "#key") + strings(v, path + "/" + str(k))]
    if isinstance(value, list):
        return [x for i, v in enumerate(value) for x in strings(v, path + "/" + str(i))]
    return []


ANSWER_KEYS = {"question_id", "status", "facts", "fixture_ids", "note"}
FACT_KEYS = {"subject", "property", "value", "confidence"}
PROPERTIES = {"offset", "length", "size", "type", "encoding", "enum_values", "range", "scale", "unit", "default",
              "condition", "meaning", "bit", "count", "order", "checksum", "alignment"}
STATUSES = {"ANSWERED", "UNKNOWN", "DECLINED"}


def shape_errors(answer: Any, question_ids: set[str], fixture_ids: set[str]) -> list[str]:
    if not isinstance(answer, dict) or set(answer) - ANSWER_KEYS:
        return ["shape"]
    errors = []
    if answer.get("question_id") not in question_ids:
        errors.append("unknown_question")
    if answer.get("status") not in STATUSES:
        errors.append("shape")
    note = answer.get("note", "")
    if not isinstance(note, str) or len(note) > 200:
        errors.append("note_length")
    facts = answer.get("facts", [])
    if not isinstance(facts, list) or len(facts) > 40:
        errors.append("shape")
        facts = []
    for fact in facts:
        if (not isinstance(fact, dict) or set(fact) - FACT_KEYS or fact.get("property") not in PROPERTIES
                or fact.get("confidence") not in ("C", "E", "?")
                or not isinstance(fact.get("subject"), str) or not 0 < len(fact["subject"]) <= 80
                or not isinstance(fact.get("value"), str) or not 0 < len(fact["value"]) <= 200):
            errors.append("fact_shape")
            break
    fixtures = answer.get("fixture_ids", [])
    if not isinstance(fixtures, list) or any(not isinstance(x, str) or x not in fixture_ids for x in fixtures):
        errors.append("unknown_fixture")
    return errors


def filter_answers(questions: list[dict[str, Any]], answers: Any, terms: list[str],
                   fixture_ids: set[str] | None = None) -> dict[str, Any]:
    """Pass an answer only when its shape is exact and no detector fires anywhere in it."""
    question_ids = {str(q.get("id")) for q in questions}
    accepted, withheld, seen = [], [], set()
    for answer in answers if isinstance(answers, list) else []:
        qid = str(answer.get("question_id")) if isinstance(answer, dict) else "?"
        reasons = shape_errors(answer, question_ids, fixture_ids or set())
        if qid in seen:
            reasons.append("duplicate")
        if not reasons:
            for _, text in strings(answer):
                reasons += scan_text(text, terms, ORACLE_CODES)
        seen.add(qid)
        if reasons:
            withheld.append({"question_id": qid if qid in question_ids else "?", "reasons": sorted(set(reasons))})
        else:
            accepted.append(answer)
    answered = {a["question_id"] for a in accepted} | {w["question_id"] for w in withheld}
    unanswered = sorted(question_ids - answered)
    return {"schema_version": 1, "answers": accepted, "withheld": withheld, "unanswered": unanswered}


def added_text(old: bytes, new: bytes) -> str | bytes:
    """What a file's new content adds. For text: the lines that the old content does not have, joined by newlines.
    A line that the old content has once and the new content has twice is added once. For content with a NUL
    byte: the whole new content, as bytes."""
    if b"\0" in new:
        return new
    had: dict[str, int] = {}
    for line in old.decode("utf-8", errors="replace").splitlines():
        had[line] = had.get(line, 0) + 1
    added = []
    for line in new.decode("utf-8", errors="replace").splitlines():
        if had.get(line):
            had[line] -= 1
        else:
            added.append(line)
    return "\n".join(added)


def finding_lines(old: bytes, new: bytes, terms: list[str], limit: int = 50,
                  literals: Iterable[str] = ()) -> list[dict[str, Any]]:
    """Where scan_diff finds something in a text file: the numbers of the new content's added lines (1-based, as
    added_text counts them) with their codes, never the text. A file with a NUL byte has no lines: []."""
    if b"\0" in new:
        return []
    had: dict[str, int] = {}
    for line in old.decode("utf-8", errors="replace").splitlines():
        had[line] = had.get(line, 0) + 1
    found = []
    for number, line in enumerate(new.decode("utf-8", errors="replace").splitlines(), 1):
        if had.get(line):
            had[line] -= 1
        elif codes := scan_text(line, terms, DIFF_CODES, literals=literals):
            found.append({"line": number, "reasons": sorted(codes)})
            if len(found) == limit:
                break
    return found


def scan_bytes(content: bytes, terms: list[str], literals: Iterable[str] = ()) -> list[str]:
    """Reason codes for content with a NUL byte: deny terms and paths. The content is read as latin-1, once as
    it is and once without its NUL bytes, so a term in a two-byte or four-byte encoding is found too."""
    found: set[str] = set()
    for data in (content, content.replace(b"\0", b"")):
        text = mask_literals(data.decode("latin-1"), literals)
        found.update(scan_text(text, terms, ("deny_term",)))
        if BINARY_PATH.search(text):
            found.add("path")
    return sorted(found)


def scan_diff(changes: list[tuple[str, str | bytes | None, bool]], terms: list[str],
              exempt: list[str] | None = None, literals: Iterable[str] = ()) -> list[dict[str, Any]]:
    """Findings for changed files: file and codes, never the text. A change is (name, added content, name is new).
    The name is the file's real name, as git lists it in machine form; it is never parsed from diff text. Added
    text is scanned line by line. Added bytes (a file with a NUL byte) are scanned whole, for deny terms and
    paths. A new name is scanned for deny terms; a relative name is no home path. Added content of None means
    that the entry cannot be read: it is withheld with the code UNSCANNABLE. The literals (policy
    leak_allow_literals) are masked in names and content."""
    import fnmatch
    literals = tuple(literals)
    findings: dict[str, set[str]] = {}
    for name, added, new in changes:
        if any(fnmatch.fnmatchcase(name, pattern) for pattern in exempt or []):
            continue
        codes = set(scan_text(name, terms, ("deny_term",), literals=literals)) if new else set()
        if added is None:
            codes.add(UNSCANNABLE)
        elif isinstance(added, bytes):
            codes.update(scan_bytes(added, terms, literals))
        else:
            for line in added.splitlines():
                codes.update(scan_text(line, terms, DIFF_CODES, literals=literals))
        if codes:
            findings.setdefault(name, set()).update(codes)
    return [{"file": name, "reasons": sorted(codes)} for name, codes in sorted(findings.items())]


def scan_outbound(fields: dict[str, str], terms: list[str], allow: Iterable[str] = (),
                  literals: Iterable[str] = ()) -> list[dict[str, Any]]:
    """Findings for text that leaves the machine: commit messages, PR title and body."""
    literals = tuple(literals)
    return [{"field": name, "reasons": found} for name, text in fields.items()
            if (found := scan_text(text, terms, OUTBOUND_CODES, allow, literals))]


# -- Outbound allowlist (docs/analyze.md, Outbound allowlist)
ALLOW_CODES = ("allow_template", "allow_slot", "allow_value")  # the refusal codes of the allowlist itself
COUNT_MAX = 999999  # six digits: below LONG_NUMBER (seven or more)
ID_MAX = 16  # characters of the longest admitted ID
LIST_MAX = 50  # members of the longest admitted list
SLOT_KINDS = ("count", "code", "id")
FIELD_NAME = re.compile(r"[a-z_][a-z0-9_]*")


class Withheld(ValueError):
    """An outbound text was withheld. It carries reason codes only, never a value."""

    def __init__(self, codes: Iterable[str]):
        self.codes = tuple(sorted(set(codes)))
        super().__init__("Withheld by the outbound allowlist: " + ", ".join(self.codes))


class Slot:
    """What one field of a template admits. count: an int from 0 to COUNT_MAX. code: a member of allowed. id: a
    string of at most ID_MAX characters that pattern matches whole. many: a list of at most LIST_MAX such values,
    joined with ", ". empty: what an absent value (None, "" or an empty list) renders as; "" admits none."""

    def __init__(self, kind: str, allowed: Iterable[str] = (), pattern: re.Pattern[str] | None = None,
                 many: bool = False, empty: str = ""):
        self.kind, self.allowed, self.pattern, self.many, self.empty = kind, frozenset(allowed), pattern, many, empty
        if (kind not in SLOT_KINDS or (kind == "code") != bool(self.allowed) or (kind == "id") != (pattern is not None)):
            raise ValueError("Invalid outbound slot")


def count(empty: str = "") -> Slot:
    return Slot("count", empty=empty)


def code(allowed: Iterable[str], many: bool = False, empty: str = "") -> Slot:
    return Slot("code", allowed=allowed, many=many, empty=empty)


def ident(pattern: re.Pattern[str], many: bool = False, empty: str = "") -> Slot:
    return Slot("id", pattern=pattern, many=many, empty=empty)


class Template:
    """Fixed text with {field} places, one per slot. Its literal text is part of the code, never a value."""

    def __init__(self, text: str, slots: Mapping[str, Slot] | None = None):
        self.text, self.slots = text, dict(slots or {})
        names = []
        for literal, name, spec, conversion in string.Formatter().parse(text):
            if "{" in literal or "}" in literal or spec or conversion:
                raise ValueError("Invalid outbound template")
            if name is not None:
                if not FIELD_NAME.fullmatch(name):
                    raise ValueError("Invalid outbound template")
                names.append(name)
        if len(names) != len(set(names)) or set(names) != set(self.slots):
            raise ValueError("Invalid outbound template")

    def render(self, rendered: Mapping[str, str]) -> str:
        return "".join(literal + (rendered[name] if name is not None else "")
                       for literal, name, _, _ in string.Formatter().parse(self.text))


def admit_one(slot: Slot, value: Any) -> str | None:
    if slot.kind == "count":
        return str(value) if type(value) is int and 0 <= value <= COUNT_MAX else None
    if slot.kind == "code":
        return value if isinstance(value, str) and value in slot.allowed else None
    ok = isinstance(value, str) and len(value) <= ID_MAX and slot.pattern.fullmatch(value)  # type: ignore[union-attr]
    return value if ok else None


def admit(slot: Slot, value: Any) -> str:
    """The rendered value of an admitted value. Anything else raises Withheld(["allow_value"])."""
    if slot.empty and (value is None or (value == "" if not slot.many else isinstance(value, (list, tuple)) and not value)):
        return slot.empty
    if slot.many:
        if not isinstance(value, (list, tuple)) or not 0 < len(value) <= LIST_MAX:
            raise Withheld(["allow_value"])
        members = [admit_one(slot, v) for v in value]
        if any(m is None for m in members):
            raise Withheld(["allow_value"])
        return ", ".join(members)  # type: ignore[arg-type]
    rendered = admit_one(slot, value)
    if rendered is None:
        raise Withheld(["allow_value"])
    return rendered


def compose(parts: Iterable[tuple[Template, Mapping[str, Any]]], terms: Iterable[str] = (),
            allow: Iterable[str] = (), literals: Iterable[str] = ()) -> str:
    """Outbound text from templates and their values, the parts joined by newlines. A part that is no Template
    (allow_template), values whose keys are not the template's slots (allow_slot), or a value its slot does not admit
    (allow_value) withholds the whole text, before any of it is built. Then the deny-list scan (OUTBOUND_CODES, the
    deny terms, the allow list and literals of the policy) checks the built text; a finding withholds it too.
    Withheld carries the codes only, never a value. Nothing is ever redacted."""
    codes: set[str] = set()
    built = []
    for part in parts:
        template, values = part if isinstance(part, tuple) and len(part) == 2 else (None, None)
        if not isinstance(template, Template):
            codes.add("allow_template")
            continue
        if not isinstance(values, Mapping) or set(values) != set(template.slots):
            codes.add("allow_slot")
            continue
        rendered = {}
        for name, slot in template.slots.items():
            try:
                rendered[name] = admit(slot, values[name])
            except Withheld:
                codes.add("allow_value")
        if not codes:
            built.append(template.render(rendered))
    if codes:
        raise Withheld(codes)
    text = "\n".join(built)
    found = scan_text(text, list(terms), OUTBOUND_CODES, allow, literals)
    if found:
        raise Withheld(found)
    return text


def build(template: Template, values: Mapping[str, Any], terms: Iterable[str] = (),
          allow: Iterable[str] = (), literals: Iterable[str] = ()) -> str:
    """One template's outbound text: compose of one part."""
    return compose([(template, values)], terms, allow, literals)
