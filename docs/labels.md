# Issue labels

The colour scheme of the issue labels, and the tool that applies it to a repository.

**Contents**

- [The scheme](#the-scheme)
- [The start labels](#the-start-labels)
- [The palette file](#the-palette-file)
- [Run it on a repository](#run-it-on-a-repository)
- [Change the palette](#change-the-palette)
- [See also](#see-also)

The start labels (`factory:*` of the rcf packs, `factory` and `factory-review` of the Software Factory) and the GitHub default labels share one colour scheme. `tools/labels.json` holds it. `tools/rcf_labels.py` applies it to a repository. The `archon-*` labels of the retired SDLC pack are not in the palette: the tool neither creates nor recolours them, and you can delete them.

## The scheme

- Hue says the family of a label.
- Strength says how much the label asks of a person now. A saturated label wants an action. A pastel label only describes the item.
- The same meaning has the same colour in every repository, including GitHub's default labels.
- Red is kept for stop. No palette label uses it.

| Family | Hue | Meaning |
| --- | --- | --- |
| Start | violet | A person hands work to the machine. Adding the label starts a run. |
| A person must answer | amber | Nothing moves until someone replies. |
| Not now | slate | The item waits on purpose. It is not dropped. |
| Closed | grey | The item is done: a duplicate, invalid, or not worked on. |
| Type | pastel | What the item is: bug, feature, docs, question, analysis, dependency update. |
| Stack | pale grey | The language or tool of a dependency update. |
| Community | pale green | Tags for outside contributors. |

## The start labels

A repository gets the start labels of its profile's family. The kind in `.archon/factory.json` decides the family ([Profiles](profiles.md)).

- **rcf** (kinds `oracle` and `product`): `factory:triage`, `factory:deliver`, `factory:bench`, `factory:analyze` and `factory:conflict`.
- **Software Factory** (kinds `site`, `service` and `pack`): `factory` orders an issue from the Software Factory, and `factory-review` asks it to review a pull request. The Software Factory pack's bindings name these labels.

In the rcf family, `factory:triage` is the universal start label. Adding it routes the issue to `rcf-deliver`, `rcf-bench` or `rcf-analyze`, or to the owner. `factory:deliver`, `factory:bench` and `factory:analyze` each start their workflow directly; `factory:conflict` starts nothing: the refresh sets it (see [Refresh of open PRs](architecture.md#refresh-of-open-prs)). See [Issue intake](intake.md).

## The palette file

`tools/labels.json` is a list of labels. Each has a `family`, a `name`, a `color` (six hex digits), a `description`, a `source` (Pack, Software Factory, GitHub, Dependabot or Repo) and `create_for`.

- `create_for` lists the families whose repositories get the label created when they lack it: `rcf` or `sf` (Software Factory). The pack labels have `rcf`, `factory` and `factory-review` have `sf`.
- An empty `create_for` marks the other labels. The tool recolours them only when the repository has them.

A start label starts nothing until the repository has its binding.

## Run it on a repository

Run the tool once on a new repository:

```sh
python3 tools/rcf_labels.py <owner>/<repo> --dry-run   # print the plan
python3 tools/rcf_labels.py <owner>/<repo>             # create and recolour
python3 tools/rcf_labels.py <owner>/<repo> --check     # exit 1 when the repository drifted
```

The tool reads `.archon/factory.json` on the repository's default branch and takes the profile kind. It creates and recolours the labels of that kind's family only. With no descriptor, an invalid one or an unknown kind it creates nothing and says why (`--check` exits 1). It never deletes a label: it lists the labels of the other family that the repository has, so you can delete them by hand when no binding uses them. It never recolours them.

The tool uses `gh` and needs write access to the repository's labels. It prints one line per action and a summary with counts. It never touches or deletes a label outside the palette. Label names match without regard to case, as on GitHub.

## Change the palette

Edit `tools/labels.json`. `tests/test_rcf_labels.py` checks that it covers every pack label and holds no `archon-*` label. A new pack label needs an entry. On a machine with the Software Factory pack installed, it also checks that the `sf` start labels are the labels the pack's `order-on-label` and `inspect-on-label` bindings listen to.

## See also

- [Issue intake](intake.md)
- [Setup](setup.md)
- [Glossary](glossary.md)
