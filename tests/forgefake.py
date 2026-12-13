"""A stand-in for `archon forge` behind rcf.execute: answers the typed operations the gates use and records
(op, request) of each call. Every other command goes to `other`."""
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".shared"))
import rcf  # noqa: E402

REPO = {"host": "example.invalid", "path": "owner/project"}
LOGIN = "automation-account"

# The variables that select how the gates act on the forge, and with which credential: the token, the App settings,
# Archon's credential source, the git config a run passes in the environment, and the run's repository and archon
# command. Every name that starts with a prefix counts too, so a setting added later is covered.
FORGE_ENVS = (rcf.FORGE_TOKEN_ENV, rcf.APP_ID_ENV, *rcf.APP_KEY_ENVS, rcf.APP_SLUG_ENV, rcf.APP_REPO_ENV, rcf.APP_URL_ENV,
              rcf.CREDENTIAL_ENV, rcf.CREDENTIAL_PORT_ENV, *rcf.AGENT_BLANK_ENVS, "GH_ENTERPRISE_TOKEN",
              "GITHUB_ENTERPRISE_TOKEN", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT", "ARCHON_RUN_REPOSITORY",
              "ARCHON_CLI_COMMAND")
FORGE_PREFIXES = ("GITHUB_APP_", "ARCHON_GITHUB_APP_", "ARCHON_GIT_CREDENTIAL", "GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")


def forge_free(env, home):
    """The environment of a test that reads nothing of this machine's forge setup: env without the variables that select
    the forge mode or the git credential, with ARCHON_HOME at home, so no real ~/.archon/.env is read. A test that
    covers a mode sets that mode's variables itself, with invented values."""
    clean = {name: value for name, value in env.items()
             if name not in FORGE_ENVS and not name.startswith(FORGE_PREFIXES)}
    clean["ARCHON_HOME"] = str(home)
    return clean


def isolate_forge(test):
    """Give the test forge_free(os.environ) until it ends, with an empty temporary ARCHON_HOME. Returns that home."""
    temp = tempfile.TemporaryDirectory(prefix="rcf-forge-home-")
    test.addCleanup(temp.cleanup)
    home = Path(temp.name) / "archon-home"  # missing: a missing .env reads as no file
    patcher = patch.dict(os.environ, forge_free(os.environ, home), clear=True)
    patcher.start()
    test.addCleanup(patcher.stop)
    return home


def pr_url(number):
    return "https://example.invalid/pull/%d" % number


def open_pr(number, base="main", draft=True):
    """The value of pr.view for an open PR."""
    return {"pr": {"repo": REPO, "number": number, "url": pr_url(number), "base": base, "is_draft": draft,
                   "state": "open", "head_repo": REPO}}


class Forge:
    def __init__(self, other=None, view=None, login=LOGIN, fail=()):
        self.other, self.view, self.login, self.fail = other, view, login, set(fail)
        self.calls, self.repos = [], {}

    def __call__(self, argv, *args, **kwargs):
        if "forge" not in argv or "--data-file" not in argv:
            return self.other(argv, *args, **kwargs)
        op = argv[argv.index("forge") + 1]
        request = json.loads(Path(argv[argv.index("--data-file") + 1]).read_text())
        self.calls.append((op, request))
        if op in self.fail:
            answer = {"ok": False, "error": {"kind": "forbidden", "message": "no permission"},
                      "mutation": {"outcome": "not_applied"}}
        else:
            answer = {"ok": True, "result": {"op": op, "value": self.value(op, request)}}
        return {"argv": argv, "exit_code": 0 if answer["ok"] else 1, "stdout": json.dumps(answer), "stderr": "",
                "timed_out": False}

    def value(self, op, request):
        if op == "resolve":
            url = request["remote"]
            found = {"kind": "resolved", "repo": self.repos.get(url, REPO)}
            if request.get("web"):
                found["subject"] = {"kind": "pr", "number": int(url.rsplit("/", 1)[1])}
            return found
        if op == "actor.self":
            return {"actor": {"login": self.login}}
        if op == "pr.view":
            return self.view
        if op == "pr.create":
            return open_pr(1, request["base"])
        return {}

    def of(self, op):
        return [request for name, request in self.calls if name == op]

    def writes(self):
        return [(op, request) for op, request in self.calls
                if op in ("pr.create", "pr.ready", "pr.draft", "comment.upsert")]
