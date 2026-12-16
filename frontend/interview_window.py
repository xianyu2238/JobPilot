"""Open the authenticated interview in a separate browser window."""

import streamlit as st


window_control = st.components.v2.component(
    "jobpilot_interview_window",
    html='<div data-interview-control hidden><button type="button"></button> <a hidden target="_blank" rel="noopener">在新标签页打开</a></div>',
    css="""
div[hidden], a[hidden] { display: none; }
button {
    font: inherit;
    color: var(--st-text-color, inherit);
    background: var(--st-background-color, transparent);
    border: 1px solid var(--st-border-color, #d9e5de);
    border-radius: 0.5rem;
    padding: 0.45rem 0.85rem;
    cursor: pointer;
}
button:hover { border-color: var(--st-primary-color, #087654); background: #eff9f3; }
button:focus-visible { outline: 3px solid #329a78; outline-offset: 2px; }
button:active { background: #e2f4e9; }
a { font: inherit; }
""",
    js=r"""
const windows = new Map();
const channelName = "jobpilot-interview-complete";
const interviewId = /^interview_[0-9a-f]{32}$/;

export default function({data, parentElement, setTriggerValue}) {
    const panel = parentElement.querySelector("[data-interview-control]");
    const button = panel.querySelector("button");
    const fallback = panel.querySelector("a");
    panel.hidden = true;
    fallback.hidden = true;
    button.onclick = null;

    if (data.mode === "listen") {
        if (typeof BroadcastChannel === "undefined") return;
        const channel = new BroadcastChannel(channelName);
        channel.onmessage = ({data: message}) => {
            if (message && typeof message.id === "string" && interviewId.test(message.id) && typeof message.chat === "string") {
                setTriggerValue("completed", message);
            }
        };
        return () => channel.close();
    }

    if (!interviewId.test(data.id)) return;
    panel.hidden = false;
    button.textContent = data.label;
    if (data.mode === "open") {
        const url = new URL(window.location.href);
        url.search = "";
        url.hash = "";
        url.searchParams.set("interview_window", data.id);
        fallback.href = url.href;
        button.onclick = () => {
            const existing = windows.get(data.id);
            if (existing && !existing.closed) {
                existing.focus();
                return;
            }
            const popup = window.open(url.href, "_blank", "popup,width=980,height=860,resizable=yes,scrollbars=yes");
            fallback.hidden = Boolean(popup);
            if (popup) {
                popup.opener = null;
                windows.set(data.id, popup);
                popup.focus();
            }
        };
        return;
    }

    button.onclick = () => window.close();
    if (data.mode === "complete") {
        if (data.chat && typeof BroadcastChannel !== "undefined") {
            const channel = new BroadcastChannel(channelName);
            channel.postMessage({id: data.id, chat: data.chat});
            channel.close();
        }
        const timer = window.setTimeout(() => window.close(), 300);
        return () => window.clearTimeout(timer);
    }
}
""",
)


def open_window(interview_id, key, label="打开面试窗口"):
    window_control(data={"mode": "open", "id": interview_id, "label": label}, key=key)


def listen_for_completion():
    result = window_control(data={"mode": "listen"}, key="interview_completion_listener",
                            on_completed_change=lambda: None)
    return result.completed


def close_window(interview_id, *, completed_here=False, chat_id=None):
    window_control(data={"mode": "complete" if completed_here else "close", "id": interview_id,
                         "chat": chat_id, "label": "关闭面试窗口"}, key="interview_close_window")
