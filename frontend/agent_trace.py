"""Show the trace reference for an operational error."""

import streamlit as st


def render_trace_link(trace_id, trace_url):
    if trace_url:
        st.link_button("在 Langfuse 查看 Trace", trace_url)
    if trace_id:
        st.caption("Trace ID " + trace_id)
