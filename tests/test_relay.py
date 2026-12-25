"""The Gemini relay, end to end: the app's real Gemini client, the real cloud, and a pretended Google."""

import json
import os
import re
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import BaseModel

from musai import paths
from musai.ai import gemini, refusals
from musai.config import settings
from musai.desktop import account
from tests.test_run_modes import PROJECT

CLOUD = '''
import json, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import date
import uvicorn
from sqlmodel import Session, select
from musai import access
from musai.ai import gemini
from musai.config import settings
from musai.db import engine
from musai.models import AiUsage, DesktopDevice, Professor, UsageEvent
from musai.web import routes_app, routes_relay
from musai.web.app import app
google, KEY = {"seen": [], "say": None, "wait": 0}, "k" * 43
class Google(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        google["seen"].append([self.path, self.headers["x-goog-api-key"], self.headers.get("authorization"), body])
        time.sleep(google["wait"])
        status, answer = google["say"] or (200, None)
        if answer is None:
            asked_tool = "tools" in body and not any("functionResponse" in p for c in body["contents"] for p in c["parts"])
            part = {"functionCall": {"name": "quiz_count", "args": {"tab": "Unit 2"}}} if asked_tool else {
                "text": json.dumps({"units": 5}) if "responseSchema" in body["generationConfig"] else "There are 7."}
            answer = {"candidates": [{"content": {"role": "model", "parts": [part]}, "finishReason": "STOP"}],
                      "modelVersion": "gemini-3.5-flash-lite", "usageMetadata": {"promptTokenCount": 1000,
                      "candidatesTokenCount": 100, "thoughtsTokenCount": 20}}
        sent = json.dumps(answer).encode()
        self.send_response(status); self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(sent))); self.end_headers(); self.wfile.write(sent)
    def log_message(self, *_): pass
fake = ThreadingHTTPServer(("127.0.0.1", 0), Google); threading.Thread(target=fake.serve_forever, daemon=True).start()
gemini.GOOGLE = f"http://127.0.0.1:{fake.server_port}"
server = uvicorn.Server(uvicorn.Config(app, port=0, log_level="info")); threading.Thread(target=server.run, daemon=True).start()
while not server.started: time.sleep(.02)
with Session(engine) as sess:
    ana = Professor(email="ana@uach.mx", full_name="Ana", access="approved"); sess.add(ana); sess.commit()
    sess.add(DesktopDevice(professor_id=ana.id, secret_hash=routes_app.digest(KEY))); sess.commit()
def person(action):
    with Session(engine) as sess:
        access.change(sess, sess.exec(select(Professor)).one(), action, actor="owner"); sess.commit()
def spend(micro):
    with Session(engine) as sess:
        sess.add(UsageEvent(actor="ana@uach.mx", day=date.today(), kind="x", micro_usd=micro)); sess.commit()
def booked():
    with Session(engine) as sess:
        return [[e.kind, e.detail, e.tokens_in, e.tokens_out, e.model, e.micro_usd > 0] for e in sess.exec(select(UsageEvent)) if e.kind != "x"]
print(server.servers[0].sockets[0].getsockname()[1], flush=True)
for line in sys.stdin:
    try: print("=" + json.dumps(eval(line)), flush=True)
    except Exception as error: print("=" + json.dumps(repr(error)), flush=True)
'''


@pytest.fixture(scope="module")
def cloud(tmp_path_factory):
    folder = tmp_path_factory.mktemp("cloud")
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("MUSAI_", "DATABASE_URL", "GEMINI"))}
    with open(folder / "log.txt", "w", encoding="utf-8") as log:
        process = subprocess.Popen([sys.executable, "-c", CLOUD], cwd=folder, text=True, encoding="utf-8", stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=log, env={
            **clean, "MUSAI_MODE": "cloud", "PYTHONPATH": str(PROJECT), "PYTHONIOENCODING": "utf-8", "PYTHONWARNINGS": "ignore",
            "DATABASE_URL": "sqlite:///./cloud.db", "GEMINI_API_KEY": "the-owners-key", "SESSION_SECRET": "s" * 40})

        def ask(code):
            process.stdin.write(code + "\n")
            process.stdin.flush()
            while not (line := process.stdout.readline()).startswith("="):
                assert line, Path(folder / "log.txt").read_text(encoding="utf-8")[-2000:]
            return json.loads(line[1:])
        port = process.stdout.readline().strip()
        while port and not port.isdecimal():
            port = process.stdout.readline().strip()
        assert port, Path(folder / "log.txt").read_text(encoding="utf-8")[-2000:]
        ask.address, ask.folder = f"http://127.0.0.1:{port}", folder
        yield ask
        process.stdin.close()
        process.wait(20)


@pytest.fixture
def app(cloud, monkeypatch):
    """This process as the desktop app of one signed-in professor."""
    monkeypatch.setattr(paths, "MODE", paths.DESKTOP)
    monkeypatch.setattr(settings, "gemini_api_key", "")
    monkeypatch.setattr(settings, "cloud_url", cloud.address)
    monkeypatch.setattr(account, "_heard_at", float("-inf"))
    monkeypatch.setattr(account, "_loaded", True)
    monkeypatch.setattr(account.keys, "write", lambda name, value: True)
    monkeypatch.setattr(account, "_saved", {"key": "k" * 43, "checked": account.time.time(), "access": "approved",
                                            "email": "ana@uach.mx", "name": "Ana", "picture": ""})
    cloud('google.update(seen=[], say=None, wait=0)')
    return cloud


class Units(BaseModel):
    units: int


FAST = gemini.Profile("course_reader", max_remote_calls=3, max_output_tokens=400, timeout_s=15)


def ask(text="How many quizzes?", profile=FAST, **more):
    return gemini.generate(system="Be brief.", contents=text, profile=profile, **more)


def test_tools_run_here_and_only_the_model_calls_travel(app):
    here = []

    def quiz_count(tab: str) -> int:
        """How many quizzes a tab has."""
        here.append(tab)
        return 7
    before = len(app("booked()"))
    result = ask(tools=[quiz_count])
    assert result.ok and result.text == "There are 7." and here == ["Unit 2"] and result.tools == ["quiz_count"]
    seen = app('google["seen"]')
    assert [call[:3] for call in seen] == [["/v1beta/models/gemini-3.5-flash-lite:generateContent", "the-owners-key", None]] * 2
    assert seen[0][3]["systemInstruction"]["parts"][0]["text"] == "Be brief."
    assert app("booked()")[before:] == [["course_reader", "ok", 1000, 120, "gemini-3.5-flash-lite", True]] * 2
    assert account.credit()["state"] == "ok" and 90 < account.credit()["pct_left"] < 100


def test_structured_answers_pictures_and_the_moving_model_name(app):
    from google.genai import types

    picture = types.Part.from_bytes(data=b"\x89PNG" * 200_000, mime_type="image/png")
    result = ask([picture, "Count"], profile=gemini.Profile("pictures", 0, 400, 15, model="gemini-flash-lite-latest"), response_schema=Units)
    assert json.loads(result.text) == {"units": 5} and result.model == "gemini-3.5-flash-lite"
    kind, _, _, _, model, _ = app("booked()")[-1]
    assert (kind, model) == ("pictures", "gemini-3.5-flash-lite")  # priced as what it was


def test_every_model_the_app_uses_is_offered():
    text = "\n".join(path.read_text(encoding="utf-8") for path in (PROJECT / "musai").rglob("*.py"))
    used = set(re.findall(r"""model=["'](gemini-[a-z0-9.-]+)""", text)) | {settings.gemini_model, settings.workbook_ai_model}
    assert used and used <= gemini.RELAY_MODELS
    limits = [int(number.replace("_", "")) for number in re.findall(r"max_output_tokens=([\d_]+)", text)]
    from musai.web import routes_relay
    assert max(limits) <= routes_relay.MAX_OUTPUT


def test_a_model_without_a_price_counts_as_the_dearest():
    from musai import metering

    assert gemini.prices_for("gemini-9-new-lite") == max(gemini.PRICES.values(), key=sum)
    assert metering.price_micro_usd(tokens_in=1_000_000, model="gemini-9-new-lite") >= 1_500_000


def test_what_a_question_without_an_answer_can_have_cost(monkeypatch):
    import httpx

    body = json.dumps({"contents": [{"role": "user", "parts": [{"text": "ñ" * 4000}, {"inlineData": {
        "mimeType": "image/png", "data": "A" * 400_000}}]}], "generationConfig": {"maxOutputTokens": 1200}}, ensure_ascii=False).encode()
    said = {}
    monkeypatch.setattr(httpx, "post", lambda *a, **k: (_ for _ in ()).throw(said["error"]))
    said["error"] = httpx.ReadTimeout("no answer")
    status, _, result = gemini.forward("gemini-3.5-flash-lite", body, timeout=1)
    assert status == 504 and 5000 <= result.tokens_in < 5100 and result.tokens_out == 1200 and not result.ok
    for error in (httpx.ConnectTimeout("x"), httpx.WriteTimeout("x"), httpx.ConnectError("x")):  # Google never had it whole
        said["error"] = error
        _, _, result = gemini.forward("gemini-3.5-flash-lite", body, timeout=1)
        assert result.tokens_in == result.tokens_out == 0


def raw(cloud, body=None, key="k" * 43, model="gemini-3.5-flash-lite", **more):
    import httpx

    body = body if body is not None else {"contents": [{"parts": [{"text": "hi"}]}], "generationConfig": {"maxOutputTokens": 5}, **more}
    answer = httpx.post(f"{cloud.address}/app/gemini/v1beta/models/{model}:generateContent", timeout=30,
                        headers={"Authorization": f"Bearer {key}"}, content=body if isinstance(body, bytes) else json.dumps(body))
    return answer.status_code


VIDEO = {"fileData": {"fileUri": "https://www.youtube.com/watch?v=abcdefghijk"}, "videoMetadata": {"startOffset": "0s", "endOffset": "90s"}}
NOT_A_VIDEO = [{"fileData": VIDEO["fileData"]}, {**VIDEO, "text": "x"}, {**VIDEO, "videoMetadata": {"endOffset": "601s"}},
               {**VIDEO, "videoMetadata": {"endOffset": "0s"}}, {**VIDEO, "videoMetadata": {"endOffset": "90s", "fps": 24}},
               {**VIDEO, "videoMetadata": {"endOffset": "90s", "startOffset": "-900s"}},
               {**VIDEO, "videoMetadata": {"endOffset": "9000s", "end_offset": "90s"}},
               *({**VIDEO, "fileData": {"fileUri": uri}} for uri in (
                   "gs://bucket/file.mp4", "https://generativelanguage.googleapis.com/v1beta/files/x",
                   "https://www.youtube.com/watch?v=abcdefghijk&list=x", "https://www.youtube.com.evil.example/watch?v=abcdefghijk"))]


def test_a_students_youtube_video_travels_by_its_address_with_its_end_written(app):
    from musai.grading import videos

    result = ask([videos.part({"url": "https://www.youtube.com/watch?v=abcdefghijk", "seconds": 90}), "Grade it"])
    assert result.ok, result.reason
    body = {"contents": [{"parts": [VIDEO]}], "generationConfig": {"maxOutputTokens": 5}}
    assert raw(app, body) == 200
    assert gemini._most(json.dumps(body).encode())[0] > 9900


def test_nothing_else_gets_through(app):
    part = {"contents": [{"parts": [{"text": "hi"}]}]}
    assert raw(app) == 200
    app('google.update(seen=[])')
    assert raw(app, key="z" * 43) == raw(app, key="none") == 401
    assert raw(app, model="gemini-3.5-pro") == 403
    refused = [part, {**part, "generationConfig": {"maxOutputTokens": 12_001}}, {**part, "generationConfig": {"maxOutputTokens": True}},
               {**part, "generationConfig": {"maxOutputTokens": 5, "candidateCount": 4}},
               {**part, "generationConfig": {"maxOutputTokens": 5, "responseModalities": ["AUDIO"]}},
               {**part, "generationConfig": {"maxOutputTokens": 5}, "tools": [{"googleSearch": {}}]},
               {**part, "generationConfig": {"maxOutputTokens": 5}, "cachedContent": "x"},
               {"contents": [{"parts": [{"fileData": {"fileUri": "x"}}]}], "generationConfig": {"maxOutputTokens": 5}},
               *({"contents": [{"parts": [part]}], "generationConfig": {"maxOutputTokens": 5}} for part in NOT_A_VIDEO),
               {"contents": [{"parts": [VIDEO] * 4}], "generationConfig": {"maxOutputTokens": 5}},
               {**part, "systemInstruction": {"parts": [VIDEO]}, "generationConfig": {"maxOutputTokens": 5}},
               {"contents": [{"parts": [{"file_data": {"file_uri": "x"}}]}], "generationConfig": {"maxOutputTokens": 5}},
               {**part, "systemInstruction": {"parts": [{"fileData": {"fileUri": "x"}}]}, "generationConfig": {"maxOutputTokens": 5}},
               {"contents": [{"parts": [{"functionResponse": {"name": "f", "response": {}, "parts": [{"fileData": {}}]}}]}],
                "generationConfig": {"maxOutputTokens": 5}},
               b"not json", b"[]", b"[" * 100_000, b""]
    assert [raw(app, body) for body in refused] == [400] * len(refused)
    assert raw(app, b"x" * (24 * 1024 * 1024 + 1)) == 413
    assert app('google["seen"]') == []


def test_a_name_sent_twice_reaches_google_once():
    """Python keeps the last one; Google could read the first. What was checked is what goes out."""
    from musai.web import routes_relay

    twice = b'{"contents":[{"parts":[{"fileData":{"fileUri":"x"}}]}],"contents":[{"parts":[{"text":"hola \xc3\xb1"}]}],"generationConfig":{"maxOutputTokens":5}}'
    out = routes_relay._checked(twice)
    assert b"fileData" not in out and out.count(b'"contents"') == 1 and "hola ñ".encode() in out


def test_googles_troubles_never_blame_the_professor(app):
    for say, reason in (([429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}}], "crowded"),
                        ([400, {"error": {"code": 400, "message": "API key not valid"}}], "crowded"),
                        ([400, {"error": {"code": 400, "message": "secret detail"}}], "bad_request"),
                        ([503, {"error": {"code": 503, "message": "overloaded"}}], "transient")):
        app(f'google.update(say={say!r}, seen=[])')
        result = ask()
        assert (result.ok, result.reason) == (False, reason)
        assert len(app('google["seen"]')) == (2 if reason == "transient" else 1)  # one retry, only when it can help
    assert app("booked()")[-1][:4] == ["course_reader", "error:503", 0, 0]
    app('google.update(say=None, wait=1.5)')
    app('[setattr(gemini, "RELAY_MARGIN", 0), setattr(routes_relay, "min", lambda *a: .5)] and 1')
    assert ask().reason == "transient"
    # Google had the question and may bill it: counted as the most it can have cost, never as free.
    kind, detail, tokens_in, tokens_out, _, costs = app("booked()")[-1]
    assert (kind, detail, tokens_out, costs) == ("course_reader", "error:504 estimated", 400, True) and 20 < tokens_in < 200
    app('[setattr(gemini, "RELAY_MARGIN", 10), delattr(routes_relay, "min")] and 1')


def test_a_ban_and_an_empty_credit_stop_the_next_call(app, monkeypatch):
    app('person("ban")')
    assert ask().reason == "not_approved"
    for _ in range(100):
        if account.status() == "pending":  # the app checks in by itself and closes
            break
        account.time.sleep(.05)
    assert account.status() == "pending" and ask().reason == "not_approved"
    app('person("unban")')
    assert account.check_in() == "ok" and ask().ok
    app("spend(2_000_000)")
    app('google.update(seen=[])')
    assert ask().reason == "credit_used_up" and app('google["seen"]') == []
    assert account.credit()["state"] == "empty" and account.credit()["pct_left"] == 0
    with monkeypatch.context() as later:
        later.setattr("musai.metering.today_local", lambda: account.today_local() + timedelta(days=31))
        assert account.credit() == {"state": "ok", "pct_left": 100, "grant_micro_usd": 1_500_000}  # a new month, not told yet
    app("spend(-2_000_000)")
    assert ask().ok and account.credit()["state"] == "ok"


def test_the_reason_arrives_even_when_a_big_file_was_on_its_way(app):
    from google.genai import types

    photo = types.Part.from_bytes(data=os.urandom(6 * 2**20), mime_type="image/png")
    app("spend(2_000_000)")
    assert ask([photo, "Count"]).reason == "credit_used_up"
    app("spend(-2_000_000)")
    app('google.update(seen=[])')
    assert ask([photo, "Count"]).ok


def test_who_may_not_ask_is_never_read(app):
    """Nobody's 24 MB reach memory: the answer comes before the body."""
    import socket

    address = app.address.split("//")[1].split(":")
    app('person("ban")')
    with socket.create_connection((address[0], int(address[1])), timeout=10) as line:
        line.sendall(b"POST /app/gemini/v1beta/models/gemini-3.5-flash-lite:generateContent HTTP/1.1\r\nHost: x\r\n"
                     b"Authorization: Bearer " + b"k" * 43 + b"\r\nContent-Length: 20000000\r\n\r\n{")
        assert line.recv(200).startswith(b"HTTP/1.1 403")
    app('person("unban")')
    assert account.check_in() == "ok"


def test_an_answer_already_paid_for_always_arrives(app):
    before = len(app("booked()"))
    app('[setattr(routes_relay.budget, "record", None), setattr(routes_relay, "_credit", None)] and 1')
    assert ask().ok  # the receipt was written, and what came after it broke
    assert len(app("booked()")) == before + 1
    app('__import__("importlib").reload(routes_relay.budget) and 1')
    app('__import__("importlib").reload(routes_relay) and 1')


def test_too_many_at_once(app):
    app('routes_relay._running.update({"ana@uach.mx": 6})')
    assert ask().reason == "crowded"
    app("routes_relay._running.clear()")
    assert ask().ok and app("dict(routes_relay._running)") == {}


def test_without_internet_or_a_sign_in(app, monkeypatch):
    monkeypatch.setattr(settings, "cloud_url", "http://127.0.0.1:9")
    result = ask()
    assert (result.reason, result.calls) == ("offline", 0)
    monkeypatch.setattr(account, "_heard_at", account.time.monotonic())  # it was awake a minute ago
    assert ask().reason == "offline"
    monkeypatch.setattr(account, "_saved", None)
    assert ask().reason == "signed_out"
    assert refusals.explain("offline", "x").startswith("MUS+AI couldn't") and refusals.explain("empty", "x") == "x"


def test_the_text_and_the_answer_are_kept_nowhere(app):
    ask("A very particular secret sentence")
    kept = (app.folder / "log.txt").read_bytes() + (app.folder / "cloud.db").read_bytes()
    for words in (b"particular secret", b"There are 7", b"Be brief", b"the-owners-key", b"k" * 43):
        assert words not in kept


def test_the_own_key_goes_straight_to_google(app, monkeypatch):
    from google import genai
    from google.genai import types

    monkeypatch.setattr(settings, "gemini_api_key", "their-own")
    client, _ = gemini._client(genai, types, FAST)
    assert "googleapis" in client._api_client._http_options.base_url and "Authorization" not in client._api_client._http_options.headers
