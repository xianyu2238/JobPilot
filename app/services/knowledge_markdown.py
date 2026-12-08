"""Extract sections and original line locations from UTF-8 Markdown."""

import re

from app.services.knowledge_pdf import Line, NUMBERED, Section


ATX = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*)|$)")
SETEXT = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
FENCE = re.compile(r"^ {0,3}(\x60{3,}|~{3,})(.*)$")
OTHER_BLOCK = re.compile(r"^(?: {4}|\t| {0,3}(?:>|[-+*][ \t]|\d+[.)][ \t]))")
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def decode_markdown(payload):
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("Markdown 文件须使用 UTF-8 编码。") from None
    if not text.strip():
        raise ValueError("Markdown 文件没有可检索的文字。")
    if CONTROL.search(text):
        raise ValueError("Markdown 文件含有无法识别的控制字符。")
    return text


def heading_at(lines, index):
    raw = lines[index]
    if match := ATX.fullmatch(raw):
        title = re.sub(r"(?:^|[ \t])#+[ \t]*$", "", (match[2] or "").strip())
        if title:
            return len(match[1]), title, 1
    if raw.strip() and not OTHER_BLOCK.match(raw) and index + 1 < len(lines):
        if match := SETEXT.fullmatch(lines[index + 1]):
            return (1 if match[1].startswith("=") else 2), raw.strip(), 2
    return None


def parse_knowledge_markdown(payload):
    lines = decode_markdown(payload).splitlines()
    current = Section(None, ["正文"], None, [])
    sections = [current]
    path = {}
    fence = None
    index, block = 0, 0
    while index < len(lines):
        raw = lines[index]
        marker = FENCE.fullmatch(raw)
        in_code = fence is not None
        if in_code:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                fence = None
        elif marker:
            fence = marker[1]
            in_code = True
            block += 1
        elif heading := heading_at(lines, index):
            level, title, width = heading
            path = {depth: value for depth, value in path.items() if depth < level}
            path[level] = title
            match = NUMBERED.match(title)
            number = next((value for value in match.groups() if value is not None), None) if match else None
            heading_line = Line(None, None, raw, False, False, block, index + 1)
            current = Section(number if number and len(number) <= 100 else None, list(path.values()), heading_line, [])
            sections.append(current)
            index += width
            continue
        current.lines.append(Line(None, None, raw, False, in_code, block, index + 1))
        if (in_code and fence is None) or (not in_code and not raw.strip()):
            block += 1
        index += 1

    populated = [section for section in sections if any(line.text.strip() for line in section.lines)]
    if not populated:
        # Titles alone still carry searchable text.
        populated = [
            Section(section.number, section.path, None, [section.heading])
            for section in sections if section.heading is not None
        ]
    return len(lines), populated
