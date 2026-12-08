"""Every relative link and anchor in the repository's front pages and docs resolves, by GitHub's rules."""
from pathlib import Path
import re
import tempfile
import unittest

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


class DocLinkTests(unittest.TestCase):
    def test_every_relative_link_and_anchor_resolves(self):
        files = [ROOT / "README.md", ROOT / "AGENTS.md", *sorted((ROOT / "docs").glob("*.md"))]
        self.assertEqual(broken_links(ROOT, files), [])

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
