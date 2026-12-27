"""Link guard: every relative link in the repository's Markdown files leads somewhere (#465).

A link is dead when its file or folder is not in the checkout, or when it names a heading (``#...``)
that the Markdown file it points to does not have. Headings get the names that GitHub gives them.

Not looked at: links to other sites, headings underlined with ``===`` or ``---``, a ``#...`` after a
file that is not Markdown, such as ``settings.py#L10``, and the files under ``docs/archive/``, which
describe code that is gone.

The development container has no ``git``, so the scan walks the checkout and leaves out the
folders in ``IGNORED_NAMES`` and ``IGNORED_PATHS``. It reads any other folder, also one that Git
ignores.
"""

import os
import re
import tempfile
from collections.abc import Iterator
from pathlib import Path
from unittest import TestCase
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[2]

#: Folders that are left out by their name, wherever they are.
IGNORED_NAMES = frozenset(
    {
        ".git",
        ".mypy_cache",
        ".playwright-mcp",
        ".pytest_cache",
        ".ruff_cache",
        ".scratch",
        ".venv",
        "node_modules",
        "staticfiles",
        "target",
        "var",
    }
)
#: Folders that are left out by their path from the root: other checkouts, and documents about code
#: that is gone.
IGNORED_PATHS = frozenset({".claude/worktrees", "docs/archive"})

FENCE = re.compile(r"\s*(`{3,}(?=[^`]*$)|~{3,})(.*)")
CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`)((?:(?!\n\s*\n).)+?)(?<!`)\1(?!`)", re.DOTALL)
HEADING = re.compile(r" {0,3}#{1,6}\s+(.*?)(?:\s+#+)?\s*$", re.MULTILINE)
LINK = re.compile(r"""\]\(\s*<?([^)\s>]+)>?(?:\s+["'][^)]*)?\)""")
LINK_DEFINITION = re.compile(r"^ {0,3}\[(?!\^)[^\]]+\]:\s*<?([^\s>]+)", re.MULTILINE)
OTHER_SITE = re.compile(r"[a-z][a-z0-9+.-]*:|//", re.IGNORECASE)


def without_fences(text: str) -> str:
    """``text`` without its fenced code blocks."""
    kept, fence = [], ""
    for line in text.splitlines():
        mark = FENCE.match(line)
        if fence:
            if mark and mark[1].startswith(fence) and not mark[2].strip():
                fence = ""
        elif mark:
            fence = mark[1]
        else:
            kept.append(line)
    return "\n".join(kept)


def heading_names(text: str) -> set[str]:
    """What a link can name in a Markdown file. A repeated heading gets ``-1``, then ``-2``."""
    names: set[str] = set()
    for heading in HEADING.findall(without_fences(text)):
        shown = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading)
        name = first = re.sub(r"[^\w\- ]", "", shown.lower()).replace(" ", "-")
        repeat = 0
        while name in names:
            repeat += 1
            name = f"{first}-{repeat}"
        names.add(name)
    return names


def relative_links(text: str) -> list[str]:
    prose = CODE_SPAN.sub("", without_fences(text))
    links = LINK.findall(prose) + LINK_DEFINITION.findall(prose)
    return [link for link in links if not OTHER_SITE.match(link)]


def markdown_files(root: Path) -> Iterator[Path]:
    for folder, folders, files in os.walk(root):
        here = Path(folder)
        folders[:] = [
            name
            for name in folders
            if name not in IGNORED_NAMES
            and (here / name).relative_to(root).as_posix() not in IGNORED_PATHS
        ]
        yield from (here / name for name in files if name.endswith(".md"))


def leads_somewhere(link: str, source: Path, root: Path) -> bool:
    path, _, heading = unquote(link).partition("#")
    base = root if path.startswith("/") else source.parent
    target = Path(os.path.normpath(base / path.lstrip("/"))) if path else source
    if not target.is_relative_to(root) or not target.exists():
        return False
    if not heading or target.suffix != ".md":
        return True
    return heading in heading_names(target.read_text(encoding="utf-8"))


def dead_links(root: Path) -> list[str]:
    return sorted(
        f"{source.relative_to(root)}: {link}"
        for source in markdown_files(root)
        for link in relative_links(source.read_text(encoding="utf-8"))
        if not leads_somewhere(link, source, root)
    )


class RepositoryLinkTests(TestCase):
    def test_every_relative_link_leads_somewhere(self):
        dead = dead_links(ROOT)

        self.assertEqual(dead, [], "Dead links:\n" + "\n".join(dead))

    def test_the_scan_reads_each_place_that_holds_documents(self):
        read = {path.relative_to(ROOT).as_posix() for path in markdown_files(ROOT)}

        for prefix in (
            "README.md",
            ".agents/",
            ".claude/skills/",
            ".out-of-scope/",
            "docs/guides/",
        ):
            with self.subTest(prefix):
                self.assertTrue(any(path.startswith(prefix) for path in read))


class DeadLinkTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "checkout"

    def write(self, name: str, text: str) -> None:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def test_a_dead_link_is_reported_with_its_file(self):
        self.write("docs/other.md", "# Other\n")
        self.write("../outside.md", "")
        for link in (
            "missing.md",
            "missing/",
            "#missing",
            "docs/other.md#missing",
            "/docs/missing.md",
            "../outside.md",
            "docs/other.md#Other",
        ):
            for text in (f"# Here\n[text]({link})\n", f"# Here\n[text]\n\n[text]: {link}\n"):
                with self.subTest(text):
                    self.write("here.md", text)

                    self.assertEqual(dead_links(self.root), [f"here.md: {link}"])

    def test_a_link_that_leads_somewhere_is_accepted(self):
        self.write(
            "docs/other.md",
            "# Twice\n## Twice\n## Twice\n## Tax & History\n## The `cap_status` *file*: [why](x)\n",
        )
        self.write("docs/a file.py", "")
        self.write("docs/x", "")
        for link in (
            "docs",
            "docs/",
            "/docs/other.md",
            "docs/other.md#twice",
            "docs/other.md#twice-1",
            "docs/other.md#twice-2",
            "docs/other.md#tax--history",
            "docs/other.md#the-cap_status-file-why",
            "docs/a%20file.py#L10",
            "#here",
            "https://example.com/missing.md#missing",
            "mailto:someone@example.com",
        ):
            with self.subTest(link):
                self.write("here.md", f'# Here\n[text]({link})\n[text]({link} "Title")\n')

                self.assertEqual(dead_links(self.root), [])

    def test_a_link_from_the_root_is_accepted_in_a_subfolder(self):
        self.write("docs/other.md", "")
        self.write("docs/guides/here.md", "[text](/docs/other.md)\n")

        self.assertEqual(dead_links(self.root), [])

    def test_a_footnote_is_not_a_link(self):
        self.write("here.md", "Text[^1]\n\n[^1]: See the county site.\n")

        self.assertEqual(dead_links(self.root), [])

    def test_a_line_that_starts_with_a_code_span_opens_no_fence(self):
        self.write("here.md", "```code``` is no fence\n\n## Later\n[a](#later) [b](missing.md)\n")

        self.assertEqual(dead_links(self.root), ["here.md: missing.md"])

    def test_code_holds_neither_links_nor_headings(self):
        for text in (
            "```\n[text](missing.md)\n```\n",
            "~~~~markdown\n~~~\n[text](missing.md)\n~~~~\n",
            "- item\n  ```bash\n  [text](missing.md)\n  ```\n",
            "Write `[text](missing.md)` or ``[`text`](missing.md)``.\n",
        ):
            with self.subTest(text):
                self.write("here.md", text)

                self.assertEqual(dead_links(self.root), [])

        self.write("here.md", "```bash\n# Comment\n```\n[text](#comment)\n[`code`](missing.md)\n")
        self.assertEqual(dead_links(self.root), ["here.md: #comment", "here.md: missing.md"])

    def test_archived_and_ignored_files_are_left_out(self):
        for folder in (
            "docs/archive",
            ".claude/worktrees/other/docs",
            ".venv/lib",
            "staticfiles",
            "var",
            "counties/harris/var/extracted",
        ):
            self.write(f"{folder}/file.md", "[text](missing.md)\n")

        self.assertEqual(dead_links(self.root), [])

    def test_a_checkout_that_lies_in_a_worktree_is_read(self):
        self.root = self.root / ".claude" / "worktrees" / "other"
        self.write("here.md", "[text](missing.md)\n")

        self.assertEqual(dead_links(self.root), ["here.md: missing.md"])
