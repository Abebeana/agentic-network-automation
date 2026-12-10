"""One autonomous conversation for the complete native GNS3 tool catalog."""
import hashlib
from copy import deepcopy
import streamlit as st

from nssa import intent, workspace
from nssa.agent_tasks import ACTIVE
from nssa.settings import api_key, model, provider
from ui.agent_activity import tasks, elapsed, current_activity


@st.fragment(run_every=2)
def lab_chat():
    from ui import pages
    current = pages.requirements()
    scope = hashlib.sha256(current.get('gns3', {}).get('url', '').encode()).hexdigest()[:20]
    manager=tasks();url=current['gns3']['url']
    chat=manager.conversation(url)
    selected = st.session_state.get('provider_id', provider())
    key = st.session_state.get('api_key_' + selected, '') or api_key(selected)
    pending = st.session_state.get('agent_continue')
    if pending and pending['url']==url:
        if pages.busy():st.warning('Stopping all lab operations. The request will continue when the lock is released.')
        elif not key:st.error('Add an AI provider API key in Settings to continue.')
        else:
            st.session_state.pop('agent_continue',None)
            request = ('The conflicting lab operations were stopped at my request. Continue the unfinished request below. '
                       'Inspect current state first, preserve completed work, and finish the requested outcome rather than stopping at a draft.\n\n'
                       'Original request:\n'+pending['request'])
            messages = deepcopy(pending['messages'])+[{'role':'user','content':request}]
            try:
                manager.start(deepcopy(current),messages,key,pending['model'],pending['provider'],state=pending['workflow'])
                chat=manager.conversation(url)
            except ValueError as exc:st.error(str(exc))
    pending = st.session_state.get('agent_continue')
    intro, reset = st.columns([4, 1])
    with intro:st.caption('Projects, design, deployment, and troubleshooting.')
    with reset:
        if st.button('Reset chat', key='agent-reset-' + scope, disabled=pages.busy()):
            chat.update(messages=[], actions=[], workflow={})
            manager.save_conversation(url,chat)
    if not key:st.caption('Add an AI provider API key in Settings.')
    transcript = st.container(height=340, border=False)
    with transcript:
        if not chat['messages']:
            with st.chat_message('assistant'):
                st.write('What would you like to do? I can explore your GNS3 projects, design a network, or work on a lab.')
        for message in chat['messages']:
            with st.chat_message(message['role']):st.write(message['content'])
    prompt = st.chat_input('Ask about GNS3 or describe what you want done…', key='agent-prompt-' + scope,
                           max_chars=12000, disabled=pages.busy() or not key or bool(pending))
    if prompt:
        chat['messages'].append({'role': 'user', 'content': prompt})
        with transcript:
            with st.chat_message('user'):st.write(prompt)
        try:
            manager.start(deepcopy(current),deepcopy(chat['messages']),key,
                st.session_state.get('model_id_'+selected,model(selected)),selected,state=chat['workflow'])
        except ValueError as exc:
            st.error(str(exc))
    task=current_activity(current)
    if task:
        active=task['status'] in ACTIVE
        label='Working' if active else 'Failed' if task['status']=='failed' else 'Interrupted' if task['status']=='interrupted' else 'Finished'
        with st.status(label+' · '+elapsed(task),expanded=active or bool(task.get('error')),
                       state='running' if active else 'error' if task['status'] in {'failed','interrupted'} else 'complete'):
            st.write(task.get('error') or task['activity'])
            if active:st.caption('You can close this chat. Progress remains visible on every page.')
            with st.expander('Live activity'):
                st.code('\n'.join(task['lines'][-20:]) or 'Starting…',language='text',wrap_lines=True)
            lock_blocked = 'lab-operation lock' in str(task.get('error','')).lower()
            if (active or lock_blocked) and st.button('Stop all & continue',key='agent-stop-continue-'+scope,
                    type='primary',disabled=bool(pending),help='Stop all app lab operations, wait for the lock to be released, then continue this request.'):
                request = _latest_request(chat['messages'])
                if request:
                    st.session_state['agent_continue'] = {'url':url,'request':request,'messages':deepcopy(chat['messages']),
                        'workflow':deepcopy(chat['workflow']),'provider':selected,
                        'model':st.session_state.get('model_id_'+selected,model(selected))}
                    manager.stop_all()
                    st.rerun()
    _draft(chat, current)
    if task and task.get('actions'):chat['actions']=task['actions']
    if chat['actions']:
        with st.expander('Action history'):
            for event in chat['actions'][-128:]:
                st.caption(_action_caption(event))


def _latest_request(messages):
    return next((message['content'] for message in reversed(messages) if message.get('role')=='user'),None)


def _action_caption(event):
    status = event.get('status') or 'unknown'
    if event.get('step'):
        label = str(event['step'])
        if event.get('device'):
            label += ' on ' + str(event['device'])
    elif event.get('tool'):
        label = event['tool'].replace('_', ' ')
    else:
        label = str(event.get('kind') or 'action')
    label = label.replace('_', ' ').capitalize() + ' · ' + status
    if isinstance(event.get('seconds'), (int, float)):
        label += f" · {event['seconds']:.2f}s"
    return label


def _draft(chat, current):
    from ui import pages
    from ui.design import topology, badge
    state = chat['workflow']
    proposal = state.get('proposal')
    if not proposal:return
    stale = (tuple(state.get('scope', ())) != workspace.identity(current) or
             state.get('base_sha') != intent.fingerprint(current))
    candidate = proposal['requirements']
    badge(f'{len(candidate["devices"])} devices · {len(candidate["links"])} links · Valid', 'good')
    with st.expander('Review draft'):
        topology(candidate, {})
        st.code(intent.dump(candidate), language='yaml', height=240)
    if proposal.get('assumptions'):
        with st.expander('Assumptions'):
            for assumption in proposal['assumptions']:st.write('• ' + assumption)
    if stale:st.caption('The saved project changed. Ask the assistant to refresh this draft.')
    use, generate = st.columns(2)
    with use:apply_only = st.button('Use requirements', type='primary', disabled=pages.busy() or stale, width='stretch')
    with generate:apply_generate = st.button('Generate Ansible', disabled=pages.busy() or stale, width='stretch')
    if apply_only or apply_generate:
        try:
            pages.save_requirements(candidate, expected_sha=state['base_sha'])
            state['proposal'] = None
            tasks().save_conversation(current['gns3']['url'],chat)
            if apply_generate:pages.generate_artifacts(candidate)
            st.toast('Requirements saved')
            st.session_state['reopen_network_assistant'] = True
            st.rerun()
        except ValueError as exc:st.error(str(exc))
