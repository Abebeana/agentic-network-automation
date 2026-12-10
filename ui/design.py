"""Shared visual primitives for the Network Lab workbench."""
import base64
import re
from html import escape
import streamlit as st

CSS = '''<style>
:root{--ink:#243348;--muted:#718096;--line:#e5eaf0;--canvas:#f7f9fc;--blue:#4b6fce;--teal:#278576}
[data-testid="stAppViewContainer"]{background:var(--canvas)}
[data-testid="stSidebar"]{background:#fff;border-right:1px solid var(--line)}
[data-testid="stSidebarUserContent"]{padding-top:1.4rem}
[data-testid="stSidebar"] [data-testid="stVerticalBlock"]{gap:.5rem}
[data-testid="stMainBlockContainer"]{max-width:1320px;padding:5rem 3rem 3rem}
[data-testid="stMainBlockContainer"]>[data-testid="stVerticalBlock"]{gap:1.4rem}
h1{font-size:1.9rem!important;letter-spacing:-.055rem;font-weight:650!important;color:var(--ink);padding:0!important;margin:0 0 .45rem!important}
h2{font-size:1.15rem!important;letter-spacing:-.02rem;font-weight:620!important;padding-top:0!important}
h3{font-size:1rem!important;font-weight:600!important;padding-top:0!important}
[data-testid="stMarkdownContainer"] p{font-size:.9rem;line-height:1.5}
[data-testid="stCaptionContainer"] p{font-size:.78rem;color:var(--muted)}
[data-testid="stVerticalBlockBorderWrapper"]>div,[data-testid="stContainer"]{border-color:var(--line)!important;border-radius:12px!important}
[data-testid="stForm"]{background:white;border:1px solid var(--line);border-radius:12px;padding:1.4rem}
[data-testid="stExpander"]{border-color:var(--line);border-radius:10px;background:#fff}
[data-testid="stExpander"] summary p{font-size:.85rem!important}
[data-testid="stTextInput"] input,[data-testid="stTextArea"] textarea{font-size:.86rem}
[data-testid="stTabs"] [role="tablist"]{gap:1.3rem;border-bottom:1px solid var(--line)}
[data-testid="stTabs"] [role="tab"]{font-size:.83rem;padding:.3rem 0 .65rem}
[data-testid="stButton"] button,[data-testid="stDownloadButton"] button,[data-testid="stFormSubmitButton"] button{border-radius:8px;min-height:39px;font-size:.85rem;font-weight:550;box-shadow:none}
[data-testid="stButton"] button p,[data-testid="stFormSubmitButton"] button p{font-size:.85rem}
[data-testid="stPageLink-NavLink"]{border-radius:8px;padding:.65rem .8rem;color:#637087;gap:.8rem}
[data-testid="stPageLink-NavLink"] p{font-size:.87rem!important;font-weight:450}
[data-testid="stPageLink-NavLink"][aria-current="page"], [data-testid="stPageLink-NavLink"]:has([aria-current="page"]){background:#edf2fc;color:#395eb6}
[data-testid="stPageLink-NavLink"]:hover{background:#f3f6fa}
.st-key-project-menu button{background:#f7f9fc;border:1px solid var(--line);justify-content:flex-start;padding:.7rem .8rem;width:100%}
.st-key-project-menu button p{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:180px;font-weight:600}
.nav-section{font-size:10px;font-weight:650;letter-spacing:.11em;text-transform:uppercase;color:#94a0b0;margin:1.4rem .8rem .3rem}
.sidebar-status{font-size:11px;color:var(--muted);padding:.9rem .8rem 0;display:flex;align-items:center;gap:7px}
.status-dot{height:6px;width:6px;border-radius:50%;background:#adb6c4;display:inline-block}.status-dot.online{background:#409d83}
[class*="st-key-stat-"]{background:#fff;border-color:var(--line)!important;border-radius:12px!important}
[class*="st-key-card-"],.st-key-topology-panel{background:white;border-color:var(--line)!important;border-radius:12px!important}
.stat-label{font-size:12px;color:var(--muted);margin-bottom:12px}
.stat-value{font:600 28px/1.2 "Segoe UI",sans-serif;letter-spacing:-1px;color:var(--ink)}
.stat-note{font-size:11px;color:var(--muted);margin-top:7px;min-height:16px}
.badge{display:inline-flex;align-items:center;gap:6px;padding:4px 9px;border-radius:20px;font-size:11px;font-weight:550;background:#eef2f7;color:#6c7a8e;white-space:nowrap}
.badge.good{background:#eaf5f0;color:#287b66}.badge.blue{background:#edf2fc;color:#4c6cc0}.badge.bad{background:#fbefed;color:#b85d51}
.stage{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:15px 0;border-bottom:1px solid var(--line);font-size:13px;color:var(--ink)}
.stage:last-child{border-bottom:0}
.empty-state{padding:3rem 1rem;text-align:center;color:var(--muted);background:white;border:1px dashed #dce3ec;border-radius:12px;font-size:13px}
.empty-state strong{display:block;color:var(--ink);font-size:15px;font-weight:550;margin-bottom:6px}
[data-testid="stCode"]{border:1px solid var(--line);border-radius:8px}
div[data-rac]:has(> [role="dialog"] .st-key-network-chat){max-width:760px;width:calc(100vw - 2rem);border-radius:14px}
[role="dialog"]:has(.st-key-network-chat){width:100%;max-width:none}
[role="dialog"]:has(.st-key-network-chat)>h2{padding:1.2rem 1.5rem .4rem!important;margin:0!important}
[role="dialog"]:has(.st-key-network-chat)>h2 p{font-size:1rem;font-weight:600}
.st-key-network-chat [data-testid="stChatMessage"]{background:transparent;padding:.6rem 0;border-radius:8px}
.st-key-network-chat [data-testid="stChatInput"]{border:1px solid var(--line);border-radius:10px}
[data-testid="stDataFrame"]{border:1px solid var(--line);border-radius:9px;overflow:hidden}
[data-testid="stAlert"]{border-radius:9px}
button:focus-visible,a:focus-visible{outline:3px solid #a6bae7!important;outline-offset:3px}
[data-testid="stHeadingWithActionElements"] a{display:none}
@media(max-width:800px){[data-testid="stMainBlockContainer"]{padding:4.5rem 1.2rem 2rem}h1{font-size:1.6rem!important}[data-testid="stForm"]{padding:1rem}.stat-value{font-size:24px}}
@media(prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
</style>'''


def heading(title, subtitle=None, eyebrow=None):
    st.title(title)


def badge(label,tone=''):
    st.html(f'<span class="badge {escape(tone)}">{escape(str(label))}</span>')


def stage(label,value,tone=''):
    st.html(f'<div class="stage"><span>{escape(label)}</span><span class="badge {escape(tone)}">{escape(str(value))}</span></div>')


def empty(title,detail=''):
    st.html(f'<div class="empty-state"><strong>{escape(title)}</strong>{escape(detail)}</div>')


def stat(label,value,note=''):
    with st.container(border=True,key='stat-'+re.sub(r'[^a-z0-9]+','-',label.lower())):
        st.html(f'<div class="stat-label">{escape(label)}</div><div class="stat-value">{escape(str(value))}</div><div class="stat-note">{escape(note)}</div>')


def result_rows(checks):
    for c in checks:
        with st.expander(f'{c["status"]} · {c.get("name") or c["id"]}'):
            st.caption(f'{c["id"]} · {c["seconds"]:.2f}s')
            st.code(c['detail'],language='text',wrap_lines=True)


def topology(d,nodes):
    from nssa.diagram import topology_svg
    encoded=base64.b64encode(topology_svg(d,nodes).encode()).decode()
    st.html(f'<img alt="Network topology" style="width:100%;height:auto" src="data:image/svg+xml;base64,{encoded}"/>')
