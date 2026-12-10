"""Network Lab · NSSA 443. Run: uv run streamlit run app.py"""
import streamlit as st
from ui.design import CSS
from ui import pages
from nssa.settings import ROOT

st.set_page_config(page_title='Network Lab · NSSA 443',page_icon=':material/hub:',layout='wide')
st.html(CSS)
st.logo(str(ROOT/'ui/brand.svg'),size='large',icon_image=str(ROOT/'ui/mark.svg'))
work_pages=[
    st.Page(pages.overview,title='Overview',icon=':material/grid_view:',default=True),
    st.Page(pages.requirements_page,title='Requirements',icon=':material/tune:',url_path='requirements'),
    st.Page(pages.automation,title='AI & Artifacts',icon=':material/auto_awesome:',url_path='automation'),
    st.Page(pages.deployment,title='Deploy',icon=':material/play_circle:',url_path='deploy'),
    st.Page(pages.verification,title='Verification',icon=':material/task_alt:',url_path='verification'),
    st.Page(pages.logs_page,title='Run Logs',icon=':material/description:',url_path='logs'),
]
settings=st.Page(pages.settings_page,title='Settings',icon=':material/settings:',url_path='settings')
navigation=st.navigation([*work_pages,settings],position='hidden')
if st.session_state.pop('show_generated_artifacts',False):st.switch_page(work_pages[2])
with st.sidebar:
    active=pages.requirements()
    st.html('<div class="nav-section">Project</div>')
    name=active.get('gns3',{}).get('project_name') or active['project']['name']
    if st.button(name,icon=':material/folder_open:',key='project-menu',width='stretch',help='Create, open, or import a project',disabled=pages.busy()):
        pages.project_dialog()
    st.html('<div class="nav-section">Workspace</div>')
    for page in work_pages:st.page_link(page,icon=page.icon,label=page.title,width='stretch')
    st.divider()
    st.page_link(settings,icon=settings.icon,label=settings.title,width='stretch')
    connection=pages.status()
    online=bool(connection['version'])
    st.html('<div class="sidebar-status"><span class="status-dot '+('online' if online else '')+'"></span>GNS3 '+('connected' if online else 'offline')+'</div>')
    st.caption('NSSA 443')
try:
    from ui.agent_activity import agent_panel
    agent_panel()
    navigation.run()
    pages.job_panel()
except ValueError as exc:st.error(str(exc))

if st.session_state.pop('reopen_network_assistant', False):
    from ui.assistant import requirements_dialog
    requirements_dialog()
