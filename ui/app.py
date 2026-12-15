"""Streamlit UI shell (identical for every domain). Everything domain-specific comes from GET /v1/domain."""
import os
import sys
from pathlib import Path

# Support direct launches from either app.py or ui/app.py on Streamlit Cloud.
# Preserve a valid domain override, but ignore unrelated platform environment values.
domains_dir = Path(__file__).resolve().parent.parent / "domains"
configured_domain = os.environ.get("APP_DOMAIN", "logistics")
if not (domains_dir / configured_domain / "domain.yaml").is_file():
    os.environ["APP_DOMAIN"] = "logistics"
# This focused RouteSphere app uses an in-process API unless external mode is
# explicitly requested; stale hosted APP_API_URL values must not break launch.
if os.environ.get("APP_USE_EXTERNAL_API") != "1":
    os.environ["APP_UI_INPROC"] = "1"
else:
    os.environ["APP_UI_INPROC"] = "0"

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import streamlit as st  # noqa: E402

from ui.client import login, make_client, stream_ask  # noqa: E402

st.set_page_config(page_title="AI Core Engine", page_icon="🧭", layout="wide")


@st.cache_resource
def client():
    return make_client()


c = client()

# ---------------------------------------------------------------- sidebar: identity
with st.sidebar:
    st.header("Session")
    tenant = st.selectbox("Tenant", ["acme", "globex"])
    roles = c.get("/v1/dev/roles").json()["roles"]
    role = st.selectbox("Role", roles)
    user = st.text_input("User id", f"{role}-1")
    headers = login(c, tenant, user, role)
    info = c.get("/v1/domain", headers=headers).json()
    st.caption(f"Scopes: {', '.join(info['your_scopes'])}")
    st.caption(f"Prompt qa@{info['prompt_versions']['qa']} · AI {'on' if info['flags']['ai_enabled'] else 'OFF'} · Agent {'on' if info['flags']['agent_enabled'] else 'OFF'}")

st.title(info["title"])
st.caption(info["description"])
scopes = set(info["your_scopes"])
tabs = st.tabs(["Assistant", "Agent actions", "Records", "Approvals", "Audit & ops"])

# ---------------------------------------------------------------- assistant
with tabs[0]:
    st.session_state.setdefault("history", [])
    for turn in st.session_state["history"]:
        with st.chat_message(turn["who"]):
            st.markdown(turn["text"])
            if turn.get("citations"):
                with st.expander(f"Sources ({len(turn['citations'])})"):
                    for ct in turn["citations"]:
                        st.markdown(f"**[{ct['tag']}] {ct['title']}** · `{ct['source_ref']}` · score {ct['score']}")
                        st.caption(ct["snippet"])
    q = st.chat_input("Ask about authorized records (generated answers are suggestions, not verified facts)") if "ask" in scopes else None
    if q:
        st.session_state["history"].append({"who": "user", "text": q})
        with st.chat_message("user"):
            st.markdown(q)
        with st.chat_message("assistant"):
            box, acc, done = st.empty(), "", None
            box.markdown("_thinking…_")  # loading state; pressing any widget interrupts the script = cancel
            try:
                for ev, data in stream_ask(c, headers, q):
                    if ev == "token":
                        acc += data["text"]
                        box.markdown(acc + "▌")
                    elif ev == "done":
                        done = data
                    elif ev == "error":
                        box.error(f"Request failed ({data['status']}). Core records still work in the Records tab.")
            except Exception as e:  # network/provider failure -> error state, never a stack trace
                box.error("The assistant is unavailable right now. Core records still work in the Records tab.")
            if done:
                box.markdown(done["answer"])
                for w in done["warnings"]:
                    st.warning(w.replace("_", " "))
                if done.get("verified_facts"):
                    st.success("**Verified from authorized records (computed, not generated):**\n\n" + "\n".join("- " + v for v in done["verified_facts"]))
                st.caption(f"{done['label']} · confidence {done['confidence']} · correlation `{done['correlation_id']}`")
                st.session_state["history"].append({"who": "assistant", "text": done["answer"], "citations": done["citations"]})
                st.session_state["last_cid"] = done["correlation_id"]
    if st.session_state.get("last_cid"):
        col1, col2, col3 = st.columns([1, 1, 4])
        fb = None
        if col1.button("👍 Helpful"):
            fb = 1
        if col2.button("👎 Wrong"):
            fb = -1
        correction = col3.text_input("Correct the answer (optional)", key="corr")
        if fb is not None:
            c.post("/v1/feedback", json={"correlation_id": st.session_state["last_cid"], "rating": fb, "correction": correction or None}, headers=headers)
            st.toast("Feedback recorded")
    if st.button("Clear conversation"):
        st.session_state["history"] = []
        st.rerun()

# ---------------------------------------------------------------- agent
with tabs[1]:
    st.subheader("Agent team (tools + human approval)" if info["agent_mode"] == "multi" else "Agent (tools + human approval)")
    if info["agent_mode"] == "multi":
        st.caption("A supervisor splits your request between research, lookup and action agents; a reviewer checks the "
                   "results. Separate parts with ';' or 'and then'.")
    tools = c.get("/v1/tools", headers=headers).json().get("tools", []) if "tools:read" in scopes else []
    for t in tools:
        kind = "🔒 write (needs approval)" if not t["annotations"]["readOnlyHint"] else "👁 read-only"
        st.markdown(f"- **{t['name']}** — {t['description']} ({kind})")
    ex = next((t for t in tools), None)
    goal = st.text_input("Ask the agent to do something", key="agent_q")
    if st.button("Run agent") and goal:
        run = c.post("/v1/agent/runs", json={"question": goal}, headers=headers).json()
        if run.get("tasks"):
            st.dataframe([{k: t[k] for k in ("id", "agent", "input", "status")} for t in run["tasks"]],
                         width="stretch")
        st.json({k: run.get(k) for k in ("status", "answer", "approval_id", "trace", "warnings", "error")})
        if run.get("status") == "awaiting_approval":
            st.info("A human with approval rights must approve this in the Approvals tab. The run is checkpointed and will resume.")
    rid = st.text_input("Resume run id")
    if st.button("Resume") and rid:
        st.json(c.post(f"/v1/agent/runs/{rid}/resume", headers=headers).json())

# ---------------------------------------------------------------- records
with tabs[2]:
    if "records:read" in scopes:
        st.dataframe(c.get("/v1/records", headers=headers).json()["records"], width="stretch")
        st.caption("This is the core, non-AI workflow: it keeps working if the model, vector store or agent is down.")

# ---------------------------------------------------------------- approvals
with tabs[3]:
    if "tools:approve" in scopes:
        for ap in c.get("/v1/approvals", headers=headers).json()["approvals"]:
            with st.container(border=True):
                st.markdown(f"**{ap['tool']}** · status `{ap['status']}` · proposed by `{ap['proposed_by']}`")
                st.code(ap["args"])
                if ap["status"] == "pending":
                    why = st.text_input("Rationale", key="why" + ap["id"])
                    a, b = st.columns(2)
                    if a.button("Approve", key="a" + ap["id"]):
                        st.json(c.post(f"/v1/approvals/{ap['id']}/approve", json={"rationale": why}, headers=headers).json())
                    if b.button("Reject", key="r" + ap["id"]):
                        st.json(c.post(f"/v1/approvals/{ap['id']}/reject", json={"rationale": why}, headers=headers).json())
                elif ap["status"] == "executed" and not ap["compensated"]:
                    if st.button("Undo (compensate)", key="u" + ap["id"]):
                        st.json(c.post(f"/v1/approvals/{ap['id']}/compensate", headers=headers).json())
    else:
        st.info("Your role cannot approve actions.")

# ---------------------------------------------------------------- audit
with tabs[4]:
    if "audit:read" in scopes:
        st.dataframe(c.get("/v1/audit?limit=100", headers=headers).json()["events"], width="stretch")
    if "ops:read" in scopes:
        b = c.get("/v1/ops/budget", headers=headers).json()
        st.metric("p95 latency (ms)", b["p95_latency_ms"])
        st.metric("Tokens today", f"{b['tokens_used_today']} / {b['tenant_budget']}")
        for a in b["alerts"]:
            st.error(f"ALERT {a['alert']}: {a['value']} > {a['threshold']}")
