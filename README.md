# radio-cps-factory

An [Archon](https://github.com/coleam00/Archon) 0.14 workflow pack that delivers changes to radio programming software (CPS) built from reverse-engineering oracles. One run takes one request to a signed branch and a pull request. It never merges, never force-pushes and never talks to a radio.

## What a run does

1. **Preflight**: Archon version, project policy, signing identity, deny lists, device isolation, oracle sources, disk space and worktree count.
2. **Oracle desk**: protocol questions go to one read-only child run per oracle. Only answers that pass a deterministic leak filter come back.
3. **Specification**: requirements traced to the project's own spec IDs. The owner is asked only for decisions, new dependencies and radio-safety changes.
4. **Rounds**: one implementer with a sandboxed shell (opus for radio-safety code), a signed commit, the project's checks and every oracle's conformance checks without device access, then independent QA.
5. **Publication**: a push without force and a pull request, after a leak check of the PR text.

Details: [docs/architecture.md](docs/architecture.md).

## Layout

```text
.archon/workflows/radio-cps-factory/   plugin root (archon-plugin.json)
├── .shared/rcf.py                     every gate
├── .shared/leakguard.py               leak filter
├── rcf-deliver/                       entrypoint: one change, end to end
└── rcf-oracle/                        oracle desk (child run, one per oracle)
tools/rcf_release.py                   pin the installed pack to a signed tag
tools/rcf_sweep.py                     remove one project's leftover worktrees, after saving their work
tests/                                 gate, filter, contract and tool tests
```

## Install

1. Archon 0.14 with the Claude provider, logged in.
2. Link the pack for development, or pin a signed release:

   ```sh
   python3 tools/rcf_release.py --dev        # ~/.archon/workflows/radio-cps-factory -> this checkout
   python3 tools/rcf_release.py v1.0.0       # -> an extracted, signed tag
   ```

3. An automation signing identity, separate from any human key: an unencrypted ed25519 key with mode 0600, described in an `identity.json` (`name`, `email`, `private_key`, `public_key`, `allowed_signers`). A signature proves which identity committed, not that anyone approved.
4. In `~/.archon/.env`: `FACTORY_SIGNING_CONFIG=<path to identity.json>`, each deny-list variable and each oracle source variable your project policies name. Restart `archon serve` after a change; approved runs continue in the server.

## Configure a project

The project holds `.archon/radio-cps-factory.json`: checks, protected and safety paths, oracles with their fixtures and conformance checks, and the names of the deny-list and oracle variables. It never holds an oracle path, a repository reference or a deny-list term. See [Project policy](docs/architecture.md#project-policy-archonradio-cps-factoryjson).

## Run

```sh
archon --cwd /path/to/project workflow run rcf-deliver "Describe the change"
archon workflow approve RUN_ID "decision"     # when the specification needs the owner
archon workflow abandon RUN_ID                # after an escalation; removes the run's worktree
```

## Maintain

```sh
python3 -m unittest discover -s tests
archon --cwd . validate workflows
```

## License

MIT, see [LICENSE](LICENSE).
