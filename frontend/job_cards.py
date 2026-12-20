"""Render validated source fields as cards inside assistant messages."""

import streamlit as st
from zoneinfo import ZoneInfo

from app.schemas.jobs import JobCard


def render_job_cards(cards):
    valid = []
    for card in cards:
        try:
            valid.append(JobCard.model_validate(card))
        except ValueError:
            st.warning("一条岗位卡片数据不完整，已跳过。")
    if not valid:
        return
    st.caption(f"本次岗位样本 · {len(valid)} 条 · 仅供了解这些职位，不代表市场平均薪资")
    for start in range(0, len(valid), 3):
        columns = st.columns(3)
        for offset, job in enumerate(valid[start:start + 3]):
            with columns[offset], st.container(border=True, gap="small"):
                st.caption(f"岗位 {start + offset + 1}")
                with st.container(height=204, border=False, gap="xxsmall"):
                    st.text(job.title)
                    st.metric("薪资", job.salary)
                    st.text(job.company)
                    st.text(job.location)
                    st.text(f"经验：{job.experience} · 学历：{job.education}")
                with st.popover("岗位详情", width="stretch"):
                    st.text(job.title)
                    if job.company_info:
                        st.text(job.company_info)
                    st.caption("职位描述（原文）" if job.job_description else "岗位要求（搜索列表摘要）")
                    st.text(job.job_description or job.requirements)
                    fetched = job.fetched_at.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M")
                    st.caption(f"来源：{job.source} · 采集于 {fetched}")
                st.link_button("查看原职位", job.source_url, width="stretch")
