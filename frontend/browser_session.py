"""Exchange the current session with the local browser over a trusted origin."""

import streamlit as st


browser_cookie = st.components.v2.component(
    "jobpilot_browser_session",
    css=":host { display: none; }",
    js=r"""
let lastAction;
let operations = Promise.resolve();
const loopback = new Set(["127.0.0.1", "localhost", "[::1]"]);

async function apply(data) {
    const endpoint = new URL(data.url);
    if (loopback.has(endpoint.hostname) && loopback.has(window.location.hostname)) {
        endpoint.hostname = window.location.hostname;
    }
    if (endpoint.hostname !== window.location.hostname ||
        endpoint.protocol !== window.location.protocol) {
        return false;
    }
    const headers = data.method === "POST" ? {Authorization: "Bearer " + data.token} : {};
    const response = await fetch(endpoint, {
        method: data.method,
        headers,
        credentials: "include",
        cache: "no-store",
        redirect: "error",
        signal: AbortSignal.timeout(8000),
    });
    return response.ok;
}

export default function({data, setTriggerValue}) {
    if (!data || lastAction === data.id) return;
    lastAction = data.id;
    operations = operations.then(async () => {
        const ok = await apply(data).catch(() => false);
        setTriggerValue("complete", {id: data.id, ok});
    });
}
""",
)
