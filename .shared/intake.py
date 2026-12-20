"""Intake gate: the request of a run, from the run's message or from one issue of the target repository (docs/intake.md).

Only this gate reads the issue tracker; the agents get the text as they get a typed message. The gate checks the issue's
state, its label, its size and that it holds text, and that neither body nor title changed since the label was added.
The label is the workflow's own factory:* label, or factory:triage, the label of rcf-triage that starts every workflow. The account that added the label
must have write access to the repository (admin or write); the trigger binding has no actor predicate. For rcf-deliver it also reads the issue's `Baseline failing:` line. A refusal is a ValueError
with a reason code and a fixed sentence, never text of the issue.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import re
import subprocess
import sys
import unicodedata
from pathlib import Path
from typing import Any, Callable

LABELS = {"deliver": "factory:deliver", "bench": "factory:bench", "analyze": "factory:analyze"}
TRIAGE_LABEL = "factory:triage"  # rcf-triage's label; an rcf-* workflow accepts it in place of its own
BODY_LIMIT = 20000  # characters of the issue body; the title has its own, smaller limit
TITLE_LIMIT = 300
GH_SECONDS = 60
FIELDS = "number,title,body,state,labels,url"
POSITIVE = re.compile(r"[1-9][0-9]{0,9}")
BASELINE_LINE = re.compile(r"(?im)^[ \t]*baseline failing:(.*)$")
SEED_LINE = re.compile(r"(?im)^[ \t]*seed:(.*)$")
SEED_PATHS_LINE = re.compile(r"(?im)^[ \t]*seed paths:(.*)$")
KIND_LINE = re.compile(r"(?im)^[ \t]*question kind:(.*)$")
QUESTION_KINDS = ("protocol", "ui-workflow")  # rcf-analyze: protocol without the line

REASONS = {
    "issue_invalid": "The issue input is not a positive whole number",
    "issue_unreadable": "gh could not read the issue, or its answer is not valid",
    "issue_not_open": "The issue is not open",
    "label_missing": "The issue carries neither the workflow's label nor " + TRIAGE_LABEL,
    "label_actor_not_writer": "The account that added the label does not have write access to the repository",
    "issue_empty": "The issue has no title or no body",
    "issue_too_long": "The issue title or body is over the limit",
    "label_event_missing": "The issue's timeline has no event that added the label the gate checks",
    "issue_edited_after_label": "The issue body was edited at or after the label was added",
    "issue_renamed_after_label": "The issue title was changed at or after the label was added",
    "baseline_line_invalid": "The issue's Baseline failing line is given more than once, has an empty entry or names a "
                             "check twice",
    "baseline_check_unknown": "The issue's Baseline failing line names a check the policy does not have",
    "seed_line_invalid": "The issue's Seed and Seed paths lines must come together, once each, and not be empty",
    "kind_line_invalid": "The request's Question kind line is given more than once, or its value is not protocol or "
                         "ui-workflow",
    "ui_workflow_not_admitted": "The request asks a ui-workflow question, but the policy has no analyze ui_workflow key",
}
# One read-only GraphQL call: when the body was last edited, and the newest label and rename events. gh fills {owner}
# and {repo} from the checkout's remote.
LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
WRITERS = ("admin", "write")  # GitHub reports the maintain role as write
HISTORY_QUERY = (
    "query($owner:String!,$repo:String!,$number:Int!){repository(owner:$owner,name:$repo){issue(number:$number){"
    "number lastEditedAt timelineItems(last:100,itemTypes:[LABELED_EVENT,RENAMED_TITLE_EVENT]){nodes{__typename "
    "... on LabeledEvent{createdAt label{name} actor{login}} ... on RenamedTitleEvent{createdAt}}}}}}")


def refuse(code: str, detail: str = "") -> ValueError:
    return ValueError("Intake refused (" + code + "): " + REASONS[code] + detail)


def issue_number(value: Any) -> int | None:
    """The issue input as a number: whole-number text, or a whole JSON number (the bridge parses JSON). None: no input."""
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, (int, str)) or not POSITIVE.fullmatch(str(value)):
        raise refuse("issue_invalid")
    return int(str(value))


def read_issue(number: int, cwd: Path, execute: Callable[..., dict[str, Any]]) -> dict[str, Any]:
    got = execute(["gh", "issue", "view", str(number), "--json", FIELDS], cwd, timeout=GH_SECONDS)
    if got.get("exit_code") != 0:
        raise refuse("issue_unreadable")
    try:
        issue = json.loads(got.get("stdout") or "")
    except ValueError:
        raise refuse("issue_unreadable") from None
    labels = issue.get("labels") if isinstance(issue, dict) else None
    if (not isinstance(issue, dict) or issue.get("number") != number or not isinstance(issue.get("state"), str)
            or not isinstance(issue.get("title"), str) or not isinstance(issue.get("body"), str)
            or not isinstance(labels, list) or any(not isinstance(x, dict) or not isinstance(x.get("name"), str) for x in labels)):
        raise refuse("issue_unreadable")
    return issue


def moment(value: Any) -> datetime:
    """A GitHub timestamp (UTC, `...Z`). Anything else is an unreadable answer."""
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value):
        raise refuse("issue_unreadable")
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        raise refuse("issue_unreadable") from None


def read_history(number: int, label: str, cwd: Path, execute: Callable[..., dict[str, Any]]) -> dict[str, Any]:
    """The label's approval: who added the workflow's label last, and when. Refuses when the body or the title changed
    at or after that time: the label approves the text as it was when the owner labelled it. A tie is a refusal too."""
    got = execute(["gh", "api", "graphql", "-f", "query=" + HISTORY_QUERY, "-F", "owner={owner}", "-F", "repo={repo}",
                   "-F", "number=" + str(number)], cwd, timeout=GH_SECONDS)
    if got.get("exit_code") != 0:
        raise refuse("issue_unreadable")
    try:
        answer = json.loads(got.get("stdout") or "")
        node = answer["data"]["repository"]["issue"]
        events = node["timelineItems"]["nodes"]
    except (ValueError, KeyError, TypeError):
        raise refuse("issue_unreadable") from None
    if not isinstance(node, dict) or node.get("number") != number or not isinstance(events, list) or "lastEditedAt" not in node:
        raise refuse("issue_unreadable")
    edited = None if node["lastEditedAt"] is None else moment(node["lastEditedAt"])
    labeled: list[tuple[datetime, str]] = []
    renamed: list[datetime] = []
    for event in events:
        kind = event.get("__typename") if isinstance(event, dict) else None
        if kind == "LabeledEvent":
            name = (event.get("label") or {}).get("name") if isinstance(event.get("label"), dict) else None
            actor = event.get("actor")
            login = actor.get("login") if isinstance(actor, dict) else None
            if not isinstance(name, str):
                raise refuse("issue_unreadable")
            if name == label:
                if not isinstance(login, str) or not login:
                    raise refuse("issue_unreadable")
                labeled.append((moment(event.get("createdAt")), login))
        elif kind == "RenamedTitleEvent":
            renamed.append(moment(event.get("createdAt")))
        else:
            raise refuse("issue_unreadable")
    if not labeled:
        raise refuse("label_event_missing")
    when, actor_login = max(labeled)
    if edited is not None and edited >= when:
        raise refuse("issue_edited_after_label")
    if renamed and max(renamed) >= when:
        raise refuse("issue_renamed_after_label")
    return {"label_actor": actor_login, "labeled_at": when.strftime("%Y-%m-%dT%H:%M:%SZ")}


def label_writer(login: str, cwd: Path, execute: Callable[..., dict[str, Any]]) -> None:
    """Refuses unless the account has write access to the repository: its permission is admin or write. An answer that
    cannot be read, or a login of another shape, is a refusal too. An App account (`<slug>[bot]`) is no collaborator."""
    if re.fullmatch(LOGIN.pattern + r"\[bot\]", login):
        raise refuse("label_actor_not_writer")
    if not LOGIN.fullmatch(login):
        raise refuse("issue_unreadable")
    got = execute(["gh", "api", "repos/{owner}/{repo}/collaborators/" + login + "/permission"], cwd, timeout=GH_SECONDS)
    if got.get("exit_code") != 0:
        raise refuse("issue_unreadable")
    try:
        permission = json.loads(got.get("stdout") or "")["permission"]
    except (ValueError, KeyError, TypeError):
        raise refuse("issue_unreadable") from None
    if permission not in WRITERS:
        raise refuse("label_actor_not_writer")


def labels_of(workflow: str) -> tuple[str, ...]:
    """The labels that start a workflow, its own first. rcf-triage has only factory:triage."""
    if workflow == "triage":
        return (TRIAGE_LABEL,)
    return (LABELS[workflow], TRIAGE_LABEL)


def request(data: dict[str, Any], workflow: str, cwd: Path, execute: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    """The intake node's output: {request, issue, source, label_actor, labeled_at}. data["issue"] is the workflow input, data["message"] the run's
    message. Without an issue the message is the request, unchanged."""
    number = issue_number(data.get("issue"))
    message = data.get("message")
    if number is None:
        return {"request": message if isinstance(message, str) else "", "issue": 0, "source": "message",
                "label_actor": "", "labeled_at": ""}
    if execute is None:
        import rcf  # the gate's forge call: the automation account's token when the machine sets one
        execute = rcf.forge_execute
    issue = read_issue(number, cwd, execute)
    if issue["state"] != "OPEN":
        raise refuse("issue_not_open")
    present = {x["name"] for x in issue["labels"]}
    label = next((x for x in labels_of(workflow) if x in present), None)  # the workflow's own label when both are on
    if label is None:
        raise refuse("label_missing")
    title, body = issue["title"].strip(), issue["body"].strip()
    if not title or not body:
        raise refuse("issue_empty")
    if len(title) > TITLE_LIMIT or len(body) > BODY_LIMIT:
        raise refuse("issue_too_long")
    approval = read_history(number, label, cwd, execute)
    label_writer(approval["label_actor"], cwd, execute)
    title_request(number, workflow, title, cwd)  # the item title; never fails the gate
    return {"request": "# " + title + "\n\n" + body, "issue": number, "source": "issue", **approval}


def baseline_line(text: str, known: set[str]) -> list[str]:
    """The check IDs of the request's `Baseline failing: <id>, <id>` line, sorted; [] without such a line. The IDs are
    those the policy has (known). Anything else is refused: a line that is read wrongly must not pass as no line."""
    lines = BASELINE_LINE.findall(text)
    if not lines:
        return []
    ids = [re.sub(r"^`(.*)`$", r"\1", part.strip()) for part in lines[0].split(",")]
    if len(lines) > 1 or len(set(ids)) != len(ids) or "" in ids:
        raise refuse("baseline_line_invalid")
    if set(ids) - known:
        raise refuse("baseline_check_unknown", ". The policy's check IDs: " + ", ".join(sorted(known)))
    return sorted(ids)


def seed_lines(text: str) -> tuple[str, str] | None:
    """The request's `Seed: <project>@<commit>` and `Seed paths: <path or glob>, ...` lines as (seed, seed_paths);
    None without either line. The values are not checked here: the request gate exports them with the same checks as
    the run inputs seed and seed_paths. A line that is read wrongly must not pass as no line, so one line without the
    other, a repeated line or an empty value is refused."""
    seeds, paths = SEED_LINE.findall(text), SEED_PATHS_LINE.findall(text)
    if not seeds and not paths:
        return None
    unquote = lambda value: re.sub(r"^`(.*)`$", r"\1", value.strip()).strip()
    entries = [unquote(part) for part in paths[0].split(",")] if len(paths) == 1 else []
    if len(seeds) != 1 or len(paths) != 1 or not unquote(seeds[0]) or not entries or "" in entries:
        raise refuse("seed_line_invalid")
    return unquote(seeds[0]), ",".join(entries)


def question_kind(text: str) -> str:
    """rcf-analyze: the kind of the request's question, from its `Question kind: <kind>` line; protocol without the
    line. A line that is read wrongly must not pass as no line, so a repeated line or another value is refused."""
    lines = KIND_LINE.findall(text)
    if not lines:
        return QUESTION_KINDS[0]
    value = re.sub(r"^`(.*)`$", r"\1", lines[0].strip()).strip()
    if len(lines) > 1 or value not in QUESTION_KINDS:
        raise refuse("kind_line_invalid")
    return value


# -- comments back on the issue (docs/intake.md)
# The comment is a fixed template per event. It holds the workflow's name, the run ID, the event, one fixed status word
# and, for a wait, how to approve or reject it (with the fixed text REJECT_PLACEHOLDER and without text) in the machine's
# mode (rcf.continue_command) and a fixed note on what the two rejects do at an rcf-deliver specification review; for an
# end, also the gate's status word, its reason codes and the number of open questions, each checked against the gate's own
# allow-list (end_fields); for triage, the route and the fixed text of the reason code. Nothing else goes into it: no agent text, no plan, no path.
EVENTS = ("started", "waiting", "ended")  # the events of the rcf-* workflows
TRIAGE_EVENTS = ("triaged",)  # rcf-triage's only event: the route and the fixed reason text (.shared/triage.py)
END_WORDS = ("completed", "stopped")
RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
COMMENT_FAILED = "issue_comment_failed"
COMMENT_WITHHELD = "comment_withheld"  # the outbound leak filter found something: nothing is posted
NOT_FROM_ISSUE = "not_from_issue"
REQUEST_SKIPPED = "skipped"  # the `source` an ended comment gets when `request` never ran
TEMPLATES = {
    "started": "rcf-{workflow} run {run_id} started for this issue.",
    "waiting": "rcf-{workflow} run {run_id} waits for an owner decision.\n\nApprove: {approve}\nReject with text: {reject_text}\n"
               "Reject without text: {reject}\n\nAt an rcf-deliver specification review, a reject with text reworks the "
               "specification and a reject without text stops the run. `archon workflow attention {run_id}` lists the wait's "
               "ref (`<ref>` above) and what approve and reject do at it.",
    "ended": "rcf-{workflow} run {run_id} ended: {status}{fields}.",
}
REJECT_PLACEHOLDER = "what to change"  # the text a waiting comment shows for a reject with text (docs/deliver.md)
OPEN_COUNT = re.compile(r"[0-9]{1,6}")
OPEN_LIMIT = 100000

# A run in which a node failed (issue-failed): the node's id and fixed advice, which resumes in the machine's mode; for
# a failed baseline also the failing check ids and the base commit. No error text, log text or path.
FAILED_TEMPLATE = "rcf-{workflow} run {run_id} ended: failed, node {node}{fields}.\n\n{advice}"
FAILED_ADVICE = {
    "baseline": ("Checks fail on the base commit, before any change. To go on, repair the base and start a new run, name "
                 "the checks in this issue's `Baseline failing:` line, or start the run with the input `baseline: continue`."),
    "resume": ("Fix the cause, then resume the run: {resume}. Or end it: "
               "`archon workflow abandon --run {run_id}`. The reason is in `archon workflow attention`."),
    "restart": ("Nothing completed, so the run cannot be resumed. Fix the cause, then start the run again. The reason is "
                "in `archon workflow attention`."),
}
FAILED_OMITTED = {
    "withheld": " The leak filter withheld the check ids; `archon workflow attention` names them.",
    "unlisted": " Too many checks fail, or an id is too long, to list here; `archon workflow attention` names them.",
}
NODE_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
CHECK_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
COMMIT = re.compile(r"[0-9a-f]{40}")
CHECKS_LIMIT = 20


def failed_text(workflow: str, run_id: str, node: str, advice: str, checks: tuple[str, ...] = (), commit: str = "",
                omitted: str = "") -> str:
    """The comment of a run in which a node failed. Checks, commit and omitted (a key of FAILED_OMITTED) belong to the baseline advice only."""
    if (workflow not in LABELS or not RUN_ID.fullmatch(run_id) or not NODE_ID.fullmatch(node) or advice not in FAILED_ADVICE
            or len(checks) > CHECKS_LIMIT or not all(CHECK_ID.fullmatch(c) for c in checks)
            or (commit and not COMMIT.fullmatch(commit)) or omitted not in ("", *FAILED_OMITTED)
            or ((checks or commit or omitted) and advice != "baseline")):
        raise ValueError("Not a comment of this pack")
    import rcf
    fields = (", failing checks " + ", ".join(checks) if checks else "") + (", base commit " + commit if commit else "")
    text = FAILED_TEMPLATE.format(workflow=workflow, run_id=run_id, node=node, fields=fields,
                                  advice=FAILED_ADVICE[advice].format(run_id=run_id,
                                                                      resume=rcf.continue_command("resume", run_id)))
    return text + FAILED_OMITTED.get(omitted, "")


def end_allowed(workflow: str, status: str, cwd: Path | None) -> tuple[tuple[str, ...], set[str]]:
    """The gate's allow-lists for an ended comment: its status words, and the reason codes it may name for status."""
    if workflow == "analyze":
        import analyze_gates
        return analyze_gates.END_STATUSES, analyze_gates.end_codes(status, cwd)
    if workflow == "bench":
        import bench_gates
        return bench_gates.END_STATUSES, set()
    import rcf
    return rcf.END_STATUSES, set()


def end_fields(workflow: str, status: Any, codes: Any, count: Any, cwd: Path | None) -> str:
    """The tail of the ended comment: `, result <STATUS>`, then `, reason <code>, ...` and for an open analysis
    `, open questions <n>`. A status outside the gate's list drops the whole tail; a code outside it is dropped."""
    if not isinstance(status, str):
        return ""
    statuses, allowed = end_allowed(workflow, status, cwd)
    if status not in statuses:
        return ""
    items = codes.split(",") if isinstance(codes, str) else codes if isinstance(codes, list) else []
    kept = sorted({c.strip() for c in items if isinstance(c, str)} & allowed)
    tail = ", result " + status + (", reason " + ", ".join(kept) if kept else "")
    if workflow == "analyze" and status == "OPEN":
        number = count if isinstance(count, int) and not isinstance(count, bool) \
            else int(count) if isinstance(count, str) and OPEN_COUNT.fullmatch(count) else -1
        if 0 <= number <= OPEN_LIMIT:
            tail += ", open questions " + str(number)
    return tail


def comment_text(workflow: str, run_id: str, event: str, ok: Any = None, route: Any = None, reason: Any = None, *,
                 status: Any = None, codes: Any = None, count: Any = None, cwd: Path | None = None) -> str:
    """The comment for one event. ok (event ended only) is the gate's own verdict: true is `completed`, anything else
    `stopped`. status, codes and count (event ended only) are the result gate's status word, reason codes and number of
    open questions; end_fields keeps only what the gate's allow-lists hold. route and reason (event triaged only) are
    the route gate's output; triage.comment_text checks both against its tables."""
    if not RUN_ID.fullmatch(run_id):
        raise ValueError("Not a comment of this pack")
    if workflow == "triage" and event in TRIAGE_EVENTS:
        import triage
        return triage.comment_text(run_id, route, reason)
    if workflow not in LABELS or event not in EVENTS:
        raise ValueError("Not a comment of this pack")
    import rcf
    fields = end_fields(workflow, status, codes, count, cwd) if event == "ended" else ""
    return TEMPLATES[event].format(workflow=workflow, run_id=run_id, status=END_WORDS[0] if ok is True else END_WORDS[1],
                                   fields=fields, approve=rcf.continue_command("approve", run_id),
                                   reject=rcf.continue_command("reject", run_id),
                                   reject_text=rcf.continue_command("reject", run_id, REJECT_PLACEHOLDER))


# The link gh prints for a posted comment. Only a link of this shape reaches an ask (.shared/ask.py).
COMMENT_URL = re.compile(r"https://[A-Za-z0-9.-]+/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/issues/\d+#issuecomment-\d+")


def post_linked(number: int, text: str, cwd: Path,
                execute: Callable[..., dict[str, Any]] | None = None) -> tuple[dict[str, Any], str]:
    """Post text as one comment on the issue, from the checkout: {posted, reason} and the comment's URL, "" when gh
    printed none of the expected shape. A failure is the reason code issue_comment_failed. The pack's only call that
    posts an issue comment."""
    if execute is None:
        import rcf
        execute = rcf.forge_execute
    try:
        got = execute(["gh", "issue", "comment", str(number), "--body-file", "-"], cwd, timeout=GH_SECONDS, stdin=text)
    except (ValueError, OSError, subprocess.SubprocessError):
        return {"posted": False, "reason": COMMENT_FAILED}, ""
    if got.get("exit_code") != 0:
        return {"posted": False, "reason": COMMENT_FAILED}, ""
    first = (str(got.get("stdout") or "").strip().splitlines() or [""])[0].strip()
    return {"posted": True, "reason": ""}, first if COMMENT_URL.fullmatch(first) else ""


def post(number: int, text: str, cwd: Path, execute: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    """Post text as one comment on the issue (post_linked, without the link)."""
    return post_linked(number, text, cwd, execute)[0]


def comment(data: dict[str, Any], workflow: str, run_id: str, cwd: Path,
            execute: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    """Post one comment on the issue that started the run, from the run's checkout, so it goes to the target's own
    repository. data: event, issue and source (the request node's output), input_issue (the run's input, used only when
    `request` never ran and the result is PREFLIGHT: a run from an issue that stops at preflight still says so), ok, status, codes and open (event ended, the
    result gate's output), route and reason (event triaged, the route gate's output). Posts nothing for a run that
    did not start from an issue. It never raises and never blocks the run: a failure is the reason code
    issue_comment_failed in the output."""
    stopped_early = data.get("source") == REQUEST_SKIPPED and data.get("status") == "PREFLIGHT"
    if data.get("source") != "issue" and not stopped_early:
        return {"posted": False, "reason": NOT_FROM_ISSUE}
    try:
        number = issue_number(data.get("input_issue") if stopped_early else data.get("issue"))
        if number is None:
            if stopped_early:
                return {"posted": False, "reason": NOT_FROM_ISSUE}
            raise ValueError("No issue")
        text = comment_text(workflow, run_id, str(data.get("event")), data.get("ok"), data.get("route"), data.get("reason"),
                            status=data.get("status"), codes=data.get("codes"), count=data.get("open"), cwd=cwd)
        return post(number, text, cwd, execute)
    except (ValueError, OSError, subprocess.SubprocessError):
        return {"posted": False, "reason": COMMENT_FAILED}


def run_comment(data: dict[str, Any]) -> dict[str, Any]:
    """The gate action issue_comment (the scripts of the workflows call it): the workflow comes from the script, the run ID from Archon."""
    import rcf
    workflow = str(data.get("workflow"))
    try:
        cwd = Path(rcf.git(Path.cwd(), "rev-parse", "--show-toplevel"))
    except ValueError:
        return {"posted": False, "reason": COMMENT_FAILED if data.get("source") == "issue" else NOT_FROM_ISSUE}
    return comment(data, workflow, os.environ.get("WORKFLOW_ID", ""), cwd)


# -- the item title (docs/profiles.md, "Item titles")
# `<project>-<n>-<kind>-<words>`: the run's item gets it through `archon item title-set` (Archon 0.20), on the item that
# `archon workflow runs --item-of $WORKFLOW_ID --json` names. It is
# built only from the issue title of the target repository, the repository's short name and fixed words. Setting it
# never fails a run: the outcome is a reason code, and every code but `titled` is one line on stderr, without the title.
TITLE_KINDS = ("triage", "analyze", "deliver", "bench", "build", "review")
TITLE_WORDS = 3
STOP_WORDS = frozenset(("a", "an", "the", "and", "or", "of", "to", "in", "on", "for", "with", "from", "by", "at", "as",
                        "is", "are", "be", "it", "its", "this", "that", "into", "when", "not", "no", "every", "each",
                        "all", "one"))
COMMIT_PREFIX = re.compile(r"(?i)^\s*[a-z]+(?:\([^)]*\))?!?:\s*")  # feat:, fix(x):, feat!:
# German letters with a fixed ASCII spelling. Capitals reach it through lower(); "ẞ".lower() is "ß".
TITLE_FOLD = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})
TITLE_TEXT = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
TITLE_SECONDS = 60
TITLE_CODES = ("titled", "title_fallback", "title_withheld", "title_no_run", "title_failed", "title_not_member")
SUBJECT_KINDS = {"issue": "build", "pr": "review"}  # rcf-item-title: what the Software Factory starts on the subject
# The first line of a split member's issue, as the Software Factory's split stage files it: the member's item key.
MEMBER_MARKER = re.compile(r"\A\s*<!-- software-factory:member ([A-Za-z0-9][A-Za-z0-9._-]{0,127}) -->")


def project_name(short_name: Any, repo: str) -> str:
    """The descriptor's short_name (rcf.py validates it), else the repository name up to its first `_` or `-`."""
    if isinstance(short_name, str) and short_name:
        return short_name
    name = repo.rsplit("/", 1)[-1].lower()
    return re.sub(r"[^a-z0-9]", "", re.split(r"[_-]", name, maxsplit=1)[0]) or re.sub(r"[^a-z0-9]+", "-", name).strip("-")


def title_words(text: str) -> list[str]:
    """At most TITLE_WORDS words of an issue title: lower case, without a conventional-commit prefix or stop words.

    Words are folded to ASCII: ä, ö, ü and ß are spelled out (TITLE_FOLD), other accents are removed. A word with a
    letter that has no ASCII form is left out whole. Marks go before the split, since \\W would split a word at a mark.
    """
    folded = unicodedata.normalize("NFC", COMMIT_PREFIX.sub("", text, count=1)).lower().translate(TITLE_FOLD)
    bare = "".join(c for c in unicodedata.normalize("NFKD", folded) if not unicodedata.combining(c))
    return [w for w in re.split(r"[\W_]+", bare)
            if w and re.fullmatch(r"[a-z0-9]+", w) and w not in STOP_WORDS][:TITLE_WORDS]


def item_title(project: str, number: int, kind: str, text: str = "") -> str:
    """`<project>-<n>-<kind>-<words>`, or `<project>-<n>-<kind>` when the text gives no words."""
    if kind not in TITLE_KINDS or isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise ValueError("Not an item title of this pack")
    title = "-".join([project, str(number), kind, *title_words(text)])
    if not TITLE_TEXT.fullmatch(title):
        raise ValueError("Not an item title of this pack")
    return title


def run_item(run_id: str, cwd: Path, execute: Callable[..., dict[str, Any]]) -> tuple[str, str]:
    """The (project key, item key) of the item the run belongs to, as `archon workflow runs --item-of` reads it.
    Raises ValueError when Archon names no item."""
    import rcf
    got = execute([*rcf.archon_command(), "workflow", "runs", "--item-of", run_id, "--json"], cwd, timeout=TITLE_SECONDS)
    if got.get("exit_code") != 0:
        raise ValueError("Archon did not name the run's item")
    item = json.loads(got.get("stdout") or "").get("item")
    project, key = (item.get("projectKey"), item.get("key")) if isinstance(item, dict) else (None, None)
    if not (isinstance(project, str) and project and isinstance(key, str) and key):
        raise ValueError("Archon did not name the run's item")
    return project, key


def set_title(project: str, number: int, kind: str, text: str, scan: tuple[list[str], list[str], list[str]] | None,
              cwd: Path, execute: Callable[..., dict[str, Any]] | None = None, item: str = "", repo: str = "") -> str:
    """Set the title of the run's item, or of the item with the key `item` in the project `repo` (its project key,
    `<owner>/<name>`); returns a code of TITLE_CODES and never raises. scan is the outbound leak filter's (terms,
    allow, literals) of a repository with an rcf policy, None on a Software Factory repository. A title the filter
    refuses falls back to the one without words; when that is refused too, nothing is set."""
    try:
        import leakguard
        import rcf
        full, bare = item_title(project, number, kind, text), item_title(project, number, kind)
        clean = [t for t in dict.fromkeys((full, bare)) if scan is None or not leakguard.scan_outbound({"title": t}, *scan)]
        run_id = os.environ.get("WORKFLOW_ID", "")
        if not clean:
            code = "title_withheld"
        elif not item and not run_id:
            code = "title_no_run"
        else:
            run = execute or rcf.execute
            target = (repo or run_item(run_id, cwd, run)[0], item) if item else run_item(run_id, cwd, run)
            got = run([*rcf.archon_command(), "item", "title-set", "--project", target[0], "--item", target[1],
                       "--title", clean[0]], cwd, timeout=TITLE_SECONDS)
            code = "title_failed" if got.get("exit_code") != 0 else "titled" if clean[0] == full else "title_fallback"
    except Exception:  # noqa: BLE001  the title never fails the run
        code = "title_failed"
    if code != "titled":
        print("item title: " + code, file=sys.stderr)
    return code


def title_request(number: int, workflow: str, text: str, cwd: Path,
                  execute: Callable[..., dict[str, Any]] | None = None) -> str:
    """The item title of an rcf run from an issue, set by the request gate once it accepted the issue. The project's
    policy gives the short name and the leak filter's lists; when it cannot be read, the title has no words."""
    try:
        import rcf
        try:
            policy, _ = rcf.load_policy(rcf.checkout_reader(cwd))
            rcf.validate_policy(policy)
            scan = rcf.policy_scan(None, cwd)
        except ValueError:
            policy, scan = {}, None
        repo = rcf.forge_repository(cwd, policy.get("target_remote", "origin"))["path"]
        if scan is None:
            text = ""  # fail closed: no words that no filter has read
        return set_title(project_name(policy.get("short_name"), repo), number, workflow, text, scan, cwd, execute)
    except Exception:  # noqa: BLE001  the title never fails the run
        print("item title: title_failed", file=sys.stderr)
        return "title_failed"


def run_item_title(data: dict[str, Any], execute: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    """The gate action item_title of rcf-item-title, on a Software Factory repository: the title of the item the
    `factory` label (an issue, kind build) or the `factory-review` label (a PR, kind review) started. With the action
    `opened` (a new issue) it is the title of a split member's item instead, kind build, when the issue's first line is
    the member marker; any other new issue sets nothing (`title_not_member`). It reads the subject's title with gh and
    the short name from the checkout's descriptor; when either cannot be read, the title goes without it. It never
    fails the run."""
    import rcf
    repo, subject, opened = data.get("repo"), str(data.get("subject")), data.get("action") == "opened"
    try:
        number = issue_number(data.get("number"))
    except ValueError:
        number = None
    if not isinstance(repo, str) or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or number is None or subject not in SUBJECT_KINDS:
        print("item title: title_failed", file=sys.stderr)
        return {"reason": "title_failed"}
    cwd = Path.cwd()
    try:
        got = (execute or rcf.forge_execute)(["gh", subject, "view", str(number), "--repo", repo, "--json",
                                              "title,body" if opened else "title"], cwd, timeout=GH_SECONDS)
        if got.get("exit_code") != 0:
            raise ValueError("gh could not read the subject")
        answer = json.loads(got.get("stdout") or "")
        text, body = answer.get("title", ""), answer.get("body") if opened else ""
    except (ValueError, AttributeError, OSError, subprocess.SubprocessError):
        text, body = "", None
    member = MEMBER_MARKER.match(body) if opened and isinstance(body, str) else None
    if opened and not member:
        if body is None:  # unread: it may have been a member
            print("item title: title_failed", file=sys.stderr)
            return {"reason": "title_failed"}
        return {"reason": "title_not_member"}
    try:
        descriptor, _ = rcf.read_descriptor(rcf.checkout_reader(cwd)(rcf.DESCRIPTOR_FILE) or "", "sf")
    except (ValueError, OSError):
        descriptor = {}
    text = text[:TITLE_LIMIT] if isinstance(text, str) else ""
    return {"reason": set_title(project_name(descriptor.get("short_name"), repo), number, SUBJECT_KINDS[subject], text,
                                None, cwd, execute, member.group(1) if member else "", repo)}
