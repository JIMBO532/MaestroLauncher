"""Descriptions strangers wrote become plain text: nothing to run, nothing to stall on.

Run with python -B scripts/test_markdown.py.
"""

from __future__ import annotations

import random
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import markdown  # noqa: E402


def plain(source: str) -> list[tuple]:
    return [(b["kind"], "".join(s["text"] for s in b["spans"])) for b in markdown.blocks(source)]


def links(source: str) -> list[tuple]:
    return [(s["text"], s["href"]) for b in markdown.blocks(source) for s in b["spans"] if "href" in s]


class Markdown(unittest.TestCase):
    def test_the_usual_pieces(self) -> None:
        source = ("# Title #\n\nOne **bold** and *it* `co*de*` \\*star\\* snake_case_name.\nsame line  \nnew line\n\n"
                  "- one\n  - two\n1. three\n\n> quoted\n> more\n\n---\n\n```java\n<b>x</b>\n```\nSetext\n---\n\n"
                  "| a | b |\n|---|---|\n| 1 | 2 |")
        self.assertEqual(plain(source), [
            ("heading", "Title"), ("text", "One bold and it co*de* *star* snake_case_name. same line\nnew line"),
            ("item", "one"), ("item", "two"), ("item", "three"), ("quote", "quoted more"), ("rule", ""),
            ("code", "<b>x</b>"), ("heading", "Setext"), ("text", "a · b"), ("text", "1 · 2")])
        spans = markdown.blocks("a **b *c* d** `e`")[0]["spans"]
        self.assertEqual([(s["text"], s.get("bold", False), s.get("italic", False), s.get("code", False)) for s in spans], [
            ("a ", False, False, False), ("b ", True, False, False), ("c", True, True, False), (" d", True, False, False),
            (" ", False, False, False), ("e", False, False, True)])

    def test_html_people_mix_in(self) -> None:
        self.assertEqual(plain('<center><h2 id="x">Hey</h2><p>a<br>b</p><ul><li>c</li></ul></center><!-- no --><img src=x>'),
                         [("heading", "Hey"), ("text", "a\nb"), ("item", "c")])
        self.assertEqual(plain("&lt;img src=x onerror=y&gt; &amp; more"), [("text", "<img src=x onerror=y> & more")])
        self.assertEqual(plain("a <script>code</script>b<style>x{}</style> <ScRiPt>never closed"), [("text", "a b")])
        self.assertEqual(plain('<iframe src="https://e.org"></iframe><object data=x>t</object>'), [("text", "t")])

    def test_links(self) -> None:
        self.assertEqual(links("[a](https://e.org/x) https://e.org/y. [![Logo](i.png)](https://e.org/z) <https://e.org/q>"), [
            ("a", "https://e.org/x"), ("https://e.org/y", "https://e.org/y"), ("Logo", "https://e.org/z"),
            ("https://e.org/q", "https://e.org/q")])
        self.assertEqual(links('<a class="b" href="https://e.org/x">\n\n<img alt="Get it" src="i.png">\n</a>'),
                         [("Get it", "https://e.org/x")])
        self.assertEqual(links("[wiki](https://e.org/a_(b))"), [("wiki", "https://e.org/a_(b)")])
        for bad in ("javascript:x", "JaVaScRiPt:x", "data:text/html,x", "file:///c:/x", "//e.org", "vbscript:x",
                    "&#106;avascript:x", "https://u:p@e.org", "ms-settings:x"):
            self.assertEqual(links(f"[x]({bad})"), [], bad)
            self.assertEqual(links(f'<a href="{bad}">x</a>'), [], bad)

    def test_nothing_stalls_or_breaks_it(self) -> None:
        for piece in ("<a href='x'>", "[", "![", "<", "`", "*", "_a", "[a](", "<!--", "- ", "# ", "|", ">", "<h1 ", "a ",
                      "\\", "&", "](", "https://", "[a](https://e.org", "<script", "\ue000", "```\n", "=\n", "&#x110000;"):
            started = time.monotonic()
            markdown.blocks(piece * (markdown.MAX_CHARS // len(piece)))
            self.assertLess(time.monotonic() - started, 1.5, piece)
        self.assertEqual(markdown.blocks(None), [])
        self.assertEqual(markdown.blocks({"a": 1}), [])
        rng = random.Random(7)
        parts = ["**", "_", "`", "[", "](", ")", "https://e.org", "<a href='https://e.org'>", "</a>", "\n", "\n\n", "- ",
                 "> ", "# ", "x y", "<li>", "|", "```\n", "&lt;"]
        for _ in range(3000):
            for block in markdown.blocks("".join(rng.choice(parts) for _ in range(30))):
                self.assertIn(block["kind"], ("heading", "text", "item", "quote", "code", "rule"))
                for span in block["spans"]:
                    self.assertIsInstance(span["text"], str)
                    self.assertTrue("href" not in span or markdown.safe_link(span["href"]))

    def test_long_pages_are_cut(self) -> None:
        self.assertEqual(len(markdown.blocks("- x\n" * 5000)), markdown.MAX_BLOCKS)


if __name__ == "__main__":
    unittest.main(verbosity=2)
