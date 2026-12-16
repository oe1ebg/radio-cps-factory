"""The ask format (issue #407, docs/architecture.md, Ask format): plain text, at most 1500 characters, shortened in a
fixed order, ending with the full detail's link or artifact path. All names and texts are invented."""
from pathlib import Path
import json
import re
import sys
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / ".shared"))
import ask  # noqa: E402
import intake  # noqa: E402
import rcf  # noqa: E402
import test_rcf  # noqa: E402  (the module: its Repo fixture; discovery would run its classes again)

URL = "https://github.com/example/product/issues/7#issuecomment-11"
ARTIFACT = "run artifact 00-specification.md"
MARKDOWN_INPUT = "# Heading\n\n**Bold** text with `code` and a | bar.\n- item one\n* item two\n> quoted\n1. first\n[link](https://example.org)"


def words(text):
    """The words of a text, without the numbers that numbering and counts add."""
    return set(re.findall(r"[A-Za-z][A-Za-z0-9]*", text))


class AskTextTests(unittest.TestCase):
    def build(self, decided="Approve the plan.", why=("Needs you: the order is large (more than 12).",),
              decisions=("Width 8 or 16?",), counted=("requirements", ["REQ-1 (test): width is 8."]),
              extras=("Affected: src/channels.py",), detail=URL, summary=""):
        return ask.ask_text(decided, list(why), list(decisions), summary=summary, counted=counted, extras=list(extras),
                            detail=detail)

    def test_order_and_ending(self):
        text = self.build(summary="The width grows.")
        self.assertEqual(text, "Approve the plan. The width grows. Needs you: the order is large (more than 12). 1) Width 8 or 16? "
                               "Requirements: REQ-1 (test): width is 8. Affected: src/channels.py. Full detail: " + URL)

    def test_markdown_becomes_plain_text(self):
        text = self.build(decided=MARKDOWN_INPUT, why=[MARKDOWN_INPUT], decisions=[MARKDOWN_INPUT],
                          extras=["Affected: src/write/**, `docs/**`"])
        self.assertIsNone(ask.MARKDOWN.search(text), text)
        self.assertIn("Bold text with code and a / bar. item one item two quoted first link (https://example.org)", text)
        self.assertIn("src/write/**, docs/**", text)  # globs stay globs
        self.assertIsNotNone(ask.MARKDOWN.search(MARKDOWN_INPUT))

    def filler(self, size):
        """An extra of exactly size characters as its own sentence (plain words, ends in a full stop)."""
        return ("x" * (size - 1)) + "."

    def test_exactly_the_limit_is_kept_and_one_more_drops_the_extras(self):
        base = len(self.build(extras=()))
        exact = self.build(extras=[self.filler(1500 - base - 1)])
        self.assertEqual(len(exact), 1500)  # the item's limit, not the module's constant
        self.assertIn("xxx.", exact)
        over = self.build(extras=["Affected: src/channels.py", self.filler(1500 - base)])  # 1501 in all
        self.assertNotIn("xxx", over)
        self.assertNotIn("Affected", over)  # step 1 drops every extra
        self.assertIn("(more than 12)", over)  # step 2 not needed
        self.assertTrue(over.endswith("Full detail: " + URL))

    def test_step_two_shortens_reasons_to_their_heads(self):
        why = ["The order is large: 31 requirements (more than 12)", "Needs a radio session with you: " + "now " * 400]
        text = self.build(why=why)
        self.assertIn("The order is large. Needs a radio session with you. 1)", text)
        self.assertNotIn("31 requirements", text)
        self.assertNotIn("Affected", text)
        self.assertIn("Requirements: REQ-1 (test): width is 8.", text)  # step 3 not needed yet
        self.assertIn("1) Width 8 or 16?", text)

    def test_step_three_reduces_the_requirements_to_a_count(self):
        reqs = ["REQ-%d (test): the width is %d in every channel editor view." % (n, n) for n in range(1, 60)]
        text = self.build(counted=("requirements", reqs), why=["The order is large: 59 requirements"])
        self.assertIn("59 requirements.", text)
        self.assertNotIn("REQ-1 ", text)
        self.assertIn("The order is large.", text)
        self.assertIn("1) Width 8 or 16?", text)  # the decisions are kept

    def test_step_four_drops_summary_then_reasons_then_decisions_then_decided_sentences(self):
        summary = " ".join("Summary sentence %d of the change." % n for n in range(1, 60))
        why = ["Reason one: detail", "Reason two: detail"]
        decisions = ["Decision number %d needs a choice between two long named options here." % n for n in range(1, 40)]
        text = self.build(summary=summary, why=why, decisions=decisions)
        self.assertNotIn("Summary sentence", text)  # the summary goes first, whole sentences
        self.assertNotIn("Reason", text)  # then the reasons
        self.assertIn("1) Decision number 1 needs", text)
        dropped = int(re.search(r"(\d+) more decisions are in the full detail\.", text).group(1))
        kept = len(re.findall(r"\d+\) Decision number", text))
        self.assertEqual(kept + dropped, 39)
        self.assertIn("1 requirements.", text)
        decided = "Approve the plan. " + " ".join("Fixed sentence %d of the decision." % n for n in range(1, 200))
        text = self.build(decided=decided, decisions=decisions)
        self.assertTrue(text.startswith("Approve the plan."))  # the first decided sentence goes last
        self.assertNotIn("Decision number", text)
        self.assertTrue(text.endswith("Full detail: " + URL))
        self.assertLessEqual(len(text), 1500)

    def test_a_long_summary_never_hides_a_decision_or_a_question(self):
        summary = " ".join("The editor change %d keeps the old layout in place." % n for n in range(1, 40))
        self.assertGreater(len(summary), 1500)  # alone over the limit: step 4 has to run
        text = self.build(summary=summary, decisions=["Width 8 or 16?", "Question: keep the old field?"],
                          why=["The change touches radio-safety paths"])
        self.assertIn("1) Width 8 or 16? 2) Question: keep the old field?", text)
        self.assertIn("The change touches radio-safety paths.", text)
        self.assertIn("The editor change 1 keeps", text)  # the summary keeps what fits, in whole sentences
        self.assertLessEqual(len(text), 1500)

    def test_last_resort_cuts_one_huge_sentence_at_a_word_boundary(self):
        huge = " ".join("word%d" % n for n in range(1000))
        text = self.build(decided=huge)
        self.assertLessEqual(len(text), ask.LIMIT)
        self.assertTrue(text.endswith("Full detail: " + URL))
        cut = text.split("...")[0]
        self.assertTrue(cut.startswith("word0 word1"))
        self.assertTrue(words(cut) <= words(huge))  # no word split: every word is one of the input

    def test_an_unmatched_link_bracket_becomes_plain_text(self):
        text = self.build(why=["Step File](x y) runs.", "[File](Save As)"])
        self.assertLessEqual(len(text), ask.LIMIT)
        self.assertIsNone(ask.MARKDOWN.search(text), text)
        self.assertIn("Step File] (x y) runs. [File] (Save As).", text)  # rewritten, not dropped

    def test_plain_never_returns_markdown(self):
        for given in ("File](x y)", "[File](Save As)", "`- x", "**- x**", "`# x", "[a]`(b)`", "[a]**(b)**", "__a](b__",
                      "- x"):
            with self.subTest(given=given):
                self.assertIsNone(ask.MARKDOWN.search(ask.plain(given)), ask.plain(given))

    def test_emphasis_across_parts_is_no_markdown(self):
        text = self.build(decided="Approve **now.", why=["The glob a** is used."])
        self.assertIsNone(ask.MARKDOWN.search(text), text)
        self.assertTrue(text.startswith("Approve now. The glob a** is used."), text)
        text = self.build(why=["Uses **kwargs.", "x** and src/**"])
        self.assertIsNone(ask.MARKDOWN.search(text), text)
        self.assertIn("src/**", text)  # only the opening marker goes: the closing one may be a glob

    def test_markdown_in_the_detail_is_a_caller_error(self):
        with self.assertRaisesRegex(AssertionError, "ask_text broke its own format"):
            self.build(detail="a](b")


class FakeGh:
    def __init__(self, stdout=URL + "\n", exit_code=0):
        self.stdout, self.exit_code, self.calls = stdout, exit_code, []

    def __call__(self, argv, cwd, timeout=None, stdin=None):
        self.calls.append({"argv": argv, "stdin": stdin})
        return {"exit_code": self.exit_code, "stdout": self.stdout, "stderr": ""}


class PublishDetailTests(unittest.TestCase):
    SCAN = (["SecretVendorTool"], [], [])

    def publish(self, gh, kind="product", issue=7, text="# Spec\n\n| REQ-1 | test |"):
        return ask.publish_detail(text, kind=kind, issue=issue, cwd=Path("."), scan=self.SCAN,
                                  artifact="00-specification.md", header="Header line.", execute=gh)

    def test_product_and_pack_post_once_and_link_the_comment(self):
        for kind in ("product", "pack"):
            gh = FakeGh()
            got = self.publish(gh, kind)
            self.assertEqual(got, {"detail": URL, "posted": True, "reason": "", "codes": [], "url": URL})
            self.assertEqual([c["argv"] for c in gh.calls], [["gh", "issue", "comment", "7", "--body-file", "-"]])
            self.assertEqual(gh.calls[0]["stdin"], "Header line.\n\n# Spec\n\n| REQ-1 | test |")

    def test_oracle_and_old_policy_files_post_nothing(self):
        for kind in ("oracle", None):
            gh = FakeGh()
            got = self.publish(gh, kind)
            self.assertEqual((got["detail"], got["posted"], got["reason"]), (ARTIFACT, False, "detail_not_posted_kind"))
            self.assertEqual(gh.calls, [])

    def test_no_issue_posts_nothing(self):
        gh = FakeGh()
        self.assertEqual(self.publish(gh, issue=None)["reason"], intake.NOT_FROM_ISSUE)
        self.assertEqual(gh.calls, [])

    def test_a_finding_withholds_the_whole_comment_with_reason_codes_only(self):
        for leak, code in (("Made with SecretVendorTool.", "deny_term"), ("Notes in /Users/someone/x.", "path")):
            gh = FakeGh()
            got = self.publish(gh, text="Spec. " + leak)
            self.assertEqual((got["detail"], got["posted"], got["reason"], got["codes"]),
                             (ARTIFACT, False, intake.COMMENT_WITHHELD, [code]))
            self.assertEqual(gh.calls, [])
            self.assertNotIn(leak.split()[-1].rstrip("."), json.dumps(got))

    def test_a_failed_post_or_a_link_of_another_shape_falls_back_to_the_artifact(self):
        failed = self.publish(FakeGh(exit_code=1))
        self.assertEqual((failed["detail"], failed["posted"], failed["reason"]), (ARTIFACT, False, intake.COMMENT_FAILED))
        for stdout in ("", "https://example.org/x\n", URL + "/../x\n", "ok " + URL + "\n"):
            odd = self.publish(FakeGh(stdout=stdout))
            self.assertEqual((odd["detail"], odd["posted"], odd["reason"]), (ARTIFACT, True, "comment_url_missing"))
            self.assertNotIn("/Users", odd["detail"])

    def test_artifact_detail_is_the_record_of_an_artifact_nothing_posted(self):
        self.assertEqual(ask.artifact_detail("loops/1/bench/batch.txt"),
                         {"detail": "run artifact loops/1/bench/batch.txt", "posted": False, "reason": "detail_artifact",
                          "codes": [], "url": ""})

    def test_ask_for_names_a_withheld_comment_by_its_codes_only(self):
        withheld = self.publish(FakeGh(), text="Spec. Notes in /Users/someone/x.")
        text = ask.ask_for(withheld, "Approve the plan.", ["Needs you."], ["Width?"], what="path review")
        self.assertTrue(text.startswith("Approve the plan. The path review was not posted on the issue: the leak "
                                        "filter withheld it (path). Needs you. 1) Width?"))
        self.assertTrue(text.endswith("Full detail: " + ARTIFACT))
        self.assertNotIn("someone", text)
        posted = ask.ask_for(self.publish(FakeGh()), "Approve the plan.", ["Needs you."], [])
        self.assertEqual(posted, "Approve the plan. Needs you. Full detail: " + URL)


class PostLinkedTests(unittest.TestCase):
    def test_post_keeps_its_output_and_post_linked_adds_the_link(self):
        self.assertEqual(intake.post(7, "t", Path("."), FakeGh()), {"posted": True, "reason": ""})
        self.assertEqual(intake.post_linked(7, "t", Path("."), FakeGh()), ({"posted": True, "reason": ""}, URL))
        self.assertEqual(intake.post_linked(7, "t", Path("."), FakeGh(exit_code=1)),
                         ({"posted": False, "reason": intake.COMMENT_FAILED}, ""))


# The digest of this report's specification, recorded on the spec gate before issue #407: the ask never changes it.
PINNED_REPORT = {"title": "Wider channels", "summary": "Make the width 8. " * 30,
                 "decisions": ["Width 8 or 16? The editor shows both: the old width (4) stays readable."] * 3,
                 "requirements": [{"id": "REQ-%d" % i, "spec_refs": ["R1"], "statement": "width is 8 in **bold** | case %d" % i,
                                   "acceptance": ["width() == 8"], "verification": "test"} for i in range(1, 31)],
                 "affected_paths": ["src/channels.py", "src/extra1.py"]}
PINNED_DIGEST = "b987dfc160f49dc7907194bb46ec5c9310ab6383f7adbbd93f44cc9b781e0283"


class SpecAskGateTests(test_rcf.Repo):
    def product_from_issue(self):
        self.start()
        context = self.gates.state.get()[1]["context"]
        self.gates.update(context={**context, "policy_source": {"profile": "product"}}, intake={"issue": 7})

    def test_the_gate_passes_the_summary_as_its_own_part(self):
        """A long summary is shortened before any decision (Ask format, step 4)."""
        self.start()
        summary = " ".join("The editor change %d keeps the old layout in place." % n for n in range(1, 38))
        self.assertGreater(len(summary), 1800)
        check = self.spec(summary=summary, decisions=["Width 8 or 16?"])
        self.assertIn("1) Width 8 or 16?", check["review"])
        self.assertIn("The editor change 1 keeps", check["review"])

    def test_the_ask_is_short_plain_and_the_digest_is_unchanged(self):
        self.start()
        check = self.spec(**PINNED_REPORT)
        self.assertTrue(check["owner"])
        self.assertEqual(self.gates.state.get()[1]["spec_digest"], PINNED_DIGEST)
        self.assertLessEqual(len(check["review"]), ask.LIMIT)
        self.assertIsNone(ask.MARKDOWN.search(check["review"]))
        self.assertTrue(check["review"].endswith("Full detail: " + ARTIFACT))  # no profile: nothing posted
        self.assertNotIn("ask", self.gates.read("spec.json"))
        self.assertNotIn("review", self.gates.read("spec.json"))
        detail = (self.gates.artifacts / "00-specification.md").read_text()
        self.assertIn("| REQ-30 | R1 | test |", detail)  # the full specification keeps its table
        self.assertNotIn("ask", check)

    def test_a_product_issue_gets_the_full_specification_once(self):
        self.product_from_issue()
        gh = FakeGh()
        with patch.object(rcf, "forge_execute", gh):
            first = self.spec(decisions=["Width 8 or 16?"])
            again = self.spec(decisions=["Width 8 or 16?"])  # the node runs again: same round, same digest
        self.assertEqual(len(gh.calls), 1)
        self.assertIn("| REQ-1 | R1 | test | width is 8 |", gh.calls[0]["stdin"])
        self.assertIn("Approve or reject in the run, not here.", gh.calls[0]["stdin"])
        self.assertTrue(first["review"].endswith("Full detail: " + URL))
        self.assertEqual(again["review"], first["review"])
        self.assertEqual(self.gates.state.get()[1]["ask_detail"]["00-specification.md"]["url"], URL)

    def test_a_withheld_comment_names_its_codes_and_the_artifact(self):
        self.product_from_issue()
        gh = FakeGh()
        with patch.object(rcf, "forge_execute", gh):
            check = self.spec(decisions=["Width 8 or 16?"], affected_paths=["src/channels.py"],
                              requirements=[{"id": "REQ-1", "spec_refs": ["R1"], "statement": "kept as in /Users/someone/n",
                                             "acceptance": ["a"], "verification": "test"}])
        self.assertEqual(gh.calls, [])
        self.assertIn("the leak filter withheld it (path)", check["review"])
        self.assertTrue(check["review"].endswith("Full detail: " + ARTIFACT))
        self.assertNotIn("someone", json.dumps(self.gates.state.get()[1]["ask_detail"]))

    def test_no_owner_no_ask_and_no_post(self):
        self.product_from_issue()
        gh = FakeGh()
        with patch.object(rcf, "forge_execute", gh):
            check = self.spec()
        self.assertEqual((check["owner"], check["review"]), (False, ""))
        self.assertEqual(gh.calls, [])


if __name__ == "__main__":
    unittest.main()
