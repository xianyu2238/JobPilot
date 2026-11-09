"""Render validated tool advice in assistant messages."""

import streamlit as st

from app.schemas.advice import AdviceResult


def render_advice_results(results):
    for raw in results[:2]:
        try:
            result = AdviceResult.model_validate(raw)
        except ValueError:
            st.warning("一项建议结果格式不完整，已跳过。")
            continue
        with st.container(border=True):
            st.subheader("简历修改建议" if result.kind == "resume" else "学习计划")
            st.text(result.target)
            if result.basis == "role":
                st.caption("通用岗位方向建议，不代表某家企业的具体要求。")
            elif result.basis == "job_card":
                st.caption("依据搜索岗位摘要，未取得完整 JD。")
            current = st.session_state.get("resume")
            if current and (current["resume_id"] != result.resume_id or current["revision"] != result.resume_revision):
                st.warning("个人信息已更新，这份建议仅供历史参考，建议重新分析。")
            else:
                st.caption("基于生成时已保存的个人信息")
            st.write(result.overview)
            if result.kind == "resume":
                for index, item in enumerate(result.resume_suggestions, start=1):
                    st.markdown(f"**{index}. {item.target}** · {item.priority}优先级")
                    st.write(item.reason)
                    st.write(item.action)
                    with st.expander(f"查看第 {index} 条建议依据"):
                        if item.original_quote:
                            st.caption("个人信息依据")
                            st.text(item.original_quote)
                        st.caption("目标岗位依据" if result.basis != "role" else "通用方向")
                        st.text(item.jd_quote)
            else:
                if not result.learning_suggestions:
                    st.info("当前未发现明确的新增学习项，可先巩固已有经验。")
                for index, item in enumerate(result.learning_suggestions, start=1):
                    st.markdown(f"**{index}. {item.topic}** · {item.priority}优先级")
                    st.write(item.task)
                    st.caption("预期成果：" + item.deliverable)
                    with st.expander(f"查看第 {index} 项学习依据"):
                        st.text(item.jd_quote)
            if result.source_url:
                st.link_button("查看目标岗位原文", result.source_url)
            if result.warnings:
                with st.expander("结果说明与待核对事项"):
                    for warning in result.warnings:
                        st.text(warning)
