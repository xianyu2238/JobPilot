"""The signed-in user's knowledge library."""

from datetime import datetime, timedelta, timezone

import streamlit as st

from frontend import api_client as api
from frontend.knowledge_sources import line_label


STATUS = {"ready": "已就绪", "processing": "处理中", "pending": "待处理", "failed": "失败"}
PAGE_STATUS = {"ready": "已提取", "needs_review": "含图待复核", "blank": "空白页"}
JOB_STATUS = {"queued": "排队中", "running": "进行中", "succeeded": "已完成", "failed": "失败"}
TIME_ZONE = timezone(timedelta(hours=8))
ENDPOINT = "/api/knowledge/documents"
STYLE = """
<style>
  .st-key-kb_hero [data-testid="stVerticalBlockBorderWrapper"],
  .st-key-kb_hero[data-testid="stVerticalBlockBorderWrapper"] {
    border: 0;
  }
  .st-key-kb_hero {
    background: linear-gradient(112deg, #132b38 0%, #174e56 100%);
    border-radius: 1rem;
    padding: .7rem 1.1rem;
  }
  .st-key-kb_hero h1 { color: #f7fffe; padding: 0; font-size: clamp(1.9rem, 4vw, 2.6rem); }
  .st-key-kb_hero p { color: #e0f3f2; font-size: .95rem; margin: 0; padding-bottom: .7rem; }
  .st-key-nav_knowledge button[data-testid="stBaseButton-primary"] {
    background: #174e56; border-color: #174e56;
  }
  .st-key-kb_metrics [data-testid="stMetric"] { min-width: 0; }
  .st-key-kb_metrics [data-testid="stMetricLabel"] p { font-weight: 600; }
  .st-key-kb_metrics [data-testid="stMetricValue"] { font-variant-numeric: tabular-nums; }
  .st-key-kb_document_rows { overflow-x: auto; }
  .st-key-kb_document_rows [data-testid="stHorizontalBlock"] { min-width: 48rem; }
  .st-key-kb_catalog h2, .st-key-kb_detail h2 { font-size: 1.3rem; padding-block: 0; }
  .st-key-kb_detail [data-testid="stHeading"] { overflow-wrap: anywhere; }
</style>
"""


def local_time(value):
    if not value:
        return "—"
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(TIME_ZONE).strftime("%Y-%m-%d %H:%M")


def reset_library_page():
    st.session_state.kb_page = 1


def render_summary(counts):
    with st.container(key="kb_metrics"):
        values = [
            ("全部资料", counts["total"]), ("已就绪", counts.get("ready", 0)),
            ("待处理 / 处理中", counts.get("pending", 0) + counts.get("processing", 0)),
            ("失败", counts.get("failed", 0)),
        ]
        for column, (label, number) in zip(st.columns(4), values, strict=True):
            column.metric(label, number, border=True)


def render_upload(base, max_mb, max_pages, job_topics):
    state = st.session_state
    with st.expander("导入资料", icon=":material/upload_file:"):
        st.caption(f"可一次选择多份 PDF 或 UTF-8 Markdown（.md），每份最多 {max_mb} MiB。PDF 需有文字层，最多 {max_pages} 页。")
        topic = st.selectbox(
            "岗位主题", [None, *job_topics], format_func=lambda value: value or "未分类",
            key="kb_upload_topic", help="本次选择的资料均归入同一岗位，可在资料列表中逐份调整。",
        )
        uploader_key = f"kb_upload_{state.get('kb_upload_epoch', 0)}"
        files = st.file_uploader(
            "选择 PDF 或 Markdown 文件", type=["pdf", "md"], accept_multiple_files=True, key=uploader_key,
            max_upload_size=max_mb,
        )
        if st.button("开始导入", type="primary", disabled=not files, key="kb_import"):
            progress = st.progress(0, text="正在导入资料…")
            results, failures, added = [], 0, 0
            for index, file in enumerate(files, 1):
                progress.progress((index - 1) / len(files), text=f"正在处理第 {index} 份，共 {len(files)} 份…")
                try:
                    result = api.request(base, "POST", ENDPOINT, data={"topic": topic} if topic else None, files={
                        "file": (file.name, file.getvalue(), file.type or "application/octet-stream"),
                    })
                    if result["status"] == "duplicate":
                        results.append((file.name, "已入库，已跳过"))
                    else:
                        added += 1
                        results.append((file.name, f"导入成功 · {result['chunk_count']} 个分块"))
                except api.APIError as exc:
                    failures += 1
                    results.append((file.name, "失败 · " + str(exc)))
            state.kb_upload_results = results
            if not failures:
                state.kb_upload_epoch = state.get("kb_upload_epoch", 0) + 1
            if added:
                reset_library_page()
                for key in ("kb_query", "kb_status", "kb_topic"):
                    state.pop(key, None)
            st.rerun()

    if state.get("kb_upload_results"):
        with st.container(border=True, key="kb_import_results"):
            st.markdown("**最近导入**")
            for filename, message in state.kb_upload_results:
                st.text(f"{filename} · {message}")


def source_length(document):
    if document.get("media_type") == "text/markdown":
        return f"{document.get('line_count') or 0} 行"
    return f"{document['page_count']} 页"


def render_document(base, document_id):
    endpoint = f"{ENDPOINT}/{document_id}"
    detail = api.request(base, "GET", endpoint)
    with st.container(key="kb_detail", border=True):
        st.subheader(detail["filename"])
        st.caption(" · ".join((
            STATUS.get(detail["status"], detail["status"]),
            detail["topic"] or "未分类",
            source_length(detail),
            f"{detail['chunk_count']} 个分块",
        )))
        error = detail["error"] or (detail["job"] or {}).get("error")
        if error:
            st.error(error)

        info, download = st.columns([3, 2], vertical_alignment="center")
        summary = []
        if detail["embedding_model"]:
            summary.append("向量模型 " + detail["embedding_model"])
        if detail["indexed_chunks"] is not None:
            summary.append(f"{detail['indexed_chunks']} 个可检索分块")
        if detail["job"]:
            job = detail["job"]
            summary.append(f"入库任务 {JOB_STATUS.get(job['status'], job['status'])} · {job['progress']}%")
        if summary:
            info.text(" / ".join(summary))
        if download.button("获取原始文件", key=f"kb_fetch_{document_id}", icon=":material/download:"):
            data = api.request(base, "GET", endpoint + "/original")
            download.download_button("保存到本机", data=data, file_name=detail["filename"],
                                     mime=detail.get("media_type"), on_click="ignore")

        if detail.get("media_type") == "text/markdown":
            if not detail.get("line_count"):
                st.info("这份资料暂无可查看的原文。")
                return
            start = st.number_input("原文起始行", min_value=1, max_value=detail["line_count"],
                                    key=f"kb_source_line_{document_id}")
            source = api.request(base, "GET", endpoint + "/text", params={"start": start})
            st.caption(line_label(source["line_start"], source["line_end"]))
            st.text_area("Markdown 原文", source["text"], height=250, disabled=True,
                         key=f"kb_markdown_{document_id}_{start}")
            return

        pages = {page["number"]: page["status"] for page in detail["pages"]}
        if not pages:
            st.info("这份资料暂无已提取的页面。")
            return
        number = st.selectbox(
            "原文页码", list(pages),
            format_func=lambda item: f"第 {item} 页 · {PAGE_STATUS.get(pages[item], pages[item])}",
            key=f"kb_source_page_{document_id}",
        )
        source = api.request(base, "GET", f"{endpoint}/pages/{number}")
        if source["status"] == "needs_review":
            st.warning("本页含图，图中内容请打开原始文件核对。")
        if source["text"]:
            st.text_area("提取原文", source["text"], height=250, disabled=True, key=f"kb_text_{document_id}_{number}")
        else:
            st.info("本页没有可显示的提取文字。")


def render_catalog(base, rows, job_topics, total):
    widths = (3.2, 1.75, 1, 1.2, 1.6, .9)
    changes = []
    generation = st.session_state.get("kb_edit_generation", 0)
    with st.form("kb_catalog_form", border=False, enter_to_submit=False):
        info, actions = st.columns([4, 1], vertical_alignment="center")
        info.caption(f"共 {total} 份 · 可直接修改当前页的文件名和岗位主题")
        save = actions.form_submit_button("保存修改", key="kb_save_changes", type="primary", width="stretch")
        height = min(500, 48 + 57 * len(rows))
        with st.container(key="kb_document_rows", height=height, border=False):
            headers = ("文件名", "岗位主题", "状态", "原文长度 / 分块", "入库时间（北京）", "原文")
            for column, label in zip(st.columns(widths), headers, strict=True):
                column.caption(label)
            for row in rows:
                document_id = row["id"]
                columns = st.columns(widths, vertical_alignment="center")
                current_topic = row["topic"] or None
                options = list(dict.fromkeys([None, *job_topics, current_topic]))
                filename = columns[0].text_input(
                    "文件名", value=row["filename"], max_chars=255,
                    key=f"kb_edit_filename_{document_id}_{generation}", label_visibility="collapsed",
                )
                topic = columns[1].selectbox(
                    "岗位主题", options, index=options.index(current_topic),
                    format_func=lambda value: value or "未分类",
                    key=f"kb_edit_topic_{document_id}_{generation}", label_visibility="collapsed",
                )
                columns[2].caption(STATUS.get(row["status"], row["status"]))
                columns[3].caption(f"{source_length(row)} / {row['chunk_count']} 块")
                columns[4].caption(local_time(row["indexed_at"]))
                if columns[5].form_submit_button("详情", key=f"kb_open_{document_id}", type="tertiary"):
                    st.session_state.kb_detail_id = document_id

                change = {"id": document_id}
                if filename != row["filename"]:
                    change["filename"] = filename
                if topic != current_topic:
                    change["topic"] = topic
                if len(change) > 1:
                    changes.append(change)
    if save:
        if not changes:
            st.info("当前页没有待保存的修改。")
            return
        api.request(base, "PATCH", ENDPOINT, json=changes)
        st.session_state.kb_edit_generation = generation + 1
        st.session_state.kb_edit_message = f"已保存 {len(changes)} 份资料。"
        st.rerun()


def knowledge_page(base):
    st.html(STYLE)
    with st.container(key="kb_hero"):
        st.title("知识库")
        st.markdown("查找面试资料，查看入库状态与原文。")

    state = st.session_state
    try:
        size = state.get("kb_page_size", 20)
        page = state.get("kb_page", 1)
        filters = {"q": state.get("kb_query", ""), "offset": (page - 1) * size, "limit": size}
        if state.get("kb_status"):
            filters["status"] = state.kb_status
        if state.get("kb_topic") is not None:
            filters["topic"] = state.kb_topic
        result = api.request(base, "GET", ENDPOINT, params=filters)
        render_summary(result["counts"])
        render_upload(base, result["upload_max_mb"], result["upload_max_pages"], result["job_topics"])
        topic_options = [None, "", *dict.fromkeys([*result["job_topics"], *result["topics"]])]
        # Keep a selected topic readable even if its last document just disappeared.
        if filters.get("topic") and filters["topic"] not in topic_options:
            topic_options.append(filters["topic"])
        with st.container(key="kb_catalog"):
            word, topic_column, status_column = st.columns([2.2, 1, 1], vertical_alignment="bottom")
            word.text_input(
                "搜索文件名", placeholder="例如 RAG、LangChain", max_chars=120, key="kb_query",
                on_change=reset_library_page,
            )
            topic_column.selectbox(
                "主题", topic_options, key="kb_topic",
                format_func=lambda value: "全部主题" if value is None else value or "未分类",
                on_change=reset_library_page,
            )
            status_column.selectbox(
                "状态", [None, *STATUS], key="kb_status",
                format_func=lambda value: STATUS[value] if value else "全部状态",
                on_change=reset_library_page,
            )

        with st.container(key="kb_results", border=True):
            rows = result["documents"]
            st.subheader("资料列表")
            if state.get("kb_edit_message"):
                st.success(state.pop("kb_edit_message"))

            total = result["total"]
            pages = max(1, (total + size - 1) // size)
            if page > pages:
                state.kb_page = pages
                st.rerun()
            if rows:
                render_catalog(base, rows, result["job_topics"], total)
            else:
                st.info("没有匹配的资料。" if result["counts"]["total"] else "当前账号还没有知识库资料。")

            size_column, _, previous, label, following = st.columns([1.25, 2.2, 1, 1, 1], vertical_alignment="bottom")
            size_column.selectbox("每页显示", [20, 50], key="kb_page_size", on_change=reset_library_page)
            if previous.button("上一页" or page <= 1, width="stretch"):
                state.kb_page = page - 1
                st.rerun()
            label.markdown(f"**{page} / {pages}**")
            if following.button("下一页" or page >= pages, width="stretch"):
                state.kb_page = page + 1
                st.rerun()

        detail_id = state.get("kb_detail_id")
        if any(row["id"] == detail_id for row in rows):
            render_document(base, detail_id)
    except api.APIError as exc:
        st.error(str(exc))
        if exc.request_id:
            st.caption("请求编号 " + exc.request_id)
