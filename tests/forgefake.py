"""A stand-in for `archon forge` behind rcf.execute: answers the typed operations the gates use and records
(op, request) of each call. Every other command goes to `other`."""
import json
from pathlib import Path

REPO = {"host": "example.invalid", "path": "owner/project"}
LOGIN = "automation-account"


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
