"""The MUSAI usage meter — what an action costs, and whose allowance it comes out of.

Two failure modes worth pinning, and neither is "the arithmetic is slightly off":

* **The bill lands on the wrong person.** Until 2026-08-16 every AI call in the app was billed
  to the literal string `web:carlos`, so a second professor would have spent the owner's budget
  and appeared in his usage. That is a leak as much as a billing bug — the Usage tab shows
  what someone did.
* **History changes price.** Gemini's introductory rate doubles on 2027-01-01. A ledger that
  re-prices old rows at today's card reports that last month got more expensive.
"""

from datetime import date, timedelta

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from musai import metering as met
from musai.config import settings
from musai.models import UsageEvent


@pytest.fixture
def sess():
    """A file-backed-shaped in-memory DB. StaticPool because the metering rollups read back
    what a previous statement wrote — see `feedback_a_flaky_test_is_a_finding`."""
    from sqlalchemy.pool import StaticPool

    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False},
                        poolclass=StaticPool)
    SQLModel.metadata.create_all(eng)
    with Session(eng) as s:
        yield s


# ── the rate card is arithmetic, not a vibe ───────────────────────────────────
def test_a_wall_second_costs_what_the_published_rates_say():
    """20 compute units on a 1 vCPU / 1 GiB machine, at $0.60 per million, and $0.16 for each hour of database.

    Pinned because every cost in the app is these numbers times a duration, so a typo here is wrong by a constant
    factor everywhere at once and looks plausible everywhere at once.
    """
    assert met.CU_PER_SECOND == pytest.approx(20.0)
    assert met.USD_PER_SECOND == pytest.approx(0.000012)
    assert met.price_micro_usd(requests=0, database=3600) == 160_000


def test_a_request_alone_pays_for_waking_the_database_and_the_next_one_only_for_the_time_between(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(met.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(met, "_database_used", float("-inf"))
    assert met.database_seconds(4) == 304
    now[0] += 20
    assert met.database_seconds(4) == 20
    now[0] += 299
    assert met.database_seconds() == 299
    now[0] += 3600  # it slept for most of that hour
    assert met.database_seconds(4) == 304


def test_an_assistant_question_costs_about_a_tenth_of_a_cent():
    micro = met.price_micro_usd(requests=1, seconds=3.0, tokens_in=1400, tokens_out=200)
    assert 800 <= micro <= 1200, f"an assistant question priced at {micro} micro-USD"


def test_the_ai_dominates_an_assistant_question_not_the_compute():
    """The fact that decides what is worth metering: tokens are the bill, seconds are rounding.

    If this ever inverts — a much cheaper model, or a much slower one — the design of the meter
    should be revisited, not just the numbers.
    """
    total = met.price_micro_usd(requests=1, seconds=3.0, tokens_in=1400, tokens_out=200)
    compute_only = met.price_micro_usd(requests=1, seconds=3.0)
    assert compute_only / total < 0.10


def test_a_page_view_is_three_orders_of_magnitude_below_a_question():
    """Why page views are not metered at all: a ledger row per view would cost more to store
    than the view. If this gap ever closes, that decision needs re-making."""
    view = met.price_micro_usd(requests=1, seconds=0.03)
    question = met.price_micro_usd(requests=1, seconds=3.0, tokens_in=1400, tokens_out=200)
    assert question / max(view, 1) > 500


def test_a_real_action_is_never_free():
    """Rounded up, so a ledger of real work can never sum to zero — which is exactly what a
    broken meter also looks like."""
    assert met.price_micro_usd(requests=1, seconds=0.001) >= 1
    assert met.price_micro_usd(requests=0, seconds=0.0) == 0


# ── the receipt does not get re-priced ────────────────────────────────────────
def test_a_recorded_cost_survives_a_rate_change(sess, monkeypatch):
    """🔴 The whole reason `micro_usd` is a stored column and not a computed property.

    Gemini's 3.6/3.7 introductory input price doubles on 2027-01-01. Re-pricing history would
    make last month more expensive than it was, and the professor who reads that has no way to
    tell a rate change from an error.
    """
    met.record(sess, "prof@uach.mx", "assistant", tokens_in=100_000, tokens_out=10_000,
               model="gemini-3.5-flash-lite")
    sess.commit()
    before = met.spent_micro_usd(sess, "prof@uach.mx", date(2000, 1, 1))
    assert before > 0

    # The rate card doubles under us.
    monkeypatch.setattr("musai.ai.gemini.PRICES",
                        {**__import__("musai.ai.gemini", fromlist=["PRICES"]).PRICES,
                         "gemini-3.5-flash-lite": (0.60, 5.00)})
    assert met.spent_micro_usd(sess, "prof@uach.mx", date(2000, 1, 1)) == before


def test_every_row_stamps_the_rate_card_that_priced_it(sess):
    met.record(sess, "prof@uach.mx", "assistant", tokens_in=1000, tokens_out=100)
    sess.commit()
    row = sess.exec(select(UsageEvent)).first()
    assert row.rate_card == met.RATE_CARD and row.rate_card


# ── whose bill is it ──────────────────────────────────────────────────────────
def test_spend_is_per_professor(sess):
    """🔴 The regression that made this feature necessary. One professor's requests must never count as another's."""
    met.record(sess, "ana@uach.mx", "assistant", tokens_in=500_000, tokens_out=50_000)
    met.record(sess, "beto@uach.mx", "assistant", tokens_in=1000, tokens_out=100)
    met.record(sess, met.SHARED, "check_in", database=100_000)
    sess.commit()
    ana, beto = met.credit(sess, "ana@uach.mx"), met.credit(sess, "beto@uach.mx")
    assert ana["used_micro_usd"] > beto["used_micro_usd"] * 10 > 0
    assert met.credit(sess, "nadie@uach.mx")["pct_left"] == 100


# ── the month ─────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("today, first, resets", [
    ("2026-12-21", "2026-11-22", "2026-12-22"), ("2026-12-22", "2026-12-22", "2027-01-22"),
    ("2027-01-21", "2026-12-22", "2027-01-22"), ("2027-01-31", "2027-01-22", "2027-02-22"),
    ("2028-02-29", "2028-02-22", "2028-03-22")])
def test_the_month_starts_on_the_22nd(today, first, resets):
    assert [str(day) for day in met.usage_month(date.fromisoformat(today))] == [first, resets]


def _spend(sess, actor, micro):
    """Book `micro` micro-dollars of recorded usage for `actor` as compute seconds."""
    met.record(sess, actor, "course_backup", requests=0, seconds=(micro / 1e6) / met.USD_PER_SECOND)
    sess.commit()


def test_everyone_gets_the_same_and_tax_and_margin_count(sess):
    """The owner, December 23, 2026: $1.50 a month for each approved professor, the owner too. What is recorded counts
    with 16% tax and a 10% margin, so the real bill stays under it."""
    _spend(sess, "prof@uach.mx", 400_000)
    c = met.credit(sess, "prof@uach.mx")
    assert c["grant_micro_usd"] == settings.usage_monthly_micro_usd == 1_500_000
    assert c["used_micro_usd"] == 510_400 and c["pct_left"] == 65 and c["state"] == "ok"
    assert met.credit(sess, settings.owner_email)["grant_micro_usd"] == 1_500_000


def test_it_is_full_again_on_the_22nd_and_what_the_owner_added_ends_too(sess, monkeypatch):
    from datetime import datetime

    from musai.models import UsageGrant

    monkeypatch.setattr(met, "today_local", lambda: date(2027, 1, 21))
    met.record(sess, "prof@uach.mx", "assistant", database=30_000, day=date(2026, 12, 22))
    sess.add(UsageGrant(actor="prof@uach.mx", micro_usd=1_000_000, granted_by="owner", created_at=datetime(2027, 1, 5)))
    sess.commit()
    c = met.credit(sess, "prof@uach.mx")
    assert c["grant_micro_usd"] == 2_500_000 and c["pct_left"] < 50 and c["resets"] == date(2027, 1, 22)
    monkeypatch.setattr(met, "today_local", lambda: date(2027, 1, 22))
    c = met.credit(sess, "prof@uach.mx")
    assert (c["grant_micro_usd"], c["pct_left"], c["resets"]) == (1_500_000, 100, date(2027, 2, 22))


def test_under_ten_percent_left_warns_and_zero_refuses_ai(sess, monkeypatch):
    monkeypatch.setattr(settings, "usage_enforce", True)
    _spend(sess, "casi@uach.mx", 1_100_000)  # 1,403,600 with tax and margin: 6% left
    assert met.credit(sess, "casi@uach.mx")["state"] == "low"
    assert met.check(sess, "casi@uach.mx") == (True, "")
    _spend(sess, "casi@uach.mx", 100_000)
    assert met.credit(sess, "casi@uach.mx")["state"] == "empty"
    assert met.check(sess, "casi@uach.mx") == (False, "credit_used_up")


def test_enforcement_can_be_switched_off(sess, monkeypatch):
    monkeypatch.setattr(settings, "usage_enforce", False)
    _spend(sess, "gastador@uach.mx", 5_000_000)
    assert met.credit(sess, "gastador@uach.mx")["state"] == "empty"
    assert met.check(sess, "gastador@uach.mx") == (True, "")


def test_the_month_is_a_professors_only_limit(sess, monkeypatch):
    from musai.ai import budget
    from musai.ai.gemini import AiResult

    monkeypatch.setattr(settings, "usage_enforce", True)
    budget.record(sess, "mucho@uach.mx", AiResult(ok=True, calls=50_000, tokens_in=90_000_000))  # no daily limit
    assert budget.check(sess, "mucho@uach.mx") == (True, "")
    _spend(sess, "sin-credito@uach.mx", 2_000_000)
    assert budget.check(sess, "sin-credito@uach.mx") == (False, "credit_used_up")
    assert budget.usage_today(sess, "sin-credito@uach.mx").blocked == 1


def test_an_unknown_kind_still_records_rather_than_crashing(sess):
    """A kind added to a route and forgotten in KINDS must show under its raw name. Losing the
    row is the one outcome that is worse than an ugly label."""
    met.record(sess, "prof@uach.mx", "some_new_thing", seconds=5.0)
    sess.commit()
    assert [row["label"] for row in met.owner_usage_report(sess)["workflows"]] == ["Some New Thing"]


def test_a_metering_failure_never_reaches_the_caller(monkeypatch):
    """`record_safely` runs on the job worker thread, where an exception is reported to the
    professor as the restore having failed. An accounting error must not do that."""
    monkeypatch.setattr(met, "record",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("ledger down")))
    met.record_safely("prof@uach.mx", "course_restore", seconds=900.0)  # must not raise


# ── the Usage tab, end to end ─────────────────────────────────────────────────
@pytest.fixture
def client(sign_in, monkeypatch):
    """Signed in, against the suite's own database copy. Follows no redirects, so the auth
    gate turning a page into a 303 shows up as a failure instead of as the landing page —
    `feedback_a_redirect_swallows_a_negative_test`."""
    from fastapi.testclient import TestClient

    from musai.web.app import app

    return sign_in(TestClient(app, follow_redirects=False))


def test_the_usage_tab_shows_a_share_of_usage_without_amounts(client):
    r = client.get("/settings?tab=usage")
    assert r.status_code == 200
    assert "Running it has real costs (hosting, database and AI)" in r.text
    assert "of this month’s usage available" in r.text and "It starts again at 100% on" in r.text
    assert "$" not in r.text.split("Your usage", 1)[1].split("</section>", 1)[0]
    assert settings.gemini_model not in r.text
    assert "Production database estimate" not in r.text


def test_owner_usage_periods_preserve_receipt_prices_and_hide_unmatched_actor_ids(sess):
    from musai.models import Professor

    today = date(2026, 12, 8)
    email = "pilot.faculty@uach.mx"
    sess.add(Professor(email=email, full_name="Pilot Professor"))
    recent = met.record(sess, email, "assistant", tokens_in=1400, tokens_out=200,
                        seconds=3, day=today - timedelta(days=29))
    old = met.record(sess, email, "course_backup", seconds=180, day=today - timedelta(days=30))
    other = met.record(sess, "legacy-actor-identifier", "course_backup", seconds=70, day=today)
    met.record(sess, email, "assistant", tokens_in=9999, day=today + timedelta(days=1))
    sess.commit()

    current = met.owner_usage_report(sess, today=today)
    assert current["start"] == today - timedelta(days=29)
    assert current["professor_count"] == 1
    assert current["total"]["actions"] == 2
    assert current["total"]["tokens_in"] == 1400
    assert current["total"]["tokens_out"] == 200
    assert current["total"]["minutes"] == pytest.approx(73 / 60)
    recent_usd = (recent.micro_usd + other.micro_usd) / met.MICRO
    assert current["total"]["combined_usd"] == pytest.approx(recent_usd)
    assert current["total"]["buffered_usd"] == pytest.approx(recent_usd * 1.16 * 1.10, abs=1e-6)
    assert current["total"]["gemini_usd"] > 0
    assert "legacy-actor-identifier" not in repr(current)
    assert any(row["email"] == email for row in current["professors"])

    month = met.owner_usage_report(sess, today=today, month=True)
    assert (month["start"], month["window"], month["total"]["actions"]) == (date(2026, 11, 22), "month", 1)

    lifetime = met.owner_usage_report(sess, today=today, lifetime=True)
    assert lifetime["total"]["actions"] == 3
    assert lifetime["total"]["combined_usd"] == pytest.approx(recent_usd + old.micro_usd / met.MICRO)
    assert lifetime["total"]["gemini_usd"] == current["total"]["gemini_usd"]


def test_usage_report_requires_the_direct_owner_and_admin_password(client, sign_in, sess, monkeypatch):
    import re

    from musai.models import Professor
    from musai.security import admin_password
    from musai.web import routes_admin, routes_settings

    monkeypatch.setattr(routes_settings, "engine", sess.get_bind())
    monkeypatch.setattr(routes_admin, "engine", sess.get_bind())
    password = "Synthetic admin password"
    monkeypatch.setattr(settings, "admin_panel_password_hash", admin_password.hash_password(password))
    participant = "Pilot Usage Participant"
    email = "pilot.participant@uach.mx"
    sess.add(Professor(email=email, full_name=participant))
    met.record(sess, email, "assistant", tokens_in=5000, tokens_out=500,
               day=met.today_local() - timedelta(days=31))
    sess.commit()

    response = client.get("/settings?tab=usage")
    assert response.status_code == 200
    assert participant not in response.text

    locked = client.get("/admin")
    assert locked.status_code == 200
    assert "Admin password" in locked.text and participant not in locked.text
    csrf = re.search(r'name="csrf" value="([^"]+)"', locked.text)[1]
    assert client.post("/admin/unlock", data={"csrf": "forged", "password": password}).status_code == 403
    assert client.post("/admin/unlock", data={"csrf": csrf, "password": "wrong"}).status_code == 403
    assert client.post("/admin/unlock", data={"csrf": csrf, "password": password}).status_code == 303
    response = client.get("/admin?usage_window=lifetime&start=&end=&db_hours=744&db_data=0.01&db_recovery=0.01")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    assert "Pilot usage" in response.text
    assert "Last 30 days" in response.text and "This month" in response.text
    assert "Lifetime" in response.text
    assert participant in response.text
    assert "5,000" in response.text
    assert "Production database estimate" in response.text
    assert "$119.06" in response.text

    assert client.post("/admin/lock", data={"csrf": csrf}).status_code == 303
    assert participant not in client.get("/admin").text

    for email, signed_in_as in (
        ("pilot.other@uach.mx", None),
        (settings.owner_email, "pilot.recovery@example.net"),
    ):
        client.cookies.clear()
        sign_in(client, email=email, signed_in_as=signed_in_as)
        response = client.get("/settings?tab=usage&usage_window=lifetime")
        assert response.status_code == 200
        assert f"Signed in as {email}" in response.text
        assert "Your usage" in response.text
        assert "Pilot usage" not in response.text
        assert participant not in response.text
        assert client.get("/admin").status_code == 404

    monkeypatch.setattr(settings, "__pydantic_fields_set__", settings.model_fields_set - {"admin_email"})
    client.cookies.clear()
    sign_in(client, email=settings.owner_email)
    assert "Pilot usage" not in client.get("/settings?tab=usage").text


def test_the_usage_tab_says_courses_and_grades_are_never_blocked(client):
    r = client.get("/settings?tab=usage")
    assert "your courses and grades are never blocked" in r.text


def test_low_credit_warns_on_every_page_and_empty_credit_says_ai_is_paused(client, sign_in, monkeypatch):
    from musai.db import engine

    monkeypatch.setattr(settings, "usage_enforce", True)
    sign_in(client, email="banner@uach.mx")
    with Session(engine) as s:
        _spend(s, "banner@uach.mx", 1_100_000)
    assert "When it runs out, AI features pause until" in client.get("/settings?tab=language").text
    with Session(engine) as s:
        _spend(s, "banner@uach.mx", 200_000)
    page = client.get("/settings?tab=language").text
    assert "AI features are paused" in page and "No usage available" in page
    assert "usage-popup" in page


def test_an_unknown_tab_falls_back_instead_of_rendering_a_blank_page(client):
    r = client.get("/settings?tab=nonsense")
    assert r.status_code == 200
    assert "Your passwords are encrypted" in r.text


def test_the_passwords_tab_is_still_the_default(client):
    r = client.get("/settings")
    assert r.status_code == 200
    assert "Your passwords are encrypted" in r.text
    assert 'name="password"' in r.text


def test_the_navbar_meter_links_to_the_usage_tab(client):
    """It is the only affordance that answers "why is that number what it is?"."""
    r = client.get("/settings")
    assert '/settings?tab=usage' in r.text


def test_a_signed_out_visitor_gets_no_meter_and_no_crash():
    """🔴 The meter is a template global on every page. If it raised when signed out — and
    `current_professor` does 401 when signed out — it would take down the landing page to
    report an accounting total."""
    from fastapi.testclient import TestClient

    from musai.web.app import app

    r = TestClient(app, follow_redirects=False).get("/")
    assert r.status_code == 200
    assert "credit left" not in r.text


# ── what the app is used FOR ──────────────────────────────────────────────────
def test_an_assistant_row_records_which_tools_ran_not_the_question(sess, monkeypatch):
    """⭐ The only record of what professors use the assistant for, and it cannot be
    backfilled — a question not classified when it was asked is gone.

    🔴 Tool names, never the question text. `student_status` says someone looked a student up
    without keeping a word of what they typed. Storing the question would answer the same
    product question and make every professor's phrasing readable by whoever opens the admin
    panel; this is the version that does not have to be walked back later.
    """
    from musai.ai.gemini import AiResult
    from musai.assistant import agent

    monkeypatch.setattr(agent, "ACTOR", "prof@uach.mx")
    monkeypatch.setattr(
        "musai.ai.gemini.generate",
        lambda **kw: AiResult(ok=True, text="1-LED-A is at 7.8.", tools=["student_status"],
                              tokens_in=1400, tokens_out=200,
                              model="gemini-3.5-flash-lite"))
    monkeypatch.setattr("musai.db.engine", sess.get_bind())

    out = agent.ask("how is she doing?", actor="prof@uach.mx", is_admin=True)
    assert out["ok"] is True

    row = sess.exec(select(UsageEvent).where(UsageEvent.kind == "assistant")).first()
    assert row.detail == "student_status"
    assert "how is she doing" not in row.detail


def test_the_pilot_credit_does_not_apply_to_susai_phone_actors(sess, monkeypatch):
    monkeypatch.setattr(settings, "usage_enforce", True)
    _spend(sess, "wa:5210000000000", 5_000_000)
    assert met.check(sess, "wa:5210000000000") == (True, "")
