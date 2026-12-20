"""Render verified knowledge excerpts and owner-checked original text."""

import streamlit as st

from frontend import api_client as api


def page_label(start, end):
    if start is None:
        return "章节来源"
    if end is None or start == end:
        return f"第 {start} 页"
    return f"第 {start}–{end} 页"


def line_label(start, end):
    return f"第 {start} 行" if end is None or start == end else f"第 {start}–{end} 行"


def render_knowledge_sources(base, sources, key_prefix):
    if not sources:
        return
    with st.expander(f"参考来源（{len(sources)}）"):
        for index, source in enumerate(sources, 1):
            line_start, line_end = source.get("line_start"), source.get("line_end")
            location = line_label(line_start, line_end) if line_start is not None else page_label(source["page_start"], source["page_end"])
            section = " / ".join(source["section_path"])
            st.caption(" · ".join(filter(None, [f"【{index}】{source['filename']}", section, location])))
        index = st.selectbox("查看引用摘录", range(len(sources)), format_func=lambda i: f"【{i + 1}】",
                             key=f"{key_prefix}_selected") if len(sources) > 1 else 0
        source = sources[index]
        start, end = source["page_start"], source["page_end"]
        line_start, line_end = source.get("line_start"), source.get("line_end")
        key = f"{key_prefix}_{index + 1}_{source['chunk_id']}"
        st.text(source["excerpt"])
        if source.get("parent_excerpt") and st.checkbox("查看小节上下文", key=f"{key}_context"):
            parent_line = source.get("parent_line_start")
            st.caption(line_label(parent_line, source.get("parent_line_end")) if parent_line is not None
                       else page_label(source.get("parent_page_start"), source.get("parent_page_end")))
            st.text(source["parent_excerpt"])
        if not source.get("available", True):
            st.caption("原始资料已不可用，以上为当时引用的摘录。")
            return
        if line_start is not None:
            if st.button("查看 Markdown 原文", key=f"{key}_open"):
                try:
                    limit = min(200, (line_end or line_start) - line_start + 1)
                    original = api.request(base, "GET", f"/api/knowledge/documents/{source['document_id']}/text",
                                           params={"start": line_start, "limit": limit})
                    st.caption(line_label(original["line_start"], original["line_end"]))
                    st.text(original["text"])
                except api.APIError as exc:
                    st.warning(str(exc))
            return
        if start is None:
            return
        columns = st.columns([1, 3], vertical_alignment="bottom")
        if start == (end or start):
            page = start
        else:
            page = columns[0].selectbox("原文页码", range(start, end + 1), key=f"{key}_number")
        if columns[1].button(f"查看原文第 {page} 页", key=f"{key}_open"):
            try:
                original = api.request(base, "GET", f"/api/knowledge/documents/{source['document_id']}/pages/{page}")
                if original["status"] == "needs_review":
                    st.caption("本页含图，可以在知识库里下载原 PDF 核对。")
                st.text(original["text"] or "该页没有可显示的提取文字。")
            except api.APIError as exc:
                st.warning(str(exc))
