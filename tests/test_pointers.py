# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""Where the messages, the help, the example config, and the documents send a reader: every section that is named
in quotes is a heading of the file that it names, and every relative link leads to a file and a heading. No network.

Run:  python3 -m unittest discover -s tests
"""
import glob
import os
import re
import shutil
import tempfile
import unittest

from test_towncal import ROOT


def found(root, pattern):
    """The files below root that fit a pattern, as paths from there."""
    return sorted(os.path.relpath(x, root) for x in glob.glob(os.path.join(root, pattern)))


def read(root, path):
    """The text of a file. The released entries of the changelog stay as they were, so they are not looked at."""
    with open(os.path.join(root, path), encoding="utf-8") as f:
        text = f.read()
    return re.split(r"(?m)^## \[\d", text)[0] if path == "CHANGELOG.md" else text


def headings(text):
    """The headings of a Markdown text, without what looks like one in a code block."""
    return [x.strip() for x in re.findall(r"(?m)^#+ (.*)$", re.sub(r"(?ms)^ *```.*?^ *```$", "", text))]


def name_of(heading):
    """How a text names a section: without the part in brackets at its end and without code marks."""
    return re.sub(r" \(.*\)$", "", heading).replace("`", "")


def anchor_of(heading):
    """The anchor that GitHub gives a heading."""
    return re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")


def one_line(text):
    """A text without its line ends, comment signs, and the seams between two Python strings: a pointer may go over them."""
    return re.sub(r'" +"', "", re.sub(r"\n[ \t]*(?:# *)*", " ", text.replace('\\"', '"')))


def check_pointers(root):
    """(what is wrong, how many pointers with a file, without one, and links there are) in the files of a towncal folder."""
    documents = ["README.md", "CONTRIBUTING.md", "SECURITY.md", "CHANGELOG.md", "examples/README.md"] + found(root, "docs/*.md")
    others = ["towncal.py", "towncal.example.toml", "pyproject.toml"] + found(root, "examples/*.toml")
    others += [x for x in found(root, "tests/*.py") if x != "tests/test_pointers.py"]       # this file has wrong ones
    heads = {f: headings(read(root, f)) for f in documents}
    names = {f: {name_of(h) for h in hs} for f, hs in heads.items()}
    known = set().union(*(n for f, n in names.items() if f != "CHANGELOG.md")) - {"towncal"}      # the title of the README
    wrong, with_file, without, links = [], 0, 0, 0
    for f in documents + others:
        text, done = one_line(read(root, f)), []
        for m in re.finditer(r"\[([^\]]+)\]\((?!https?:)([^)\s]+)\)", text) if f in heads else ():
            links += 1
            done.append(m.span())
            path, _, anchor = m[2].partition("#")
            path = os.path.normpath(os.path.join(os.path.dirname(f), path)) if path else f
            quoted = re.fullmatch(r'"(.+)"', m[1])
            if not os.path.exists(os.path.join(root, path)):
                wrong.append("%s: no file for the link %s" % (f, m[0]))
            elif anchor and anchor not in [anchor_of(h) for h in heads.get(path, ())]:
                wrong.append("%s: no heading for the link %s" % (f, m[0]))
            elif quoted and path in names and quoted[1] not in names[path]:
                wrong.append("%s: the text of the link %s is no heading there" % (f, m[0]))
        for m in re.finditer(r'\b(README(?:\.md)?|docs/[\w-]+\.md),? "([^"]+)"', text):
            with_file += 1
            done.append(m.span())
            if m[2] not in names.get("README.md" if m[1] == "README" else m[1], ()):
                wrong.append("%s: no such section: %s" % (f, m[0]))
        for m in re.finditer(r"\bdocs/[\w-]+\.(?:md|png)", text):
            if not os.path.exists(os.path.join(root, m[0])):
                wrong.append("%s: no file %s" % (f, m[0]))
        # a section without a file is one of the same document: after "see" always, elsewhere when the name is one of a section
        for m in re.finditer(r'(\b[Ss]ee )?"([^"\n]+)"', text):
            if (m[1] and f in heads or m[2] in known) and not any(a <= m.start(2) < b for a, b in done):
                without += 1
                if m[2] not in names.get(f, ()):
                    wrong.append('%s: "%s" is no section of this file, and no file is named' % (f, m[2]))
    return wrong, (with_file, without, links)


class TestPointers(unittest.TestCase):
    def copy(self):
        """A copy of what is checked, to change something in it."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for pattern in ("*.md", "*.toml", "towncal.py", "docs/*", "tests/*.py", "examples/*.*"):
            for path in found(ROOT, pattern):
                os.makedirs(os.path.dirname(os.path.join(tmp.name, path)), exist_ok=True)
                shutil.copy(os.path.join(ROOT, path), os.path.join(tmp.name, path))
        return tmp.name

    def test_every_pointer_leads_somewhere(self):
        wrong, counts = check_pointers(ROOT)
        self.assertEqual(wrong, [])
        self.assertTrue(all(counts), counts)     # the patterns still find pointers of each kind

    def test_a_renamed_heading_is_found(self):
        for path, old, want in (
                ("README.md", "Run it regularly", {"README.md", "towncal.py", "docs/phone.md"}),
                ("README.md", "Your first calendar", {"README.md", "towncal.example.toml"}),
                ("docs/configuration.md", "Mirror calendars", {"README.md", "towncal.py", "towncal.example.toml",
                                                               "docs/configuration.md", "docs/how-it-works.md", "docs/sources.md"}),
                ("docs/sources.md", "National parks", {"towncal.example.toml", "docs/sources.md"})):
            with self.subTest(old=old):
                root = self.copy()
                with open(os.path.join(root, path), encoding="utf-8") as f:
                    text = f.read()
                new = re.sub(r"(?m)^(#+ )%s" % re.escape(old), r"\1Another name", text)
                self.assertNotEqual(new, text)
                with open(os.path.join(root, path), "w", encoding="utf-8") as f:
                    f.write(new)
                self.assertEqual({x.split(":")[0] for x in check_pointers(root)[0]}, want)

    def test_a_missing_file_is_found(self):
        root = self.copy()
        os.unlink(os.path.join(root, "docs", "phone.md"))
        self.assertTrue(any("no file for the link" in x and "docs/phone.md" in x for x in check_pointers(root)[0]))


if __name__ == "__main__":
    unittest.main()
