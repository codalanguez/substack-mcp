"""Markdown -> Substack ProseMirror JSON.

Substack's Notes and Posts APIs both take a ProseMirror document as JSON.
This module turns ordinary markdown into that schema. It covers the marks and
block types that show up in author copy: bold, italic, bold+italic, inline
code, links, strikethrough, headings, bullet/ordered lists, blockquotes, code
blocks, horizontal rules and standalone images.

Two entry points:
  * md_to_prosemirror(text)  -> full post schema (keeps headings)
  * md_to_note_body(text)    -> Notes schema (headings collapse to bold text,
                                since the Notes composer has no heading levels)
"""

from __future__ import annotations

import re

_DOC_ATTRS = {"schemaVersion": "v1"}


def md_to_prosemirror(text: str) -> dict:
    """Convert markdown to a ProseMirror 'doc' node for post bodies."""
    return _build_doc(text, note_mode=False)


def md_to_note_body(text: str) -> dict:
    """Convert markdown to a ProseMirror 'doc' node for Notes."""
    return _build_doc(text, note_mode=True)


def _build_doc(text: str, note_mode: bool) -> dict:
    blocks = _split_blocks(text.split("\n"))
    content = [node for block in blocks if (node := _parse_block(block, note_mode))]
    if not content:
        # Substack rejects an empty doc; hand back a single blank paragraph.
        content = [_paragraph([{"type": "text", "text": " "}])]
    return {"type": "doc", "attrs": dict(_DOC_ATTRS), "content": content}


def _split_blocks(lines: list[str]) -> list[list[str]]:
    """Group lines into blocks separated by blank lines, keeping fenced code intact."""
    blocks: list[list[str]] = []
    current: list[str] = []
    in_fence = False

    for line in lines:
        fence = line.strip().startswith("```")
        if fence and not in_fence:
            if current:
                blocks.append(current)
            current = [line]
            in_fence = True
        elif fence and in_fence:
            current.append(line)
            blocks.append(current)
            current = []
            in_fence = False
        elif in_fence:
            current.append(line)
        elif line.strip() == "":
            if current:
                blocks.append(current)
                current = []
        else:
            current.append(line)

    if current:
        blocks.append(current)
    return blocks


def _parse_block(lines: list[str], note_mode: bool) -> dict | None:
    if not lines:
        return None
    first = lines[0]
    stripped = first.strip()

    # Horizontal rule
    if stripped in ("---", "***", "___") and len(lines) == 1:
        return {"type": "horizontal_rule"}

    # Fenced code block
    if stripped.startswith("```"):
        lang = stripped.lstrip("`").strip()
        body = lines[1:]
        if body and body[-1].strip().startswith("```"):
            body = body[:-1]
        node = {"type": "codeBlock", "content": [{"type": "text", "text": "\n".join(body)}]}
        if lang:
            node["attrs"] = {"language": lang}
        return node

    # Heading
    heading = re.match(r"^(#{1,6})\s+(.+)$", first)
    if heading:
        text = heading.group(2)
        if note_mode:
            # Notes have no headings; render as a bold paragraph.
            return _paragraph(_parse_inline(f"**{text}**"))
        return {
            "type": "heading",
            "attrs": {"level": len(heading.group(1))},
            "content": _parse_inline(text),
        }

    # Blockquote
    if first.startswith(">"):
        inner = "\n".join(re.sub(r"^>\s?", "", ln) for ln in lines)
        inner_content = [n for b in _split_blocks(inner.split("\n")) if (n := _parse_block(b, note_mode))]
        if not inner_content:
            inner_content = [_paragraph(_parse_inline(inner))]
        return {"type": "blockquote", "content": inner_content}

    # Bullet list
    if re.match(r"^[-*]\s+", first):
        return _list("bulletList", _list_items(lines, r"^[-*]\s+"))

    # Ordered list
    if re.match(r"^\d+\.\s+", first):
        return _list("orderedList", _list_items(lines, r"^\d+\.\s+"))

    # Standalone image
    img = re.match(r"^!\[([^\]]*)\]\(([^)]+)\)$", stripped)
    if img and len(lines) == 1:
        alt = img.group(1)
        return {"type": "captionedImage", "attrs": {"src": img.group(2), "alt": alt, "title": alt}}

    # Paragraph (default)
    inline = _parse_inline("\n".join(lines))
    return _paragraph(inline) if inline else None


def _list(kind: str, items: list[str]) -> dict:
    return {
        "type": kind,
        "content": [
            {"type": "listItem", "content": [_paragraph(_parse_inline(item))]}
            for item in items
        ],
    }


def _list_items(lines: list[str], pattern: str) -> list[str]:
    return [re.sub(pattern, "", ln, count=1) for ln in lines]


def _paragraph(content: list[dict]) -> dict:
    return {"type": "paragraph", "content": content}


_INLINE = re.compile(
    r"(\*\*\*(.+?)\*\*\*)"          # 1,2  bold+italic
    r"|(\*\*(.+?)\*\*)"             # 3,4  bold
    r"|(\*(.+?)\*)"                 # 5,6  italic
    r"|(`([^`]+)`)"                 # 7,8  inline code
    r"|(\[([^\]]+)\]\(([^)]+)\))"   # 9,10,11  link
    r"|(~~(.+?)~~)"                 # 12,13  strikethrough
)


def _parse_inline(text: str) -> list[dict]:
    """Turn a run of text into ProseMirror text nodes with marks."""
    if not text.strip():
        return [{"type": "text", "text": " "}]

    nodes: list[dict] = []
    pos = 0
    for m in _INLINE.finditer(text):
        if m.start() > pos:
            nodes.append({"type": "text", "text": text[pos:m.start()]})

        if m.group(2) is not None:        # bold+italic
            nodes.append(_marked(m.group(2), [{"type": "bold"}, {"type": "italic"}]))
        elif m.group(4) is not None:      # bold
            nodes.append(_marked(m.group(4), [{"type": "bold"}]))
        elif m.group(6) is not None:      # italic
            nodes.append(_marked(m.group(6), [{"type": "italic"}]))
        elif m.group(8) is not None:      # inline code
            nodes.append(_marked(m.group(8), [{"type": "code"}]))
        elif m.group(10) is not None:     # link
            nodes.append(_marked(m.group(10), [{"type": "link", "attrs": {"href": m.group(11)}}]))
        elif m.group(13) is not None:     # strikethrough
            nodes.append(_marked(m.group(13), [{"type": "strikethrough"}]))
        pos = m.end()

    if pos < len(text):
        nodes.append({"type": "text", "text": text[pos:]})

    return nodes or [{"type": "text", "text": text}]


def _marked(text: str, marks: list[dict]) -> dict:
    return {"type": "text", "text": text, "marks": marks}
