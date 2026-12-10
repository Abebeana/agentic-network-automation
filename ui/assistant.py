"""Project-scoped requirements conversation and explicit draft handoff."""
from copy import deepcopy
import hashlib
import streamlit as st

from nssa import intent, planner, workspace
from nssa.settings import api_key, model, provider
from ui.design import topology, badge


def conversation(d):
    scope = repr(workspace.identity(d))
    key = hashlib.sha256(scope.encode()).hexdigest()[:20]
    chats = st.session_state.setdefault('requirements_chats', {})
    if key not in chats:
        chats[key] = {'messages': [], 'draft': None, 'proposal': None, 'base_sha': intent.fingerprint(d)}
    return chats[key]


@st.dialog('Network assistant', width='large', on_dismiss='rerun')
def requirements_dialog():
    from ui.lab_assistant import lab_chat
    with st.container(key='network-chat'):
        lab_chat()


def requirements_chat():
    from ui import pages
    d = pages.requirements()
    chat = conversation(d)
    selected = st.session_state.get('provider_id', provider())
    key = st.session_state.get('api_key_'+selected, '') or api_key(selected)
    header, reset = st.columns([4, 1])
    with header:st.caption('Describe → Review → Ansible')
    with reset:
        if st.button('Reset', disabled=pages.busy()):
            chat.update(messages=[], draft=None, proposal=None, error=None, base_sha=intent.fingerprint(d))
    stale = chat['base_sha'] != intent.fingerprint(d)
    if stale:st.warning('Requirements changed. Reset to continue.')
    if not key:st.caption('Add an API key in Settings.')
    transcript = st.container(height=260, border=False)
    with transcript:
        if not chat['messages']:
            with st.chat_message('assistant', avatar=':material/auto_awesome:'):
                st.write('What should your network do?')
        for message in chat['messages']:
            avatar=':material/auto_awesome:' if message['role']=='assistant' else None
            with st.chat_message(message['role'],avatar=avatar):st.write(message['content'])
    review = st.container()
    with review:
        error_slot = st.empty()
        retry_slot = st.empty()
    with st.container():
        prompt_scope=hashlib.sha256(repr(workspace.identity(d)).encode()).hexdigest()[:20]
        prompt = st.chat_input('Describe your network or refine the draft…', key='network-prompt-'+prompt_scope, max_chars=4000,
                               disabled=pages.busy() or stale or not key)
    retry = False
    if chat.get('error') or prompt:
        with retry_slot.container():
            retry = st.button('Try again', disabled=pages.busy() or stale or not key)
    if prompt or retry:
        if prompt:
            message = {'role': 'user', 'content': prompt}
            chat['messages'].append(message)
            with transcript:
                with st.chat_message('user'):st.write(prompt)
        chat['error'] = None
        # A failed/ambiguous refinement cannot leave the old draft actionable.
        chat['proposal'] = None
        try:
            with st.spinner('Designing…'):
                result = planner.propose(deepcopy(chat['draft'] or d), deepcopy(chat['messages']), key,
                                         st.session_state.get('model_id_'+selected, model(selected)), selected)
            chat['messages'].append({'role': 'assistant', 'content': result['message']})
            with transcript:
                with st.chat_message('assistant', avatar=':material/auto_awesome:'):st.write(result['message'])
            if result['requirements'] is not None:
                chat['draft'] = result['requirements']
                chat['proposal'] = result
            retry_slot.empty()
        except planner.DraftValidationError as exc:
            chat['error'] = {'message': str(exc), 'issues': exc.issues}
        except ValueError as exc:
            chat['error'] = {'message': str(exc), 'issues': []}
    if chat.get('error'):
        with error_slot.container():
            st.error(chat['error']['message'])
            if chat['error']['issues']:
                with st.expander('Details'):
                    for issue in chat['error']['issues']:st.text(issue)
    proposal = chat['proposal']
    if proposal is None:return
    candidate = proposal['requirements']
    with review:
        badge(f'{len(candidate["devices"])} devices · {len(candidate["links"])} links · Valid', 'good')
        with st.expander('Review draft'):
            topology(candidate, {})
            st.caption(f'{len(candidate["vlans"])} VLANs · {len(candidate["access_lists"])} ACLs · {len(candidate["verification"])} checks')
            st.code(intent.dump(candidate), language='yaml', height=240)
        if proposal['assumptions']:
            with st.expander('Assumptions'):
                for assumption in proposal['assumptions']:st.write('• '+assumption)
        use, generate = st.columns(2)
        with use:apply_only = st.button('Use requirements', type='primary', disabled=pages.busy() or stale, width='stretch')
        with generate:apply_generate = st.button('Generate Ansible', disabled=pages.busy() or stale, width='stretch')
        if apply_only or apply_generate:
            try:
                pages.save_requirements(candidate, expected_sha=chat['base_sha'])
                chat.update(base_sha=intent.fingerprint(candidate), proposal=None)
                if apply_generate:
                    pages.generate_artifacts(candidate)
                    st.session_state['show_generated_artifacts']=True
                st.toast('Requirements saved')
                st.rerun()
            except ValueError as exc:st.error(str(exc))
