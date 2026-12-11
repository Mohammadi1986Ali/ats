"""Shared job-title filter that sends edits after a short typing pause."""

import streamlit as st

_search_input = st.components.v2.component(
    "ats_job_title_search",
    html="""
<div class="ats-live-search">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor"
         stroke-width="1.8" stroke-linecap="round" aria-hidden="true">
        <circle cx="10.5" cy="10.5" r="5.5"></circle>
        <path d="m15 15 4 4"></path>
    </svg>
    <input type="search" aria-label="Search by job title" placeholder="Search by job title"
           autocomplete="off" spellcheck="false">
</div>
""",
    js="""
const edits = new WeakMap();
export default function ({parentElement, data, setStateValue}) {
    const input = parentElement.querySelector("input");
    let edit = edits.get(input);
    if (!edit) {
        input.value = data.value;
        edit = { lastSent: input.value, timer: null };
        edits.set(input, edit);
    }
    // A server rerender must not replace text the person is still typing.
    edit.send = setStateValue;
    const queue = () => {
        clearTimeout(edit.timer);
        edit.timer = setTimeout(() => {
            if (!input.isConnected || input.value === edit.lastSent) return;
            edit.lastSent = input.value;
            edit.send("value", input.value);
        }, 180);
    };
    input.oncompositionstart = () => clearTimeout(edit.timer);
    input.oncompositionend = queue;
    input.oninput = (event) => {
        if (!event.isComposing) queue();
    };
}
""",
    isolate_styles=False,
)


def job_title_search(key, *, on_change=None):
    state = st.session_state.get(key, {})
    value = state.get("value", "") if isinstance(state, dict) else ""
    result = _search_input(
        key=key, data={"value": value}, default={"value": ""},
        on_value_change=on_change or (lambda: None),
    )
    return (result.value or "").strip().casefold()
