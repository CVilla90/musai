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


def test_the_retired_side_assistant_and_builder_send_old_links_to_the_courses(sign_in):
    """Retired December 21, 2026 (the owner): each course's chat answers and writes. No AI runs here."""
    from fastapi.testclient import TestClient
    from musai.web.app import app
    client = sign_in(TestClient(app, follow_redirects=False))
    assert client.get('/assistant').headers['location'] == '/'
    assert client.post('/assistant/ask', data={'q': 'x'}).status_code in (404, 405)
    assert client.get('/courses/987654321/build').status_code == 404  # not this professor's course
    assert client.post('/courses/987654321/build/publish', data={}).status_code in (404, 405)


def test_the_retired_home_page_opens_the_courses_chat_and_publishes_nothing(sign_in, my_course):
    """Retired December 24, 2026 (the owner): an introduction is content, in a tab and as the professor describes it."""
    from fastapi.testclient import TestClient
    from musai.web.app import app
    client = sign_in(TestClient(app, follow_redirects=False))
    course = f'/courses/{my_course[1]}'
    assert client.get(f'{course}/hub').headers['location'] == course
    assert client.get('/courses/987654321/hub').status_code == 404  # not this professor's course
    for action in ('hub/save', 'hub/publish', 'content-assistant/1/home/apply'):
        assert client.post(f'{course}/{action}', data={'action': 'publish'}).status_code in (404, 405)
    assert '/hub' not in client.get(course).text


def test_new_tool_schema_is_accepted_by_installed_sdk():
    from google.genai import types
    from musai.assistant.tools import tools_for
    tool = next(t for t in tools_for(None) if t.__name__ == 'student_activity_grades')
    declaration = types.FunctionDeclaration.from_callable_with_api_option(callable=tool)
    assert declaration.name == 'student_activity_grades'
