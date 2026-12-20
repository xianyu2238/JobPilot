"""Structure-aware PDF parsing and shared knowledge chunk helpers."""

import re
from dataclasses import dataclass, replace

import pymupdf

from app.services.knowledge_visual import VisualBlock, image_blocks, table_blocks

NUMBERED = re.compile(
    r"^(?:(?P<decimal>\d+(?:\.\d+)+)[.、]?\s+|"
    r"(?P<integer>\d+)(?:[.、]\s*|\s+)|"
    r"(?:问题)?(?P<chinese>[一二三四五六七八九十]+)[、：:])\s*\S"
)
UNNUMBERED = {
    "前言", "总结", "LangChain 存在哪些问题及方法方案？", "LangChain 替代方案？",
}


@dataclass(frozen=True)
class Line:
    page: int | None
    rect: tuple[float, float, float, float] | None
    text: str
    bold: bool
    code: bool
    block: int
    number: int | None = None


@dataclass
class Section:
    number: str | None
    path: list[str]
    heading: Line | None
    lines: list[Line]
    kind: str = "text"


@dataclass(frozen=True)
class Fragment:
    content: str
    page_start: int | None
    page_end: int | None
    regions: list[dict]


def heading_level(line: Line, left: float):
    text = line.text
    if not line.bold or line.code or line.rect[0] > left + 4 or len(text) > 150:
        return None
    if text in UNNUMBERED:
        return 1, None
    match = NUMBERED.match(text)
    if not match:
        return None
    number = next(number for number in match.groups() if number is not None)
    return number.count(".") + 1, number


def page_lines(page):
    ordered = []
    blocks = page.get_text("dict", flags=pymupdf.TEXTFLAGS_TEXT)["blocks"]
    for index, block in enumerate(blocks):
        for line in block["lines"]:
            spans = [span for span in line["spans"] if span["text"].strip()]
            value = "".join(span["text"] for span in line["spans"]).strip()
            if not spans or not value:
                continue
            first = spans[0]
            code = first["font"] == "NSimSun"
            if code:
                # The exporter positions indentation geometrically.
                indent = max(0, round((first["origin"][0] - block["bbox"][0]) / (first["size"] / 2)))
                value = " " * indent + value
            row = Line(
                page.number + 1, tuple(line["bbox"]), value,
                all(span["flags"] & pymupdf.TEXT_FONT_BOLD for span in spans), code, index,
            )
            ordered.append((round(first["origin"][1], 1), first["origin"][0], row))
    ordered.sort(key=lambda item: item[:2])
    return [row for _, _, row in ordered]


def visual_section(block, page_number, path, block_number):
    label = {"table": "表格", "figure": "图片描述", "text": "图片文字"}.get(block.kind, "图片")
    if block.kind == "table" and block.method == "vision":
        label = "图片表格描述"
    title = f"{label} · 第 {page_number} 页 · {block.title}"
    lines = [
        Line(page_number, tuple(block.rect), text, False, False, block_number)
        for text in block.content.splitlines()
    ]
    kind = "image_text" if block.kind == "text" else block.kind
    return Section(None, [*path, title], None, lines, kind)


def parse_knowledge_pdf(payload: bytes, *, max_pages: int | None = None, model=None, deadline=None):
    pages, sections, active = [], [], {}
    current = None
    active_number = None
    page_text_lines = []
    with pymupdf.open(stream=payload, filetype="pdf") as document:
        if not document.is_pdf or not document.page_count:
            raise ValueError("PDF 无法读取。")
        if document.needs_pass:
            raise ValueError("PDF 已加密，请先解密后再导入。")
        if max_pages is not None and document.page_count > max_pages:
            raise ValueError(f"PDF 最多允许 {max_pages} 页。")
        for page in document:
            if not active:
                current = None
            lines = page_lines(page)
            if lines:
                page_text_lines.append(lines)
            images = [list(image["bbox"]) for image in page.get_image_info()]
            text = page.get_text(sort=True).strip()
            kind = "mixed" if images and text else "image" if images else "text" if text else "blank"
            tables = table_blocks(page) if lines else []
            pictures = image_blocks(page, images, model, deadline)
            visuals = [*tables, *pictures]
            if tables:
                # Replace flattened text within detected tables with their
                # structured rows instead of indexing both representations.
                lines = [
                    line for line in lines
                    if not any((pymupdf.Rect(line.rect) & table.rect).get_area()
                               >= pymupdf.Rect(line.rect).get_area() * 0.8 for table in tables)
                ]
            candidates = [
                line.rect[0] for line in lines
                if line.bold and (NUMBERED.match(line.text) or line.text in UNNUMBERED)
            ]
            left = min(candidates, default=0)
            events = [(line.rect[1], line.rect[0], line) for line in lines]
            events.extend((block.rect.y0, block.rect.x0, block) for block in visuals
                          if block.content and block.kind != "decorative")
            events.sort(key=lambda item: item[:2])
            page_content = []
            for index, (_, _, line) in enumerate(events):
                path = list(active.values()) or [f"第 {page.number + 1} 页"]
                if isinstance(line, VisualBlock):
                    section = visual_section(line, page.number + 1, path, -index - 1)
                    sections.append(section)
                    page_content.append(f"【{section.path[-1]}】\n{line.content}")
                    current = None
                    continue
                page_content.append(line.text)
                heading = heading_level(line, left)
                if heading:
                    level, number = heading
                    active = {depth: title for depth, title in active.items() if depth < level}
                    active[level] = line.text
                    active_number = number
                    current = Section(number, list(active.values()), line, [])
                    sections.append(current)
                else:
                    if current is None:
                        current = Section(active_number, path, None, [])
                        sections.append(current)
                    current.lines.append(line)
            review = bool(images and not pictures) or any(block.status == "needs_review" for block in pictures)
            pages.append({
                "page_number": page.number + 1, "page_type": kind,
                "status": "needs_review" if review else "ready" if page_content else "blank",
                "extracted_text": "\n".join(page_content).strip() if visuals else text,
                "layout": {"width": page.rect.width, "height": page.rect.height, "image_regions": images,
                           "visual_blocks": [block.metadata() for block in visuals]},
            })
    sections = [
        section for section in sections
        if section.lines and (not section.heading or section.heading.text not in {"前言", "一、前言"})
    ]
    if not sections:
        sections = [Section(None, [f"第 {lines[0].page} 页"], None, lines) for lines in page_text_lines]
    return pages, sections


def fragment(lines):
    if not lines:
        return Fragment("", None, None, [])
    if lines[0].page is None:
        return Fragment(
            "\n".join(line.text for line in lines), None, None,
            [{"line_start": lines[0].number, "line_end": lines[-1].number}],
        )
    bounds = {}
    content = []
    previous = None
    for line in lines:
        if previous is not None and (line.page, line.block) != (previous.page, previous.block):
            if not (previous.code and line.code):
                content.append("")
        content.append(line.text)
        rect = pymupdf.Rect(line.rect)
        if line.page in bounds:
            bounds[line.page] |= rect
        else:
            bounds[line.page] = rect
        previous = line
    return Fragment(
        "\n".join(content), min(bounds), max(bounds),
        [{"page": page, "bbox": list(rect)} for page, rect in bounds.items()],
    )


def split_for_embedding(section, max_chars):
    """Pack whole lines and favor paragraph boundaries when a section is long."""
    body = section.lines
    if section.kind == "table" and len(body) > 2 and "|" in body[0].text and re.fullmatch(r"[\s|:\-]+", body[1].text):
        header, rows = body[:2], body[2:]
        header_size = sum(len(line.text) + 2 for line in header)
        if all(header_size + len(row.text) + 2 <= max_chars for row in rows):
            batch, length = [], header_size
            for row in rows:
                size = len(row.text) + 2
                if length + size > max_chars:
                    yield fragment([*header, *batch])
                    batch, length = [], header_size
                batch.append(row)
                length += size
            if batch:
                yield fragment([*header, *batch])
            return
    if body and (body[0].page is None or section.kind != "text"):
        width = max_chars - 2
        body = [
            replace(line, text=line.text[offset:offset + width])
            for line in body for offset in range(0, max(1, len(line.text)), width)
        ]
    start = 0
    while start < len(body):
        end = start
        boundary = start
        length = 0
        while end < len(body) and length + len(body[end].text) + 2 <= max_chars:
            if end > start and (body[end].page, body[end].block) != (body[end - 1].page, body[end - 1].block):
                if not (body[end].code and body[end - 1].code):
                    boundary = end
            length += len(body[end].text) + 2
            end += 1
        if end == start:
            raise ValueError("A PDF text line exceeds the embedding limit")
        if end < len(body) and boundary > start:
            end = boundary
        yield fragment(body[start:end])
        start = end
