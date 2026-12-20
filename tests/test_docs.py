"""Every relative link and anchor in the repository's front pages and docs resolves, by GitHub's rules."""
from pathlib import Path
import re
import tempfile
import unittest
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]


def slug(heading):
    text = re.sub(r"<[^>]+>", "", heading).strip().lower()
    return re.sub(r"[^\w\- ]", "", text).replace(" ", "-")


def prose(text):
    return re.sub(r"^ *```.*?^ *```", "", text, flags=re.S | re.M)


def anchors(path):
    seen, found = {}, set()
    for heading in re.findall(r"^#{1,6} (.*)$", prose(path.read_text(encoding="utf-8")), flags=re.M):
        name = slug(heading)
        number = seen.get(name, 0)
        seen[name] = number + 1
        found.add(f"{name}-{number}" if number else name)
    return found


def broken_links(root, files):
    root, broken = root.resolve(), []
    for source in files:
        text = re.sub(r"`[^`\n]*`", "", prose(source.read_text(encoding="utf-8")))
        for target in re.findall(r"\]\(([^)\s]+)\)", text):
            if re.match(r"[a-z][a-z+.-]*:", target):
                continue
            path, _, anchor = target.partition("#")
            destination = (source.parent / path).resolve() if path else source.resolve()
            name = f"{source.name}: {target}"
            if not destination.exists() or not destination.is_relative_to(root):
                broken.append(name + ": no file")
            elif anchor and destination.suffix == ".md" and anchor not in anchors(destination):
                broken.append(name + ": no anchor")
    return broken


def section(text, title):
    """The lines of the section under heading `title`, up to the next heading of the same or a higher level."""
    lines, level, fenced = [], 0, False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
        heading = None if fenced else re.match(r"(#{1,6}) (.*)$", line)
        if level and heading and len(heading.group(1)) <= level:
            break
        if level:
            lines.append(line)
        elif heading and heading.group(2).strip() == title:
            level = len(heading.group(1))
    return "\n".join(lines)


class ServeBodyTests(unittest.TestCase):
    def test_continue_a_run_names_the_approve_and_reject_bodies(self):
        setup = section((ROOT / "docs/setup.md").read_text(encoding="utf-8"), "Continue a run")
        for field in ("`text`", '"choose":["approve"]', '"choose":["reject"],"text":', '{"run":', "/api/attention/answer",
                      "/api/run/resume"):  # Archon 0.20
            self.assertIn(field, setup)
        deliver = section((ROOT / "docs/deliver.md").read_text(encoding="utf-8"), "Approve the specification")
        self.assertIn("`text`", deliver)

    def test_the_check_finds_a_section_without_the_field(self):
        text = "## Continue a run\n`comment` only\n```sh\n# reason\n```\n## Next\n`reason`\n"
        self.assertNotIn("`reason`", section(text, "Continue a run"))
        self.assertIn("`comment`", section(text, "Continue a run"))


class DocLinkTests(unittest.TestCase):
    def test_every_relative_link_and_anchor_resolves(self):
        files = [ROOT / "README.md", ROOT / "AGENTS.md", ROOT / "how-it-works.md",
                 ROOT / "packs/radio-cps-refresh/how-it-works.md", *sorted((ROOT / "docs").glob("*.md"))]
        self.assertEqual(broken_links(ROOT, files), [])

    def test_the_readme_keeps_its_diagram_and_shows_the_picture(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("```mermaid", readme)
        self.assertIn("](assets/how-it-works.svg)", readme)

    def test_the_picture_holds_no_script_and_no_outside_reference(self):
        tree = ElementTree.parse(ROOT / "assets" / "how-it-works.svg").getroot()
        for element in tree.iter():
            name = element.tag.rpartition("}")[2]
            self.assertNotIn(name, ("script", "foreignObject"))
            for key, value in element.attrib.items():
                if key.rpartition("}")[2] == "href":
                    self.assertFalse(re.match(r"[A-Za-z][A-Za-z0-9+.-]*:|/", value), value)

    def test_the_check_finds_a_broken_link(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "a.md").write_text("# One\n[ok](#one) [bad](#two) [gone](b.md) `[code](c.md)`\n")
            self.assertEqual(len(broken_links(root, [root / "a.md"])), 2)

    def test_slugs_match_github(self):
        self.assertEqual(slug("Project policy: `.archon/radio-cps-factory.json`"),
                         "project-policy-archonradio-cps-factoryjson")
        self.assertEqual(slug("Machine settings (`~/.archon/.env`)"), "machine-settings-archonenv")


if __name__ == "__main__":
    unittest.main()
