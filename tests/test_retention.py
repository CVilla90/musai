"""Old usage and error reports go; this month's usage, the lifetime numbers and other records do not change."""
import json
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlmodel import Session, SQLModel, select

from musai import audit, metering, observability, paths, retention
from musai.models import AppSetting, AuditLog, Professor, UsageEvent, UsageGrant

TODAY = date(2027, 7, 15)


@pytest.fixture
def cloud(tmp_path, monkeypatch):
    monkeypatch.setattr(metering, "today_local", lambda: TODAY)
    engine = create_engine(f"sqlite:///{(tmp_path / 'cloud.db').as_posix()}")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as sess:
        for who in ("ana@uach.mx", "luis@uach.mx"):
            sess.add(Professor(email=who, full_name=who))
            for day, kind in ((date(2026, 12, 20), "assistant"), (date(2026, 12, 21), "assistant"),
                              (date(2027, 1, 10), "content"), (date(2027, 1, 15), "assistant"), (TODAY, "assistant")):
                sess.add(UsageEvent(actor=who, day=day, kind=kind, tokens_in=100, tokens_out=10, seconds=1.5,
                                    micro_usd=333, model="gemini-3.5-flash-lite"))
        sess.add(UsageGrant(actor="ana@uach.mx", micro_usd=500, granted_by="owner@uach.mx"))
        for action in (observability.HTTP_ERROR, observability.AI_TURN, "people.approve"):
            for age in (91, 89):
                audit.log(sess, action, dry_run=False).created_at = datetime(2027, 7, 15, 12) - timedelta(days=age)
        sess.commit()
    return engine


def _numbers(sess):
    report = metering.owner_usage_report(sess, lifetime=True, today=TODAY)
    return ([metering.credit(sess, who) for who in ("ana@uach.mx", "luis@uach.mx")],
            {key: value for key, value in report["total"].items() if key != "actions"},
            metering.owner_usage_report(sess, today=TODAY)["total"])


def test_old_records_go_and_no_credit_comes_back(cloud):
    with Session(cloud) as sess:
        before = _numbers(sess)
        assert retention.clear(sess, today=TODAY) == {"usage_events": 6, "error_reports": 2, "use_counts": 0}
        sess.commit()
        assert _numbers(sess) == before
        rows = sess.exec(select(UsageEvent).where(UsageEvent.actor == "ana@uach.mx").order_by(UsageEvent.day)).all()
        assert [(row.kind, row.micro_usd) for row in rows] == [("earlier", 999), ("assistant", 333), ("assistant", 333)]
        left = [row.action for row in sess.exec(select(AuditLog)).all()]
        assert left.count("people.approve") == 2 and left.count(observability.HTTP_ERROR) == left.count(observability.AI_TURN) == 1
        assert left.count("retention_cleared") == 1 and sess.exec(select(UsageGrant)).one().micro_usd == 500


def test_the_monthly_totals_name_nobody_and_later_runs_add_to_them(cloud):
    with Session(cloud) as sess:
        before = _numbers(sess)[0]
        for today in (TODAY, TODAY, TODAY + timedelta(days=1)):  # twice the same day changes nothing
            retention.clear(sess, today=today)
            sess.commit()
        text = sess.get(AppSetting, retention.TOTALS).value
        months = json.loads(text)
        assert "@" not in text and months["2026-12"]["assistant"]["actions"] == 4
        assert months["2027-01"]["content"]["micro_usd"] == 666 and months["2027-01"]["assistant"]["requests"] == 2
        assert len(sess.exec(select(UsageEvent).where(UsageEvent.kind == "earlier")).all()) == 2
        assert _numbers(sess)[0] == before


def test_only_the_cloud_clears_once_a_day_and_a_failure_is_quiet(cloud, monkeypatch):
    runs = []
    monkeypatch.setattr(retention, "clear", lambda sess: runs.append(1) or 1 / 0)
    monkeypatch.setattr(retention, "_checked", None)
    monkeypatch.setattr(paths, "MODE", paths.DESKTOP)
    retention.now_and_then(cloud)
    assert not runs
    monkeypatch.setattr(paths, "MODE", paths.CLOUD)
    retention.now_and_then(cloud)
    retention.now_and_then(cloud)
    assert len(runs) == 1


@pytest.mark.parametrize("today, first_kept", [(date(2027, 7, 15), date(2027, 1, 15)), (date(2027, 3, 31), date(2026, 9, 28)),
                                                (date(2027, 6, 30), date(2026, 12, 28))])
def test_six_months_back(today, first_kept):
    assert retention._months_ago(today) == first_kept
