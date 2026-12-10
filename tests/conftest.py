"""Keep background agent activity isolated from the user's running application."""
import pytest


@pytest.fixture(autouse=True)
def isolated_agent_tasks(tmp_path,monkeypatch):
    from nssa.settings import _SECRETS
    previous_secrets=set(_SECRETS);_SECRETS.clear()
    from nssa.agent_tasks import AgentTasks
    from ui import agent_activity, lab_assistant
    manager=AgentTasks(tmp_path/'agent-tasks')
    monkeypatch.setattr(agent_activity,'tasks',lambda:manager)
    monkeypatch.setattr(lab_assistant,'tasks',lambda:manager)
    monkeypatch.setattr('nssa.agent_tasks.RUNTIME',tmp_path)
    yield manager
    manager.executor.shutdown(wait=True,cancel_futures=True)
    _SECRETS.clear();_SECRETS.update(previous_secrets)
