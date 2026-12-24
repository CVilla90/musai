"""What MUS+AI costs the owner, and how much of the month's usage a professor has left.

Each approved professor may use the same amount every month (`settings.usage_monthly_micro_usd`), counted
from the 22nd, the day the owner's card closes. Professors only ever see a percentage.

What one AI request costs is the sum of what the owner is billed for it:

    Gemini             the tokens, at the model's price (`ai.gemini.PRICES`)
    Replit, the app    the seconds the machine worked, and the request
    Replit, database   the time the request keeps PostgreSQL awake: it is billed by the hour awake, and it stays
                       awake 5 minutes after each use, so a request on its own costs more here than in Gemini

plus the tax, plus a margin (`with_margin`), so the real bill stays under the estimate. The app's own check-ins
wake the database too: they are written down as shared cost (`SHARED`), never in a professor's usage.

* **Price at the time of the event and store the receipt.** `UsageEvent.micro_usd` is written once, before tax and
  margin. Prices change; re-pricing history at today's would report that last month got more expensive.
* **Page views are not written down.** A row would cost more than the view it measures.
"""

from __future__ import annotations

import threading
import time
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal, ROUND_CEILING
from typing import Optional

from sqlmodel import Session, func, select

from musai import paths
from musai.config import settings
from musai.models import Professor, UsageEvent
from musai.semesters import today_local

#: Bump when a rate below changes. Stamped onto every row so an old number stays explainable.
RATE_CARD = "2026-12-23"

POSTGRES_RATES = (
    Decimal("0.16"), Decimal("0.35"), Decimal("0.20"), Decimal("0.09"),
)


def round_cost(usd: Decimal | float) -> Decimal:
    return Decimal(str(usd)).quantize(Decimal("0.01"), rounding=ROUND_CEILING)


def postgres_estimate(hours: Decimal, data: Decimal, recovery: Decimal, backups: Decimal) -> dict:
    quantities = (hours, data, recovery, backups)
    costs = [round_cost(quantity * rate) for quantity, rate in zip(quantities, POSTGRES_RATES)]
    return {"quantities": quantities, "rates": POSTGRES_RATES, "costs": costs, "total": sum(costs)}

# ── Replit Autoscale ──────────────────────────────────────────────────────────
# docs.replit.com/billing/deployment-pricing, read 2026-12-23.
USD_PER_COMPUTE_UNIT = 0.60 / 1e6
USD_PER_REQUEST = 0.40 / 1e6
CU_PER_CPU_SECOND = 18.0
CU_PER_GIB_SECOND = 2.0

#: The container we size for. Autoscale bills the machine you configured, not the CPU you
#: happened to use, so these are the two numbers that turn wall-clock into money.
CONTAINER_VCPU = 1.0
CONTAINER_GIB = 1.0

#: 20 compute units per wall-second on a 1 vCPU / 1 GiB machine → $0.000012/s.
CU_PER_SECOND = CU_PER_CPU_SECOND * CONTAINER_VCPU + CU_PER_GIB_SECOND * CONTAINER_GIB
USD_PER_SECOND = CU_PER_SECOND * USD_PER_COMPUTE_UNIT

# ── Replit PostgreSQL ─────────────────────────────────────────────────────────
# docs.replit.com/billing/about-usage-based-billing, read 2026-12-23: billed while awake, and awake for five
# minutes after the last use.
USD_PER_DATABASE_SECOND = float(POSTGRES_RATES[0]) / 3600
DATABASE_STAYS_AWAKE = 300.0

MICRO = 1_000_000  # micro-USD per USD
#: Mexican IVA. Google and Replit bill before tax.
TAX_PCT = 16
#: On top of everything, so the bill never passes the estimate.
MARGIN_PCT = 10
#: The day of the month the owner's card closes, when everyone's usage starts again. Several texts say "the 22nd".
RESET_DAY = 22
#: Who a cost belongs to when no professor asked for it. Without "@", so it is nobody's usage.
SHARED = "shared"


# ── kinds ─────────────────────────────────────────────────────────────────────
#: The name of each kind in Admin. One missing here is still written down, under its own name.
KINDS = {
    "assistant": "Assistant question",
    "build_compose": "Content composed",
    "course_publish": "Content published",
    "susai": "Student assistant",
    "map_courses": "Course mapping",
    "course_backup": "Course backup",
    "course_restore": "Course restore",
    "credential_check": "Password test",
    "messages": "Messages sent",
    "check_in": "App check-ins",
    "earlier": "Earlier usage",
}


def label_for(kind: str) -> str:
    return KINDS.get(kind, kind.replace("_", " ").title())


# ── pricing ───────────────────────────────────────────────────────────────────
_database = threading.Lock()
_database_used = float("-inf")


def database_seconds(working: float = 0.0) -> float:
    """How much longer the database is awake because of this use, now ending after `working` seconds.

    Alone, it woke up for this one: the work and the five minutes after it. Right behind another use, only the time
    between the two. Counted in memory: the cloud is one machine, and a machine that just started found it asleep.
    """
    global _database_used
    with _database:
        now = time.monotonic()
        awake, _database_used = min(now - _database_used, working + DATABASE_STAYS_AWAKE), now
    return awake


def price_micro_usd(*, requests: int = 1, seconds: float = 0.0, database: float = 0.0,
                    tokens_in: int = 0, tokens_out: int = 0, model: str = "") -> int:
    """Cost of one action in millionths of a USD, at today's rate card, before tax and margin.

    Rounded UP to the nearest micro-dollar when anything at all was consumed, so that a real
    action never books as free. A ledger of zeroes that sums to zero is indistinguishable from
    a broken meter.
    """
    from musai.ai.gemini import prices_for

    usd = requests * USD_PER_REQUEST + seconds * USD_PER_SECOND + database * USD_PER_DATABASE_SECOND
    if tokens_in or tokens_out:
        pin, pout = prices_for(model or settings.gemini_model)
        usd += (tokens_in / 1e6) * pin + (tokens_out / 1e6) * pout
    micro = usd * MICRO
    if micro <= 0:
        return 0
    return max(1, int(micro + 0.5))


def record(sess: Session, actor: str, kind: str, *, detail: str = "",
           requests: int = 1, seconds: float = 0.0, database: float = 0.0, tokens_in: int = 0,
           tokens_out: int = 0, model: str = "", day: Optional[date] = None) -> UsageEvent:
    """Book one priced action. The caller commits.

    Never raises into the caller's path: a metering failure must not break a restore. The
    worst outcome of a lost row is an understated bill, and that is strictly better than a
    professor's course write dying because the accountant tripped.
    """
    ev = UsageEvent(
        actor=actor, day=day or today_local(), kind=kind, detail=detail[:200],
        tokens_in=tokens_in, tokens_out=tokens_out, model=model or "",
        seconds=round(seconds, 2), requests=requests,
        micro_usd=price_micro_usd(requests=requests, seconds=seconds, database=database, tokens_in=tokens_in,
                                  tokens_out=tokens_out, model=model),
        rate_card=RATE_CARD,
    )
    sess.add(ev)
    return ev


def record_safely(actor: str, kind: str, **kw) -> None:
    """`record` + its own session + its own commit, swallowing every failure.

    For the call sites that are NOT in a request handler — the job worker thread, most
    importantly, where an exception has nothing above it to catch and would be reported to the
    professor as the restore having failed.
    """
    from musai.db import engine

    try:
        with Session(engine) as sess:
            record(sess, actor, kind, **kw)
            sess.commit()
    except Exception:                                            # noqa: BLE001
        from musai.automation._log import logger as log

        log.warning(f"usage: could not record {kind} for {actor} (not fatal)")


# ── the month ─────────────────────────────────────────────────────────────────
def usage_month(today: Optional[date] = None) -> tuple[date, date]:
    """The first day of the current usage month and of the next one: from the 22nd to the 21st, on campus time."""
    today = today or today_local()
    first = today.replace(day=RESET_DAY)
    if first > today:
        first = (first.replace(day=1) - timedelta(days=1)).replace(day=RESET_DAY)
    return first, (first.replace(day=1) + timedelta(days=32)).replace(day=RESET_DAY)


def spent_micro_usd(sess: Session, actor: str, since: date) -> int:
    """What was written down for them from that day on, before tax and margin."""
    return int(sess.exec(select(func.coalesce(func.sum(UsageEvent.micro_usd), 0))
                         .where(UsageEvent.actor == actor, UsageEvent.day >= since)).one() or 0)


def owner_usage_report(sess: Session, *, lifetime: bool = False, today: date | None = None, month: bool = False,
                       professor: str = "", start_date: date | None = None,
                       end_date: date | None = None) -> dict:
    """Summarize the recorded ledger for the professors edition."""
    from musai.ai.gemini import prices_for

    end = end_date or today or today_local()
    start = start_date or (None if lifetime else usage_month(end)[0] if month else end - timedelta(days=29))
    has_ai = (UsageEvent.tokens_in + UsageEvent.tokens_out) > 0
    query = (
        select(Professor.email, Professor.full_name, UsageEvent.kind, has_ai,
               func.count(UsageEvent.id), func.sum(UsageEvent.tokens_in),
               func.sum(UsageEvent.tokens_out), func.sum(UsageEvent.seconds),
               func.sum(UsageEvent.requests), func.sum(UsageEvent.micro_usd))
        .select_from(UsageEvent)
        .join(Professor, Professor.email == UsageEvent.actor, isouter=True)
        .where(UsageEvent.day <= end)
        .group_by(Professor.email, Professor.full_name, UsageEvent.kind, has_ai)
    )
    if start is not None:
        query = query.where(UsageEvent.day >= start)
    if professor:
        query = query.where(Professor.email == professor)

    prices = prices_for(settings.gemini_model)
    total = Counter()
    by_professor = defaultdict(Counter)
    by_workflow = defaultdict(Counter)
    for email, name, kind, ai, actions, tokens_in, tokens_out, seconds, requests, cost in sess.exec(query):
        # A receipt stores one cost. Gemini's part is its tokens at the model's price; the rest is Replit.
        gemini = min(cost, round((tokens_in * prices[0] + tokens_out * prices[1]) * MICRO / 1e6)) if ai else 0
        hosting = cost - gemini
        usage = dict(actions=actions, tokens_in=tokens_in, tokens_out=tokens_out,
                     seconds=seconds, cost=cost, hosting=hosting)
        total.update(usage)
        by_professor[email, name].update(usage)
        by_workflow[kind].update(usage)

    def summarize(usage: Counter) -> dict:
        combined_micro = usage["cost"]
        hosting_micro = usage["hosting"]
        buffered_micro = with_margin(combined_micro)
        return {
            "actions": usage["actions"],
            "tokens_in": usage["tokens_in"],
            "tokens_out": usage["tokens_out"],
            "minutes": usage["seconds"] / 60,
            "hosting_usd": hosting_micro / MICRO,
            "gemini_usd": (combined_micro - hosting_micro) / MICRO,
            "combined_usd": combined_micro / MICRO,
            "buffered_usd": buffered_micro / MICRO,
        }

    return {
        "total": summarize(total),
        "professors": [
            {"email": email, "name": name, **summarize(usage)}
            for (email, name), usage in sorted(by_professor.items(), key=lambda row: -row[1]["cost"])
        ],
        "workflows": [
            {"label": label_for(kind), **summarize(usage)}
            for kind, usage in sorted(by_workflow.items(), key=lambda row: -row[1]["cost"])
        ],
        "professor_count": sum(bool(email) for email, _ in by_professor),
        "lifetime": lifetime,
        "start": start,
        "end": end,
        "window": "lifetime" if lifetime else "month" if month else "30",
        "tax_pct": TAX_PCT, "margin_pct": MARGIN_PCT,
    }


#: Below this share left, every page warns the professor to finish and save.
CREDIT_LOW_PCT = 10


def with_margin(micro: int) -> int:
    """A recorded cost with the tax and the margin, rounded up: what counts against the month's usage."""
    return (int(micro) * (100 + TAX_PCT) * (100 + MARGIN_PCT) + 9_999) // 10_000


def left_of(grant: int, spent: int) -> dict:
    """What is left of `grant` after a recorded cost of `spent`. `state` is `ok`, `low` (warn) or `empty` (AI stops)."""
    used = with_margin(spent)
    left = max(0, grant - used)
    pct_left = (100 * left) // grant if grant else 0
    return {"grant_micro_usd": grant, "used_micro_usd": used, "left_micro_usd": left, "pct_left": int(pct_left),
            "state": "empty" if left <= 0 else "low" if pct_left < CREDIT_LOW_PCT else "ok"}


def credit(sess: Session, actor: str) -> dict:
    """This month's usage (the owner's decision, December 23, 2026): the same for every professor and full again on
    the 22nd. What the owner adds by hand (`UsageGrant`) counts until then. `resets` is that day.
    """
    first, resets = usage_month()
    if paths.MODE == paths.DESKTOP:  # the cloud keeps the count; this computer keeps its last answer
        from musai.desktop import account

        return {"actor": actor, "enforced": True, "resets": resets, **account.credit()}
    from musai.access import granted_micro_usd

    return {"actor": actor, "enforced": settings.usage_enforce, "resets": resets,
            **left_of(settings.usage_monthly_micro_usd + granted_micro_usd(sess, actor, first),
                      spent_micro_usd(sess, actor, first))}


def check(sess: Session, actor: str) -> tuple[bool, str]:
    """(allowed, reason) before an AI action: refused only when the month's usage ran out.

    Only AI actions call this. Saving grades, Moodle jobs and browsing never do.
    """
    # Professor accounts only (an email). SUSAI's phone numbers (`wa:<phone>`) have daily limits instead (`ai.budget`).
    if "@" in (actor or "") and settings.usage_enforce and credit(sess, actor)["state"] == "empty":
        return False, "credit_used_up"
    return True, ""
