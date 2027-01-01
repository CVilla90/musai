"""Owner reports and shareable exports built from structured diagnostic data."""

import csv
import json
import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from io import BytesIO, StringIO
from math import ceil
from zipfile import ZIP_DEFLATED, ZipFile
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import and_, or_
from sqlmodel import Session, select

from musai import jobs, observability, use_counts
from musai.config import settings
from musai.models import AuditLog, JobRequest, UsageEvent
from musai.semesters import day_start

ROW_LIMIT = 5000
_PENDING = ("pending", "running")
_REASONS = observability.AI_REASONS | {"budget", "format", "provider"}
_WORKFLOW_NAMES = {"content_agent": "content_assistant", "content_proposal": "content_assistant",
                   "content_apply": "content_assistant", "syllabus_draft": "syllabus_plan"}
COUNTERS = ("completed", "failed_jobs", "awaiting_input", "in_progress", "stalled", "writes_to_check",
            "approved", "approved_after_edits", "declined", "http_errors", "ai_turns", "ai_failures",
            "provider_attempts", "usage_records", "input_tokens", "output_tokens", "estimated_micro_usd")


def _workflow(value):
    key = observability.identifier(value)
    return _WORKFLOW_NAMES.get(key, key)


def _object(raw):
    try:
        data = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _integer(value):
    return value if type(value) is int and 0 <= value <= 10**12 else None


def _code(value, allowed, default=None):
    return value if isinstance(value, str) and value in allowed else default


def _reference(value):
    return value if isinstance(value, str) and re.fullmatch(r"[a-f0-9]{24}", value) else None


def _iso(instant):
    return instant.isoformat(timespec="seconds") + "Z"


def _progress(result, created_at):
    stamp = result.get("last_progress_at")
    if isinstance(stamp, str):
        try:
            value = datetime.fromisoformat(stamp)
            return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value
        except ValueError:
            pass
    return created_at


def _bounded(sess, statement):
    # Project only the fields necessary for the report and read large job results in batches.
    return sess.exec(statement.limit(ROW_LIMIT + 1).execution_options(yield_per=100))


def _job_event(row, now):
    job_id, kind, status, created, finished, raw = row
    result = _object(raw)
    last_progress = _progress(result, created)
    if status in _PENDING and (now - last_progress).total_seconds() > jobs.STALE_AFTER_S:
        outcome = "stalled"
    elif status == "done" and result.get("needs_file") is True:
        outcome = "awaiting_input"
    else:
        outcome = _code(status, {*_PENDING, "done", "failed"}, "unknown")

    revision = _integer(result.get("revision"))
    decision = _code(result.get("decision"), {"approve", "auto", "decline"})
    if kind == "syllabus_plan" and _integer(result.get("build_job_id")):
        decision = "approve"
    error_code = None
    if outcome == "failed":
        error_code = (observability.identifier(result.get("diagnostics_error_code"), None)
                      or _code(result.get("provider_reason"), _REASONS)
                      or _code(result.get("reason"), _REASONS))
        if not error_code and isinstance(result.get("events"), list):
            for event in reversed(result["events"]):
                if isinstance(event, dict) and _code(event.get("event"), {
                    "proposal_failed", "apply_failed", "activity_restore_failed",
                }):
                    error_code = observability.identifier(event.get("error_type"), "workflow_failed")
                    break
        error_code = error_code or "workflow_failed"
    return {
        "source": "job", "workflow": _workflow(kind), "job_id": job_id, "at": _iso(finished or created),
        "started_at": _iso(created), "last_progress_at": _iso(last_progress),
        "duration_ms": max(0, round((finished - created).total_seconds() * 1000)) if finished else None,
        "outcome": outcome, "error_code": error_code, "decision": decision,
        "draft_edits": revision, "related_plan_id": _integer(result.get("syllabus_plan_id")),
        "write_needs_verification": result.get("check_moodle") is True or result.get("delivery_unknown") is True,
        "request_id": _reference(result.get("request_id")),
        "release": observability.identifier(result.get("release"), "unlabeled"),
    }


_AI_NUMBERS = ("input_characters", "input_tokens", "output_tokens", "thinking_tokens",
               "cached_input_tokens", "tool_input_tokens", "provider_attempts", "distinct_tools")


def _audit_event(row):
    action, stamp, raw = row
    fields = _object(raw)
    common = {"at": _iso(stamp), "request_id": _reference(fields.get("request_id")),
              "release": observability.identifier(fields.get("release"), "unlabeled"),
              "duration_ms": _integer(fields.get("elapsed_ms"))}
    if action == observability.HTTP_ERROR:
        return {**common, "source": "http", "workflow": "http", "outcome": "failed",
                "route": observability.route_pattern(fields.get("route")),
                "method": _code(fields.get("method"), {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}, "OTHER"),
                "status_code": _integer(fields.get("status_code")),
                "error_code": observability.identifier(fields.get("error_code"), "http_error")}
    return {**common, "source": "ai", "workflow": _workflow(fields.get("workflow")),
            "job_id": _integer(fields.get("job_id")),
            "outcome": _code(fields.get("outcome"), {"done", "failed"}, "unknown"),
            "error_code": _code(fields.get("error_code"), _REASONS),
            "model": observability.model_name(fields.get("model")),
            "requested_model": observability.model_name(fields.get("requested_model")),
            **{key: _integer(fields.get(key)) for key in _AI_NUMBERS}}


def _usage_event(row):
    day, stamp, kind, model, inputs, outputs, requests, cost, seconds, rate_card = row
    return {"source": "usage", "at": _iso(stamp), "day": day.isoformat(), "workflow": _workflow(kind),
            "metered_kind": observability.identifier(kind),
            "model": observability.model_name(model) if model else "", "input_tokens": inputs, "output_tokens": outputs,
            "metered_requests": requests, "estimated_micro_usd": cost, "worker_seconds": seconds,
            "rate_card": observability.identifier(rate_card, "")}


def _local_day(stamp, zone):
    return datetime.fromisoformat(stamp).astimezone(zone).date().isoformat()


def _rollups(events, *, by_day):
    groups = defaultdict(lambda: ({key: 0 for key in COUNTERS}, []))
    for event in events:
        key = (event["day"] if by_day else "", event["workflow"])
        row, latencies = groups[key]
        source = event["source"]
        if source == "job":
            outcome = event["outcome"]
            counter = {"done": "completed", "failed": "failed_jobs", "pending": "in_progress",
                       "running": "in_progress", "stalled": "stalled", "awaiting_input": "awaiting_input"}.get(outcome)
            if counter:
                row[counter] += 1
            row["writes_to_check"] += event["write_needs_verification"]
            row["approved"] += event["decision"] == "approve"
            row["approved_after_edits"] += event["decision"] == "approve" and bool(event["draft_edits"])
            row["declined"] += event["decision"] == "decline"
            if outcome in ("done", "failed") and event["duration_ms"] is not None:
                latencies.append(event["duration_ms"])
        elif source == "http":
            row["http_errors"] += 1
        elif source == "ai":
            row["ai_turns"] += 1
            row["ai_failures"] += event["outcome"] == "failed"
            row["provider_attempts"] += event["provider_attempts"] or 0
        else:
            row["usage_records"] += 1
            for metric in ("input_tokens", "output_tokens", "estimated_micro_usd"):
                row[metric] += event[metric]
    output = []
    for (day, workflow), (row, latencies) in sorted(groups.items()):
        latencies.sort()
        output.append({"day": day, "workflow": workflow, **row,
                       "job_p95_ms": latencies[ceil(.95 * len(latencies)) - 1] if latencies else None})
    return output


def report(sess: Session, start: date, end: date, *, now: datetime | None = None):
    now = now or datetime.utcnow()
    try:
        zone = ZoneInfo(settings.timezone)
    except ZoneInfoNotFoundError:
        zone = timezone.utc
    begin, after = day_start(start), day_start(end + timedelta(days=1))
    job_stamp = or_(and_(JobRequest.finished_at >= begin, JobRequest.finished_at < after),
                    and_(JobRequest.finished_at.is_(None), JobRequest.created_at >= begin, JobRequest.created_at < after))
    if begin <= now < after:
        # Keep an older job visible while it is waiting for reconciliation.
        job_stamp = or_(job_stamp, and_(JobRequest.status.in_(_PENDING), JobRequest.created_at < begin))
    job_rows = select(JobRequest.id, JobRequest.kind, JobRequest.status, JobRequest.created_at,
                      JobRequest.finished_at, JobRequest.result_json).where(job_stamp).order_by(JobRequest.id.desc())
    audit_rows = select(AuditLog.action, AuditLog.created_at, AuditLog.detail_json).where(
        AuditLog.action.in_((observability.HTTP_ERROR, observability.AI_TURN)),
        AuditLog.created_at >= begin, AuditLog.created_at < after,
    ).order_by(AuditLog.id.desc())
    usage_rows = select(UsageEvent.day, UsageEvent.created_at, UsageEvent.kind, UsageEvent.model,
                        UsageEvent.tokens_in, UsageEvent.tokens_out, UsageEvent.requests, UsageEvent.micro_usd,
                        UsageEvent.seconds, UsageEvent.rate_card).where(
        UsageEvent.day >= start, UsageEvent.day <= end,
    ).order_by(UsageEvent.id.desc())

    events, limited = [], []
    for source, statement, shape in (("jobs", job_rows, lambda row: _job_event(row, now)),
                                     ("diagnostics", audit_rows, _audit_event), ("usage", usage_rows, _usage_event)):
        for index, row in enumerate(_bounded(sess, statement)):
            if index == ROW_LIMIT:
                limited.append(source)
                break
            event = shape(row)
            if "day" not in event:
                event["day"] = _local_day(event["at"], zone)
            events.append(event)

    events.sort(key=lambda event: event["at"], reverse=True)
    workflows = _rollups(events, by_day=False)
    problems = [event for event in events if event.get("outcome") in ("failed", "stalled")
                or event.get("write_needs_verification")]
    problems.sort(key=lambda event: (not event.get("write_needs_verification"),
                                      event.get("outcome") != "stalled"))
    return {"start": start.isoformat(), "end": end.isoformat(), "timezone": str(zone), "generated_at": _iso(now),
            "release": observability.identifier(settings.diagnostics_release, "unlabeled"),
            "limited": limited, "events": events, "daily": _rollups(events, by_day=True), "workflows": workflows,
            "totals": {key: sum(row[key] for row in workflows) for key in COUNTERS},
            "problems": problems[:15], "use": use_counts.summary(sess, start, end), "use_daily": use_counts.daily(sess, start, end)}


def archive(data):
    fields = ["day", "workflow", *COUNTERS, "job_p95_ms"]
    summary = StringIO()
    writer = csv.DictWriter(summary, fieldnames=fields)
    writer.writeheader()
    writer.writerows(data["daily"])
    manifest = {key: data[key] for key in ("start", "end", "timezone", "generated_at", "release", "limited")}
    manifest.update(schema_version=1, max_rows_per_source=ROW_LIMIT, event_count=len(data["events"]))
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as zipped:
        zipped.writestr("summary.csv", summary.getvalue())
        use = StringIO()
        csv.writer(use).writerows([("day", "what", "count"), *data["use_daily"]])
        zipped.writestr("use.csv", use.getvalue())
        zipped.writestr("manifest.json", json.dumps(manifest, indent=2) + "\n")
        with zipped.open("events.jsonl", "w") as output:
            for event in reversed(data["events"]):
                output.write((json.dumps(event, separators=(",", ":")) + "\n").encode())
        zipped.writestr("README.txt", (
            "MUS+AI diagnostics\n\n"
            "summary.csv groups jobs, AI calls and recorded usage by workflow and local day. "
            "Job durations are in milliseconds. p95 is the 95th percentile of finished job durations.\n"
            "Token and estimated cost totals use UsageEvent receipts. AI events describe individual "
            "provider turns and should not be added to the receipts. Output includes thinking tokens.\n"
            "use.csv has how MUS+AI was used, everyone together: chat.<kind>.<how it ended>, vote, why, mood, page "
            "and own_ai (questions from the professors' own AI, read or refused). "
            "not_done means that the chat asked back or could not do it.\n"
            "events.jsonl has chronological job snapshots, HTTP errors, AI turns and usage receipts. "
            "Event timestamps are UTC. Job IDs and request IDs can link related events.\n"
            "A stalled job has no recorded progress for over an hour. Older jobs use creation time "
            "when no progress timestamp is available. A write to check may have reached Moodle.\n"
            "Current exports can include older, still-open jobs. The manifest flags any source "
            "that reached the row limit; use a narrower range for more detail.\n"
        ))
    return buffer.getvalue()
