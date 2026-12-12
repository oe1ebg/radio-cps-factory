# Issue labels

The colour scheme of the issue labels, and the tool that applies it to a repository.

**Contents**

- [The scheme](#the-scheme)
- [The start labels](#the-start-labels)
- [The palette file](#the-palette-file)
- [Run it on a repository](#run-it-on-a-repository)
- [Change the palette](#change-the-palette)
- [See also](#see-also)

The labels that Archon and the pack write (`archon-*`, `factory:*`) and the GitHub default labels share one colour scheme. `tools/labels.json` holds it. `tools/rcf_labels.py` applies it to a repository.

## The scheme

- Hue says the family of a label.
- Strength says how much the label asks of a person now. A saturated label wants an action. A pastel label only describes the item.
- The same meaning has the same colour in every repository, including GitHub's default labels.
- Only one label is red, so red always means stop.

| Family | Hue | Meaning |
| --- | --- | --- |
| Start | violet | A person hands work to the machine. Adding the label starts a run. |
| Go | green and blue | Triage cleared the item and chose its route. |
| A person must answer | amber | Nothing moves until someone replies. |
| Blocked | red | A prerequisite or a human decision must land first. |
| Not now | slate | The item waits on purpose. It is not dropped. |
| Closed | grey | The item is done: a duplicate, invalid, or not worked on. |
| Type | pastel | What the item is: bug, feature, refactor, docs, question, analysis, maintenance. |
| Size | pastel sand | How large the item is: s, m, l. |
| Stack | pale grey | The language or tool of a dependency update. |
| Community | pale green | Tags for outside contributors. |

## The start labels

`factory:triage` is the universal start label. Adding it routes the issue to `rcf-deliver`, `rcf-bench` or `rcf-analyze`, or to the owner. `factory:deliver`, `factory:bench` and `factory:analyze` each start their workflow directly; `factory:conflict` starts nothing: the refresh sets it (see [Refresh of open PRs](architecture.md#refresh-of-open-prs)). `factory` on an issue and `factory-review` on a pull request belong to the Archon Software Factory: in a repository bound to a Software Factory profile they order a change and ask for a review ([Profiles](profiles.md)). They start no rcf workflow. See [Issue intake](intake.md).

## The palette file

`tools/labels.json` is a list of labels. Each has a `family`, a `name`, a `color` (six hex digits), a `description`, a `source` (Archon, Pack, Software Factory, GitHub, Dependabot or Repo) and `everywhere`.

- `everywhere: true` marks the Archon and pack labels. The tool creates them when a repository lacks them.
- `everywhere: false` marks the other labels. The tool recolours them only when the repository has them.

A pack label starts nothing until the repository has its binding.

## Run it on a repository

Archon creates a missing label with its own colour. It never recolours an existing label. Run the tool once on a new repository, before Archon writes its first label:

```sh
python3 tools/rcf_labels.py <owner>/<repo> --dry-run   # print the plan
python3 tools/rcf_labels.py <owner>/<repo>             # create and recolour
python3 tools/rcf_labels.py <owner>/<repo> --check     # exit 1 when the repository drifted
```

The tool uses `gh` and needs write access to the repository's labels. It prints one line per action and a summary with counts. It never touches or deletes a label outside the palette. Label names match without regard to case, as on GitHub.

On a repository that already has Archon labels, run it once to set the palette colours. Archon keeps them from then on.

## Change the palette

Edit `tools/labels.json`. `tests/test_rcf_labels.py` checks that it covers every label Archon 0.19 declares and every pack label. A new Archon label or pack label needs an entry.

## See also

- [Issue intake](intake.md)
- [Setup](setup.md)
- [Glossary](glossary.md)
