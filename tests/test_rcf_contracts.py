"""Every $node.output.field a prompt or a with: value uses must be declared in that node's output_format.

Archon fails such a node at run time ("references field ... which is not declared"), and `archon validate`
does not catch it, so this test does. `archon workflow test` catches it only in prompts a fixture reaches.

The workflow files are read with the small parser below, so these tests need nothing but Python. The parser
accepts only the YAML these files use and refuses everything else, so it cannot misread a file silently.
"""
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
# The agents of rcf-deliver's code review: the route, one lens each, and the verifiers.
REVIEW_AGENTS = ["review-route", *("review-" + lens for lens in ("seams", "code", "tests", "errors", "docs", "ux")),
                 "review-verify-1", "review-verify-2", "review-verify-3"]
REF = re.compile(r"\$([a-z][a-z0-9-]*)\.output\.([a-z_][a-z0-9_]*)")
KEY = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*):(?:\s+(.*))?")
NUMBER = re.compile(r"-?(0|[1-9][0-9]*)(\.[0-9]+)?")
WORDS = {"true": True, "false": False, "null": None, "~": None}
# Plain scalars that YAML versions or parsers read differently. Quote them instead.
AMBIGUOUS = re.compile(r"(?i)(true|false|null|yes|no|on|off|y|n|[-+.]?[0-9].*|[-+]?\.(inf|nan))")


class UnsupportedYaml(ValueError):
    pass


def strip_comment(line):
    quote, i = "", 0
    while i < len(line):
        char = line[i]
        if quote == '"' and char == "\\":
            i += 1
        elif quote:
            quote = "" if char == quote else quote
        elif char in "\"'":
            quote = char
        elif char == "#" and (i == 0 or line[i - 1] in " \t"):
            return line[:i]
        i += 1
    return line


def split_flow(text, number):
    """Top-level items of a flow sequence body: commas inside quotes or brackets do not split."""
    items, depth, quote, start, i = [], 0, "", 0, 0
    while i < len(text):
        char = text[i]
        if quote == '"' and char == "\\":
            i += 1
        elif quote:
            quote = "" if char == quote else quote
        elif char in "\"'":
            quote = char
        elif char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
        elif char == "," and depth == 0:
            items.append(text[start:i])
            start = i + 1
        i += 1
    if quote or depth:
        raise UnsupportedYaml("line %d: unbalanced flow sequence" % number)
    items.append(text[start:])
    return [] if not text.strip() else [item.strip() for item in items]


def scalar(text, number):
    if text[0] == '"':
        try:
            value = json.loads(text)
        except ValueError:
            raise UnsupportedYaml("line %d: unsupported double-quoted scalar" % number) from None
        if not isinstance(value, str):
            raise UnsupportedYaml("line %d: unsupported double-quoted scalar" % number)
        return value
    if text[0] == "'":
        body = text[1:-1]
        if len(text) < 2 or text[-1] != "'" or "'" in body.replace("''", ""):
            raise UnsupportedYaml("line %d: unsupported single-quoted scalar" % number)
        return body.replace("''", "'")
    if text[0] == "[":
        if text[-1] != "]":
            raise UnsupportedYaml("line %d: a flow sequence must end on its line" % number)
        items = split_flow(text[1:-1], number)
        if any(not item for item in items):
            raise UnsupportedYaml("line %d: empty item in a flow sequence" % number)
        return [scalar(item, number) for item in items]
    if text == "{}":
        return {}
    if text[0] in "{|>&*!%@`?" or ": " in text or text.endswith(":") or text in ("-", "---", "..."):
        raise UnsupportedYaml("line %d: unsupported YAML: %s" % (number, text[:40]))
    if text in WORDS:
        return WORDS[text]
    if NUMBER.fullmatch(text):
        return float(text) if "." in text else int(text)
    if AMBIGUOUS.fullmatch(text):
        raise UnsupportedYaml("line %d: quote this scalar: %s" % (number, text[:40]))
    return text


def is_item(content):
    return content == "-" or content.startswith("- ")


def block(lines, i, indent):
    return (sequence if is_item(lines[i][1]) else mapping)(lines, i, indent)


def nested(lines, i, indent):
    """The block that belongs to the key or the dash on line i - 1."""
    if i >= len(lines) or lines[i][0] <= indent:
        return None, i
    return block(lines, i, lines[i][0])


def sequence(lines, i, indent):
    items = []
    while i < len(lines) and lines[i][0] == indent and is_item(lines[i][1]):
        _, content, number = lines[i]
        rest = content[1:].lstrip()
        inner = indent + len(content) - len(rest)
        if not rest:
            value, i = nested(lines, i + 1, indent)
        elif KEY.fullmatch(rest):
            lines[i] = (inner, rest, number)  # "- key: value" opens a mapping at the key's column
            value, i = mapping(lines, i, inner)
        else:
            value, i = scalar(rest, number), i + 1
        items.append(value)
    if i < len(lines) and lines[i][0] > indent:
        raise UnsupportedYaml("line %d: unexpected indentation" % lines[i][2])
    return items, i


def mapping(lines, i, indent):
    result = {}
    while i < len(lines) and lines[i][0] == indent:
        _, content, number = lines[i]
        match = KEY.fullmatch(content)
        if not match:
            raise UnsupportedYaml("line %d: expected `key: value`: %s" % (number, content[:40]))
        key, rest = match.group(1), (match.group(2) or "").strip()
        if key in result:
            raise UnsupportedYaml("line %d: duplicate key %s" % (number, key))
        if rest:
            value, i = scalar(rest, number), i + 1
        elif i + 1 < len(lines) and lines[i + 1][0] == indent and is_item(lines[i + 1][1]):
            value, i = sequence(lines, i + 1, indent)  # a sequence may sit at its key's indentation
        else:
            value, i = nested(lines, i + 1, indent)
        result[key] = value
    if i < len(lines) and lines[i][0] > indent:
        raise UnsupportedYaml("line %d: unexpected indentation" % lines[i][2])
    return result, i


def parse_yaml(text):
    lines = []
    for number, raw in enumerate(text.splitlines(), 1):
        content = strip_comment(raw).rstrip()
        if not content.strip():
            continue
        indent = len(content) - len(content.lstrip(" "))
        if content[indent] == "\t":
            raise UnsupportedYaml("line %d: tab in indentation" % number)
        lines.append((indent, content.strip(), number))
    if not lines:
        return None
    value, i = block(lines, 0, lines[0][0])
    if i != len(lines):
        raise UnsupportedYaml("line %d: unexpected indentation" % lines[i][2])
    return value


def load(path):
    return parse_yaml(Path(path).read_text(encoding="utf-8"))


REFRESH_PACK = ROOT / "packs" / "radio-cps-refresh"


def workflows():
    """Every workflow of both packs. .pack/pack.yaml holds bindings, not a workflow."""
    return sorted(p for p in (*ROOT.glob("*/*.yaml"), *REFRESH_PACK.glob("*/*.yaml")) if not p.parent.name.startswith("."))


def workflow_file(name):
    return next(p for p in workflows() if p.parent.name == name and p.stem == name)


def nodes(items):
    for node in items:
        yield node
        yield from nodes((node.get("loop_group") or {}).get("nodes", []))


# What Archon's wait forms answer with (such a wait has no output_format).
FORM_FIELDS = {"approval": {"decision", "text"}, "select": {"decision", "text", "value"}}


def declared_fields(doc):
    return {n["id"]: set(((n.get("output_format") or {}).get("properties") or {}).keys())
            | FORM_FIELDS.get((n.get("wait") or {}).get("form"), set()) for n in nodes(doc["nodes"])}


def references(declared, text):
    """(node, field, is declared) for every $node.output.field in text that names a node of this workflow."""
    return [(node, field, field in declared[node]) for node, field in REF.findall(text) if node in declared]


class ParserTests(unittest.TestCase):
    """The parser reads the YAML the workflows use and refuses the rest."""
    def test_supported_yaml(self):
        text = (
            "name: demo  # trailing comment\n"
            "description: \"quoted: with # and \\\"escapes\\\"\"\n"
            "single: 'it''s'\n"
            "flags: {}\n"
            "limits:\n"
            "  count: 12\n"
            "  ratio: 0.5\n"
            "  on_exhausted: complete\n"
            "  enabled: true\n"
            "  nothing: null\n"
            "empty:\n"
            "paths: [\"/dev/a.*\", '~/b, c', plain]\n"
            "nodes:\n"
            "  - id: first\n"
            "    when: \"$first.output.ok == true\"\n"
            "    with:\n"
            "      report: $first.output\n"
            "    required:\n"
            "    - ok\n"
            "    - reason\n"
            "  # a comment line\n"
            "  - id: second\n"
            "    depends_on: [first]\n"
            "  - plain item\n")
        self.assertEqual(parse_yaml(text), {
            "name": "demo", "description": 'quoted: with # and "escapes"', "single": "it's", "flags": {},
            "limits": {"count": 12, "ratio": 0.5, "on_exhausted": "complete", "enabled": True, "nothing": None},
            "empty": None, "paths": ["/dev/a.*", "~/b, c", "plain"],
            "nodes": [{"id": "first", "when": "$first.output.ok == true", "with": {"report": "$first.output"},
                       "required": ["ok", "reason"]},
                      {"id": "second", "depends_on": ["first"]}, "plain item"]})

    def test_unsupported_yaml_is_refused(self):
        for text in ("text: |\n  block scalar\n", "text: >\n  folded\n", "base: &anchor 1\n", "copy: *anchor\n",
                     "tagged: !!str 1\n", "flow: {a: 1}\n", "list: [a, [b\n", "a: 1\na: 2\n", "a:\n\tb: 1\n",
                     "a: 1\n   b: 2\n", "a:\n    b: 1\n  c: 2\n", "- a\nb: 1\n", "a: yes\n", "a: True\n", "a: 0x10\n",
                     "a: 1e3\n", "a: \"bad \\q escape\"\n", "a: 'it's'\n", "a: b: c\n", "just text\n", "---\na: 1\n",
                     "a: plain\n  continued\n"):
            with self.subTest(text), self.assertRaises(UnsupportedYaml):
                parse_yaml(text)

    def test_workflows_parse_to_nodes(self):
        self.assertLessEqual({"rcf-deliver.yaml", "rcf-oracle.yaml"}, {w.name for w in workflows()})
        for workflow in workflows():
            doc = load(workflow)
            self.assertEqual(doc["name"], workflow.stem)
            ids = [n["id"] for n in nodes(doc["nodes"])]
            self.assertEqual(len(ids), len(set(ids)), workflow.name)
        deliver = declared_fields(load(ROOT / "rcf-deliver" / "rcf-deliver.yaml"))
        self.assertEqual(deliver["verdict"], {"ready", "stop", "reason", "ask", "paths_review"})  # a node inside the loop group
        self.assertEqual(deliver["finish"], set())

    def test_parser_agrees_with_bun(self):
        """Optional cross-check against a full YAML parser. The other tests do not depend on it."""
        script = ("const fs=require('fs');const text=fs.readFileSync(process.argv[1],'utf8');"
                  "const parse=(typeof Bun!=='undefined'&&Bun.YAML)?Bun.YAML.parse:require('yaml').parse;"
                  "console.log(JSON.stringify(parse(text)))")
        if not shutil.which("bun"):
            self.skipTest("optional cross-check: bun is not installed")
        for workflow in workflows():
            out = subprocess.run(["bun", "-e", script, str(workflow)], capture_output=True, text=True, cwd=ROOT)
            if out.returncode != 0:
                self.skipTest("optional cross-check: bun has no YAML parser")
            self.assertEqual(load(workflow), json.loads(out.stdout), workflow.name)


class PromptReferenceTests(unittest.TestCase):
    def test_references_are_declared(self):
        for workflow in workflows():
            declared = declared_fields(load(workflow))
            texts = [(workflow.name, workflow.read_text(encoding="utf-8"))]
            texts += [(p.name, p.read_text(encoding="utf-8")) for p in sorted((workflow.parent / "commands").glob("*.md"))]
            found = [(name, *ref) for name, text in texts for ref in references(declared, text)]
            if len(list(nodes(load(workflow)["nodes"]))) > 1:  # one node has nothing to reference
                self.assertTrue(found, workflow.name + ": no reference was checked")
            for name, node, field, ok in found:
                self.assertTrue(ok, name + " uses $" + node + ".output." + field)

    def test_qa_reads_the_brief_with_the_owner_answer_and_the_reference_commit(self):
        text = (ROOT / "rcf-deliver" / "commands" / "qa.md").read_text(encoding="utf-8")
        for word in ("$start.output.brief", "owner_answer", "reference_commit", "stale_after_sync"):
            self.assertIn(word, text)

    def test_an_undeclared_reference_is_found(self):
        declared = declared_fields(load(ROOT / "rcf-deliver" / "rcf-deliver.yaml"))
        text = "Round $start.output.round, then $start.output.bogus and $elsewhere.output.anything."
        self.assertEqual(references(declared, text), [("start", "round", True), ("start", "bogus", False)])


LIMIT = re.compile(r"(?i:at) most ([0-9]+)(?: ([a-z]+))?")
FIELD = re.compile(r"`([a-z_]+)`")


def prompt_limits(text):
    """(fields, kind, number) for each "at most N characters" or "at most N items" a prompt names. The fields are
    the plain names in backticks since the line start or the previous limit, or the counted noun when the schema
    has a property of that name. No fields means the limit names none."""
    found = []
    for line in text.splitlines():
        start = 0
        for match in LIMIT.finditer(line):
            names = FIELD.findall(line[start:match.start()])
            start = match.end()
            unit = match.group(2)
            kind = "maxLength" if unit == "characters" else "maxItems"
            found.append((names, unit, kind, int(match.group(1))))
    return found


def schema_limits(schema, kind, found=None, name=None):
    """{property name: [limit, ...]} for every `kind` limit anywhere in an output_format schema."""
    found = {} if found is None else found
    if isinstance(schema, dict):
        if name and kind in schema:
            found.setdefault(name, []).append(schema[kind])
        for key, value in (schema.get("properties") or {}).items():
            schema_limits(value, kind, found, key)
        schema_limits(schema.get("items"), kind, found, name)
    return found


def limit_problems(text, schema):
    """What a prompt promises beyond its schema, and how many limits were compared."""
    problems, checked = [], 0
    for names, unit, kind, number in prompt_limits(text):
        limits = schema_limits(schema, kind)
        wanted = [n for n in names + [unit or ""] if n in limits]
        if wanted:
            compared = {n: min(limits[n]) for n in wanted}
        elif not names and kind == "maxLength" and limits:
            compared = {"(any field)": max(v for values in limits.values() for v in values)}
        else:
            continue
        for field, limit in compared.items():
            checked += 1
            if number > limit:
                problems.append("%s: the prompt allows %d, the schema %d (%s)" % (field, number, limit, kind))
    return problems, checked


class LimitTests(unittest.TestCase):
    """A length a prompt allows must fit the node's output_format, or the node fails on a valid-looking answer."""
    def test_prompt_limits_fit_the_schema(self):
        checked_by_command = {}
        for workflow in workflows():
            for node in nodes(load(workflow)["nodes"]):
                command = node.get("command")
                if not command:
                    continue
                text = (workflow.parent / "commands" / (command + ".md")).read_text(encoding="utf-8")
                problems, checked = limit_problems(text, node.get("output_format") or {})
                self.assertEqual(problems, [], workflow.name + ": " + node["id"])
                checked_by_command[command] = checked_by_command.get(command, 0) + checked
        for command in ("oracle", "oracle-questions", "specification", "implement", "plan", "analyse", "survey",
                        "static", "compare", "experiment", "result-write"):
            self.assertGreater(checked_by_command.get(command, 0), 0, command + ": no limit was compared")

    def test_a_limit_above_the_schema_is_found(self):
        schema = {"properties": {"summary": {"type": "string", "maxLength": 2000},
                                 "answers": {"type": "array", "maxItems": 12, "items": {"properties": {
                                     "note": {"type": "string", "maxLength": 200}}}}}}
        self.assertEqual(limit_problems("`summary`: at most 2000 characters. At most 12 answers.", schema), ([], 2))
        text = "`summary`: at most 2001 characters. At most 13 answers. `note` at most 201 characters."
        self.assertEqual(len(limit_problems(text, schema)[0]), 3)


INPUT = re.compile(r"\$INPUTS\.([A-Za-z_][A-Za-z0-9_-]*)")


def input_problems(text, node):
    """Archon fails a command node at run time when its prompt reads $INPUTS.<name> and the node binds no such name."""
    used, bound = set(INPUT.findall(text)), set((node.get("with") or {}).keys())
    return sorted("unbound " + n for n in used - bound) + sorted("unused " + n for n in bound - used)


class CommandInputTests(unittest.TestCase):
    """A command prompt is shared by the nodes that name it; each node passes the inputs the prompt reads through
    with:. `archon validate` does not check this."""
    def test_every_node_binds_the_inputs_its_prompt_reads(self):
        seen = set()
        for workflow in workflows():
            for node in nodes(load(workflow)["nodes"]):
                if node.get("command"):
                    text = (workflow.parent / "commands" / (node["command"] + ".md")).read_text(encoding="utf-8")
                    self.assertEqual(input_problems(text, node), [], workflow.name + ": " + node["id"])
                    seen.add(node["command"])
        self.assertIn("implement", seen)

    def test_the_two_implementer_nodes_share_one_prompt(self):
        by_id = {n["id"]: n for n in nodes(load(ROOT / "rcf-deliver" / "rcf-deliver.yaml")["nodes"])}
        self.assertEqual(by_id["implement"]["command"], "implement")
        self.assertEqual(by_id["implement-opus"]["command"], "implement")
        self.assertFalse((ROOT / "rcf-deliver" / "commands" / "implement-safety.md").exists())
        self.assertEqual(by_id["implement-opus"]["with"]["part"], "safety")
        self.assertEqual(by_id["implement"]["with"]["part"], "all")

    def test_init_gets_the_issue_so_an_issue_run_never_stacks(self):
        # Issue #255: init did not get the issue and stacked an issue run on an unrelated open PR.
        by_id = {n["id"]: n for n in nodes(load(ROOT / "rcf-deliver" / "rcf-deliver.yaml")["nodes"])}
        self.assertEqual(by_id["init"]["with"].get("issue"), "$INPUTS.issue")
        self.assertEqual(by_id["init"]["with"].get("target_ref"), "$INPUTS.target_ref")

    def test_a_missing_or_unused_binding_is_found(self):
        text = "Part `$INPUTS.part`, report $INPUTS.first_report."
        self.assertEqual(input_problems(text, {"with": {"part": "all", "first_report": "none"}}), [])
        self.assertEqual(input_problems(text, {"with": {"part": "all"}}), ["unbound first_report"])
        self.assertEqual(input_problems(text, {"with": {"part": "all", "first_report": "x", "extra": "y"}}),
                         ["unused extra"])
        self.assertEqual(input_problems(text, {}), ["unbound first_report", "unbound part"])


def step_ids(items, group=None):
    """The ids Archon records a run's steps under: a loop group's body node is <group>.<node>, and a node of a loop
    group inside another is <outer>.<inner>.<node>."""
    for node in items:
        step = (group + "." if group else "") + node["id"]
        yield step
        yield from step_ids((node.get("loop_group") or {}).get("nodes", []), step)


# Archon 0.19 ignores a whole display block, with only a warning, when a string in it is longer than this.
# It trims a string before it counts.
WORKFLOW_WORDS = {"label": 80, "short": 24, "blurb": 300}
PHASE_LABEL = 80
PHASE_CARDS = 6
CARD_WORDS = {"title": 80, "text": 160}
NODE_WORDS = {"label": 80, "text": 160}


def display_problems(doc):
    """One problem for each display string of a workflow that is longer than Archon accepts, and for each phase
    with more cards than it accepts. A missing field is no problem here."""
    def over(place, words, limits):
        return [f"{place} {key}: {len(words[key].strip())} > {limit}" for key, limit in limits.items()
                if isinstance(words.get(key), str) and len(words[key].strip()) > limit]

    display = doc.get("display") or {}
    problems = over("workflow", display, WORKFLOW_WORDS)
    for phase in display.get("phases") or []:
        label = phase.get("label", "")
        problems += over("phase", {"label": label}, {"label": PHASE_LABEL})
        cards = phase.get("cards") or []
        if len(cards) > PHASE_CARDS:
            problems.append(f"phase {label} cards: {len(cards)} > {PHASE_CARDS}")
        for card in cards:
            problems += over(f"phase {label} card {card.get('title', '')!r}", card, CARD_WORDS)
    for node in nodes(doc.get("nodes") or []):
        problems += over("node " + node["id"], node.get("display") or {}, NODE_WORDS)
    return problems


class DisplayTests(unittest.TestCase):
    """The Console reads the words in display: blocks. Archon only warns on missing or wrong words, so this test
    keeps them complete: every node has a label, and the phases' cards cover every step exactly once."""
    def test_every_node_has_words_and_every_step_is_on_one_card(self):
        for workflow in workflows():
            doc = load(workflow)
            self.assertTrue(doc["display"]["label"], workflow.name)
            for node in nodes(doc["nodes"]):
                self.assertTrue((node.get("display") or {}).get("label"), workflow.name + ": " + node["id"])
            covered = [step for phase in doc["display"].get("phases", []) for card in phase["cards"]
                       for step in card["covers"]]
            if covered:
                self.assertEqual(sorted(covered), sorted(step_ids(doc["nodes"])), workflow.name)

    def test_display_words_fit_archons_limit(self):
        for workflow in workflows():
            self.assertEqual(display_problems(load(workflow)), [], workflow.name)

    def test_a_display_word_over_the_limit_is_found(self):
        card_text = ("Merges the target into each factory PR that is behind it, runs the checks and pushes; a conflict "
                     "or a failed check labels the PR for a person. A PR it put back to draft for the push is marked "
                     "ready again when its checks pass.")
        doc = {"display": {"label": "x", "blurb": "b" * 301,
                           "phases": [{"label": "P", "cards": [{"title": "t", "text": card_text, "covers": ["n"]}]}]},
               "nodes": [{"id": "n", "display": {"label": "n", "text": "x" * 161}}]}
        self.assertEqual(display_problems(doc), ["workflow blurb: 301 > 300", "phase P card 't' text: 225 > 160",
                                                 "node n text: 161 > 160"])
        doc["display"]["blurb"] = "b" * 300
        doc["display"]["phases"][0]["cards"][0]["text"] = " " + "c" * 160 + " "
        doc["nodes"][0]["display"]["text"] = "x" * 160
        self.assertEqual(display_problems(doc), [])

    def test_a_missing_step_is_found(self):
        doc = load(ROOT / "rcf-deliver" / "rcf-deliver.yaml")
        self.assertIn("rounds.implement", list(step_ids(doc["nodes"])))
        self.assertNotIn("implement", list(step_ids(doc["nodes"])))


class ReadOnlyNodeTests(unittest.TestCase):
    """Archon fails a node that declares mutates_checkout: false and changes the checkout (issue #157). Only nodes that
    write nothing but artifacts and state may declare it; a node that writes the checkout would fail every run."""
    READ_ONLY = {"oracle-questions", "specification", "questions", "answers", "spec-decide", "spec-check",
                 "spec-result", "verdict", "result", "radio-plan", "ci",
                 # The code review: its agents and gates write only artifacts and state.
                 *REVIEW_AGENTS, "review-start", "review-findings", "review-gate",
                 # The intake request and the comments on the issue touch the tracker and the run state, never the checkout.
                 "request", "issue-start", "issue-spec-ask", "issue-spec-stopped", "issue-path-ask", "issue-radio-ask", "issue-end", "issue-failed"}
    WRITES = {"init", "denials", "baseline", "start", "implement", "implement-opus", "checkpoint", "qa-prepare", "qa", "qa-run", "radio",
              "finish", "publish"}

    def test_exactly_the_read_only_nodes_are_guarded(self):
        by_id = {n["id"]: n for n in nodes(load(ROOT / "rcf-deliver" / "rcf-deliver.yaml")["nodes"])}
        guarded = {i for i, n in by_id.items() if n.get("mutates_checkout") is False}
        self.assertEqual(guarded, self.READ_ONLY)
        self.assertFalse(guarded & self.WRITES)
        self.assertLessEqual(self.READ_ONLY | self.WRITES, set(by_id))

    # rcf-analyze: every node is in one of the two sets, so a new node needs a decision (issue #458).
    ANALYZE_GUARDED = {
        "request", "intake", "issue-start", "survey", "lock", "loop-start", "vm-start", "dispatch", "vm-check", "collect",
        "session-end", "static", "compare", "ui", "plan-start", "experiment", "plan-check", "plan-result", "issue-ask",
        "review-start", "review-route", "review-lenses", "review-evidence", "review-completeness", "review-consistency",
        "review-code", "review-findings", "review-verify-1", "review-verify-2", "review-verify-3", "review-gate",
        "review-end", "review-ask", "ready", "result", "issue-end", "issue-failed"}
    ANALYZE_UNGUARDED = {
        "preflight", "denials", "loops", "vm-wait", "verify", "planning", "approve", "settle", "review", "result-write",
        "review-diff", "result-check", "review-owner", "finish", "publish", "stopped"}

    def test_every_analysis_node_is_guarded_or_listed_as_unguarded(self):
        by_id = {n["id"]: n for n in nodes(load(ROOT / "rcf-analyze" / "rcf-analyze.yaml")["nodes"])}
        self.assertEqual({i for i, n in by_id.items() if n.get("mutates_checkout") is False}, self.ANALYZE_GUARDED)
        self.assertEqual({i for i, n in by_id.items() if n.get("mutates_checkout") is not False}, self.ANALYZE_UNGUARDED)


class BaselineOrderTests(unittest.TestCase):
    """A dry run does not simulate the order of nodes, so a lost dependency on `baseline` would pass every fixture.
    The baseline must finish before any node that follows init starts (issue #199)."""
    def test_every_node_that_follows_init_waits_for_the_baseline(self):
        top = {n["id"]: n for n in load(ROOT / "rcf-deliver" / "rcf-deliver.yaml")["nodes"]}
        # init, then the agents' read denials (issue #200), then the request gate (no agent), whose issue line the
        # baseline reads (issue #285), then the baseline: every agent follows them.
        self.assertEqual(top["denials"]["depends_on"], ["init"])
        self.assertEqual(top["request"]["depends_on"], ["denials"])
        self.assertEqual(top["baseline"]["depends_on"], ["request"])
        for name, node in top.items():
            if {"init", "denials", "request"} & set(node.get("depends_on") or []) and name not in ("denials", "request", "baseline"):
                self.assertIn("baseline", node["depends_on"], name)
        # Everything else follows from those nodes: no other node may start from init or from preflight alone.
        for name, node in top.items():
            if name not in ("preflight", "init", "denials", "request", "baseline"):
                self.assertTrue(node.get("depends_on"), name)

    def test_the_baseline_is_on_the_card_of_preflight_and_init(self):
        doc = load(ROOT / "rcf-deliver" / "rcf-deliver.yaml")
        cards = [c for phase in doc["display"]["phases"] for c in phase["cards"] if "baseline" in c["covers"]]
        self.assertEqual([c["covers"] for c in cards], [["preflight", "init", "denials", "request", "baseline", "issue-start"]])


class AgentSettingsTests(unittest.TestCase):
    """Agents read the denials from the checkout's .claude/settings.json (issue #200). Only a node that loads project
    settings alone reads it without the user's settings; finish removes the file, so the node that writes it must run
    again on every resume (always_run), with the same output, before any agent."""
    def test_every_delivery_agent_loads_project_settings_only(self):
        doc = load(ROOT / "rcf-deliver" / "rcf-deliver.yaml")
        agents = [n for n in nodes(doc["nodes"]) if "command" in n or "prompt" in n]
        self.assertEqual(sorted(n["id"] for n in agents),
                         sorted(["implement", "implement-opus", "oracle-questions", "qa", "specification",
                                 *REVIEW_AGENTS]))
        for node in agents:
            self.assertEqual(node.get("settingSources"), ["project"], node["id"])
        self.assertNotIn("settingSources", doc)

    def test_the_oracle_desk_loads_no_settings(self):
        doc = load(ROOT / "rcf-oracle" / "rcf-oracle.yaml")
        agents = [n for n in nodes(doc["nodes"]) if "command" in n or "prompt" in n]
        self.assertEqual([(n["id"], n.get("settingSources")) for n in agents], [("answer", [])])

    def test_the_denials_run_again_on_every_resume(self):
        top = {n["id"]: n for n in load(ROOT / "rcf-deliver" / "rcf-deliver.yaml")["nodes"]}
        self.assertIs(top["denials"].get("always_run"), True)
        self.assertEqual([i for i, n in top.items() if n.get("always_run")], ["denials"])
        self.assertEqual(top["denials"]["output_format"]["properties"], {"written": {"type": "boolean"}})

    def test_the_preflight_scan_agrees_with_the_parser(self):
        sys.path.insert(0, str(ROOT / ".shared"))
        import rcf
        for workflow in (ROOT / "rcf-deliver" / "rcf-deliver.yaml",):
            doc = load(workflow)
            expected = [n["id"] for n in nodes(doc["nodes"])
                        if ("command" in n or "prompt" in n) and n.get("settingSources") != ["project"]]
            self.assertEqual(rcf.unprojected_agent_nodes(workflow.read_text(encoding="utf-8")), expected)


class CodeReviewTests(unittest.TestCase):
    """Issue #308: reviewers only read, the review posts nothing, and the loop has room for every bounded round."""
    @staticmethod
    def by_id():
        return {n["id"]: n for n in nodes(load(ROOT / "rcf-deliver" / "rcf-deliver.yaml")["nodes"])}

    def test_review_agents_only_read_files(self):
        by_id = self.by_id()
        for name in REVIEW_AGENTS:
            node = by_id[name]
            self.assertEqual((node["allowed_tools"], node["mutates_checkout"], node["context"]),
                             (["Read", "Grep", "Glob"], False, "fresh"), name)
            self.assertFalse({"tools", "agents", "mcp"} & set(node), name)

    def test_no_node_runs_archon_review(self):
        """Its publish node posts on the branch's open PR from inside the child, past the leak filter."""
        self.assertFalse([i for i, n in self.by_id().items() if n.get("workflow") == "archon-review"])

    def test_a_failed_reviewer_skips_the_gates_after_it(self):
        by_id = self.by_id()
        for name in ("review-findings", "review-gate"):
            self.assertEqual(by_id[name]["trigger_rule"], "none_failed_min_one_success", name)

    def test_the_gates_get_every_reviewers_output(self):
        """A dry run does not check `with:` values."""
        by_id = self.by_id()
        sources = {name: {k: v["from"] for k, v in by_id[name]["with"].items()}
                   for name in ("review-findings", "review-gate")}
        self.assertEqual(sources["review-findings"], {name: "$review-%s.output" % name for name in
                                                      ("route", "seams", "code", "tests", "errors", "docs", "ux")})
        self.assertEqual(sources["review-gate"], {"votes%d" % n: "$review-verify-%d.output" % n for n in (1, 2, 3)})

    def test_a_lens_runs_when_the_gate_forces_it_or_the_route_picks_it(self):
        """The finding gate expects a report from exactly these lenses."""
        by_id = self.by_id()
        for lens in ("seams", "tests", "errors", "docs", "ux"):
            self.assertEqual(by_id["review-" + lens]["when"],
                             "$review-start.output.%s == true || $review-route.output.%s == true" % (lens, lens))
        self.assertEqual(by_id["review-code"]["when"], "$review-start.output.review == true")

    def test_the_lens_schemas_match_the_finding_gate(self):
        """A value the schema allows and the gate does not would drop a finding without blocking."""
        sys.path.insert(0, str(ROOT / ".shared"))
        import rcf
        by_id = self.by_id()
        for lens in rcf.REVIEW_LENSES:
            listed = by_id["review-" + lens]["output_format"]["properties"]["findings"]
            item = listed["items"]
            self.assertEqual((listed["maxItems"], set(item["required"]), set(item["properties"]),
                              tuple(item["properties"]["severity"]["enum"]), item["properties"]["text"]["maxLength"]),
                             (rcf.REVIEW_LENS_FINDINGS, set(rcf.REVIEW_FINDING_KEYS), set(rcf.REVIEW_FINDING_KEYS),
                              rcf.REVIEW_SEVERITIES, rcf.REVIEW_TEXT_MAX), lens)
        self.assertEqual(len([i for i in by_id if i.startswith("review-verify-")]), rcf.REVIEW_VERIFIERS)

    def test_the_answer_schemas_match_the_review_gates(self):
        """A key the gate does not read would let no verifier demote a finding, and no lens close one."""
        sys.path.insert(0, str(ROOT / ".shared"))
        import rcf
        by_id = self.by_id()
        for names, field, keys in ((["review-" + lens for lens in rcf.REVIEW_LENSES], "resolved", rcf.REVIEW_RESOLVED_KEYS),
                                   (["review-verify-" + str(n) for n in range(1, rcf.REVIEW_VERIFIERS + 1)], "votes",
                                    rcf.REVIEW_VOTE_KEYS)):
            for name in names:
                item = by_id[name]["output_format"]["properties"][field]["items"]
                self.assertEqual((set(item["required"]), set(item["properties"])), (set(keys), set(keys)), name)

    def test_the_loop_bound_matches_the_gates(self):
        sys.path.insert(0, str(ROOT / ".shared"))
        import rcf
        self.assertEqual(self.by_id()["rounds"]["loop_group"]["max_iterations"], rcf.ROUND_ITERATIONS)


class BenchWorkflowTests(unittest.TestCase):
    """rcf-bench (docs/bench.md): read-only agents with project settings only and no network, denials on every
    resume, the gates' bounds tied to the workflow, the durable wait at the end of the VM loop, and finish after
    every path that can hold the bench lock or a job."""
    @staticmethod
    def doc():
        return load(ROOT / "rcf-bench" / "rcf-bench.yaml")

    @staticmethod
    def gates():
        sys.path.insert(0, str(ROOT / ".shared"))
        import bench_gates
        return bench_gates

    def test_agents_read_only_with_project_settings_and_no_network(self):
        doc = self.doc()
        agents = {n["id"]: n for n in nodes(doc["nodes"]) if "command" in n or "prompt" in n}
        self.assertEqual(sorted(agents), ["analyse", "plan"])
        for node in agents.values():
            self.assertEqual(node.get("settingSources"), ["project"], node["id"])
            self.assertEqual(node.get("allowed_tools"), ["Read", "Grep", "Glob"], node["id"])
            self.assertIs(node.get("mutates_checkout"), False, node["id"])
        self.assertEqual(doc["sandbox"]["network"]["allowedDomains"], [])
        self.assertFalse(doc["sandbox"]["allowUnsandboxedCommands"])
        for path in ("/dev/cu.*", "/dev/tty.*", "~/.archon/factory/signing", "~/.ssh"):
            self.assertIn(path, doc["sandbox"]["filesystem"]["denyRead"])
        rcf = NodeTimeoutTests.rcf()
        self.assertEqual(rcf.unprojected_agent_nodes((ROOT / "rcf-bench" / "rcf-bench.yaml").read_text(encoding="utf-8")), [])

    def test_the_planner_schemas_bound_program_facts_like_the_gate(self):
        sys.path.insert(0, str(ROOT / ".shared"))
        import bench
        for workflow, node_id in (("rcf-bench", "plan"), ("rcf-analyze", "experiment")):
            node = next(n for n in nodes(load(ROOT / workflow / (workflow + ".yaml"))["nodes"]) if n["id"] == node_id)
            step = node["output_format"]["properties"]["steps"]["items"]["properties"]
            for field in ("program", "version", "model"):
                self.assertEqual(step[field]["maxLength"], bench.FACT_MAX, (workflow, field))
            self.assertEqual((step["inputs"]["maxItems"], step["inputs"]["items"]["maxLength"]),
                             (bench.INPUTS_MAX, bench.INPUT_PATH_MAX), workflow)

    def test_the_denials_run_first_and_again_on_every_resume(self):
        top = {n["id"]: n for n in self.doc()["nodes"]}
        self.assertEqual([i for i, n in top.items() if n.get("always_run")], ["denials"])
        self.assertEqual(top["denials"]["depends_on"], ["preflight"])
        self.assertEqual(top["request"]["depends_on"], ["denials"])
        self.assertEqual(top["planning"]["depends_on"], ["request"])

    def test_bounds_match_the_gates(self):
        gates = self.gates()
        by_id = {n["id"]: n for n in nodes(self.doc()["nodes"])}
        self.assertEqual(by_id["planning"]["loop_group"]["max_iterations"], gates.PLAN_ROUNDS)
        self.assertEqual(by_id["vm-wait"]["loop_group"]["max_iterations"], gates.VM_WAIT_ITERATIONS)
        self.assertEqual(by_id["queue"]["loop_group"]["max_iterations"], gates.QUEUE_ITERATIONS)
        for node, seconds in gates.NODE_TIMEOUT_SECONDS.items():
            self.assertEqual(by_id[node]["timeout"], seconds * 1000, node)
        self.assertEqual(sorted("bench_" + n.replace("-", "_") for n in
                                [p.stem for p in (ROOT / "rcf-bench" / "scripts").glob("*.ts") if p.stem not in ("issue-comment", "issue-failed")]), sorted(gates.ACTIONS))

    def test_the_vm_loop_ends_with_a_durable_wait_until_the_next_check(self):
        loop = {n["id"]: n for n in self.doc()["nodes"]}["vm-wait"]
        body = loop["loop_group"]["nodes"]
        self.assertEqual([n["id"] for n in body], ["vm-check", "vm-pause"])
        self.assertEqual(body[-1]["wait"], {"until": "$vm-check.output.next_at"})
        self.assertEqual(body[-1]["when"], "$vm-check.output.waiting == true")
        self.assertEqual(loop["when"], "$dispatch.output.vm == true")

    def test_the_queue_loop_waits_durably_for_the_lock_and_comes_right_after_the_approval(self):
        doc = self.doc()
        order = [n["id"] for n in doc["nodes"]]
        top = {n["id"]: n for n in doc["nodes"]}
        self.assertLess(order.index("approve"), order.index("queue"))
        self.assertLess(order.index("queue"), order.index("vm-start"))
        queue = top["queue"]
        # An approved batch queues whatever its steps are; a rejection never takes a place.
        self.assertEqual(queue["when"], "$approve.output.decision == 'approve'")
        # The place in the queue is the order of approval: nothing but the approval comes before it.
        self.assertEqual(queue["depends_on"], ["approve"])
        body = queue["loop_group"]["nodes"]
        self.assertEqual([n["id"] for n in body], ["queue-check", "queue-pause"])
        self.assertEqual(body[0]["with"], {"decision": "$approve.output"})
        self.assertEqual(body[-1]["wait"], {"until": "$queue-check.output.next_at"})
        self.assertEqual(body[-1]["when"], "$queue-check.output.waiting == true")
        self.assertEqual(queue["loop_group"]["until_bash"], 'waiting=$queue-check.output.waiting; test "$waiting" != "true"')
        self.assertEqual(body[0]["output_format"]["required"], ["state", "waiting", "position", "next_at", "reason"])

    def test_vm_start_runs_after_the_queue_for_an_approved_batch_the_gate_marked_and_dispatch_waits_for_it(self):
        top = {n["id"]: n for n in self.doc()["nodes"]}
        order = [n["id"] for n in self.doc()["nodes"]]
        self.assertLess(order.index("approve"), order.index("queue"))
        self.assertLess(order.index("queue"), order.index("vm-start"))
        self.assertLess(order.index("vm-start"), order.index("dispatch"))
        # vm-start runs under the bench lock the queue took; a failed queue or vm-start stops dispatch.
        self.assertEqual(top["vm-start"]["depends_on"], ["approve", "plan-result", "queue"])
        # The route is a gate output (the decision, and vm_start from the checked plan), never an agent's.
        self.assertEqual(top["vm-start"]["when"],
                         "$approve.output.decision == 'approve' && $plan-result.output.vm_start == true")
        self.assertIn("vm_start", top["plan-result"]["output_format"]["required"])
        self.assertEqual(top["vm-start"]["with"], {"decision": "$approve.output"})
        # approve stays: a rejection skips queue and vm-start, and dispatch must still run to record it.
        self.assertEqual(top["dispatch"]["depends_on"], ["approve", "queue", "vm-start"])
        self.assertEqual(top["dispatch"]["trigger_rule"], "none_failed_min_one_success")
        self.assertEqual(top["vm-start"]["output_format"]["required"],
                         ["agent", "vm_started", "agent_started", "run_level", "logon_type", "seconds"])

    def test_finish_follows_every_node_that_can_hold_the_lock_or_a_job(self):
        top = {n["id"]: n for n in self.doc()["nodes"]}
        self.assertEqual(top["finish"]["trigger_rule"], "all_done")
        self.assertLessEqual({"plan-result", "approve", "queue", "vm-start", "dispatch", "vm-wait", "collect", "analyse"},
                             set(top["finish"]["depends_on"]))
        self.assertEqual(top["result"]["depends_on"], ["finish"])
        self.assertEqual(top["stopped"]["when"], "$result.output.ok != true")
        self.assertEqual(top["dispatch"]["with"], {"decision": "$approve.output"})
        self.assertEqual(top["approve"]["wait"]["form"], "approval")

    def test_the_manifest_names_the_bench_entrypoint(self):
        manifest = json.loads((ROOT / "archon-plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["entrypoints"]["rcf-bench"], "rcf-bench/rcf-bench.yaml")


class AnalyzeWorkflowTests(unittest.TestCase):
    """rcf-analyze (docs/analyze.md): agents with project settings only and no network, the MCP server on the static
    lane alone, denials on every resume, the gates' bounds tied to the workflow, the owner's answer as the loop body's
    only wait, and finish after every node."""
    @staticmethod
    def doc():
        return load(ROOT / "rcf-analyze" / "rcf-analyze.yaml")

    @staticmethod
    def gates():
        sys.path.insert(0, str(ROOT / ".shared"))
        import analyze_gates
        return analyze_gates

    def test_agents_have_project_settings_no_network_and_only_the_static_lane_has_mcp(self):
        doc = self.doc()
        agents = {n["id"]: n for n in nodes(doc["nodes"]) if "command" in n or "prompt" in n}
        lenses = ["review-" + lens for lens in self.gates().analyze.LENSES]
        verifiers = ["review-verify-" + str(n) for n in range(1, self.gates().VERIFIERS + 1)]
        self.assertEqual(sorted(agents), sorted(["compare", "experiment", "result-write", "static", "survey", "ui",
                                                 "review-route", *lenses, *verifiers]))
        # The ui lane returns what ui_workflow.merge_proposals reads.
        import ui_workflow
        item = agents["ui"]["output_format"]["properties"]["observations"]["items"]
        self.assertEqual(set(item["required"]), ui_workflow.PROPOSAL_KEYS)
        self.assertEqual(tuple(item["properties"]["evidence"]["items"]["properties"]["root"]["enum"]), ui_workflow.ROOTS)
        self.assertEqual(tuple(item["properties"]["gap_kind"]["enum"]), ("", *self.gates().analyze.OBSERVATION_KINDS))
        self.assertEqual(tuple(item["properties"]["evidence_type"]["enum"]), ("", *ui_workflow.EVIDENCE_TYPES))
        for node in agents.values():
            self.assertEqual(node.get("settingSources"), ["project"], node["id"])
            if node["id"] == "result-write":
                self.assertEqual(node.get("allowed_tools"), ["Read", "Grep", "Glob", "Write", "Edit"])
                self.assertEqual({k: v["script"] for k, v in node["tools"].items()}, {"run_check": "run-check"})
            else:
                self.assertEqual(node.get("allowed_tools"), ["Read", "Grep", "Glob"], node["id"])
                self.assertIs(node.get("mutates_checkout"), False, node["id"])
        self.assertEqual([n["id"] for n in nodes(doc["nodes"]) if "mcp" in n], ["static"])
        self.assertEqual([n["id"] for n in nodes(doc["nodes"]) if "tools" in n], ["result-write"])
        self.assertEqual(agents["static"]["mcp"]["path"], self.gates().MCP_FILE)
        self.assertEqual(doc["sandbox"]["network"]["allowedDomains"], [])
        self.assertFalse(doc["sandbox"]["allowUnsandboxedCommands"])
        for path in ("/dev/cu.*", "/dev/tty.*", "~/.archon/factory/signing", "~/.ssh"):
            self.assertIn(path, doc["sandbox"]["filesystem"]["denyRead"])
        rcf = NodeTimeoutTests.rcf()
        self.assertEqual(rcf.unprojected_agent_nodes((ROOT / "rcf-analyze" / "rcf-analyze.yaml").read_text(encoding="utf-8")), [])

    def test_the_denials_run_after_a_ready_preflight_and_again_on_every_resume(self):
        top = {n["id"]: n for n in self.doc()["nodes"]}
        self.assertEqual([i for i, n in top.items() if n.get("always_run")], ["denials"])
        self.assertEqual(top["denials"]["depends_on"], ["preflight"])
        self.assertEqual(top["denials"]["when"], "$preflight.output.ready == true")
        self.assertEqual(top["intake"]["depends_on"], ["denials", "request"])  # the question kind names its folders
        self.assertEqual(top["request"]["depends_on"], ["denials"])
        self.assertEqual(top["survey"]["depends_on"], ["intake", "request"])

    def test_the_loops_run_only_with_the_lock_of_the_survey_scope(self):
        top = {n["id"]: n for n in self.doc()["nodes"]}
        self.assertEqual(top["lock"]["depends_on"], ["survey"])
        self.assertEqual((top["loops"]["depends_on"], top["loops"]["when"]), (["lock"], "$lock.output.ready == true"))
        self.assertIn("lock", top["finish"]["depends_on"])

    def test_bounds_match_the_gates(self):
        gates = self.gates()
        by_id = {n["id"]: n for n in nodes(self.doc()["nodes"])}
        self.assertEqual(by_id["loops"]["loop_group"]["max_iterations"], gates.LOOPS_MAX)
        self.assertEqual(by_id["planning"]["loop_group"]["max_iterations"], gates.PLAN_ROUNDS)
        self.assertEqual(by_id["vm-wait"]["loop_group"]["max_iterations"], gates.VM_WAIT_ITERATIONS)
        self.assertEqual(by_id["review"]["loop_group"]["max_iterations"], gates.RESULT_ITERATIONS)
        # A rework is offered only for codes of a REFUSED result, and the result gate may answer REWORK.
        self.assertLessEqual(set(gates.FIXABLE_CODES), set(gates.REFUSED_CODES))
        self.assertIn("REWORK", by_id["result-check"]["output_format"]["properties"]["status"]["enum"])
        for node, seconds in gates.NODE_TIMEOUT_SECONDS.items():
            self.assertEqual(by_id[node]["timeout"], seconds * 1000, node)
        # The result agent's tool runs one check, so it allows what result-check allows for all of them.
        self.assertEqual(by_id["result-write"]["tools"]["run_check"]["timeout"],
                         gates.NODE_TIMEOUT_SECONDS["result-check"] * 1000)
        # run_check reports result-check's test-rule codes, each one a code of a REFUSED result.
        schema = by_id["result-write"]["tools"]["run_check"]["output_schema"]
        self.assertEqual(tuple(schema["properties"]["test_rules"]["items"]["enum"]), gates.TEST_RULE_CODES)
        self.assertIn("test_rules", schema["required"])
        self.assertLessEqual(set(gates.TEST_RULE_CODES), set(gates.REFUSED_CODES))
        self.assertEqual(sorted("analyze_" + n.replace("-", "_") for n in
                                [p.stem for p in (ROOT / "rcf-analyze" / "scripts").glob("*.ts") if p.stem not in ("issue-comment", "issue-failed")]), sorted(gates.ACTIONS))

    def test_the_owners_answer_ends_the_loop_body_and_the_next_loop_reads_it(self):
        gates = self.gates()
        doc = self.doc()
        loops = {n["id"]: n for n in doc["nodes"]}["loops"]
        body = loops["loop_group"]["nodes"]
        waits = [n["id"] for n in nodes(doc["nodes"]) if "wait" in n]
        self.assertEqual(waits, ["approve", "review-owner"])
        # Each wait ends the body of its loop group, as its only sink; the next iteration reads the answer.
        for group, wait in (("loops", "approve"), ("review", "review-owner")):
            members = {n["id"]: n for n in doc["nodes"]}[group]["loop_group"]["nodes"]
            self.assertEqual(members[-1]["id"], wait)
            self.assertEqual(members[-1]["wait"]["form"], "approval")
            used = {d for n in members for d in n.get("depends_on") or []}
            self.assertEqual([n["id"] for n in members if n["id"] not in used], [wait])
        self.assertIn(gates.APPROVE_NODE, list(step_ids(doc["nodes"])))
        by_id = {n["id"]: n for n in body}
        for node in ("vm-start", "dispatch"):
            self.assertEqual(by_id[node]["with"], {"decision": "$LOOP_PREV.approve.output"}, node)
        self.assertEqual(by_id["loop-start"]["with"], {"decision": "$LOOP_PREV.approve.output", "survey": "$survey.output"})
        self.assertEqual(by_id["plan-result"]["trigger_rule"], "all_done")
        self.assertIn("continue", by_id["plan-result"]["output_format"]["required"])
        self.assertIn("$plan-result.output.continue", loops["loop_group"]["until_bash"])
        self.assertEqual(by_id["session-end"]["trigger_rule"], "all_done")
        # the gate names a failed lane by these node ids
        lanes = tuple(n["id"] for n in body if str(n.get("when", "")).startswith("$session-end.output.analyse == true"))
        self.assertEqual(lanes, gates.LANES)
        # The question kind picks the lanes: the ui lane, or the protocol lanes.
        for lane in lanes:
            kind = "== 'ui-workflow'" if lane not in gates.PROTOCOL_LANES else "!= 'ui-workflow'"
            self.assertEqual(by_id[lane]["when"], "$session-end.output.analyse == true && $loop-start.output.kind " + kind)
        self.assertEqual((by_id["verify"]["depends_on"], by_id["verify"]["trigger_rule"]),
                         (list(gates.LANES), "none_failed_min_one_success"))
        self.assertEqual({k: v["from"] for k, v in by_id["verify"]["with"].items()},
                         {lane: "$" + lane + ".output" for lane in gates.LANES})

    def test_finish_follows_every_node_and_the_result_decides(self):
        top = {n["id"]: n for n in self.doc()["nodes"]}
        self.assertEqual(top["finish"]["trigger_rule"], "all_done")
        self.assertEqual(set(top["finish"]["depends_on"]), set(top) - {"finish", "publish", "ready", "result", "stopped", "issue-end", "issue-failed"})
        # publish reads the run state after finish, also after a failure; the result reads what publish recorded.
        self.assertEqual((top["publish"]["depends_on"], top["publish"]["trigger_rule"]), (["finish"], "all_done"))
        self.assertNotIn("when", top["publish"])
        # ready runs only for a PR that publish opened with publication_ready; the result waits for it.
        self.assertEqual((top["ready"]["depends_on"], top["ready"]["when"]), (["publish"], "$publish.output.ready_due == true"))
        self.assertEqual(top["result"]["depends_on"], ["finish", "publish", "ready"])
        self.assertEqual(top["publish"]["output_format"]["properties"]["status"]["enum"],
                         ["KEPT_LOCAL", "SKIPPED", "PR_OPEN", "NOT_PUBLISHED"])
        self.assertEqual(top["stopped"]["when"], "$result.output.ok != true")
        # Every result runs through the review group; a ui-workflow result runs it without a write.
        self.assertEqual(top["review"]["when"], "$settle.output.write == true")
        self.assertEqual(top["finish"]["depends_on"][-1], "review")

    def test_the_review_gates_pick_the_lenses_and_the_result_gate_reads_the_owners_answer(self):
        gates = self.gates()
        analyze = gates.analyze
        doc = self.doc()
        top = {n["id"]: n for n in doc["nodes"]}
        body = {n["id"]: n for n in top["review"]["loop_group"]["nodes"]}
        self.assertEqual({n["id"].split("-")[0] for n in body.values()}, {"review", "result"})
        # review-start routes each iteration from the run state: the group ends when it says done, and every node of
        # a write round runs only when it says write.
        self.assertIn("$review-start.output.done", top["review"]["loop_group"]["until_bash"])
        for node in ("result-write", "review-lenses", "review-findings", "review-gate"):
            self.assertEqual(body[node]["when"], "$review-start.output.write == true", node)
        self.assertEqual((body["review-end"]["depends_on"], body["review-end"]["when"], body["review-end"]["trigger_rule"]),
                         (["review-start", "review-gate"], "$review-start.output.done != true",
                          "none_failed_min_one_success"))
        for lens in analyze.LENSES:
            node = body["review-" + lens]
            self.assertEqual(node["when"], "$review-lenses.output." + lens + " == true")
            schema = node["output_format"]["properties"]["findings"]
            self.assertEqual(schema["maxItems"], analyze.FINDINGS_MAX)
            item = schema["items"]
            self.assertEqual(set(item["required"]), analyze.FINDING_KEYS, lens)
            self.assertEqual(tuple(item["properties"]["kind"]["enum"]), analyze.LENS_KINDS[lens])
            self.assertEqual(tuple(item["properties"]["severity"]["enum"]), analyze.SEVERITIES)
            self.assertEqual(item["properties"]["text"]["maxLength"], analyze.FINDING_TEXT_MAX)
        prompt = (ROOT / "rcf-analyze" / "commands" / "review-lens.md").read_text(encoding="utf-8")
        self.assertIn(" and ".join("`" + kind + "`" for kind in analyze.NEEDS_HYPOTHESIS) + " always name one", prompt)
        for lens in analyze.LENSES:
            self.assertEqual(body["review-" + lens]["with"], {"lens": lens})
            self.assertIn("### Lens `" + lens + "`", prompt)
        for n in range(1, gates.VERIFIERS + 1):
            self.assertEqual(body["review-verify-" + str(n)]["when"], "$review-findings.output.verify == true")
            self.assertEqual(body["review-verify-" + str(n)]["output_format"]["properties"]["votes"]["maxItems"],
                             analyze.FINDINGS_MAX * len(analyze.LENSES))
        for node in ("review-lenses", "review-findings", "review-gate"):
            self.assertEqual(body[node]["trigger_rule"], "all_done", node)
        # The gates read these inputs by name, and a dry run does not check them.
        inputs = lambda node: {name: value["from"] for name, value in body[node]["with"].items()}  # noqa: E731
        self.assertEqual(inputs("review-lenses"), {"route": "$review-route.output"})
        self.assertEqual(inputs("review-findings"), {lens: "$review-" + lens + ".output" for lens in analyze.LENSES})
        self.assertEqual(inputs("review-gate"), {"votes" + str(n): "$review-verify-" + str(n) + ".output"
                                                 for n in range(1, gates.VERIFIERS + 1)})
        self.assertEqual(body["review-owner"]["wait"]["form"], "approval")
        self.assertEqual(body["review-owner"]["when"], "$review-end.output.ask == true")
        self.assertEqual((body["result-check"]["depends_on"], body["result-check"]["when"]),
                         (["review-end"], "$review-end.output.check == true"))
        # The owner's answer ends an iteration; the result gate reads it in the next one.
        self.assertEqual(body["result-check"]["with"], {"decision": "$LOOP_PREV.review-owner.output"})
        self.assertEqual(gates.REVIEW_TAIL, tuple("review." + n for n in ("review-end", "review-ask", "review-owner",
                                                                          "result-check")))
        self.assertEqual([n["id"] for n in top["review"]["loop_group"]["nodes"]][-4:],
                         ["review-end", "review-ask", "result-check", "review-owner"])

    def test_the_lanes_get_the_grading_and_the_scope_and_the_static_lane_returns_a_location(self):
        """issue #222: the static lane's C and E need a location (verify refuses one without), the survey names the
        files the question applies to, and the gate hands the policy's grading and the checked scope to both lanes."""
        by_id = {n["id"]: n for n in nodes(self.doc()["nodes"])}
        item = lambda node: by_id[node]["output_format"]["properties"]["hypotheses"]["items"]  # noqa: E731
        self.assertIn("location", item("static")["required"])
        self.assertIn("location", item("compare")["properties"])
        self.assertNotIn("location", item("compare")["required"])
        self.assertEqual(item("static")["properties"]["location"]["maxLength"], self.gates().analyze.LOCATION_MAX)
        self.assertLessEqual({"scope", "scope_note"}, set(by_id["survey"]["output_format"]["required"]))
        self.assertLessEqual({"grading", "scope", "scope_files"}, set(by_id["loop-start"]["output_format"]["required"]))
        for lane in ("static", "compare"):
            text = (ROOT / "rcf-analyze" / "commands" / (lane + ".md")).read_text(encoding="utf-8")
            self.assertIn("$loop-start.output.grading", text, lane)
            self.assertIn("$loop-start.output.scope", text, lane)
        analyze = self.gates().analyze
        self.assertIn("subjects", by_id["survey"]["output_format"]["required"])
        self.assertIn("subjects", by_id["loop-start"]["output_format"]["required"])
        self.assertEqual(by_id["survey"]["output_format"]["properties"]["subjects"]["maxItems"], analyze.SUBJECTS_MAX)
        for lane in ("static", "compare"):
            text = (ROOT / "rcf-analyze" / "commands" / (lane + ".md")).read_text(encoding="utf-8")
            self.assertIn("$loop-start.output.subjects", text, lane)
            # The prompt explains each kind of observation, so it names them itself: the same set as the gate's.
            explained = text.split("`kind` is ", 1)[1].split("\n", 1)[0]
            self.assertEqual(set(re.findall(r"`(\w+)` \(", explained)), set(analyze.OBSERVATION_KINDS), lane)
            self.assertIn("notes", by_id[lane]["output_format"]["required"])
            self.assertEqual(by_id[lane]["output_format"]["properties"]["notes"]["maxItems"], analyze.NOTES_MAX)
            observation = item(lane)["properties"]["observation"]["properties"]
            self.assertNotIn("observation", item(lane)["required"])
            self.assertEqual(observation["text"]["maxLength"], analyze.OBSERVATION_MAX)
            self.assertEqual(tuple(observation["kind"]["enum"]), analyze.OBSERVATION_KINDS)
            self.assertEqual(set(item(lane)["properties"]["observation"]["required"]), {"kind", "text"}, lane)
            note = by_id[lane]["output_format"]["properties"]["notes"]["items"]
            self.assertEqual(set(note["required"]), analyze.NOTE_KEYS, lane)
            self.assertEqual((note["properties"]["subject"]["maxLength"], note["properties"]["text"]["maxLength"]),
                             (analyze.SUBJECT_MAX, analyze.NOTE_MAX), lane)
        self.assertEqual(by_id["survey"]["output_format"]["properties"]["subjects"]["items"]["maxLength"],
                         analyze.SUBJECT_MAX)
        writer = (ROOT / "rcf-analyze" / "commands" / "result-write.md").read_text(encoding="utf-8")
        for words in ("$settle.output.notes_path", "$settle.output.notes_new", "`[C]`", "`[E]`", "synthetic bytes"):
            self.assertIn(words, writer)

    def test_the_manifest_names_the_analyze_entrypoint(self):
        manifest = json.loads((ROOT / "archon-plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["entrypoints"]["rcf-analyze"], "rcf-analyze/rcf-analyze.yaml")


class CiOrderTests(unittest.TestCase):
    """A dry run does not simulate the order of nodes. The ci gate marks a PR ready, so it must follow publish and run
    only when publish says a PR to the target branch is due (issue #203); nothing may mark a PR ready before it."""
    def test_ci_follows_publish_and_runs_only_when_a_check_is_due(self):
        top = {n["id"]: n for n in load(ROOT / "rcf-deliver" / "rcf-deliver.yaml")["nodes"]}
        self.assertEqual(top["ci"]["depends_on"], ["publish"])
        self.assertEqual(top["ci"]["when"], "$publish.output.ci_due == true")
        self.assertIn("ci_due", top["publish"]["output_format"]["required"])

    def test_the_ci_node_is_on_the_publication_card_only(self):
        doc = load(ROOT / "rcf-deliver" / "rcf-deliver.yaml")
        cards = [c for phase in doc["display"]["phases"] for c in phase["cards"] if "ci" in c["covers"]]
        self.assertEqual([c["title"] for c in cards], ["Publish"])


class NodeTimeoutTests(unittest.TestCase):
    """rcf.py validates a policy's check timeouts against the timeouts of the gate nodes. It cannot read the
    workflow file, so it holds the numbers; this test ties them to the workflow that holds each node."""
    @staticmethod
    def rcf():
        import importlib.util
        import sys
        sys.path.insert(0, str(ROOT / ".shared"))
        spec = importlib.util.spec_from_file_location("rcf", ROOT / ".shared" / "rcf.py")
        rcf = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(rcf)
        return rcf

    @staticmethod
    def timeouts(*names):
        found = {}
        for name in names:
            for node in nodes(load(workflow_file(name))["nodes"]):
                if "timeout" in node:
                    found.setdefault(node["id"], []).append(node["timeout"])
        return found

    def test_gate_node_timeouts_match_the_workflow(self):
        rcf = self.rcf()
        by_id = self.timeouts("rcf-deliver", "rcf-oracle")
        self.assertEqual(set(rcf.NODE_TIMEOUT_SECONDS), {"checkpoint", "qa-prepare", "qa-run", "radio", "ci", "locate"})
        for node, seconds in rcf.NODE_TIMEOUT_SECONDS.items():
            self.assertEqual(by_id.get(node), [seconds * 1000], node)  # one node of that id; milliseconds
            self.assertGreater(seconds, rcf.GATE_MARGIN_SECONDS)

    def test_the_refresh_node_outlasts_one_pr_and_matches_its_label(self):
        """A PR whose checks never fit the node would be deferred forever."""
        sys.path.insert(0, str(ROOT / ".shared"))
        import analyze_gates
        import refresh
        self.assertEqual(self.timeouts("rcf-refresh"), {"refresh": [refresh.NODE_TIMEOUT_SECONDS["refresh"] * 1000]})
        longest = max(analyze_gates.NODE_TIMEOUT_SECONDS["verify"], refresh.rcf.NODE_TIMEOUT_SECONDS["checkpoint"]) \
            - refresh.rcf.GATE_MARGIN_SECONDS
        self.assertGreaterEqual(refresh.NODE_TIMEOUT_SECONDS["refresh"],
                                longest + refresh.REFRESH_PR_SECONDS + refresh.rcf.GATE_MARGIN_SECONDS)
        label = next(x for x in json.loads((ROOT / "tools" / "labels.json").read_text(encoding="utf-8"))
                     if x["name"] == refresh.rcf.CONFLICT_LABEL)
        self.assertEqual((label["color"], label["description"]), (refresh.LABEL_COLOR, refresh.LABEL_DESCRIPTION))

    def test_locate_timeout_covers_the_clone_limits(self):
        rcf = self.rcf()
        needed = rcf.ORACLE_CLONE_WAIT + rcf.ORACLE_CLONE_SECONDS + rcf.ORACLE_FETCH_SECONDS + rcf.GATE_MARGIN_SECONDS
        self.assertGreaterEqual(rcf.NODE_TIMEOUT_SECONDS["locate"], needed)


def skill_problems(node, pack):
    """Why a node's `skills:` entries are not what the pack allows: each entry names the pack's skill as optional
    ({name, optional: true}), and the pack ships it. A required skill that cannot load refuses the whole run."""
    sys.path.insert(0, str(ROOT / ".shared"))
    import rcf
    problems = []
    for entry in node.get("skills") or []:
        if not isinstance(entry, dict) or set(entry) != {"name", "optional"} or entry["optional"] is not True:
            problems.append(node["id"] + ": the entry is not {name, optional: true}: " + repr(entry))
        elif entry["name"] != rcf.AGENT_SKILL or not (pack / ".shared" / "skills" / entry["name"] / "SKILL.md").is_file():
            problems.append(node["id"] + ": names a skill the pack does not ship: " + entry["name"])
    return problems


class SkillTests(unittest.TestCase):
    """The pack ships one skill, plain-technical-english, in .shared/skills. Nodes that write prose for people name it
    as optional; the denials gate places it in the checkout's .claude/skills, where these nodes find it."""
    PROSE_NODES = {("rcf-deliver", "specification"), ("rcf-deliver", "implement"), ("rcf-deliver", "implement-opus"),
                   ("rcf-analyze", "result-write"), ("rcf-bench", "analyse")}

    def test_every_skill_entry_is_optional_and_shipped(self):
        for workflow in workflows():
            pack = REFRESH_PACK if REFRESH_PACK in workflow.parents else ROOT
            for node in nodes(load(workflow)["nodes"]):
                self.assertEqual(skill_problems(node, pack), [], workflow.name)

    def test_a_required_or_unknown_skill_entry_is_found(self):
        for entry in ("plain-technical-english", {"name": "plain-technical-english", "optional": False},
                      {"name": "plain-technical-english"}, {"name": "invented-skill", "optional": True}):
            self.assertEqual(len(skill_problems({"id": "n", "skills": [entry]}, ROOT)), 1, repr(entry))
        self.assertEqual(len(skill_problems({"id": "n", "skills": [{"name": "plain-technical-english",
                                                                     "optional": True}]}, REFRESH_PACK / "none")), 1)

    def test_the_prose_nodes_name_the_skill(self):
        named = set()
        for workflow in workflows():
            doc = load(workflow)
            for node in nodes(doc["nodes"]):
                if "skills" in node:
                    named.add((workflow.stem, node["id"]))
                    self.assertEqual(node.get("settingSources"), ["project"], node["id"])
                    self.assertIn("denials", [n["id"] for n in nodes(doc["nodes"])], workflow.stem)
        self.assertEqual(named, self.PROSE_NODES)

    def test_the_pack_ships_one_skill(self):
        sys.path.insert(0, str(ROOT / ".shared"))
        import rcf
        folder = ROOT / ".shared" / "skills"
        self.assertEqual(sorted(p.name for p in folder.iterdir()), [rcf.AGENT_SKILL])
        self.assertIn("\nname: " + rcf.AGENT_SKILL + "\n", (folder / rcf.AGENT_SKILL / "SKILL.md").read_text(encoding="utf-8"))


OPENSPEC_GUARD = "has `openspec/` at its root"
OPENSPEC_QUOTES = {"rcf-deliver/commands/implement.md": [2], "rcf-deliver/commands/qa.md": [1, 2, 3], "rcf-deliver/commands/review-lens.md": [1, 2, 3],
                   "rcf-deliver/commands/review-verify.md": [1, 2, 3], "rcf-deliver/commands/review-route.md": [3],
                   "rcf-triage/commands/classify.md": [4]}


def openspec_rules():
    """The four numbered rules of the OpenSpec rules section of docs/profiles.md, the one owner of their wording."""
    text = (ROOT / "docs" / "profiles.md").read_text(encoding="utf-8")
    section = text.split("\n## OpenSpec rules\n", 1)[1].split("\n## ", 1)[0]
    return {int(m.group(1)): m.group(2) for m in re.finditer(r"^(\d+)\. (\*\*.+)$", section, re.M)}


def missing_openspec_quotes(text, numbers, rules):
    """The rule numbers whose text, word for word, or the openspec/ guard phrase (as 0) the prompt lacks."""
    missing = [n for n in numbers if rules[n] not in text]
    return ([0] if OPENSPEC_GUARD not in text else []) + missing


class OpenSpecRuleTests(unittest.TestCase):
    """docs/profiles.md owns the OpenSpec rules. The service and pack policies cite it; each rcf prompt quotes, word
    for word and behind the openspec/ guard, only the rules its role applies."""
    def test_the_section_holds_four_rules(self):
        self.assertEqual(sorted(openspec_rules()), [1, 2, 3, 4])

    def test_each_prompt_quotes_its_rules_word_for_word(self):
        rules = openspec_rules()
        for path, numbers in OPENSPEC_QUOTES.items():
            self.assertEqual(missing_openspec_quotes((ROOT / path).read_text(encoding="utf-8"), numbers, rules), [],
                             path)

    def test_a_changed_or_unguarded_quote_is_found(self):
        rules = openspec_rules()
        text = "When the checkout " + OPENSPEC_GUARD + ": " + " ".join(rules[n] for n in (1, 2, 3))
        self.assertEqual(missing_openspec_quotes(text, [1, 2, 3], rules), [])
        self.assertEqual(missing_openspec_quotes(text.replace("no longer holds", "fails"), [1, 2, 3], rules), [1])
        self.assertEqual(missing_openspec_quotes(text.replace(OPENSPEC_GUARD, "has openspec"), [1, 2, 3], rules), [0])

    def test_no_other_prompt_quotes_a_rule(self):
        rules = openspec_rules()
        for path in sorted(ROOT.glob("*/commands/*.md")) + sorted(REFRESH_PACK.glob("*/commands/*.md")):
            quoted = [n for n, rule in rules.items() if rule in path.read_text(encoding="utf-8")]
            self.assertEqual(quoted, OPENSPEC_QUOTES.get(path.relative_to(ROOT).as_posix(), []), path)

    def test_service_and_pack_policies_cite_the_section_and_do_not_restate_it(self):
        rules = openspec_rules()
        for kind in ("service", "pack"):
            for stage in ("triage", "build", "tests", "review"):
                text = (ROOT / "profiles" / kind / "factory" / "policy" / (stage + ".md")).read_text(encoding="utf-8")
                self.assertIn("*OpenSpec rules* in `docs/profiles.md`", text, (kind, stage))
                self.assertFalse([n for n, rule in rules.items() if rule.split(".** ", 1)[1] in text], (kind, stage))


class LayoutTests(unittest.TestCase):
    """A folder with exactly one direct YAML file is a workflow, so fixtures live in fixtures/ and nowhere else."""
    def test_each_workflow_has_dry_run_fixtures_in_its_fixtures_folder(self):
        for workflow in workflows():
            folder = workflow.parent
            self.assertEqual([p.name for p in folder.glob("*.y*ml")], [folder.name + ".yaml"])
            fixtures = sorted((folder / "fixtures").glob("*"))
            self.assertTrue(fixtures, folder.name + " has no dry-run fixture")
            for fixture in fixtures:
                self.assertTrue(fixture.name.endswith(".stubs.yaml"), fixture.name)
                self.assertRegex(fixture.read_text(encoding="utf-8"), r"(?m)^fixture:$", fixture.name)

    def test_no_yaml_outside_the_workflow_folders(self):
        for folder in ("tests", "docs", "tools", ".shared", "profiles", "packs/radio-cps-refresh/.shared",
                       "packs/radio-cps-refresh/profiles"):
            self.assertEqual([str(p) for p in (ROOT / folder).rglob("*.y*ml")], [], folder)

    def test_the_refresh_pack_holds_its_own_copy_of_shared(self):
        """A pack is installed and frozen alone, so it cannot reach ../.shared; plugin install refuses symlinks. This
        covers the skill in .shared/skills too."""
        def files(folder):
            return {p.relative_to(folder): p.read_bytes() for p in sorted(folder.rglob("*"))
                    if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"
                    and p.relative_to(folder) != Path("metric-views.json")}  # each pack keeps its own cards
        self.assertEqual(files(REFRESH_PACK / ".shared"), files(ROOT / ".shared"),
                         "run: rsync -a --delete --exclude __pycache__ --exclude '*.pyc' --exclude /metric-views.json .shared/ packs/radio-cps-refresh/.shared/")

    def test_the_refresh_pack_holds_its_own_copy_of_the_profiles(self):
        def files(folder):
            return {p.relative_to(folder): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}
        self.assertEqual(files(REFRESH_PACK / "profiles"), files(ROOT / "profiles"),
                         "run: rsync -a --delete profiles/ packs/radio-cps-refresh/profiles/")

    def test_no_pack_file_is_a_symlink(self):
        self.assertEqual([str(p) for p in (ROOT / "packs").rglob("*") if p.is_symlink()], [])

    def test_the_two_manifests_split_the_entrypoints(self):
        """A pack binding names only its own pack's entrypoints, so rcf-refresh and its bindings live in their own pack."""
        root = json.loads((ROOT / "archon-plugin.json").read_text(encoding="utf-8"))
        refresh = json.loads((REFRESH_PACK / "archon-plugin.json").read_text(encoding="utf-8"))
        self.assertNotIn("rcf-refresh", root["entrypoints"])
        self.assertEqual(refresh["entrypoints"], {"rcf-refresh": "rcf-refresh/rcf-refresh.yaml"})
        self.assertEqual(root["compatibility"], refresh["compatibility"])

    def test_the_manifest_and_preflight_accept_the_same_archon_line(self):
        """Both manifests pin the 0.21 line, and preflight accepts exactly that line (rcf.ARCHON_LINE)."""
        sys.path.insert(0, str(ROOT / ".shared"))
        import rcf
        line = rcf.ARCHON_LINE
        major, minor = (int(x) for x in line.split("."))
        for pack in (ROOT, REFRESH_PACK):
            manifest = json.loads((pack / "archon-plugin.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["compatibility"]["archon"], ">=" + line + ".0 <" + str(major) + "." + str(minor + 1) + ".0")
        self.assertTrue(rcf.archon_supported("Archon CLI v" + line + ".0"))
        self.assertFalse(rcf.archon_supported("Archon CLI v" + str(major) + "." + str(minor + 1) + ".0"))

    def test_no_pack_code_or_doc_names_a_cli_form_or_route_that_archon_removed(self):
        """Archon 0.20 removed `workflow approve|reject|respond|title|merged|rule`, `archon complete`, `hold lift` and the
        /api/workflows/ run routes, and takes `resume|abandon|cancel --run <id>` instead of a positional run id.
        Archon 0.21 reads no sources file, so `--sources` and the unserved bindings of `trigger check` are gone."""
        removed = re.compile(r"workflow (approve|reject|respond|title|merged|rule)\b|archon complete\b|hold lift\b"
                             r"|/api/workflows/|workflow (resume|abandon|cancel) (?!--)[A-Za-z0-9<{$\"]"
                             r"|--sources\b|unservedBindings")
        found = []
        for path in [*(ROOT / ".shared").glob("*.py"), *(ROOT / "tools").glob("*.py"), *(ROOT / "docs").glob("*.md"),
                     ROOT / "README.md", *(ROOT / ".shared").glob("*.ts")]:
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if removed.search(line):
                    found.append(path.relative_to(ROOT).as_posix() + ":" + str(number))
        self.assertEqual(found, [])

    def test_the_manifest_names_a_document_the_pack_holds(self):
        """Archon refuses to install a pack whose manifest names a document it does not hold."""
        for pack in (ROOT, REFRESH_PACK):
            document = json.loads((pack / "archon-plugin.json").read_text(encoding="utf-8"))["document"]
            self.assertTrue(document.endswith(".md") and not document.startswith(("/", "..")), document)
            self.assertTrue((pack / document).is_file(), document)
            self.assertEqual(document, "how-it-works.md")  # Archon reads the map from the named document


def flow_stages(pack):
    """The stages of a pack's flow: the workflows its bindings start, and both ends of every run-ended arrow. This is
    what `archon pack graph <pack> --json` lists as `.stages[]` with `inFlow` true (Archon 0.19). A step inside a
    workflow is not a stage; rcf-oracle is started only as a child run, so it is not one."""
    # Read by pattern: the bindings use flow mappings, which parse_yaml refuses. Only a binding's `workflow:` and a
    # run-ended arrow's `workflow:` start with this key.
    text = (pack / ".pack" / "pack.yaml").read_text(encoding="utf-8")
    return set(re.findall(r"(?m)^ +workflow: (\S+)$", text))


def front_matter(path):
    text = Path(path).read_text(encoding="utf-8")
    match = re.match(r"---\n(.*?\n)---\n", text, re.S)
    return parse_yaml(match.group(1)) if match else None


WORD_NAME = re.compile(r"[a-z][A-Za-z0-9_-]*")
KIND_SLUG = re.compile(r"[a-z][a-z0-9-]*")
CARD_SHAPES = ("count", "ratio", "cost_per", "score")


def map_problems(map_, stages):
    """What Archon reports about a pack's map: a stage in no group or in two, a group stage outside the flow, a bad exit."""
    problems, seen = [], {}
    for group in map_["groups"]:
        for stage in group["stages"]:
            if stage not in stages:
                problems.append(stage + " is not a stage of the flow")
            if stage in seen:
                problems.append(stage + " is in two groups")
            seen[stage] = group["name"]
    problems += [stage + " is in no group" for stage in sorted(stages - set(seen))]
    if "exit" in map_ and map_["exit"] not in stages:
        problems.append("the exit is not a stage")
    for group in map_["groups"]:
        if not 1 <= len(group.get("blurb", "x")) <= 160 or not KIND_SLUG.fullmatch(group.get("kind", "x")):
            problems.append("group " + group["name"] + " breaks the schema")
    for name, word in (map_.get("words") or {}).items():
        if not WORD_NAME.fullmatch(name) or not 1 <= len(word) <= 80:
            problems.append("word " + name + " breaks the schema")
    return problems


def card_metrics(card):
    names = [card.get(k) for k in ("metric", "numerator", "denominator", "cost_of")]
    names += [b["metric"] for b in card.get("breakdown", [])]
    names += [card["calibration"]["metric"]] if isinstance(card.get("calibration"), dict) else []
    return [n for n in names if n]


def view_problems(views, recorded, pack_workflows):
    """A card on a metric that no gate of this pack records stays empty for ever."""
    problems = []
    if not 1 <= len(views["cards"]) <= 6:
        problems.append("a pack has one to six cards")
    for card in views["cards"]:
        if card["shape"] not in CARD_SHAPES or len(card["title"]) > 80 or len(card.get("breakdown", [])) > 4:
            problems.append("card " + card["title"] + " breaks the schema")
        if card["shape"] == "score" and card.get("statistic") not in ("mean", "median"):
            problems.append("card " + card["title"] + " has no statistic")
        for name in card_metrics(card):
            kind, unit, workflows = recorded.get(name, (None, None, ()))
            if kind is None:
                problems.append(name + " is recorded by no gate")
            elif not set(workflows) <= pack_workflows:
                problems.append(name + " is recorded by " + ", ".join(sorted(set(workflows) - pack_workflows))
                                + ", which is not in this pack")
            elif (card["shape"] == "score" and name == card["metric"]) != (kind == "score"):
                problems.append(name + " has the wrong kind for card " + card["title"])
            elif card["shape"] == "score" and name == card["metric"] and unit != card["unit"]:
                problems.append(name + " has another unit than card " + card["title"])
    problems += [name + " is named but recorded by no gate" for name in views.get("names", {}) if name not in recorded]
    return problems


class ConsoleTests(unittest.TestCase):
    """The Console's factory map (how-it-works.md) and metric cards (.shared/metric-views.json) of both packs."""
    PACKS = {ROOT: "rcf-deliver", REFRESH_PACK: "rcf-refresh"}

    def recorded(self):
        sys.path.insert(0, str(ROOT / ".shared"))
        try:
            import rcf
        finally:
            sys.path.remove(str(ROOT / ".shared"))
        return rcf.METRICS

    def entrypoints(self, pack):
        return set(json.loads((pack / "archon-plugin.json").read_text(encoding="utf-8"))["entrypoints"])

    def test_every_stage_is_in_exactly_one_group_and_the_exit_is_a_stage(self):
        for pack in self.PACKS:
            stages = flow_stages(pack)
            self.assertTrue(stages <= self.entrypoints(pack), pack.name)
            map_ = front_matter(pack / "how-it-works.md")
            self.assertEqual(map_problems(map_, stages), [], pack.name)
            self.assertIn("exit", map_)

    def test_the_delivery_flow_leaves_the_child_run_out(self):
        self.assertEqual(flow_stages(ROOT), {"rcf-triage", "rcf-bench", "rcf-analyze", "rcf-deliver", "rcf-item-title"})
        self.assertNotIn("rcf-oracle", flow_stages(ROOT))

    def test_the_check_finds_each_map_problem(self):
        stages = {"a", "b"}
        group = lambda name, *names: {"name": name, "stages": list(names)}
        self.assertEqual(map_problems({"groups": [group("G", "a", "b")], "exit": "b"}, stages), [])
        self.assertEqual(map_problems({"groups": [group("G", "a")]}, stages), ["b is in no group"])
        self.assertEqual(map_problems({"groups": [group("G", "a", "b"), group("H", "b")]}, stages), ["b is in two groups"])
        self.assertEqual(map_problems({"groups": [group("G", "a", "b", "rcf-oracle")]}, stages),
                         ["rcf-oracle is not a stage of the flow"])
        self.assertEqual(map_problems({"groups": [group("G", "a", "b")], "exit": "c"}, stages), ["the exit is not a stage"])
        self.assertEqual(map_problems({"groups": [{**group("G", "a", "b"), "blurb": "x" * 161}]}, stages),
                         ["group G breaks the schema"])

    def test_every_card_names_a_metric_that_a_gate_of_the_pack_records(self):
        recorded = self.recorded()
        for pack in self.PACKS:
            views = json.loads((pack / ".shared" / "metric-views.json").read_text(encoding="utf-8"))
            self.assertEqual(view_problems(views, recorded, self.entrypoints(pack)), [], pack.name)

    def test_the_check_finds_each_card_problem(self):
        recorded = {"m.count": ("count", "runs", ("w",)), "m.score": ("score", "rounds", ("w",)),
                    "m.other": ("count", "x", ("other",)), "m.both": ("count", "runs", ("w", "other"))}
        card = lambda **kw: {"cards": [{"shape": "count", "title": "T", "metric": "m.count", **kw}]}
        self.assertEqual(view_problems(card(), recorded, {"w"}), [])
        self.assertEqual(view_problems(card(metric="m.none"), recorded, {"w"}), ["m.none is recorded by no gate"])
        self.assertEqual(view_problems(card(metric="m.other"), recorded, {"w"}),
                         ["m.other is recorded by other, which is not in this pack"])
        self.assertEqual(view_problems(card(metric="m.both"), recorded, {"w"}),
                         ["m.both is recorded by other, which is not in this pack"])
        self.assertEqual(view_problems(card(shape="score", metric="m.score", unit="runs", statistic="mean"), recorded, {"w"}),
                         ["m.score has another unit than card T"])
        self.assertEqual(view_problems(card(shape="score", metric="m.count", unit="runs", statistic="mean"), recorded, {"w"}),
                         ["m.count has the wrong kind for card T"])
        self.assertEqual(view_problems({"cards": [], "names": {"m.none": "N"}}, recorded, {"w"}),
                         ["a pack has one to six cards", "m.none is named but recorded by no gate"])

    def test_every_recording_node_declares_metrics(self):
        # The nodes that end a run also record rcf.runs with its metric_dimensions.
        run_ends = {("rcf-triage", "route"), ("rcf-deliver", "spec-result"), ("rcf-deliver", "result"),
                    ("rcf-bench", "result"), ("rcf-analyze", "result")}
        recorders = run_ends | {("rcf-deliver", "checkpoint"), ("rcf-deliver", "publish"), ("rcf-analyze", "settle"),
                                ("rcf-refresh", "refresh")}
        for workflow, node_id in recorders:
            node = next(n for n in nodes(load(workflow_file(workflow))["nodes"]) if n["id"] == node_id)
            properties = node["output_format"]["properties"]
            self.assertEqual(properties["metrics"], {"type": "array"}, workflow + " " + node_id)
            if (workflow, node_id) in run_ends:
                self.assertEqual(properties["metric_dimensions"], {"type": "array"}, workflow + " " + node_id)
        recorded = self.recorded()
        self.assertEqual({w for _, _, workflows in recorded.values() for w in workflows}, {w for w, _ in recorders})
        self.assertEqual(set(recorded["rcf.runs"][2]), {w for w, _ in run_ends})


class WaitFormTests(unittest.TestCase):
    """Issue #201: the specification and path reviews declare their decisions."""

    def test_the_two_reviews_offer_approve_and_reject_and_say_what_each_does(self):
        waits = {n["id"]: n["wait"] for path in workflows() for n in nodes(load(path)["nodes"]) if n.get("wait", {}).get("form")}
        for name in ("spec-review", "path-review"):
            wait = waits[name]
            self.assertEqual((wait["form"], [o["id"] for o in wait["options"]]), ("select", ["approve", "reject"]), name)
            self.assertTrue(all(o["label"] and o["does"] for o in wait["options"]), name)


class AskTests(unittest.TestCase):
    """Issues #407 and #408: every ask a person answers shows one gate's ask and nothing else, so the gate builds it
    in the pack's ask format (.shared/ask.py)."""

    def test_every_wait_with_a_form_shows_one_gate_output_alone(self):
        waits = [(path.parent.name, n["id"], n["wait"]) for path in workflows() for n in nodes(load(path)["nodes"])
                 if (n.get("wait") or {}).get("form")]
        self.assertEqual(len(waits), 6)  # spec review, path review, radio session; two batch approvals; review end
        for workflow, node, wait in waits:
            self.assertRegex(wait["attention"], r"^\$[a-z0-9-]+\.output\.[a-z_]+$", workflow + " " + node)
        found = {(w, n): wait["attention"] for w, n, wait in waits}
        self.assertEqual(found[("rcf-deliver", "spec-review")], "$spec-check.output.review")


class SandboxTests(unittest.TestCase):
    """Agents may write the tool caches they build with, never devices, the signing key or the whole home."""
    def test_agent_sandbox(self):
        sandbox = load(ROOT / "rcf-deliver" / "rcf-deliver.yaml")["sandbox"]
        fs = sandbox["filesystem"]
        self.assertTrue(sandbox["enabled"])
        self.assertFalse(sandbox["allowUnsandboxedCommands"])
        for device in ("/dev/cu.*", "/dev/tty.*"):
            self.assertIn(device, fs["denyRead"])
            self.assertIn(device, fs["denyWrite"])
        self.assertIn("~/.archon/factory/signing", fs["denyRead"])
        for cache in ("~/.cache/uv", "~/Library/Caches/pnpm", "~/.cache/pnpm", "~/Library/Caches/ms-playwright", "~/.cache/ms-playwright"):
            self.assertIn(cache, fs["allowWrite"])  # macOS and Linux locations
        self.assertIn("~/.cargo/advisory-dbs", fs["allowWrite"])  # cargo-deny's advisory database
        # Test servers on localhost; outbound traffic stays limited to the listed domains, no wildcard.
        self.assertIs(sandbox["network"]["allowLocalBinding"], True)
        self.assertTrue(all("*" not in d for d in sandbox["network"]["allowedDomains"]))
        for path in fs["allowWrite"]:
            self.assertTrue(path.startswith("~/") and len(path.strip("/")) > 2, path)  # inside home, never home itself
            self.assertNotIn(".archon", path)
            self.assertNotIn("..", path)


if __name__ == "__main__":
    unittest.main()
