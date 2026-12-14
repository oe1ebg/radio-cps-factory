# Rules with examples

The examples are our own. The section numbers point to Part 1 of
ASD-STE100 issue 9, for readers who have the standard.

## Cut (house rules)

| Before | After |
| --- | --- |
| "In this PR, I have made some changes to improve the way the release workflow handles tags." | "Release builds now start from `v*` tags." |
| "This PR changes `ci.sh`, `release.yml` and `README.md`." (the diff shows this) | Leave it out. |
| "## Open points\nNone." | Leave the section out. |
| A commit body that retells the diff for a one-line typo fix | No body. |
| "Verification: see below" followed by the same list again | One list. |

**Size test for a commit body:** if the subject says everything, stop. If
the reason is not obvious from the diff, add one sentence. Write more
only when the change is large or the reason is not obvious.

## Structure (STE sections 4, 5 and 6)

**Procedure** - one action per step, imperative, condition first:

> Before: "You should first make sure the tests are passing and then you
> can go ahead and tag the release, after which the CI will build it."
>
> After:
> 1. Run `scripts/ci.sh`. Make sure that it passes.
> 2. Tag the release commit.
> 3. Wait for the release CI to attach the artifacts.

**List that completes a lead-in** - items are not full sentences and
have no period:

> This release adds the items that follow:
> - A release workflow that builds artifacts from `v*` tags
> - A version check that compares the three manifests

**Description** - one topic per paragraph, at most six sentences, in the
order the reader needs.

## Phrase (STE sections 1, 2, 3, 4, 8 and 9)

Each "after" keeps the meaning of the "before". Change the words, not the facts.

| Rule | Before | After |
| --- | --- | --- |
| Complete sentences (4.2) | "Tag-triggered, not branch-triggered; avoids double builds." | "A tag starts the workflow, not a branch push. This prevents two builds of one commit." |
| Active voice (3.6) | "The cache is invalidated by the worker." | "The worker invalidates the cache." |
| Verbs for actions (3.7, 1.13) | "Perform a validation of the config." | "Validate the config." |
| One term per thing (1.11, 9.4) | "worker" in one paragraph, "runner" and "agent" for the same thing later | "worker" everywhere |
| Noun stacks (2.1) | "release artifact upload retry policy" | "the retry policy for release artifact uploads" |
| Clear references (GR-1, GR-3, GR-4) | "Make sure the lock is released, otherwise it blocks the job." | "Make sure that the lock is released. A held lock blocks the job." |
| Latin abbreviations (GR-6) | "Formats (e.g. JSON, YAML, etc.)" | "Formats such as JSON and YAML" |
| Semicolons (8.1) | "The check is fast; it runs on every push." | "The check is fast. It runs on every push." |
| Simple tenses (3.2, 3.4) | "The fix will have been deployed by the release team by Friday." | "The release team will deploy the fix by Friday." |

**Word count:** each sentence of a list lead-in and each list item counts
on its own, because the colon ends the lead-in (8.4). Text in parentheses
counts as one word (8.5). Numbers, numbers with units, abbreviations,
identifiers, quoted text and titles count as one word (8.6). We also
count a code span or a path as one word.

**Caution (section 7):** STE uses "warning" for risk of injury and
"caution" for damage to things. Data loss is a caution. Give the command
or condition first, then the result.

## Differences from ASD-STE100

- **Not used:** the controlled dictionary and its rules (1.1 to 1.4,
  3.1). We use "the common word with one clear meaning" instead.
- **Changed:** software terms such as commit, merge, deploy, build and
  release are allowed as nouns and verbs. In STE, rule 1.13 does not let
  a technical verb act as a noun.
- **Changed:** phrasal verbs (9.3) are allowed when they are the
  established term: set up, roll back, log in.
- **Not used:** American spelling (1.14). Follow the repository.
- **Not used:** GR-2, GR-5, GR-8 and rules 3.3 and 3.5.
- **Added:** the cut step, the size table, the formatting rules, and code
  spans and paths counted as one word.
