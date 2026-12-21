"""Render incremental Agent text, progress and validated advice previews."""

import time

import streamlit as st

from frontend.advice_results import render_advice_results


def stream_reply(request, base, path, payload):
    progress_area = st.empty()
    answer_area = st.empty()
    advice_area = st.empty()
    progress_area.caption("助手正在处理…")
    steps, previews, answer = {}, {}, ""
    last_render = 0.0

    def on_event(event, data):
        nonlocal answer, last_render
        if event == "progress":
            icons = {"running": "⏳", "completed": "✓", "failed": "✗", "needs_input": "…", "skipped": "—"}
            steps[data["key"]] = f"{icons.get(data['status'], '')} {data['message']}"
            progress_area.markdown("  \n".join(steps.values()))
        elif event == "delta":
            answer += data["text"]
            now = time.monotonic()
            if now - last_render >= 0.05:
                answer_area.markdown(answer + "▌")
                last_render = now
        elif event == "reset":
            answer = ""
            last_render = 0.0
            answer_area.empty()
        elif event == "advice":
            if data["results"]:
                previews[data["key"]] = data["results"]
            else:
                previews.pop(data["key"], None)
            if previews:
                with advice_area.container():
                    for results in previews.values():
                        render_advice_results(results)
            else:
                advice_area.empty()

    try:
        response = request(base, "POST", path, json=payload, on_event=on_event)
    finally:
        progress_area.empty()
        answer_area.empty()
        advice_area.empty()
    answer_area.markdown(response["answer"])
    render_advice_results(response.get("advice_results", []))
    return response
