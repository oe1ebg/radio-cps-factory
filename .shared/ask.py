"""The ask format of the pack (docs/architecture.md, Ask format).

Archon's Console shows an ask's text as one plain paragraph: it keeps no line breaks and renders no markdown. So an
ask is plain sentences, in a fixed order, at most LIMIT characters, and it ends with "Full detail: <link or path>".
ask_text builds that text and shortens it in a fixed order; it never cuts silently and never inside a word.
publish_detail decides where the full detail is: a comment on the issue, or the run artifact (artifact_detail).
ask_for builds the ask from a publish_detail record and says when the leak filter withheld the comment.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any, Callable, Iterable

import intake
import leakguard

LIMIT = 1500  # characters of the whole ask text, the "Full detail:" ending included
DETAIL_LEAD = "Full detail: "
ARTIFACT_LEAD = "run artifact "  # followed by the path relative to the run's artifacts
POSTING_KINDS = ("product", "pack")  # the project kinds whose issue gets the full detail as a comment
ELLIPSIS = "..."

# Markdown an ask never holds. Emphasis counts only as a pair around text, so a glob such as src/** is no markdown.
EMPHASIS = re.compile(r"(?<![\w/*])\*\*(?=\S)(.+?)(?<=\S)\*\*(?![\w*])|(?<![\w/])__(?=\S)(\S[^_]*\s[^_]*\S)__(?!\w)")
LINK = re.compile(r"\[([^\]\n]+)\]\(([^)\s]+)\)")
LINE_MARKER = re.compile(r"^\s*(?:#{1,6}\s+|[-*+]\s+|>\s*|\d{1,3}[.)]\s+)+")
START_MARKER = re.compile(r"^\s*(?:#{1,6}|[-*+>]) ")
MARKDOWN = re.compile(r"\n|`|\||\]\(|" + EMPHASIS.pattern + "|" + START_MARKER.pattern)
SENTENCE_END = re.compile(r"(?<=[.?!])\s+(?=\S)")


def unmark(text: str, emphasis: Callable[[re.Match[str]], str]) -> str:
    """text on one line without the inline markdown that is left in it: each emphasis pair becomes emphasis(match), an
    unmatched "](" becomes "] (", a marker at the start goes, all whitespace is one space. One rewrite can show
    another, so it repeats until nothing changes."""
    while True:
        out = EMPHASIS.sub(emphasis, text).replace("](", "] (")
        out = START_MARKER.sub("", " ".join(out.split()))
        if out == text:
            return out
        text = out


def plain(text: Any) -> str:
    """One agent or gate string as plain text: no line markers (headings, list items, quotes), no backticks, no
    emphasis, no table bars, links as "text (url)", any other "](" as "] (", all whitespace one space. Underscores and
    stars inside words and globs stay. The result never matches MARKDOWN. This is formatting, not leak filtering: it
    never decides what is withheld."""
    lines = [LINE_MARKER.sub("", line) for line in str(text or "").splitlines()]
    out = " ".join(line for line in lines if line.strip() and not re.fullmatch(r"[\s|:-]+", line))
    out = LINK.sub(r"\1 (\2)", out).replace("`", "").replace("|", "/")
    return unmark(out, lambda m: m.group(1) or m.group(2))


def sentence(text: Any) -> str:
    """plain(text) ending in a full stop, a question mark or an exclamation mark; "" for empty text."""
    out = plain(text)
    return out if not out or out[-1] in ".?!" else out + "."


def cut(text: str, room: int) -> str:
    """The last resort: text cut at a word boundary to at most room characters, ending in "...". "" if no word fits."""
    if len(text) <= room:
        return text
    head = text[:max(room - len(ELLIPSIS), 0) + 1].rsplit(" ", 1)[0] if room > len(ELLIPSIS) else ""
    head = head if len(head) + len(ELLIPSIS) <= room else ""
    return head + ELLIPSIS if head else ""


def head(reason: str) -> str:
    """A reason shortened to its head: the text before its first ": " or " (". The cut is at a word boundary."""
    end = min([i for i in (reason.find(": "), reason.find(" (")) if i > 0] or [len(reason)])
    return sentence(reason[:end])


def ask_text(decided: str, why: Iterable[str], decisions: Iterable[str], *, detail: str, summary: str = "",
             counted: tuple[str, Iterable[str]] | None = None, extras: Iterable[str] = ()) -> str:
    """The ask: what is decided (fixed sentences: the decision and how to answer), the summary, why a person is
    needed, the decisions as "1) ... 2) ...", the counted list (for example the requirements), the extras (paths,
    companions, trailers), then "Full detail: <detail>". At most LIMIT characters. Shortened in this order until it
    fits: (1) drop the extras; (2) shorten each reason to its head; (3) reduce the counted list to its count; (4) drop
    whole sentences from the end: the summary, then the reasons, then the decisions, then the decided part down to its
    first sentence. Last resort: that sentence is cut at a word boundary and ends in "...". The ending is always kept.
    When emphasis would form across two parts, its opening marker goes; the closing one may belong to a glob. detail is
    not cleaned, so a link or path stays exact: markdown in it is a caller error and raises AssertionError."""
    decided_parts = [s for s in SENTENCE_END.split(plain(decided)) if s]
    summary_parts = [s for s in SENTENCE_END.split(plain(summary)) if s]
    reasons = [s for s in map(sentence, why) if s]
    items = [s for s in map(sentence, decisions) if s]
    label, members = counted if counted else ("", ())
    listed = [s for s in map(sentence, members) if s]
    counted_text = (plain(label).capitalize() + ": " + " ".join(listed)) if listed else ""
    extra = [s for s in map(sentence, extras) if s]
    ending = " ".join(str(detail).split())
    dropped = 0

    def compose() -> str:
        numbered = " ".join(str(n) + ") " + d for n, d in enumerate(items, 1))
        more = (str(dropped) + " more decision" + ("s are" if dropped > 1 else " is") + " in the full detail.") if dropped else ""
        body = " ".join(p for p in (*decided_parts, *summary_parts, *reasons, numbered, more, counted_text, *extra,
                                    DETAIL_LEAD) if p)
        return unmark(body, lambda m: m.group(0)[2:]) + " " + ending

    text = compose()
    if len(text) > LIMIT:  # (1)
        extra = []
        text = compose()
    if len(text) > LIMIT:  # (2)
        reasons = [head(r) for r in reasons]
        text = compose()
    if len(text) > LIMIT and listed:  # (3)
        counted_text = str(len(listed)) + " " + plain(label) + "."
        text = compose()
    for parts in (summary_parts, reasons, items):  # (4)
        while len(text) > LIMIT and parts:
            parts.pop()
            if parts is items:
                dropped += 1
            text = compose()
    while len(text) > LIMIT and len(decided_parts) > 1:
        decided_parts.pop()
        text = compose()
    if len(text) > LIMIT and decided_parts:  # the last resort: the one cut inside a sentence
        room = len(decided_parts[0]) - (len(text) - LIMIT)
        decided_parts = [p for p in [cut(decided_parts[0], room)] if p]
        text = compose()
    assert len(text) <= LIMIT and not MARKDOWN.search(text), "ask_text broke its own format"
    return text


def artifact_detail(path: str, reason: str = "detail_artifact") -> dict[str, Any]:
    """The full detail as the run artifact, named by its path relative to the run's artifacts: the record
    publish_detail gives when nothing is posted, and the detail of an ask whose full text is an artifact already."""
    return {"detail": ARTIFACT_LEAD + path, "posted": False, "reason": reason, "codes": [], "url": ""}


def ask_for(published: dict[str, Any], decided: str, why: Iterable[str], decisions: Iterable[str], *,
            what: str = "full detail", **rest: Any) -> str:
    """ask_text with the detail of a publish_detail record. When the leak filter withheld the comment, the first
    reason says so, with the reason codes only. rest: the other ask_text arguments (summary, counted, extras)."""
    why = list(why)
    if published["reason"] == intake.COMMENT_WITHHELD:
        why.insert(0, "The " + what + " was not posted on the issue: the leak filter withheld it ("
                   + ", ".join(published["codes"]) + ").")
    return ask_text(decided, why, decisions, detail=published["detail"], **rest)


def publish_detail(text: str, *, kind: Any, issue: Any, cwd: Path, scan: tuple[list[str], list[str], list[str]],
                   artifact: str, header: str, execute: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    """Where the full detail of an ask is. It is posted as a comment on the issue only for a product or pack project
    (kind) with an issue, and only when the outbound leak filter finds nothing in the whole comment: a finding
    withholds the comment whole, and the result keeps its reason codes, never the matched text. Otherwise the detail is
    the run artifact, named by its path relative to the run's artifacts. scan: the run's deny terms, allow list and
    literals. It never raises. Result: detail (the comment URL or "run artifact <path>"), posted, reason, codes, url."""
    fallback = artifact_detail(artifact)
    if kind not in POSTING_KINDS:
        return {**fallback, "reason": "detail_not_posted_kind"}
    if isinstance(issue, bool) or not isinstance(issue, int) or issue < 1:
        return {**fallback, "reason": intake.NOT_FROM_ISSUE}
    body = header + "\n\n" + text
    try:
        found = leakguard.scan_outbound({"detail": body}, *scan)
        if found:
            codes = sorted({code for f in found for code in f["reasons"]})
            return {**fallback, "reason": intake.COMMENT_WITHHELD, "codes": codes}
        posted, url = intake.post_linked(issue, body, cwd, execute)
    except (ValueError, OSError, subprocess.SubprocessError):
        return {**fallback, "reason": intake.COMMENT_FAILED}
    if not posted["posted"]:
        return {**fallback, "reason": posted["reason"]}
    if not url:  # posted, but gh printed no comment URL this gate can check: the ask names the artifact
        return {**fallback, "posted": True, "reason": "comment_url_missing"}
    return {"detail": url, "posted": True, "reason": "", "codes": [], "url": url}
