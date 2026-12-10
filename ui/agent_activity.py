"""Application-wide agent activity, independent of the chat dialog."""
import time
import streamlit as st

from nssa.agent_tasks import ACTIVE, AgentTasks


@st.cache_resource
def tasks():return AgentTasks()


def elapsed(task):
    seconds=max(0,int((task.get('finished_at') or time.time())-task['started_at']))
    minutes,seconds=divmod(seconds,60)
    return f'{minutes}m {seconds:02d}s' if minutes else f'{seconds}s'


def current_activity(current):
    return tasks().latest(current['gns3']['url'])


@st.fragment(run_every=2)
def agent_panel():
    from ui import pages
    current=pages.requirements();task=current_activity(current)
    if not task:return
    active=task['status'] in ACTIVE
    if not active and st.session_state.get('dismissed_agent_task')==task['id']:return
    label={'queued':'Starting','running':'Running','complete':'Finished','failed':'Failed','interrupted':'Interrupted'}[task['status']]
    with st.container(border=True,key='agent-activity'):
        text,action=st.columns([4,1])
        with text:
            st.markdown('**Network assistant · '+label+'**')
            st.caption(str(task.get('project_name') or 'GNS3')+' · '+elapsed(task))
            if task.get('error'):st.error(task['error'])
            else:st.write(task['activity'])
        with action:
            if st.button('Open chat',key='open-agent-chat',width='stretch'):
                st.session_state['reopen_network_assistant']=True
                st.rerun()
            if not active and st.button('Dismiss',key='dismiss-agent-task',width='stretch'):
                st.session_state['dismissed_agent_task']=task['id'];st.rerun()
        if active:st.caption('You can close the chat or switch pages. The agent will keep working.')
        with st.expander('Activity details'):
            st.code('\n'.join(task.get('lines',[])[-20:]) or task['activity'],language='text',wrap_lines=True)
            st.caption('Run '+task['id'])
