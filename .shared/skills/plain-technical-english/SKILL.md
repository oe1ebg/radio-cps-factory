---
name: plain-technical-english
description: Use when you write English text that someone reads - documentation, READMEs, specs, pull request and issue bodies, commit message bodies, release notes, changelog lines, review comments, user-facing strings in code, chat replies and status reports, and text for agents (AGENTS.md, CLAUDE.md, skills, subagent briefs). Cut first (each fact once, no ceremony, size follows the change), then write short, complete, active sentences with one term per thing. Based on ASD-STE100 Simplified Technical English, without its controlled dictionary. For other languages, use its cut and structure steps. Not for code, commands, logs, quotes, or output in a style the user asked for.
---

# Plain Technical English

Readers must understand each sentence the first time they read it, and
they must not read a sentence they do not need. Work in three steps:
**cut, structure, phrase**. When brevity and a phrasing rule disagree,
drop a whole low-value item instead of writing in telegraph style.

These rules are based on
[ASD-STE100 Simplified Technical English](https://www.asd-ste100.org/)
(issue 9). They are not a conforming implementation: they leave out the
controlled dictionary and add house rules for brevity and formatting.
[references/rules.md](references/rules.md) gives examples and lists the
differences from the standard.

## Scope

- **Apply to text you write or change.** Rewrite other text only when
  the user asks. A one-line fix does not turn into a rewrite of the
  paragraph.
- **The repository's own style guide wins** (`CONTRIBUTING.md`, a Vale
  or markdownlint config, a terminology list). These rules fill the gaps.
- **In scope:** documents, `README.md`, specs, PR and issue bodies,
  commit bodies, release notes, `CHANGELOG.md` lines, review comments
  and reports, code comments that explain, and new user-facing strings
  in code (error messages, `--help` text, log messages, UI labels).
- **Leave as they are:** code, commands, quoted logs and errors, quotes,
  identifiers, existing strings that tests or users depend on,
  Conventional Commit subjects, `Closes #123` lines, attribution lines,
  fixed values that tools or skills read (a spec `Verdict:`, a review
  finding's severity).
- **A style the user asked for** wins for that output.
  Facts and the cut step still apply.
- **Other languages:** apply the cut and structure steps and the sentence
  rules. The word rules are for English only.

## Reader profiles

| Reader | Cut | Structure | Phrase |
| --- | --- | --- | --- |
| People: docs, PRs, issues, commits, strings | yes | yes | all rules |
| Agents: `AGENTS.md`, `CLAUDE.md`, skills, subagent briefs | yes, strictly: every line costs context on every run | yes | precision rules only: one term per thing, one instruction per step in the imperative, condition first, clear references. Short notes are fine. |
| The user, in chat and status reports | yes | result first | not required |

## 1. Cut

- **Each fact once.** Do not repeat what a table, the diff, a heading, a
  linked issue or an earlier section already says.
- **No ceremony.** No preamble ("In this PR, I..."), no closing recap, no
  notes about your process, no stacked hedges, no thanks.
- **Say what the reader cannot see.** A PR body gives the reason,
  decisions, risks and verification. It does not walk through the diff.
- **Omit empty sections.** Do not write "Open points: none".
- **Link, do not copy.** Point to the spec, the issue or the CI run.
- **Result first.** The first sentence says what changed for the reader.

### Size follows the change

| Change | Commit body | PR body |
| --- | --- | --- |
| Trivial (typo, version bump, internal rename) | none | one sentence |
| Small (one-line fix, config value) | at most one sentence: why | two or three sentences |
| Medium (feature slice, multi-file fix) | a short paragraph: why, how verified | the sections that have content |
| Large (refactor, migration, changed interface) | motivation, approach, what stays the same, risks, verification | all sections, with tables where they help |

A rename or change of anything that users or other code call (a flag,
an API, a config key, a file format) is a changed interface, so it is
Large, however small the diff. A small change needs more than one
sentence only in rare cases: a root
cause that is not obvious, a security fix, or code that looks wrong but
is correct. Test each line: would someone who reads `git log` in a year
miss it?

## 2. Structure

- **Procedures** (steps the reader does): a numbered list, one action per
  step, in the imperative. Put a condition first: "If the build fails,
  ...". Notes give information, not instructions.
- **Descriptions**: one topic per paragraph, at most six sentences. Give
  information in the order the reader needs it.
- **Lists**: a lead-in sentence ends with a colon. An item can be a noun
  phrase or a phrase with a verb that completes the lead-in. Such an item
  has no period. Do not end items with a semicolon or a comma.
- Use a list or a table for three or more parallel parts that each need
  more than a few words. A short series fits in a sentence.

## 3. Phrase

1. **Short sentences**: at most 20 words in a step, 25 in a description.
   A code span, path, identifier, number with its unit, quoted text or
   text in parentheses counts as one word.
2. **Complete sentences**: keep the subject, the verb and the articles.
   "Windows runner untested" becomes "Nobody tested the Windows
   runner." No contractions.
3. **Active voice, with the real actor**: the agent, the owner, CI, a
   named tool. Not a vague "we". Use the passive only when the actor is
   unknown or does not matter.
4. **Verbs for actions**: "validate the input", not "perform validation
   of the input".
5. **One term per thing.** Choose a term, define it once if needed, and
   do not change it.
6. **Simple words and tenses**: the common word with one clear meaning,
   and simple present, past or future.
7. **Clear references**: keep "that" in "make sure that". Replace an
   "it" or "this" that can point to two things with the noun.
8. **No Latin abbreviations** (e.g., i.e., etc.), no semicolons, and noun
   stacks of at most three words.

Software terms are technical words and are allowed: commit, merge,
deploy, build, release, lint, also as nouns where that is the established
use. Use gender-neutral words.

## Data loss

Before a step that can destroy data or history (force-push, `rm -rf`,
dropping a table, rewriting tags), write a caution: first the condition
or command, then the result, then what to do. Example: "CAUTION: `git
push --force` replaces the remote branch. Commits that only exist there
are lost. Fetch and compare the branches before you push."

## Formatting

STE does not cover formatting. These are house rules: headings, titles,
labels, table cells and fixed field values can be fragments. A
CHANGELOG line under a heading (Added, Fixed) is a list item: a phrase
with a verb is fine ("Fixed a crash when the response is empty"). Follow the
spelling the repository already uses.

## Self-check before you hand over text

- Is each sentence needed, and said only once?
- Does the size match the change?
- Do steps and descriptions stay within 20 and 25 words?
- Are there missing subjects or verbs, passive sentences with a known
  actor, or changed terms?
