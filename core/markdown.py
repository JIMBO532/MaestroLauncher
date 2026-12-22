"""Project descriptions from Modrinth, as plain pieces of text.

Anyone can publish a project, so its page is never handed on as HTML. ``blocks``
turns the Markdown (and the HTML people mix into it) into headings, paragraphs
and list items made of text spans; whoever shows them only ever sets text.
Pictures are left out. Every pattern here is bounded, so a hostile page cannot
stall the launcher either.
"""

from __future__ import annotations

import html
import re
from typing import Any, Optional
from urllib.parse import urlsplit

MAX_CHARS = 60_000
MAX_BLOCKS = 500

_TAG = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9]{0,15})((?:\s[^<>]{0,3000})?)/?>")
_HREF = re.compile(r"""\shref\s*=\s*(?:"([^"]{0,2000})"|'([^']{0,2000})')""", re.IGNORECASE)
_ALT = re.compile(r"""\salt\s*=\s*(?:"([^"]{0,300})"|'([^']{0,300})')""", re.IGNORECASE)
_OPEN, _CLOSE = "\ue000", "\ue001"
_LINK_WORDS = re.compile(f"{_OPEN}([^{_OPEN}{_CLOSE}]{{0,3000}}){_CLOSE}")
_AROUND = frozenset(
    "p div center ul ol table thead tbody tr details summary blockquote section iframe video figure pre".split())
_MARKS = {"b": "**", "strong": "**", "i": "*", "em": "*", "code": "`", "kbd": "`", "s": "~~", "del": "~~"}

_LINKED_IMAGE = re.compile(r"\[\s{0,9}!\[([^\[\]]{0,300})\]\([^()]{0,2000}\)\s{0,9}\]")
_IMAGE = re.compile(r"!\[[^\[\]]{0,1000}\](?:\([^()]{0,2000}\)|\[[^\[\]]{0,200}\])")
_INLINE = re.compile(
    r"\\(?P<escaped>[\\`*_{}\[\]()#+\-.!~>|])"
    r"|`{1,2}(?P<code>[^`]{1,2000})`{1,2}"
    r"|\[(?P<label>[^\[\]]{0,1000})\]\(\s{0,9}<?(?P<href>[^()\s<>]{1,2000}(?:\([^()\s<>]{0,200}\)[^()\s<>]{0,200})?)>?[^()]{0,300}\)"
    r"|<?(?P<bare>https?://[^\s<>()\[\]]{1,2000})>?"
    r"|(?P<mark>\*\*\*|\*\*|\*|(?<!\w)_{1,3}(?=\S)|(?<=\S)_{1,3}(?!\w)|~~)"
)
_HEADING = re.compile(r"\s{0,3}(#{1,6})\s+(.*?)[\s#]*$")
_ITEM = re.compile(r"(\s{0,40})(?:[-*+]|\d{1,4}[.)])\s+(\S.*)$")
_RULE = re.compile(r"\s{0,3}([-*_])(?:\s{0,3}\1){2,}\s*$")
_TABLE_LINE = re.compile(r"[\s|:\-]+$")


def safe_link(url: object) -> Optional[str]:
    """``url`` if it is an ordinary web address worth opening in a browser, else None."""
    if not isinstance(url, str) or len(url) > 2000 or re.search(r"[\s\x00-\x1f\x7f\\\"<>]", url):
        return None
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 -- reading it checks it
    except ValueError:
        return None
    if parts.scheme not in ("https", "http") or not parts.hostname or parts.username is not None or parts.password is not None:
        return None
    return url


def _without(text: str, start: str, end: str) -> str:
    """Drop everything between two markers. One that never closes runs to the end."""
    lower, kept, at = text.lower(), [], 0
    while (found := lower.find(start, at)) >= 0:
        kept.append(text[at:found])
        close = lower.find(end, found + len(start))
        if close < 0:
            return "".join(kept)
        at = close + len(end)
    return "".join(kept) + text[at:]


def _from_html(text: str) -> str:
    """The HTML people mix in, rewritten as Markdown. Unknown tags disappear, their text stays."""
    for start, end in (("<!--", "-->"), ("<script", "</script>"), ("<style", "</style>")):
        text = _without(text, start, end)
    links: list[str] = []

    def tag(match: re.Match) -> str:
        closing, name, rest = match.group(1), match.group(2).lower(), match.group(3)
        if name == "a":
            if closing:
                href = links.pop() if links else ""
                return f"{_CLOSE}({href})" if href else ""
            found = _HREF.search(rest)
            href = html.unescape((found.group(1) or found.group(2) or "").strip()) if found else ""
            href = href if safe_link(href) and not re.search(r"[()]", href) else ""
            links.append(href)
            return _OPEN if href else ""
        if name == "img":  # A picture that is a link keeps its words.
            words = _ALT.search(rest) if links and links[-1] else None
            return html.unescape(words.group(1) or words.group(2) or "") if words else ""
        if len(name) == 2 and name[0] == "h" and name[1] in "123456":
            return "\n\n" if closing else "\n\n" + "#" * int(name[1]) + " "
        if name == "br":
            return "  \n"
        if name == "hr":
            return "\n\n---\n\n"
        if name == "li":
            return "" if closing else "\n- "
        if name in _AROUND:
            return "\n\n"
        return _MARKS.get(name, "")

    text = _TAG.sub(tag, text)
    # The words of one link on one line, however the HTML was laid out.
    return _LINK_WORDS.sub(lambda m: "[" + " ".join(re.sub(r"[\[\]#]", "", m.group(1)).split()) + "]", text)


def _spans(text: str) -> list[dict[str, Any]]:
    """Text with bold, italics, code and links, as pieces that each hold plain text."""
    text = _IMAGE.sub("", _LINKED_IMAGE.sub(lambda m: f"[{m.group(1)}]", text))
    found: list[dict[str, Any]] = []
    style = {"bold": False, "italic": False}

    def add(piece: str, **extra: Any) -> None:
        piece = html.unescape(piece)
        if not piece:
            return
        span = {"text": piece, **{key: True for key, on in style.items() if on}, **extra}
        if found and {**found[-1], "text": ""} == {**span, "text": ""}:
            found[-1]["text"] += piece
        else:
            found.append(span)

    at = 0
    for match in _INLINE.finditer(text):
        add(text[at:match.start()])
        at = match.end()
        if match["escaped"]:
            add(match["escaped"])
        elif match["code"]:
            add(match["code"], code=True)
        elif match["href"]:
            href = safe_link(html.unescape(match["href"]))
            label = re.sub(r"\*\*|~~|[*`]", "", match["label"]).strip()
            add(label or (urlsplit(href).hostname or "" if href else ""), **({"href": href} if href else {}))
        elif match["bare"]:
            url = match["bare"].rstrip(".,;:!?'\"*_")
            add(url, **({"href": url} if safe_link(url) else {}))
            add(match["bare"][len(url):])
        elif match["mark"] != "~~":
            size = len(match["mark"])
            if size >= 2:
                style["bold"] = not style["bold"]
            if size != 2:
                style["italic"] = not style["italic"]
    add(text[at:])
    return found


def blocks(source: object) -> list[dict[str, Any]]:
    """``[{"kind": "heading"|"text"|"item"|"quote"|"code"|"rule", "level": int, "spans": [...]}, ...]``."""
    if not isinstance(source, str):
        return []
    text = re.sub(f"[\0{_OPEN}{_CLOSE}]", "", source[:MAX_CHARS].replace("\r\n", "\n").replace("\r", "\n"))
    result: list[dict[str, Any]] = []
    paragraph: list[str] = []
    kind = "text"

    def put(what: str, content: str, level: int = 0) -> None:
        spans = _spans(content.strip())
        if spans and any(span["text"].strip() for span in spans):
            result.append({"kind": what, "level": level, "spans": spans})

    def flush() -> None:
        if paragraph:
            put(kind, "".join(paragraph))
            paragraph.clear()

    # Code keeps its tags; everything else has them turned into Markdown first.
    for number, part in enumerate(re.split(r"^[ \t]{0,3}(?:```|~~~)[^\n]*$", text, flags=re.MULTILINE)):
        if number % 2:
            flush()
            if part.strip():
                result.append({"kind": "code", "level": 0, "spans": [{"text": part.strip("\n")}]})
            continue
        for line in _from_html(part).split("\n"):
            if len(result) >= MAX_BLOCKS:
                break
            if not line.strip():
                flush()
            elif match := _HEADING.match(line):
                flush()
                put("heading", match.group(2), len(match.group(1)))
            elif paragraph and kind == "text" and re.fullmatch(r"\s{0,3}(=+|-+)\s*", line):
                title = "".join(paragraph)
                paragraph.clear()
                put("heading", title, 1 if "=" in line else 2)
            elif _RULE.match(line):
                flush()
                if result and result[-1]["kind"] != "rule":
                    result.append({"kind": "rule", "level": 0, "spans": []})
            elif match := _ITEM.match(line):
                flush()
                kind = "item"
                paragraph.append(match.group(2) + " ")
                indent = len(match.group(1).expandtabs(4)) // 2
                flush()
                if result and result[-1]["kind"] == "item":
                    result[-1]["level"] = min(indent, 3)
                kind = "text"
            elif line.lstrip().startswith(">"):
                if kind != "quote":
                    flush()
                kind = "quote"
                paragraph.append(line.lstrip().lstrip("> ") + " ")
                continue
            elif "|" in line and line.strip().startswith("|"):
                flush()
                if not _TABLE_LINE.match(line):
                    put("text", " · ".join(cell.strip() for cell in line.strip().strip("|").split("|") if cell.strip()))
            else:
                if kind == "quote" and not paragraph:
                    kind = "text"
                paragraph.append(line.strip() + ("\n" if line.endswith("  ") else " "))
                continue
            kind = "text"
        flush()
        kind = "text"
    while result and result[-1]["kind"] == "rule":
        result.pop()
    return result[:MAX_BLOCKS]
