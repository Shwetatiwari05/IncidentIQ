"""IncidentIQ dashboard: live view of incidents, the agent's investigation, and approvals.

Run from the project root, with the webhook server running:
    streamlit run dashboard/app.py
"""
import html
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx
import streamlit as st

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import config  # noqa: E402

CFG = config.load()
API = os.getenv("INCIDENTIQ_API", "http://localhost:8080")
ALERTMANAGER_URL = os.getenv("ALERTMANAGER_URL", CFG["alertmanager_url"])
APPROVAL_TIMEOUT = int(os.getenv("APPROVAL_TIMEOUT_SECONDS", "600"))
ALERT_TYPES = ["HighLatency", "HighErrorRate", "ServiceDown"]

STATUS = {  # status -> (label, colour)
    "investigating": ("Investigating", "blue"),
    "awaiting_approval": ("Awaiting approval", "amber"),
    "completed": ("Completed", "green"),
    "failed": ("Failed", "red"),
    "abandoned": ("Abandoned", "gray"),
}
CONFIDENCE = {"high": (90, "#34C77B"), "medium": (60, "#F5A623"), "low": (30, "#F0616D")}
EVENT_STYLES = [  # (start of the event text, Tabler icon, colour)
    ("Alert received", "bell", "amber"),
    ("Plan ready", "compass", "gray"),
    ("Calling", "tool", "blue"),
    ("Result", "file-text", "gray"),
    ("Investigation finished", "search", "gray"),
    ("Root cause", "target", "red"),
    ("Evidence verified", "circle-check", "green"),
    ("Verification failed", "alert-triangle", "amber"),
    ("Proposed fix", "tools", "purple"),
    ("Waiting for human approval", "hourglass", "amber"),
    ("Approved", "thumb-up", "green"),
    ("Rejected", "thumb-down", "red"),
    ("No answer", "clock-x", "red"),
    ("Action result", "bolt", "green"),
    ("Report ready", "file-report", "green"),
    ("Problem on", "pin", "amber"),
    ("Related alert", "link", "amber"),
    ("Failed", "circle-x", "red"),
    ("Server restarted", "refresh", "gray"),
]
EVIDENCE_KINDS = {  # evidence id prefix -> (Tabler icon, label)
    "metric": ("chart-line", "Metric"),
    "log": ("notes", "Log line"),
    "deploy": ("rocket", "Deploy"),
    "incident": ("history", "Past incident"),
    "topology": ("affiliate", "Topology"),
}

CSS = """
<style>
@import url("https://cdn.jsdelivr.net/npm/@tabler/icons-webfont@3/dist/tabler-icons.min.css");
.block-container {padding-top: 3.2rem; max-width: 1450px;}
header[data-testid="stHeader"] {background: transparent;}
.ti {line-height: 1; vertical-align: -2px;}
.iq-header {display:flex; align-items:center; justify-content:space-between; margin-bottom:.6rem;}
.iq-title {font-size:1.75rem; font-weight:700; letter-spacing:-.02em; display:flex; align-items:center; gap:10px;}
.iq-title .ti {color:#A99CFF; font-size:1.8rem;}
.iq-sub {color:#8B93A7; font-size:.88rem;}
.side-title {font-size:1.15rem; font-weight:700; display:flex; align-items:center; gap:8px;}
.side-title .ti {color:#A99CFF; font-size:1.3rem;}
.pills {display:flex; gap:8px; align-items:center;}
.section {color:#8B93A7; font-size:.78rem; text-transform:uppercase; letter-spacing:.08em; margin:.2rem 0 .5rem;}
.metrics {display:grid; grid-template-columns:repeat(4, minmax(0,1fr)); gap:14px; margin:.4rem 0 1.3rem;}
.metric {background:#161B26; border:1px solid #232A3A; border-radius:14px; padding:14px 16px;}
.metric .label {color:#8B93A7; font-size:.8rem; display:flex; align-items:center; gap:6px;}
.metric .label .ti {font-size:1rem;}
.metric .value {font-size:1.75rem; font-weight:700; margin-top:2px;}
.metric .hint {color:#5F6880; font-size:.74rem;}
.badge {padding:3px 10px; border-radius:999px; font-size:.72rem; font-weight:600; white-space:nowrap;
        display:inline-flex; align-items:center; gap:6px;}
.blue {background:rgba(77,141,255,.15); color:#7FB0FF;}
.amber {background:rgba(245,166,35,.15); color:#F5B54A;}
.green {background:rgba(52,199,123,.15); color:#5BD69A;}
.red {background:rgba(240,97,109,.15); color:#FF8A94;}
.gray {background:rgba(139,147,167,.15); color:#A3AABB;}
.purple {background:rgba(124,108,242,.18); color:#A99CFF;}
.live {width:7px; height:7px; border-radius:50%; background:currentColor; box-shadow:0 0 0 3px rgba(91,214,154,.18);}
.inc-top {display:flex; justify-content:space-between; align-items:center; gap:8px;}
.inc-title {font-weight:600; font-size:.9rem;}
.inc-meta {color:#7A8299; font-size:.75rem; margin-top:3px;}
.inc-cause {color:#C9CEDA; font-size:.78rem; margin-top:4px;}
.detail-title {font-size:1.3rem; font-weight:700; letter-spacing:-.01em;}
.card {background:#161B26; border:1px solid #232A3A; border-radius:14px; padding:16px 18px; margin:12px 0;}
.card.approval {border-color:rgba(245,166,35,.55); background:rgba(245,166,35,.06);}
.card .label {color:#8B93A7; font-size:.78rem; margin-bottom:4px;}
.ap-title {font-weight:700; font-size:1rem; margin-bottom:6px; display:flex; align-items:center; gap:8px; color:#F5B54A;}
.ap-body {font-size:.92rem;}
.rc-row {display:flex; align-items:center; gap:10px; flex-wrap:wrap;}
.rc-service {font-size:1.5rem; font-weight:700;}
.rc-summary {color:#C9CEDA; font-size:.9rem; margin:8px 0 12px; line-height:1.55;}
.bar {height:8px; background:#232A3A; border-radius:99px; overflow:hidden; margin-top:4px;}
.bar > div {height:100%; border-radius:99px;}
.split {display:flex; justify-content:space-between; font-size:.8rem; color:#8B93A7;}
.pending {display:flex; align-items:center; gap:8px; font-size:.9rem;}
.spin {animation: spin 1.2s linear infinite; display:inline-block;}
@keyframes spin {to {transform: rotate(360deg);}}
.tl {margin-left:12px; border-left:2px solid #232A3A; padding-left:22px;}
.tl-item {position:relative; padding:6px 0 8px;}
.tl-dot {position:absolute; left:-35px; top:6px; width:24px; height:24px; border-radius:50%;
         display:flex; align-items:center; justify-content:center; font-size:14px;}
.tl-time {color:#5F6880; font-size:.72rem; font-family:ui-monospace, monospace;}
.tl-text {font-size:.88rem;}
.tl-text.result {font-family:ui-monospace, monospace; font-size:.75rem; color:#8B93A7; word-break:break-all;}
.ev-row {display:grid; grid-template-columns:22px 1fr auto; gap:12px; padding:10px 0;
         border-bottom:1px solid #1F2534; align-items:start;}
.ev-id {font-family:ui-monospace, monospace; font-size:.74rem; color:#A3AABB; background:#1B2130;
        padding:2px 8px; border-radius:6px; white-space:nowrap;}
.ok {color:#5BD69A; font-size:1.05rem;} .bad {color:#FF8A94; font-size:1.05rem;}
.warn {color:#F5B54A;}
.legend {display:flex; gap:14px; color:#8B93A7; font-size:.78rem; margin-top:4px;}
.dot {display:inline-block; width:10px; height:10px; border-radius:3px; margin-right:5px; vertical-align:-1px;}
.empty {text-align:center; color:#8B93A7; padding:4rem 1rem;}
.empty .ti {font-size:2.4rem; display:block; margin-bottom:10px; color:#5F6880;}
</style>
"""


# ---------- helpers ----------

def esc(value) -> str:
    """Escape text before putting it in HTML (logs and LLM output are untrusted)."""
    return html.escape(str(value or ""))


def icon(name: str, cls: str = "") -> str:
    return f'<i class="ti ti-{name} {cls}" aria-hidden="true"></i>'


def badge(text: str, colour: str, prefix: str = "") -> str:
    return f'<span class="badge {colour}">{prefix}{esc(text)}</span>'


def parse(ts: str | None):
    return datetime.fromisoformat(ts) if ts else None


def seconds_between(start: str | None, end: str | None = None) -> float:
    s = parse(start)
    if not s:
        return 0
    e = parse(end) if end else datetime.now(timezone.utc)
    return max(0.0, (e - s).total_seconds())


def fmt_duration(sec: float) -> str:
    sec = int(sec)
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}h {m}m"
    return f"{m}m {s}s" if m else f"{s}s"


def ago(ts: str | None) -> str:
    return f"{fmt_duration(seconds_between(ts))} ago" if ts else ""


def local(ts: str | None, fmt: str = "%H:%M:%S") -> str:
    t = parse(ts)
    return t.astimezone().strftime(fmt) if t else "–"


def api(method: str, path: str, **kwargs):
    response = httpx.request(method, f"{API}{path}", timeout=10, **kwargs)
    response.raise_for_status()
    return response.json()


def fetch_incidents() -> list[dict]:
    rows = api("GET", "/incidents", params={"limit": 30})
    return [api("GET", f"/incidents/{row['id']}") for row in rows]


def active_alerts() -> set[str]:
    """Services with an alert firing right now (empty if Alertmanager can't be reached)."""
    try:
        response = httpx.get(f"{ALERTMANAGER_URL}/api/v2/alerts", timeout=3)
        response.raise_for_status()
        return {a.get("labels", {}).get("service") for a in response.json()} - {None}
    except httpx.HTTPError:
        return set()


def event_style(text: str) -> tuple[str, str]:
    for start, name, colour in EVENT_STYLES:
        if text.startswith(start):
            return name, colour
    return "point", "gray"


def error_detail(error: httpx.HTTPStatusError) -> str:
    try:
        return error.response.json().get("detail", str(error))
    except ValueError:
        return str(error)


# ---------- actions ----------

def start_investigation(alertname: str, service: str):
    try:
        result = api("POST", "/investigate", json={"alertname": alertname, "service": service})
        st.session_state.selected = result["started"]
        st.toast(f"Investigation {result['started']} started")
    except httpx.HTTPStatusError as error:
        st.toast(error_detail(error))
    except httpx.HTTPError:
        st.toast("IncidentIQ server is not reachable")


def decide(incident_id: str, approved: bool):
    try:
        api("POST", f"/incidents/{incident_id}/approve", json={"approved": approved})
        st.toast("Fix approved: running it now" if approved else "Fix rejected")
    except httpx.HTTPStatusError as error:
        st.toast(error_detail(error))
    except httpx.HTTPError:
        st.toast("IncidentIQ server is not reachable")
    st.rerun(scope="fragment")


# ---------- page parts ----------

def header(online: bool, alerting: set[str]):
    live = '<span class="live"></span>'
    status = badge("Agent online", "green", live) if online else badge("Agent offline", "red", live)
    alerts = (badge(f"{len(alerting)} service(s) alerting", "amber", icon("alert-triangle"))
              if alerting else badge("No active alerts", "gray", icon("circle-check")))
    st.markdown(f"""
        <div class="iq-header">
          <div><div class="iq-title">{icon("radar-2")}IncidentIQ</div>
               <div class="iq-sub">Agentic incident root-cause analysis · {esc(CFG["name"])}</div></div>
          <div class="pills">{alerts}{status}</div>
        </div>""", unsafe_allow_html=True)


def metrics(incidents: list[dict]):
    waiting = sum(1 for i in incidents if i.get("status") == "awaiting_approval")
    fixed = sum(1 for i in incidents
                if i.get("status") == "completed" and i.get("approved") and i.get("proposal"))
    durations = [seconds_between(i["started_at"], i["finished_at"]) for i in incidents
                 if i.get("status") == "completed" and i.get("finished_at")]
    average = fmt_duration(sum(durations) / len(durations)) if durations else "–"
    cards = [
        ("stack-2", "Incidents", len(incidents), "last 30", ""),
        ("hourglass", "Awaiting approval", waiting, "needs a human", "color:#F5B54A" if waiting else ""),
        ("shield-check", "Fixed by the agent", fixed, "after human approval",
         "color:#5BD69A" if fixed else ""),
        ("clock", "Avg time to close", average, "completed incidents", ""),
    ]
    st.markdown('<div class="metrics">' + "".join(
        f'<div class="metric"><div class="label">{icon(name)}{label}</div>'
        f'<div class="value" style="{style}">{value}</div><div class="hint">{hint}</div></div>'
        for name, label, value, hint, style in cards) + "</div>", unsafe_allow_html=True)


def incident_list(incidents: list[dict]):
    st.markdown('<div class="section">Incidents</div>', unsafe_allow_html=True)
    if not incidents:
        st.caption("No incidents match the filter.")
        return
    with st.container(height=720, border=False):
        for inc in incidents:
            alert = inc.get("alert") or {}
            label, colour = STATUS.get(inc.get("status"), (inc.get("status", "?"), "gray"))
            rca = inc.get("rca") or {}
            cause = (f'{icon("arrow-right")} {esc(rca["root_cause_service"])} '
                     f'({esc(rca["cause_type"])})') if rca else ""
            with st.container(border=True):
                st.markdown(f"""
                    <div class="inc-top">
                      <span class="inc-title">{esc(alert.get("alertname"))} · {esc(alert.get("service"))}</span>
                      {badge(label, colour)}
                    </div>
                    <div class="inc-meta">{esc(inc["id"])} · {ago(inc.get("started_at"))}</div>
                    <div class="inc-cause">{cause}</div>""", unsafe_allow_html=True)
                selected = inc["id"] == st.session_state.selected
                if st.button("Viewing" if selected else "Open", key=f"open-{inc['id']}",
                             type="primary" if selected else "secondary", use_container_width=True):
                    st.session_state.selected = inc["id"]
                    st.rerun(scope="fragment")


def approval_card(inc: dict):
    proposal = inc.get("proposal") or {}
    try:
        would_do = json.loads(proposal.get("preview") or "{}").get("would_do", "")
    except (TypeError, ValueError):
        would_do = ""
    waiting_since = next((e["ts"] for e in reversed(inc.get("events", []))
                          if e["text"].startswith("Waiting for human approval")), None)
    left = max(0, APPROVAL_TIMEOUT - seconds_between(waiting_since))
    service = (proposal.get("args") or {}).get("service", "")
    st.markdown(f"""
        <div class="card approval">
          <div class="ap-title">{icon("shield-lock")}Approval needed</div>
          <div class="ap-body">The agent wants to run <code>{esc(proposal.get("tool"))}</code> on
               <b>{esc(service)}</b>{": " + esc(would_do) if would_do else ""}.</div>
          <div class="inc-meta">Why: {esc(proposal.get("reason"))}</div>
          <div class="inc-meta">{icon("clock")} Rejected automatically in {fmt_duration(left)} if nobody answers.</div>
        </div>""", unsafe_allow_html=True)
    approve, reject, _ = st.columns([1, 1, 2])
    if approve.button("Approve fix", type="primary", key=f"approve-{inc['id']}",
                      use_container_width=True):
        decide(inc["id"], True)
    if reject.button("Reject", key=f"reject-{inc['id']}", use_container_width=True):
        decide(inc["id"], False)


def root_cause_card(inc: dict):
    rca = inc.get("rca")
    if not rca:
        text = (f'{icon("loader-2", "spin")} The agent is still investigating…'
                if inc.get("status") == "investigating" else "No root cause was recorded.")
        st.markdown(f'<div class="card"><div class="label">Root cause</div>'
                    f'<div class="pending">{text}</div></div>', unsafe_allow_html=True)
        return

    check = inc.get("verification") or {}
    verified = (badge("Evidence verified", "green", icon("shield-check")) if check.get("verified")
                else badge("Not verified", "red", icon("shield-x")))
    pct, colour = CONFIDENCE.get(rca.get("confidence"), (30, "#F0616D"))
    action = rca.get("action") or {}
    if action.get("tool") in (None, "none"):
        action_text = "No action needed"
    else:
        action_text = f"<code>{esc(action['tool'])}</code> on <b>{esc(action.get('service'))}</b>"
        if inc.get("approved") is True and inc.get("proposal"):
            action_text += " " + badge("applied", "green", icon("check"))
        elif inc.get("approved") is False:
            action_text += " " + badge("rejected", "red", icon("x"))
    problems = "".join(f'<div class="inc-meta">{icon("alert-triangle", "warn")} {esc(p)}</div>'
                       for p in check.get("problems") or [])

    st.markdown(f"""
        <div class="card">
          <div class="label">Root cause</div>
          <div class="rc-row">
            <span class="rc-service">{esc(rca.get("root_cause_service"))}</span>
            {badge(rca.get("cause_type", ""), "purple")} {verified}
          </div>
          <div class="rc-summary">{esc(rca.get("summary"))}</div>
          <div class="split"><span>Confidence</span><span>{esc(rca.get("confidence"))}</span></div>
          <div class="bar"><div style="width:{pct}%; background:{colour}"></div></div>
          <div class="inc-meta" style="margin-top:12px">Suggested action: {action_text}</div>
          {problems}
        </div>""", unsafe_allow_html=True)


def timeline(events: list[dict]):
    if not events:
        st.caption("No events yet.")
        return
    items = []
    for event in events:
        name, colour = event_style(event["text"])
        cls = "tl-text result" if event["text"].startswith("Result:") else "tl-text"
        items.append(f'<div class="tl-item"><div class="tl-dot {colour}">{icon(name)}</div>'
                     f'<div class="tl-time">{local(event["ts"])}</div>'
                     f'<div class="{cls}">{esc(event["text"])}</div></div>')
    st.markdown(f'<div class="tl">{"".join(items)}</div>', unsafe_allow_html=True)


def evidence(inc: dict):
    claims = (inc.get("rca") or {}).get("claims") or []
    if not claims:
        st.caption("No claims yet.")
        return
    check = inc.get("verification") or {}
    missing = set(check.get("missing") or [])
    rows = []
    for claim in claims:
        eid = claim.get("evidence_id", "")
        name, kind = EVIDENCE_KINDS.get(eid.split(":")[0], ("point", "Evidence"))
        ok = bool(check) and eid not in missing
        mark = icon("circle-check", "ok") if ok else icon("circle-x", "bad")
        rows.append(f'<div class="ev-row"><div>{mark}</div>'
                    f'<div><div class="tl-text">{esc(claim.get("statement"))}</div>'
                    f'<div class="inc-meta">{icon(name)} {kind}</div></div>'
                    f'<div><span class="ev-id">{esc(eid)}</span></div></div>')
    st.markdown("".join(rows), unsafe_allow_html=True)
    st.caption("A green check means the evidence ID was really returned by a tool during this investigation.")


def service_map(root: str | None, alerting: set[str]):
    lines = [
        "digraph G {",
        'bgcolor="transparent"; rankdir=LR; pad=0.3; nodesep=0.35; ranksep=0.7;',
        'node [shape=box style="rounded,filled" fontname="Helvetica" fontsize=12 '
        'color="#2A3142" fillcolor="#1B2130" fontcolor="#C9CEDA" penwidth=1.2 margin="0.25,0.1"];',
        'edge [color="#4A5268" arrowsize=0.7];',
    ]
    for name in CFG["services"]:
        if name == root:
            style = 'fillcolor="#4A1D24" color="#F0616D" fontcolor="#FFD7DA" penwidth=2'
        elif name in alerting:
            style = 'fillcolor="#3D2E12" color="#F5A623" fontcolor="#FFE2B0" penwidth=1.6'
        else:
            style = ""
        lines.append(f'"{name}" [{style}];')
    for name, info in CFG["services"].items():
        for target in (info or {}).get("calls", []):
            lines.append(f'"{name}" -> "{target}";')
    lines.append("}")
    st.graphviz_chart("\n".join(lines), use_container_width=True)
    st.markdown('<div class="legend">'
                '<span><span class="dot" style="background:#F0616D"></span>Root cause</span>'
                '<span><span class="dot" style="background:#F5A623"></span>Alerting now</span>'
                '<span><span class="dot" style="background:#2A3142"></span>Healthy</span>'
                '</div>', unsafe_allow_html=True)


def incident_detail(inc: dict, alerting: set[str]):
    alert = inc.get("alert") or {}
    label, colour = STATUS.get(inc.get("status"), (inc.get("status", "?"), "gray"))
    end = inc.get("finished_at")
    took = fmt_duration(seconds_between(inc.get("started_at"), end))
    st.markdown(f"""
        <div class="detail-title">{esc(alert.get("summary"))}</div>
        <div class="inc-meta">{esc(inc["id"])} · started {local(inc.get("started_at"), "%d %b, %H:%M:%S")}
             · {"took" if end else "running for"} {took} &nbsp; {badge(label, colour)}</div>""",
                unsafe_allow_html=True)

    if inc.get("status") == "awaiting_approval":
        approval_card(inc)
    if inc.get("status") == "failed":
        st.error(inc.get("error") or "The investigation failed.")
    root_cause_card(inc)

    tabs = st.tabs(["Timeline", "Evidence", "Service map", "Plan", "Report"])
    with tabs[0]:
        timeline(inc.get("events", []))
    with tabs[1]:
        evidence(inc)
    with tabs[2]:
        service_map((inc.get("rca") or {}).get("root_cause_service"), alerting)
    with tabs[3]:
        st.markdown(inc.get("plan") or "_No plan yet._")
    with tabs[4]:
        report = inc.get("report")
        if report:
            st.download_button("Download report (.md)", report, file_name=f"{inc['id']}.md")
            st.markdown(report)
        else:
            st.caption("The report appears when the incident is finished.")


# ---------- page ----------

st.set_page_config(page_title="IncidentIQ", page_icon=":material/radar:", layout="wide")
st.markdown(CSS, unsafe_allow_html=True)
st.session_state.setdefault("selected", None)

with st.sidebar:
    st.markdown(f'<div class="side-title">{icon("radar-2")}IncidentIQ</div>'
                f'<div class="iq-sub">Watching <b>{esc(CFG["name"])}</b></div>', unsafe_allow_html=True)
    st.divider()
    st.markdown("**Start an investigation**")
    with st.form("investigate", border=False):
        alertname = st.selectbox("Alert", ALERT_TYPES)
        service = st.selectbox("Service", CFG["app_services"])
        if st.form_submit_button("Investigate", type="primary", use_container_width=True):
            start_investigation(alertname, service)
    st.divider()
    live = st.toggle("Live updates", value=True)
    refresh = st.select_slider("Refresh every", options=[2, 3, 5, 10], value=3,
                               format_func=lambda s: f"{s} s")
    statuses = st.multiselect("Show", list(STATUS), default=list(STATUS),
                              format_func=lambda s: STATUS[s][0])
    st.caption(f"API: {API}")


@st.fragment(run_every=refresh if live else None)
def main():
    try:
        incidents = fetch_incidents()
    except httpx.HTTPError:
        header(False, set())
        st.error(f"Can't reach the IncidentIQ server at {API}. "
                 "Start it with: uvicorn webhook.app:app --port 8080")
        return

    alerting = active_alerts()
    header(True, alerting)
    metrics(incidents)
    if not incidents:
        st.markdown(f'<div class="empty">{icon("mood-empty")}No incidents yet. Break something with '
                    '<code>python chaos/break.py bad_deploy</code> or start one from the sidebar.</div>',
                    unsafe_allow_html=True)
        return

    ids = [i["id"] for i in incidents]
    if st.session_state.selected not in ids:
        st.session_state.selected = ids[0]
    shown = [i for i in incidents if i.get("status") in statuses]

    left, right = st.columns([1, 2.3], gap="large")
    with left:
        incident_list(shown)
    with right:
        incident_detail(next(i for i in incidents if i["id"] == st.session_state.selected), alerting)


main()