import pytest
from musai.assistant import conversation as C


@pytest.fixture(autouse=True)
def signing_key(monkeypatch):
    monkeypatch.setattr(C.settings, 'session_secret', 'test-conversation-secret')


def test_history_is_signed_and_bound_to_actor():
    token, _ = C.append([], 'Student 123456?', 'Parcial 1: 8.', 'owner')
    assert C.read(token, 'owner') == [['Student 123456?', 'Parcial 1: 8.']]
    with pytest.raises(ValueError):
        C.read(token, 'other')
    with pytest.raises(ValueError):
        C.read(token + 'tampered', 'owner')
    assert C.read('', 'owner') == []


def test_old_context_is_dropped_as_complete_turns():
    turns = []
    for i in range(20):
        token, trimmed = C.append(turns, str(i), 'answer', 'owner')
        turns = C.read(token, 'owner')
    assert trimmed and len(turns) == 6
    assert turns[0][0] == '14'
    token, trimmed = C.append(turns, 'x' * 2000, 'a' * 20000, 'owner')
    turns = C.read(token, 'owner')
    assert trimmed and sum(len(q) + len(a) for q, a in turns) <= C.MAX_CHARS
    assert len(turns[-1][1]) == 6000


def test_history_expires(monkeypatch):
    monkeypatch.setattr('itsdangerous.timed.time.time', lambda: 10000)
    token, _ = C.append([], 'question', 'answer', 'owner')
    monkeypatch.setattr('itsdangerous.timed.time.time', lambda: 20000)
    with pytest.raises(ValueError, match='expired'):
        C.read(token, 'owner')


def test_history_uses_native_roles():
    contents = C.contents([['student 123456', 'First partial: 8']], 'And the second?')
    assert [c['role'] for c in contents] == ['user', 'model', 'user']
    assert contents[0]['parts'][0]['text'] == 'student 123456'


def test_route_passes_history_and_rejects_bad_context_before_ai(monkeypatch, sign_in):
    import re
    from fastapi.testclient import TestClient
    from musai.web.app import app
    from musai.web import routes_assistant as routes
    client = sign_in(TestClient(app))
    monkeypatch.setattr(routes, '_me', lambda request: ('owner', False, 'en'))
    calls = []
    def fake_ask(q, **kwargs):
        calls.append((q, kwargs))
        return {'answer': 'Partial 1: 8', 'tools': [], 'ok': True}
    monkeypatch.setattr(routes, 'ask', fake_ask)
    first = client.post('/assistant/ask', data={'q': 'Student 123456?'})
    assert first.status_code == 200
    assert first.headers['cache-control'] == 'no-store'
    token = re.search('data-history="([^"]+)"', first.text).group(1)
    second = client.post('/assistant/ask', data={'q': 'And the second?', 'history': token})
    assert second.status_code == 200
    assert calls[1][1]['history'] == [['Student 123456?', 'Partial 1: 8']]
    assert client.post('/assistant/ask', data={'q': 'x', 'history': 'bad'}).status_code == 400
    assert client.post('/assistant/ask', data={'q': 'x' * 2001}).status_code == 422
    assert len(calls) == 2


def test_new_tool_schema_is_accepted_by_installed_sdk():
    from google.genai import types
    from musai.assistant.tools import tools_for
    tool = next(t for t in tools_for(None) if t.__name__ == 'student_activity_grades')
    declaration = types.FunctionDeclaration.from_callable_with_api_option(callable=tool)
    assert declaration.name == 'student_activity_grades'
