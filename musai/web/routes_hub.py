"""Pages the Course Assistant chat replaced, and the progress of a publish job.

What the retired home page saved (`hub_profile`, `course_hub`) and the code that drew and published it
(`coursebuild.hub`, `hub_store`, `publish_section`, `jobs`) are still here, and nothing in the app reaches them.
"""

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlmodel import Session

from musai.coursebuild import jobs
from musai.db import engine
from musai.web.app import templates
from musai.web.deps import my_course, owned_job

router = APIRouter()

@router.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_progress(request: Request, job_id: int):
    """Poll fragment for a publish job: the real steps the browser job has reached so far.

    Only a job from before the home page was retired can still be here."""
    return templates.TemplateResponse(request, "job_progress.html", {
        "request": request, "job": owned_job(request, jobs.get_job(job_id)),
        "job_id": job_id, "course": None,
    })


# ── retired pages: the Course Assistant chat in each course does what they did ──

@router.get("/assistant")
def retired_assistant():
    """The side assistant: its questions are answered by each course's chat."""
    return RedirectResponse("/", status_code=303)


@router.get("/courses/{course_id}/build")
def retired_builder(request: Request, course_id: int):
    """The Course Builder: the chat creates and changes content, reviewed on its card."""
    with Session(engine) as sess:
        my_course(request, sess, course_id)  # another professor's course is a 404, as everywhere
    return RedirectResponse(f"/courses/{course_id}", status_code=303)


@router.get("/courses/{course_id}/hub")
def retired_home_page(request: Request, course_id: int):
    """The home page form (retired December 24, 2026): one fixed design, published above the course's tabs. A course's
    introduction is content now: the professor describes it in the chat and it goes inside a tab."""
    with Session(engine) as sess:
        my_course(request, sess, course_id, allow_testing=True)
    return RedirectResponse(f"/courses/{course_id}", status_code=303)
