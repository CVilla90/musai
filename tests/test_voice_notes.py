"""A student's voice note, recorded in Moodle's editor or uploaded as a file: read, measured, drafted, saved."""

import base64
import io
import math
import wave
from array import array
from pathlib import Path
from types import SimpleNamespace

import pytest

from musai.ai import gemini
from musai.grading import (activity_submission, activity_submission_writer, assignment_drafts, forum_drafts, quiz_drafts,
                           recordings, student_work)
from tests.test_forum_drafts import ACTIVITY, COURSE, FakeForum, fake_moodle, post  # noqa: F401

HOST = "virtual3.uach.mx"
BOX = "/assignsubmission_onlinetext/submissions_onlinetext/"
NOTE = f"https://{HOST}/pluginfile.php/71{BOX}9/recording.ogg"
FILE = f"https://{HOST}/pluginfile.php/71/assignsubmission_file/submission_files/9/voice.m4a?forcedownload=1"
#: How Moodle writes a recording: its player, and inside it the file's name for browsers without one.
PLAYER = ('<div class="mediaplugin mediaplugin_videojs d-block"><div style="max-width:400px;"><audio data-setup-lazy="{{}}" '
          'class="video-js" controls="true"><source src="{url}" type="audio/ogg" /><a class="mediafallbacklink" '
          'href="{url}">recording.ogg</a></audio></div></div>')


def tone(seconds=1.0, loud=6000, rate=8000):
    out = io.BytesIO()
    with wave.open(out, "wb") as sound:
        sound.setnchannels(1), sound.setsampwidth(2), sound.setframerate(rate)
        sound.writeframes(array("h", (int(loud * math.sin(n / 3)) for n in range(int(rate * seconds)))).tobytes())
    return out.getvalue()


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
        yield browser
        browser.close()


def _mp4(*tracks, brand=b"isom"):
    return b"\0\0\0\x14ftyp" + brand + b"\0\0\2\0" + brand + b"".join(
        b"\0\0\0\x21hdlr" + b"\0" * 8 + track + b"\0" * 13 for track in tracks)


@pytest.mark.parametrize("body, kind", [
    (tone(0.1), "audio/wav"), (b"OggS\0\2" + b"\0" * 22 + b"OpusHead", "audio/ogg"),
    (b"OggS\0\2" + b"\0" * 22 + b"\x01vorbis", "audio/ogg"), (b"OggS\0\2" + b"\0" * 22 + b"\x80theora", ""),
    (b"ID3\4\0\0\0\0\0\0", "audio/mp3"), (b"\xff\xfb\x90\x64" + b"\0" * 9, "audio/mp3"), (b"\xff\xf3\x44\xc4", "audio/mp3"),
    (b"\xff\xf1\x50\x80", "audio/aac"), (b"\xff\xf9\x5c\x40", "audio/aac"), (b"fLaC\0", "audio/flac"),
    (_mp4(b"soun", brand=b"M4A "), "audio/mp4"), (_mp4(b"soun"), "audio/mp4"), (_mp4(b"vide", b"soun"), ""), (_mp4(), ""),
    (b"\x1aE\xdf\xa3webm\x86\x86A_OPUS", "audio/webm"), (b"\x1aE\xdf\xa3webm\x86\x85V_VP8\x86\x86A_OPUS", ""),
    (b"\xff\xd8\xff\xe0", ""), (b"%PDF-1.7", ""), (b"RIFF\0\0\0\0WEBPVP8 ", ""), (b"", ""), (b"\xff", "")])
def test_a_recording_is_known_by_its_bytes_and_a_video_is_not_one(body, kind):
    assert recordings.sniff(body) == kind


def _item(tmp_path, body, name="note"):
    path = tmp_path / name
    path.write_bytes(body)
    return {"content_type": recordings.sniff(body), "path": str(path), "bytes": len(body)}


def test_a_recording_is_measured_and_an_empty_or_long_one_is_left_for_the_professor(browser, tmp_path, monkeypatch):
    context = browser.new_context()
    voice, empty = _item(tmp_path, tone(2.2)), _item(tmp_path, tone(1, loud=20), "empty")
    recordings.listen(context, [voice, empty, {"content_type": "application/pdf"}])
    assert (voice["seconds"], voice["silent"], empty["silent"]) == (2, False, True)
    with pytest.raises(recordings.Unheard, match="no sound"):
        recordings.listen(context, [empty])
    broken = _item(tmp_path, b"ID3\4\0\0\0\0\0\0 not a sound", "broken")
    with pytest.raises(recordings.Unheard, match="could not open"):
        recordings.listen(context, [voice, broken])
    monkeypatch.setattr(recordings, "MAX_SECONDS", 4)
    with pytest.raises(recordings.Unheard, match="longer than"):  # each one fits, both together don't
        recordings.listen(context, [voice, _item(tmp_path, tone(2.4), "second")])
    assert context.pages == []
    context.close()


def test_what_a_browser_records_has_no_length_written_and_is_still_measured(browser, tmp_path):
    context = browser.new_context()
    made = context.new_page().evaluate("""async () => {
      const sound = new AudioContext(), out = sound.createMediaStreamDestination(), voice = sound.createOscillator();
      voice.connect(out); voice.start();
      const recorder = new MediaRecorder(out.stream, {mimeType: 'audio/webm;codecs=opus'}), parts = [];
      recorder.ondataavailable = event => parts.push(event.data);
      const end = new Promise(done => recorder.onstop = done);
      recorder.start(200); await new Promise(done => setTimeout(done, 1200)); recorder.stop(); await end;
      return btoa(String.fromCharCode(...new Uint8Array(await new Blob(parts).arrayBuffer())));
    }""")
    note = _item(tmp_path, base64.b64decode(made))
    recordings.listen(context, [note])
    assert note["content_type"] == "audio/webm" and note["seconds"] == 1 and not note["silent"]
    context.close()


def test_the_text_box_gives_the_words_the_students_files_and_what_cannot_be_opened():
    html = (f'<p>Hello,&nbsp;teacher!</p>{PLAYER.format(url=NOTE)}<p>My <b>dog</b><br>Max '
            f'<img class="icon emoticon" src="/theme/smile.svg"> <img src="{NOTE[:-13]}dog%20one.jpg"></p>')
    work = student_work.read(html, host=HOST, area=BOX)
    assert work.text == "Hello, teacher!\n\nMy dog\nMax" and not work.unseen
    assert work.files == [NOTE, NOTE[:-13] + "dog%20one.jpg"]
    linked = student_work.read('<p>My talk is <a href="https://example.org/v/1">here</a></p>', host=HOST, area=BOX)
    assert linked.text == "My talk is here [link, not opened: https://example.org/v/1]" and not linked.unseen
    assert student_work.count(linked.text) == 4
    plain = student_work.read(f'<p><a href="{NOTE}">recording.ogg</a></p>', host=HOST, area=BOX)
    assert plain.files == [NOTE]


@pytest.mark.parametrize("html", [
    '<iframe src="https://www.youtube.com/embed/x"></iframe>', '<img src="https://example.org/a.png">',
    f'<audio src="https://evil.example/pluginfile.php/71{BOX}9/a.ogg"></audio>',
    f'<audio src="https://{HOST}/pluginfile.php/71/mod_page/content/9/a.ogg"></audio>',
    f'<audio src="https://{HOST}/pluginfile.php/71{BOX}../../../course/secret.ogg"></audio>',
    '<video src="blob:https://x/1"></video>', '<img src="data:image/png;base64,AAAA">'])
def test_what_is_not_the_students_own_file_is_never_opened(html):
    work = student_work.read(html, host=HOST, area=BOX)
    assert work.unseen and work.files == []


class Moodle:
    """The grading table's row for one student, and the files behind it."""

    def __init__(self, browser, *, attached=None, typed=None, note=None):
        self.answers, self.asked = {}, []
        self.context = browser.new_context()
        self.page = self.context.new_page()
        box = f"https://{HOST}/mod/assign/view.php?id=5&sid=9&gid=9&plugin=onlinetext&action=viewpluginassignsubmission"
        self.answers = {FILE: attached, NOTE: note, box: None if typed is None else
                        '<html><script>document.title = "ran"</script><div class="box submissionfull"><a href="/report">Similarity 12%'
                        f'</a><div class="no-overflow">{typed}</div></div></html>'}
        links = (f'<a href="{FILE}">voice.m4a</a>' if attached else "") + (
            f'<a href="{box.replace("&", "&amp;")}"><i></i></a>' if typed is not None else "")
        self.page.set_content(f'<table><tr><td>{links}</td><td><input name="quickgrade_11"></td></tr></table>')
        self.request = SimpleNamespace(get=self.get)

    def get(self, url, **_):
        self.asked.append(url)
        found = self.answers.get(url)
        body = found.encode() if isinstance(found, str) else found or b""
        return SimpleNamespace(ok=found is not None, status=200 if found else 404, body=lambda: body,
                               text=lambda: body.decode(), headers={"content-type": "video/mp4"})

    def work(self, tmp_path=None, **options):
        return activity_submission.fetch_artifacts_on_page(SimpleNamespace(request=self.request), self.page, host=HOST,
                                                           moodle_user_id="11", destination=tmp_path, **options)


def test_homework_is_read_whole_the_attached_voice_the_recorded_one_and_the_words(browser, tmp_path):
    moodle = Moodle(browser, attached=_mp4(b"soun"), typed="<p>My voice:</p>" + PLAYER.format(url=NOTE), note=tone(1))
    work = moodle.work(tmp_path, whole_work=True)
    assert [item["content_type"] for item in work] == ["audio/mp4", "text/plain", "audio/wav"]
    assert work[1]["text"] == "My voice:" and Path(work[2]["path"]).read_bytes() == tone(1)
    assert activity_submission.attached_names(work) == ["voice.m4a"] and moodle.page.title() == ""
    assert not any("Similarity" in str(item) for item in work)


def test_the_photo_graders_read_only_attached_files_as_before(browser):
    moodle = Moodle(browser, typed="<p>Hello</p>")
    with pytest.raises(activity_submission.InventoryRefused, match="no downloadable"):
        moodle.work()
    assert moodle.asked == []


@pytest.mark.parametrize("typed, reason", [("", activity_submission.InventoryRefused),
                                           ("<iframe src='https://example.org'></iframe>", student_work.Unread),
                                           (PLAYER.format(url=NOTE), student_work.Unread)])
def test_an_empty_box_and_work_that_cannot_be_opened_are_never_a_draft(browser, typed, reason):
    with pytest.raises(reason):  # the last one: Moodle no longer has the recording
        Moodle(browser, typed=typed).work(whole_work=True)


def test_a_mark_is_not_saved_on_a_voice_that_changed(browser, tmp_path):
    moodle = Moodle(browser, typed=PLAYER.format(url=NOTE), note=tone(1))
    drafted = activity_submission_writer.artifact_fingerprint(moodle.work(tmp_path, whole_work=True))
    plan = {"moodle_user_id": "11", "whole_work": True}

    def now():
        return activity_submission_writer.artifact_fingerprint(activity_submission_writer._fetch_again(
            SimpleNamespace(request=moodle.request), moodle.page, HOST, plan))

    assert now() == drafted
    moodle.answers[NOTE] = tone(1.5)
    assert now() != drafted
    moodle.answers[NOTE] = None
    assert now() != drafted


def test_the_draft_hears_the_voice_with_its_length_and_shows_what_it_heard(tmp_path, monkeypatch):
    note = _item(tmp_path, tone(1)) | {"seconds": 48, "silent": False}
    silent = _item(tmp_path, tone(1, loud=0), "silent") | {"seconds": 5, "silent": True}
    typed = {"content_type": "text/plain", "bytes": 5, "text": "Hello"}
    row = {"ok": True, "full_name": "Ana López", "email": "a100011@uach.mx", "description": "Speak for 40 seconds.",
           "moodle_user_id": "11", "submitted_at": "", "file_names": [], "artifacts": [typed, note, silent], "problem": ""}
    problem = row | {"full_name": "Luis Pérez", "artifacts": [], "problem": recordings.SILENT}
    asked = []

    def generate(**call):
        asked.append(call)
        return gemini.AiResult(ok=True, model="m", calls=1, text='{"heard": "Hello, I am Ana.", "mistakes": ["he go → he goes"], "score_percent": 90, '
                               '"feedback": "Clear and complete.", "criteria": ["Speaks"], "instructor_note": null}')

    monkeypatch.setattr(activity_submission, "download_submissions", lambda **options: {
        "downloads": [row, problem], "unreadable": [], "maximum_points": 10} if options["whole_work"] else None)
    monkeypatch.setattr(assignment_drafts.gemini, "generate", generate)
    monkeypatch.setattr(assignment_drafts.budget, "check", lambda *a, **k: (True, ""))
    activity = SimpleNamespace(name="Speak", rubric="", max_points=10, id=1)
    monkeypatch.setattr("musai.coursedates.late_windows.apply_score", lambda c, a, when, score: (score, ""))
    result = assignment_drafts.draft(SimpleNamespace(id=1), activity, None, owner="p@uach.mx", is_admin=False, student="",
                                     on_step=lambda _: None, for_save=True)
    plan = result["plans"][0]
    assert (plan["heard"], plan["seconds"], plan["proposed_grade"], plan["whole_work"]) == ("Hello, I am Ana.", 53, "9.0", True)
    assert plan["mistakes"] == ["he go → he goes"]
    assert "Ana" not in plan["proposed_feedback"]
    assert result["unavailable"] == [{"name": "Luis Pérez", "reason": recordings.SILENT}] and len(asked) == 1
    _, words, label, sound, nothing = asked[0]["contents"]
    assert words.endswith("Hello") and "48 seconds" in label and "no sound" in nothing
    assert sound.inline_data.mime_type == "audio/wav" and assignment_drafts.SPOKEN in asked[0]["system"]
    assert list(asked[0]["response_schema"].model_fields)[:3] == ["heard", "mistakes", "score_percent"]
    assignment_drafts.review_evidence("Write.", "", ["Hello"], owner="p@uach.mx", is_admin=False)
    assert asked[1]["response_schema"] is assignment_drafts.Review and assignment_drafts.SPOKEN not in asked[1]["system"]


def test_a_forum_voice_note_is_drafted_with_the_post_it_came_in(fake_moodle, monkeypatch, tmp_path):  # noqa: F811
    recorded = f"https://{HOST}/pluginfile.php/71/mod_forum/post/21/recording.ogg"
    attached = f"https://{HOST}/pluginfile.php/71/mod_forum/attachment/22/talk.mp3?forcedownload=1"
    FakeForum.posts_by["11"] = [{**post(21, 11, "Hello"), "message": "<p>Hello</p>" + PLAYER.format(url=recorded)},
                                {**post(22, 11, "And this"), "attachments": [{"url": attached}]}]
    monkeypatch.setattr(FakeForum, "posts", lambda self, uid, until=None: forum_drafts.user_posts(
        {"discussions": [{"id": 1, "name": "Topic", "posts": {"userposts": self.posts_by.get(uid, [])}}]}, uid, host=HOST, until=until))
    monkeypatch.setattr(forum_drafts, "_open", lambda *_: (SimpleNamespace(close=lambda: None),
                                                           SimpleNamespace(context="the session"), HOST))
    asked = []

    def fetch(context, groups, **options):
        asked.append((context, groups, options["area"], options["destination"].is_dir()))
        return [[_item(tmp_path, tone(1), f"n{n}") | {"seconds": 30 + n, "silent": False}] for n, _ in enumerate(groups)]

    monkeypatch.setattr(forum_drafts, "fetch_heard", fetch)
    seen = {}

    def review(instructions, guide, evidence, **options):
        seen.update(evidence=evidence, **options)
        return assignment_drafts.SpokenReview(heard="Hello.", score_percent=80, feedback="Good.", criteria=[])

    monkeypatch.setattr(assignment_drafts, "review_evidence", review)
    options = {"owner": "p", "is_admin": False, "student": "", "on_step": lambda _: None, "for_save": True}
    plan = forum_drafts.draft(COURSE, ACTIVITY, None, **options)["plans"][0]
    assert asked == [("the session", [[recorded], [attached]], "/mod_forum/", True)]
    first, _, _, second, label, _ = seen["evidence"]
    assert "1 words" in first and "recording.ogg" not in first and "And this" in second and "31 seconds" in label
    assert seen["spoken"] and (plan["heard"], plan["seconds"]) == ("Hello.", 61)
    FakeForum.posts_by["11"][1]["attachments"] = [{"url": attached.replace("talk", "talk2")}]
    assert forum_drafts.save_marks(COURSE, ACTIVITY, None, [plan], on_step=print)["reason"] == forum_drafts.CHANGED_SINCE
    monkeypatch.setattr(forum_drafts, "fetch_heard", lambda *a, **k: (_ for _ in ()).throw(recordings.Unheard(recordings.TOO_LONG)))
    result = forum_drafts.draft(COURSE, ACTIVITY, None, **options)
    assert result["plans"] == [] and result["unavailable"][0]["reason"] == recordings.TOO_LONG


def test_a_quiz_essay_gives_its_recording_and_not_the_players_buttons(browser):
    note = f"https://{HOST}/pluginfile.php/71/question/response_answer/10/3/55/recording.ogg"
    sent = f"https://{HOST}/pluginfile.php/71/question/response_attachments/10/3/55/talk.mp3?forcedownload=1"
    page = browser.new_page()

    def read(inside, attachments=""):
        page.set_content(f'''<form id="manualgradingform"><input name="qubaids" value="10">
            <h4>Attempt number 1 for Ana López (100011)</h4><div class="que essay"><div class="qtext">Talk about you.</div>
            <div class="ablock"><div class="answer"><div class="qtype_essay_response readonly">{inside}</div></div>
            <div class="attachments">{attachments}</div></div>
            <input name="q10:3_-mark" value=""><input name="q10:3_-maxmark" value="2"></div></form>''')
        return quiz_drafts.with_files(page.evaluate(quiz_drafts._ANSWERS)["answers"][0], HOST)

    built = (f'<p>My voice</p><div class="mediaplugin"><div class="video-js"><audio class="vjs-tech" src="{note}"><source '
             f'src="{note}"></audio><div class="vjs-control-bar"><button>Play</button>0:00</div></div></div>')
    answer = read(built, f'<a href="{sent}"><img class="icon" src="/theme/mp3.svg">talk.mp3</a>')
    assert (answer["answer"], answer["files"], answer["simple"]) == ("My voice", [note, sent], True)
    typed = read("<p>I am Ana.</p>")
    assert (typed["answer"], typed["files"], typed["simple"]) == ("I am Ana.", [], True)
    assert not read('<p>Look</p><iframe src="https://example.org/v"></iframe>')["simple"]
    assert quiz_drafts.response_fingerprint(answer) != quiz_drafts.response_fingerprint({**answer, "files": [note]})
    old = {key: typed[key] for key in ("id", "slot", "max", "heading", "prompt", "guide", "answer")}
    assert quiz_drafts.response_fingerprint(typed) == quiz_drafts.response_fingerprint(old)
    page.close()


WATCH = "https://www.youtube.com/watch?v=abcdefghijk"


@pytest.mark.parametrize("html", [
    '<p>My video: <a href="https://youtu.be/abcdefghijk?si=x1">here</a></p>', "<p>My video: https://www.youtube.com/shorts/abcdefghijk</p>",
    '<iframe src="https://www.youtube-nocookie.com/embed/abcdefghijk?rel=0"></iframe>',
    '<p><a href="https://m.youtube.com/watch?app=desktop&amp;v=abcdefghijk&amp;t=5s">https://m.youtube.com/watch?app=desktop&amp;v=abcdefghijk</a></p>',
    # What Moodle's own player makes of a pasted link.
    '<div class="mediaplugin mediaplugin_videojs d-block"><video data-setup-lazy="{&quot;techOrder&quot;: [&quot;youtube&quot;], '
    '&quot;sources&quot;: [{&quot;src&quot;:&quot;https:\\/\\/youtu.be\\/abcdefghijk&quot;}]}" class="video-js"><a class="mediafallbacklink" '
    'href="https://youtu.be/abcdefghijk">My talk</a></video></div>'])
def test_a_youtube_video_is_found_however_the_student_pasted_it(html):
    work = student_work.read(html, host=HOST, area=BOX)
    assert work.files == [WATCH] and not work.unseen and "not opened" not in work.text


@pytest.mark.parametrize("html, unseen", [
    ('<video class="video-js"><a class="mediafallbacklink" href="https://vimeo.com/76979871">Talk</a></video>', True),
    ('<a href="https://www.youtube.com/@somebody">my channel</a>', False), ('<a href="https://drive.google.com/file/d/1/view">v</a>', False)])
def test_another_site_is_never_taken_for_a_youtube_video(html, unseen):
    work = student_work.read(html, host=HOST, area=BOX)
    assert work.files == [] and work.unseen is unseen and ("not opened" in work.text) is not unseen


def _youtube(answers):
    """YouTube's two public answers about a video: (status, its page)."""
    def get(url, **_):
        status, page = answers[0] if "oembed" in url else (200, answers.pop(0)[1])
        return SimpleNamespace(ok=status == 200, status=status, text=lambda: page)

    outside = SimpleNamespace(request=SimpleNamespace(get=get), close=lambda: None)
    return SimpleNamespace(browser=SimpleNamespace(new_context=lambda **_: outside))


def _page(seconds, more='"isUnlisted":false'):
    return f'"videoDetails":{{"videoId":"abcdefghijk","title":"My talk","lengthSeconds":"{seconds}"}},{more}'


def test_a_video_is_measured_and_one_gemini_cannot_open_is_refused_before_it_costs():
    from musai.grading import videos

    def look(*answers):
        items = [{"content_type": videos.TYPE, "url": WATCH} for _ in answers]
        videos.look(_youtube(list(answers)), [*items, {"content_type": "text/plain"}])
        kept, = videos.handed_in([items], "Upload your video")
        return [item["seconds"] for item in kept]

    assert look((200, _page(150))) == [150] and look((200, _page(300)), (200, _page(300))) == [300, 300]
    for answers, reason in [([(401, "")], "public"), ([(400, "")], "public"), ([(200, _page(90, '"isUnlisted":true'))], "public"),
                            ([(200, _page(0))], "didn't answer"), ([(200, "Sign in to confirm")], "didn't answer"),
                            ([(500, "")], "didn't answer"), ([(200, _page(400)), (200, _page(400))], "10 minutes"),
                            ([(200, _page(5))] * 11, "more than 10")]:
        with pytest.raises(videos.Unwatched, match=reason):
            look(*answers)


@pytest.mark.parametrize("directions, words, more, watched", [
    ("Graba un video de dos minutos sobre tu ciudad", 200, [], True), ("Record yourself in English", 40, [], True),
    ("Exposición: tu tema en el foro", 60, [], True), ("Essay: the causes of the war", 3, [], True),
    ("Essay: the causes of the war", 200, [], False), ("Ensayo sobre el grabado mexicano", 200, [], False),
    ("Solve the exercises", 0, [{"content_type": "application/pdf"}], False),
    (f"Watch {WATCH} and record your opinion", 0, [], False)])
def test_a_video_is_the_students_work_or_a_source_they_cite(directions, words, more, watched):
    from musai.grading import videos

    long = {"content_type": videos.TYPE, "url": WATCH, "seconds": 90}
    (item, *_), rest = videos.handed_in([[long, *more], []], directions, words)
    assert rest == [] and (item == long if watched else item["content_type"] == "text/plain" and WATCH in item["text"])
    broken = {"content_type": videos.TYPE, "url": WATCH, "problem": videos.NOT_PUBLIC}
    if watched:
        with pytest.raises(videos.Unwatched):
            videos.handed_in([[broken, *more]], directions, words)
    else:  # a source nobody can open doesn't stop the grade of the writing
        assert WATCH in videos.handed_in([[broken, *more]], directions, words)[0][0]["text"]


def test_a_video_goes_to_gemini_by_its_address_with_its_length(monkeypatch):
    item = activity_submission.fetch_own_files(None, [WATCH], host=HOST, area=BOX)[0] | {"seconds": 150}
    asked = []

    def generate(**call):
        asked.append(call)
        return gemini.AiResult(ok=True, calls=1, text='{"heard": "Hi", "score_percent": 80, "feedback": "Good.", "criteria": []}')

    monkeypatch.setattr(assignment_drafts.gemini, "generate", generate)
    monkeypatch.setattr(assignment_drafts.budget, "check", lambda *a, **k: (True, ""))
    review = assignment_drafts.review_evidence("Present a place.", "", assignment_drafts.evidence([item]), owner="p@uach.mx",
                                               is_admin=False, spoken=assignment_drafts.spoken([item]))
    _, label, video = asked[0]["contents"]
    assert "150 seconds" in label and video.file_data.file_uri == WATCH and video.video_metadata.end_offset == "150s"
    assert assignment_drafts.WATCHED in asked[0]["system"] and asked[0]["profile"].name == "video_draft"
    told = assignment_drafts.heard(review, [item])
    assert told["seconds"] == 150 and told["videos"] == [WATCH]
