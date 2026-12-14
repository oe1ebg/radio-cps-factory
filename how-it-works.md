---
groups:
  - name: "Intake"
    blurb: "A label on an issue starts rcf-triage. It routes the issue to delivery, the bench or analysis, or to the owner."
    kind: "intake"
    stages: [rcf-triage]
  - name: "Bench"
    blurb: "One approved batch of bench work: the owner approves the batch, then a VM runs it and returns the outputs."
    stages: [rcf-bench]
  - name: "Analysis"
    blurb: "One question about the oracle material: loops of hypotheses, graded findings, and a reviewed result."
    stages: [rcf-analyze]
  - name: "Delivery"
    blurb: "One change from request to a signed branch and a draft PR, checked by project, oracle and radio checks."
    kind: "build"
    stages: [rcf-deliver]
  - name: "Merge queue"
    blurb: "Only where the merge queue step is bound: puts an approved factory PR into the merge queue as the factory's App."
    stages: [rcf-land-queue]
  - name: "Item title"
    blurb: "Only on a Software Factory repository: names the item a factory label starts, and each split member filed as an issue."
    stages: [rcf-item-title]
words:
  run: "run"
  round: "round"
  rounds: "rounds"
  oracleCheck: "oracle check"
  owner: "owner"
exit: rcf-deliver
---

# How the factory works

This pack delivers changes to radio programming software (CPS) that is built from a reverse-engineering oracle.
Each station of the map is one workflow. Gates written in code decide; agents only propose. The owner approves at fixed points.
The pack never merges and never force-pushes. A merge is the owner's act: where the merge queue step is bound, the owner's approving review lets it put a factory PR into the merge queue, and the queue merges it.

The details are in [Architecture](docs/architecture.md). This page is the short tour.

## The stations

- **Intake** (`rcf-triage`). The owner adds the label `factory:triage` to an issue. An agent proposes a route and the paths the change would touch. A gate checks the route against the project's policy and its protected paths. Anything else goes to the owner, who decides. The route is the run's outcome, and the pack's bindings start the next workflow on the same issue. See [Intake](docs/intake.md).
- **Bench** (`rcf-bench`). The owner approves one batch of bench work. The batch runs in a VM at the bench host, and only the approved inputs leave the machine. The outputs stay in the run's artifacts. See [Bench](docs/bench.md).
- **Analysis** (`rcf-analyze`). One question about the oracle material. Loops of hypotheses are graded, the gates keep the candidates, and a reviewed result is written. What stays unknown is listed as open questions. See [Analysis](docs/analyze.md).
- **Delivery** (`rcf-deliver`). One change per run. This is the exit of the map: a delivered change is how an item leaves the factory. See [Deliver a change](docs/deliver.md).
- **Merge queue** (`rcf-land-queue`). Not part of a delivery. It is bound only for a Software Factory repository whose default branch requires the merge queue. On a review, a push, a change between draft and ready, or settled checks of a pull request, it adds an approved factory PR to the merge queue as the factory's GitHub App, or takes it out when a land rule fails. See [Merge queue step](docs/profiles.md#merge-queue-step).
- **Item title** (`rcf-item-title`). Not part of a delivery either. It is bound only for a Software Factory repository. When the `factory` label starts a build on an issue, or `factory-review` a review on a pull request, it gives the item a title from the subject's title. When the split files a member as a new issue, it titles the member's item. The rcf workflows title their items in their own request gate. See [Item titles](docs/profiles.md#item-titles).

## Inside a delivery run

A delivery run has these steps. The Console shows them as the phases of the run, not as stations.

1. Preflight and the request gate check the machine, the project and the request.
2. The oracle desk (`rcf-oracle`, a child run) answers questions about the oracle. Its answers pass the leak filter.
3. A specification is written, checked by a gate, and approved by the owner.
4. Build rounds. In each round an agent implements, and the checkpoint gate signs the commit and runs the project checks and the oracle checks on that exact commit.
5. QA and a code review judge the candidate. Kept blocking findings send it back for another round.
6. When the policy asks for it, the owner plans a radio session, and the radio checks run at the radio.
7. Publish pushes the signed branch and opens a draft PR. The checks gate marks the PR ready only when the project's CI passed.

`rcf-oracle` is not a station. The delivery run starts it as a child run, and no binding starts it by itself.

## Where the owner acts

- Adds the label that starts a run.
- Approves the specification, paths outside the approved scope, the radio session, and the bench batch.
- Decides on review findings that are kept at the limit.
- Reviews and merges the PR.

## What the Console counts

The cards of [`.shared/metric-views.json`](.shared/metric-views.json) read numbers that gates record. A record holds numbers only. It holds no path, no project name and no oracle content.

- **Pull requests opened**, delivery runs and escalated runs: `Gates.publish` and `Gates.result` (rcf-deliver). A run stopped at the specification never reaches `Gates.result`, so `Gates.spec_result` counts it as a delivery run. Only a newly opened pull request counts. A later run that updates an open pull request, a plain push and a change kept local count nothing.
- **Cost per opened pull request**: the cost of the delivery runs divided by the opened pull requests. It is a floor.
- **Rounds to a ready candidate**: `Gates.result`, for a ready candidate.
- **Oracle checks passed**: `Gates.checkpoint`, as a share of the oracle checks that ran.
- **Issues triaged**: the route gate of rcf-triage, with one count per route.
- **Analysis findings**: the settle gate of rcf-analyze: candidates, grade C, grade E and open questions.

The gate that ends a run of rcf-triage, rcf-deliver, rcf-bench or rcf-analyze also records `rcf.runs`, with the workflow and its outcome as dimensions (for example `rcf-bench/rejected`).
It has no card: a card cannot split by a dimension. `archon metrics rcf.runs --by-dimension outcome` shows the runs per workflow and outcome.

## How the map is checked

A stage of the map is a workflow in the pack's flow: a workflow that a binding starts, or either end of a run-ended binding. A step inside a workflow is not a stage.
`archon pack graph <pack> --json` lists them under `stages` with `inFlow`. That is how this map was settled: the flow of this pack is `rcf-triage`, `rcf-bench`, `rcf-analyze`, `rcf-deliver`, `rcf-land-queue` and `rcf-item-title`.
`rcf-oracle` is a child run of `rcf-deliver`, so Archon refuses it as a stage.
The contract tests and `tools/ci.sh` check that every stage is in exactly one group, that the exit is a stage, and that every card names a recorded metric.

See also the [glossary](docs/glossary.md).
