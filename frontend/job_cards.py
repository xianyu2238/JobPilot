"""Render validated source fields as cards inside assistant messages."""

import streamlit as st
from zoneinfo import ZoneInfo

from app.schemas.jobs import JobCard


def render_job_cards(cards):
    valid = []
    for card in cards[:3]:
        try:
            valid.append(JobCard.model_validate(card))
        except ValueError:
            st.warning("一条岗位卡片数据不完整，已跳过。")
    if not valid:
        return
    st.caption(f"本次岗位样本 · {len(valid)} 条 · 仅供了解这些职位，不代表市场平均薪资")
    for index, (column, job) in enumerate(zip(st.columns(len(valid)), valid), start=1):
        with column, st.container(border=True):
            st.caption(f"岗位 {index}")
            st.text(job.title)
            st.metric("薪资", job.salary)
            st.text(job.company)
            st.text(job.location)
            st.text(f"经验：{job.experience}\n学历：{job.education}")
            if job.company_info:
                st.text(job.company_info)
            st.caption("岗位要求（原文摘要）")
            st.text(job.requirements[:180] + ("…" if len(job.requirements) > 180 else ""))
            if len(job.requirements) > 180:
                with st.expander("展开岗位要求"):
                    st.text(job.requirements)
            st.link_button("查看原职位", job.source_url, width="stretch")
            fetched = job.fetched_at.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M")
            st.caption(f"来源：{job.source} · 采集于 {fetched}")
