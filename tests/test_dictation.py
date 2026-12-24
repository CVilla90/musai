"""Speaking a request: what is refused before it costs anything, and the button in a real browser."""

import array
import concurrent.futures
import io
import json
import math
import wave
from urllib.parse import urlsplit

import pytest

from musai.ai import gemini
from musai.assistant import dictation
from musai.web import routes_content
from tests.test_content_assistant import pilot  # noqa: F401


def recording(seconds=1.0, volume=8000, *, rate=dictation.RATE, channels=1):
    held = io.BytesIO()
    with wave.open(held, "wb") as sound:
        sound.setnchannels(channels), sound.setsampwidth(2), sound.setframerate(rate)
        sound.writeframes(array.array("h", (int(volume * math.sin(i / 9)) for i in range(int(rate * seconds) * channels))).tobytes())
    return held.getvalue()


@pytest.fixture
def chat(pilot, monkeypatch):  # noqa: F811
    client, _, (professor, course, _), _, _ = pilot
    heard = []

    def generate(**asked):
        heard.append(asked)
        return gemini.AiResult(ok=True, text=json.dumps({"text": " Oculta la Tarea 3\nen Repaso. "}), calls=1, tokens_in=900, tokens_out=20)

    monkeypatch.setattr(dictation.gemini, "generate", generate)

    def say(audio, csrf=None):
        return client.post(f"/courses/{course}/content-assistant/dictate", files={"audio": ("request.wav", audio, "audio/wav")},
                           data={"csrf": csrf or routes_content._csrf(professor, course)})

    say.client, say.course, say.heard = client, course, heard
    return say


def test_what_was_said_comes_back_as_text_and_starts_nothing(chat, monkeypatch):
    booked = []
    monkeypatch.setattr(routes_content.metering, "record_safely", lambda actor, kind, **used: booked.append((kind, used["tokens_in"])))
    answer = chat(recording())
    assert answer.status_code == 200 and answer.json()["text"] == "Oculta la Tarea 3 en Repaso."
    assert answer.headers["cache-control"] == "no-store" and booked == [("assistant_dictation", 900)]
    part, = chat.heard[0]["contents"]
    assert part.inline_data.mime_type == "audio/wav" and part.inline_data.data == recording()
    assert "data-status-url" not in chat.client.get(f"/courses/{chat.course}/workspace/content").text


@pytest.mark.parametrize("audio, why", [
    (recording(volume=0), dictation.NOTHING), (recording(volume=60), dictation.NOTHING), (recording(0), dictation.NOTHING),
    (b"not a sound", dictation.BAD), (recording(rate=44_100), dictation.BAD), (recording(channels=2), dictation.BAD),
    (recording(dictation.MAX_SECONDS + 6), dictation.BAD)])
def test_a_recording_with_nothing_to_write_costs_nothing(chat, audio, why):
    answer = chat(audio)
    assert (answer.status_code, answer.json()["error"], chat.heard) == (422, why, [])


def test_two_minutes_fit(chat):
    assert chat(recording(dictation.MAX_SECONDS + 1)).status_code == 200


def test_only_the_open_page_can_ask(chat):
    assert chat(recording(), csrf="x").status_code == 403 and not chat.heard


def test_the_daily_limit_and_a_failed_answer_say_so(chat, monkeypatch):
    monkeypatch.setattr(dictation.gemini, "generate", lambda **_: gemini.AiResult(ok=False, reason="error", calls=1))
    assert (chat(recording()).status_code, chat(recording()).json()["error"]) == (502, dictation.FAILED)
    monkeypatch.setattr(dictation.gemini, "generate", lambda **_: gemini.AiResult(ok=True, text='{"text": ""}', calls=1))
    assert chat(recording()).json()["error"] == dictation.NOTHING
    monkeypatch.setattr(routes_content.budget, "check", lambda *_, **__: (False, "daily_requests"))
    assert chat(recording()).status_code == 429


def test_the_button_writes_in_the_box_and_sends_nothing(chat, tmp_path):
    from playwright.sync_api import sync_playwright

    (tmp_path / "said.wav").write_bytes(recording(3))
    page_text, asked = chat.client.get(f"/courses/{chat.course}/workspace/content").text, []

    def serve(route):
        path = urlsplit(route.request.url).path
        asked.append((route.request.method, path.rsplit("/", 1)[-1]))
        if path == "/page":
            return route.fulfill(body=page_text, content_type="text/html; charset=utf-8")
        got = chat.client.request(route.request.method, path, content=route.request.post_data_buffer,
                                  headers={k: v for k, v in route.request.headers.items() if k == "content-type"})
        route.fulfill(status=got.status_code, body=got.content, content_type=got.headers.get("content-type", ""))

    def drive():
        with sync_playwright() as p:
            browser = p.chromium.launch(args=["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
                                              f"--use-file-for-fake-audio-capture={tmp_path / 'said.wav'}"])
            page = browser.new_page()
            page.route("**/*", serve)
            page.goto("http://localhost/page")
            box, mic, send = page.locator("#content-prompt"), page.locator("[data-dictate]"), page.locator(".content-send")
            box.fill("Por favor:")
            mic.click()
            page.wait_for_selector("[data-dictate][data-state=recording]")
            page.wait_for_timeout(700)
            seen = [send.is_disabled()]
            box.press("Enter")  # finishes the recording; it does not send
            page.wait_for_function("document.querySelector('#content-prompt').value.includes('Repaso')")
            seen += [box.input_value(), send.is_disabled(), page.locator("[data-dictate-status]").inner_text()]
            mic.click()
            page.wait_for_selector("[data-dictate][data-state=recording]")
            page.locator("[data-dictate-cancel]").click()
            page.wait_for_timeout(300)
            seen += [box.input_value(), mic.get_attribute("data-state")]
            browser.close()
            return seen

    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        locked, text, still_locked, status, after, state = pool.submit(drive).result()
    assert locked and not still_locked and text == after == "Por favor: Oculta la Tarea 3 en Repaso."
    assert status.startswith("Read it") and state == "idle"
    assert asked.count(("POST", "dictate")) == 1 == len(chat.heard) and ("POST", "propose") not in asked
