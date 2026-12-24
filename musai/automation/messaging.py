"""Send one message to a group's participants. LOCAL RUNNER ONLY.

**Every other MUSAI write is a course page. This one reaches students, and it cannot be
unsent.** A wrong label is embarrassing for an hour; a wrong message is in 32 phones forever.
That asymmetry is why this module is mostly refusals.

Live sends use Moodle's authenticated AJAX service with an explicit recipient list and
require one correlated positive message id per recipient. No token API is needed. A failed
or ambiguous request is never retried or switched to the form automatically.

## The form path (`transport='ui'` and dry runs; measured 2026-08-07)

    1. GET  /user/index.php?id=<idc>&perpage=200        the roster + its checkboxes
    2. tick input.usercheckbox[name="user<uid>"]         enumerated ids, one per recipient
    3. select #formactionid → "messageselect.php"        auto-submits to action_redir.php
    4. tinyMCE.get('edit-messagebody').setContent(body)
    5. click input[name="preview"]                       ◀ A DRY RUN STOPS HERE
    6. click input[name="send"]                          the only step that delivers

Three things the spec assumed and the probe disproved, each of which would have shipped a bug:

* `GET /user/messageselect.php` returns **200 with no form on it** — the recipient list lives
  in the server session, so there is no "POST the ids directly" shortcut.
* `perpage=5000` renders 5000 empty `<tr>` — **counting rows counts the padding.** Count
  checkboxes.
* The compose page shows a **count**, never the names. So the recipient list a professor
  approves has to be printed by MUSAI from the roster it read, not screenshotted from Moodle.

## The rails

1. **Dry run is the default** and reaches Moodle's own *Vista previa*, never `send`.
2. **Recipients are an explicit enumerated list**, never `#checkallonpage` — whose id says
   *on page*, and which on a 32-student group ticks 20.
3. **The roster is cross-checked against MUSAI's own enrolment** before dispatch. The form
   heading or the AJAX recipient receipts must also match. Any disagreement refuses.
4. **`only_me` sends through the real path to exactly one recipient, the owner.** That is the
   intended first live test, so it is built in rather than improvised.
5. **Self is excluded by default**, identified by the logged-in user id — discovered from the
   user menu, never hardcoded.
6. **One fresh context per form batch.** The form keeps recipients in the server session.
   Sequential AJAX batches may share authentication because every request names its own
   recipients. Session cookies stay in memory, scoped to one resolved account.
7. **Atomic local attempt records precede dispatch.** Unknown or partial results block
   repeats, including an explicitly requested repeat, until separately reviewed.
"""

import hashlib
import re
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from threading import Lock
from time import perf_counter
from typing import Callable, Dict, List, Optional, Sequence
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

from musai import paths
from musai.automation._log import describe_exception, logger as log
from musai.automation._loop import ensure_subprocess_capable_loop
from musai.config import settings
from musai.automation import moodle_direct
from musai.automation.credentials import MoodleIdentity, resolve as resolve_identity
from musai.coursebuild.publish import enter_course
from musai.messaging import attempts

SHOT_DIR = paths.SCREENSHOTS

PURPOSES = ("bienvenida", "seguimiento", "cierre", "aviso")
# Enable automatically only where a self-only live test has established the contract.
AJAX_VERIFIED_HOSTS = frozenset({'virtual3.uach.mx'})

# A course email is `a<matricula>@uach.mx`. The owner's own is `professor@uach.mx` — no digits —
# which is also how "exclude self" recognises a teacher without a hardcoded id.
_STUDENT_EMAIL = re.compile(r"^a(\d{4,})@", re.I)

# Read every participant row: the checkbox that selects them, their Moodle user id, name and
# email. Rows are read from the checkbox outward, because Moodle pads the table to `perpage`
# with empty <tr> and a row-first scan counts the padding as people.
_ROSTER_JS = """
() => {
  const rows = [];
  document.querySelectorAll('input.usercheckbox').forEach(box => {
    const tr = box.closest('tr');
    if (!tr) return;
    const link = tr.querySelector('a[href*="/user/view.php"], a[href*="/user/profile.php"]');
    const m = link ? (link.getAttribute('href')||'').match(/[?&]id=(\\d+)/) : null;
    const cells = Array.from(tr.querySelectorAll('td')).map(
      td => (td.textContent||'').replace(/\\s+/g,' ').trim());
    const email = cells.find(c => c.indexOf('@') > 0) || '';
    const name = link?.closest('td, th')?.textContent?.trim() ||
      cells.find(c => c && c.indexOf('@') < 0 && c.length > 3) || '';
    rows.push({
      checkbox: box.name,
      user_id: m ? m[1] : (box.name || '').replace(/^user/, ''),
      name: name, email: email,
    });
  });
  const me = document.querySelector('.usermenu a[href*="/user/profile.php"]');
  const mm = me ? (me.getAttribute('href')||'').match(/[?&]id=(\\d+)/) : null;
  return {rows: rows, me: mm ? mm[1] : null};
}
"""

_MESSAGE_CONFIG_JS = """
() => {
  const cfg = window.M?.cfg || {};
  return {userId: cfg.userId, userid: cfg.userid, sesskey: cfg.sesskey, wwwroot: cfg.wwwroot};
}
"""

# The ONLY machine-readable confirmation of how many people Moodle thinks it will message.
# Parse the trailing integer, never the phrase: it is localized and inflects for plurals.
_HEADING_JS = """
() => {
  const h = document.querySelector('#region-main h2, [role=main] h2');
  const t = h ? h.textContent.replace(/\\s+/g,' ').trim() : null;
  const m = t ? t.match(/(\\d+)\\s*$/) : null;
  return {text: t, count: m ? parseInt(m[1], 10) : null};
}
"""

_FILL_JS = """
(body) => {
  if (window.tinyMCE && tinyMCE.get('edit-messagebody')) {
    tinyMCE.get('edit-messagebody').setContent(body);
    tinyMCE.get('edit-messagebody').save();
    return 'tinymce';
  }
  const ta = document.querySelector('textarea[name=messagebody]');
  if (ta) { ta.value = body; return 'textarea'; }
  return 'none';
}
"""

_TICKED_JS = """
() => Array.from(document.querySelectorAll('input.usercheckbox'))
        .filter(i => i.checked).map(i => i.name)
"""

_EDITOR_READY_JS = """
() => {
  const ta = document.querySelector('textarea[name=messagebody]');
  if (!ta) return false;
  const ed = window.tinyMCE && tinyMCE.get('edit-messagebody');
  return ed ? !!ed.initialized : !!ta.getClientRects().length;
}
"""


class MessagingRefused(RuntimeError):
    """A rail said no. Never retried automatically — a refusal is information."""


class RosterStale(MessagingRefused):
    """The group in Moodle isn't the one MUS+AI has: updating the Gradebook brings it up to date."""


@dataclass(frozen=True)
class CourseSend:
    host: str
    identity: MoodleIdentity
    matriculas: tuple[str, ...]
    all_students: bool


class MessagingSession:
    """Sequential batches in one browser. Only explicit-recipient AJAX shares cookies.

    The form transport always gets a fresh context: its recipients live in Moodle's
    session. AJAX names every recipient in the request and never touches that form.
    Authentication remains in memory and is discarded when this session closes.
    """

    def __init__(self, *, as_user=None, headless=True, identity=None):
        self.as_user, self.headless = as_user, headless
        self.identity = identity
        self.browser = self._shared_context = None
        self._use_lock = Lock()

    def __enter__(self):
        self.identity = self.identity or resolve_identity(self.as_user)
        ensure_subprocess_capable_loop()
        self._manager = sync_playwright()
        self._playwright = self._manager.__enter__()
        try:
            self.browser = self._playwright.chromium.launch(headless=self.headless)
        except Exception:
            self._manager.__exit__(None, None, None)
            raise
        return self

    def context(self, *, username, reusable):
        if self.browser is None or username != self.identity.username:
            raise MessagingRefused('La sesión de mensajes no está disponible para esta cuenta.')
        if not self._use_lock.acquire(blocking=False):
            raise MessagingRefused('La sesión de mensajes ya está procesando otro grupo.')
        try:
            if reusable and self._shared_context is not None:
                return self._shared_context
            ctx = self.browser.new_context(viewport={'width': 1500, 'height': 1100})
            if reusable:
                self._shared_context = ctx
            return ctx
        except Exception:
            self._use_lock.release()
            raise

    def release(self, ctx):
        try:
            if ctx is self._shared_context:
                for page in list(ctx.pages):
                    page.close()
            else:
                ctx.close()
        finally:
            self._use_lock.release()

    def __exit__(self, *exc):
        try:
            if self._shared_context is not None:
                self._shared_context.close()
            if self.browser is not None:
                self.browser.close()
        finally:
            self.browser = None
            self._manager.__exit__(*exc)


@dataclass
class Recipient:
    moodle_user_id: str
    checkbox: str
    full_name: str = ""
    email: str = ""
    matricula: Optional[str] = None
    included: bool = True
    excluded_reason: Optional[str] = None


@dataclass
class Roster:
    recipients: List[Recipient] = field(default_factory=list)
    me: Optional[str] = None

    @property
    def included(self) -> List[Recipient]:
        return [r for r in self.recipients if r.included]

    @property
    def excluded(self) -> List[Recipient]:
        return [r for r in self.recipients if not r.included]


def body_hash(body: str) -> str:
    """Identity of a message for the idempotency guard — whitespace-insensitive."""
    return hashlib.sha256(re.sub(r"\s+", " ", body or "").strip().encode()).hexdigest()[:32]


def to_html(body: str) -> str:
    """The compose form is `format=1` (HTML), so a plain-text body would collapse.

    The owner writes plain text with emoji and likes it that way (`MESSAGING_HUB.md`), so the
    conversion happens here rather than by asking him to type markup. Escaping first means a
    student's message can never carry markup he did not intend.
    """
    esc = (body or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    paras = [p.strip() for p in re.split(r"\n\s*\n", esc) if p.strip()]
    return "".join(f"<p>{p.replace(chr(10), '<br>')}</p>" for p in paras) or "<p></p>"


def build_roster(raw: Dict, *, expected_matriculas: Sequence[str],
                 exclude_self: bool = True, only_me: bool = False) -> Roster:
    """Turn the page's rows into a decided recipient list, with reasons for every exclusion.

    `expected_matriculas` is MUSAI's own enrolment. It is what makes this trustworthy: the
    roster page carries **no role column**, so nothing on it distinguishes a student from a
    teacher. Matching against the enrolment does.
    """
    me = raw.get("me")
    roster = Roster(me=me)

    for row in raw.get("rows", []):
        uid = str(row.get("user_id") or "")
        m = _STUDENT_EMAIL.match(row.get("email") or "")
        rec = Recipient(moodle_user_id=uid, checkbox=row.get("checkbox") or f"user{uid}",
                        full_name=row.get("name") or "", email=row.get("email") or "",
                        matricula=m.group(1) if m else None)

        if only_me:
            rec.included = bool(me and uid == me)
            if not rec.included:
                rec.excluded_reason = "modo sólo-a-mí"
        elif me and uid == me and exclude_self:
            rec.included, rec.excluded_reason = False, "es la cuenta que envía"
        elif rec.matricula is None:
            rec.included, rec.excluded_reason = False, "no tiene correo de estudiante"
        elif expected_matriculas and rec.matricula not in set(expected_matriculas):
            rec.included = False
            rec.excluded_reason = "no está inscrito en MUS+AI para este grupo"

        roster.recipients.append(rec)
    return roster


def check_counts(roster: Roster, *, expected: int, only_me: bool,
                 allow_stale_roster: bool = False) -> None:
    """Rail 3. Refuse on any disagreement between the page and MUSAI's own enrolment.

    This is free accuracy that exists only because the gradebook was already ingested — no
    scraper working from the page alone could catch a short recipient list, which is exactly
    the failure `#checkallonpage` produces on a group that paginates.

    🔴 **Two directions, not one.** The first version only compared counts of the
    intersection, and that is one-sided: if MUSAI knows 3 students and Moodle's course holds
    10, the intersection is 3, the counts agree, and seven students silently get nothing.
    That is not hypothetical — it is what 1-LED-A looks like right now, because MUSAI's
    enrolment is last semester's and the 2026-2 cohort enrolled afterwards. So a
    student-shaped participant MUSAI has never heard of is treated as **evidence that the
    roster is stale**, and refused, rather than quietly dropped.
    """
    got = len(roster.included)
    if got == 0:
        raise MessagingRefused("La lista de destinatarios quedó vacía.")
    if only_me:
        if got != 1:
            raise MessagingRefused(f"El modo sólo-a-mí seleccionó {got} destinatarios.")
        return
    if expected and got != expected:
        missing = expected - got
        raise RosterStale(
            f"MUS+AI esperaba {expected} destinatario(s) y la página ofrece {got}"
            + (f" — faltan {missing}. ¿La lista está paginada?" if missing > 0
               else " — hay de más. Revisa la inscripción."))

    unknown = [r for r in roster.excluded
               if r.matricula and r.excluded_reason
               and "no está inscrito" in r.excluded_reason]
    if unknown and not allow_stale_roster:
        names = ", ".join((r.full_name or r.matricula) for r in unknown[:5])
        raise RosterStale(
            f"En Moodle hay {len(unknown)} estudiante(s) que MUS+AI no conoce ({names}"
            f"{' …' if len(unknown) > 5 else ''}). El mensaje sólo llegaría a {got} de "
            f"{got + len(unknown)}. Vuelve a importar el libro de calificaciones antes de "
            f"enviar.")


def _select_recipients(roster: Roster, selection: CourseSend) -> None:
    selected = set(selection.matriculas)
    matches = [r for r in roster.included if r.matricula in selected]
    if ({r.matricula for r in matches} != selected or len(matches) != len(selected)
            or len({r.moodle_user_id for r in roster.included}) != len(roster.included)):
        raise MessagingRefused("Moodle could not verify each selected student in this course.")
    for recipient in roster.included:
        if recipient.matricula not in selected:
            recipient.included = False
            recipient.excluded_reason = "Not selected"


def _shot(page, tag: str) -> str:
    SHOT_DIR.mkdir(exist_ok=True)
    path = SHOT_DIR / f"message_{tag}_{datetime.now():%Y%m%d_%H%M%S}.png"
    try:
        page.screenshot(path=str(path), full_page=True)
    except Exception:                                        # a shot is evidence, not a step
        return ""
    return str(path)


def _session_user_id(cfg):
    # Current Moodle publishes userId. Older sites may use userid or only the profile menu.
    user_id = cfg.get('userId')
    return cfg.get('userid') if user_id is None else user_id


def _ajax_plan(roster, *, body, cfg, host, only_me):
    root = str(cfg.get('wwwroot') or '').rstrip('/')
    url = urlsplit(root)
    if (url.scheme != 'https' or url.hostname != host or url.username or url.password
            or url.query or url.fragment or not cfg.get('sesskey')):
        raise MessagingRefused('No pude validar el servidor o la sesión de mensajería.')
    if not re.fullmatch(r'[1-9][0-9]*', str(roster.me or '')):
        raise MessagingRefused('No pude identificar la cuenta de Moodle que envía.')
    user_id = _session_user_id(cfg)
    if user_id is not None and str(user_id) != str(roster.me):
        raise MessagingRefused('La cuenta de Moodle no coincide con la cuenta del roster.')
    ids = [r.moodle_user_id for r in roster.included]
    if not ids or len(ids) != len(set(ids)) or any(not re.fullmatch(r'[1-9][0-9]*', uid) for uid in ids):
        raise MessagingRefused('Los identificadores de los destinatarios no son válidos.')
    if only_me and ids != [str(roster.me)]:
        raise MessagingRefused('La prueba sólo puede enviarse a la cuenta que inició sesión.')
    messages = [{'touserid': int(uid), 'text': to_html(body), 'textformat': 1,
                 'clientmsgid': f'{body_hash(body)}_{uid}'} for uid in ids]
    return root + '/lib/ajax/service.php', messages


def _ajax_results(payload, messages):
    """A positive, correlated message id per recipient is the completion evidence."""
    if (not isinstance(payload, list) or len(payload) != 1 or not isinstance(payload[0], dict)
            or payload[0].get('error') is not False):
        raise ValueError('Moodle no devolvió una confirmación de mensajes válida.')
    data = payload[0].get('data')
    if not isinstance(data, list) or len(data) != len(messages):
        raise ValueError('La confirmación de Moodle no incluye todos los destinatarios.')
    by_client = {m['clientmsgid']: m for m in messages}
    results = []
    seen = set()
    for row in data:
        if not isinstance(row, dict):
            raise ValueError('La confirmación de Moodle no es válida.')
        client = row.get('clientmsgid')
        if not isinstance(client, str) or client not in by_client or client in seen:
            raise ValueError('La confirmación de Moodle no corresponde a los destinatarios.')
        mid = row.get('msgid')
        if isinstance(mid, bool) or not re.fullmatch(r'-?[0-9]+', str(mid)):
            raise ValueError('Moodle no devolvió un identificador de mensaje válido.')
        seen.add(client)
        results.append({'moodle_user_id': str(by_client[client]['touserid']),
                        'msgid': int(mid), 'ok': int(mid) > 0})
    positive = [r['msgid'] for r in results if r['ok']]
    if len(positive) != len(set(positive)):
        raise ValueError('Moodle devolvió identificadores de mensaje repetidos.')
    return results


def send_message(
    *,
    idc: str,
    body: str,
    expected_matriculas: Sequence[str],
    dry_run: bool = True,
    only_me: bool = False,
    exclude_self: bool = True,
    headless: bool = True,
    group_label: str = "",
    as_user: Optional[str] = None,
    on_step: Optional[Callable[[str], None]] = None,
    transport: str = 'auto',
    session: Optional[MessagingSession] = None,
    again: bool = False,
    selection: Optional[CourseSend] = None,
    on_dispatch: Optional[Callable[[], None]] = None,
    direct_host: Optional[str] = None,
) -> Dict:
    """Compose and (optionally) send. `dry_run=True` stops on Moodle's own preview.

    Returns a dict carrying the decided recipient list, so the caller can record who was
    included AND who was excluded with the reason — the thing the page itself never shows.

    🔴 `as_user` (2026-08-11) sends from **another professor's** account, resolved through
    `credentials.resolve` (`MOODLE_PWD_<USERNAME>`), which refuses rather than falling back to
    The owner's login. Without it this function silently logged in as the owner: on a colleague's
    course that fails loudly at `_find_tile`, but on a course he *shares* it would have sent
    91 students a message signed by the wrong professor — and a message cannot be unsent.
    Consent is not a code path; Moodle attributes the message to whoever's account is used.
    """
    if not (body or "").strip():
        raise MessagingRefused("El mensaje está vacío.")
    if transport not in ('auto', 'ajax', 'ui'):
        raise MessagingRefused('Transporte de mensajes desconocido.')
    if not only_me and not expected_matriculas:
        raise MessagingRefused('No se envían mensajes a alumnos sin un roster esperado.')
    # `direct_host` signs in to the course's Moodle directly instead of through the Campus Virtual portal,
    # which was down on December 20, 2026. Only for the test to yourself: students are reached only
    # through a confirmed `selection`, which already signs in directly.
    if direct_host is not None and (not only_me or selection is not None or as_user or session is not None):
        raise MessagingRefused("A direct sign-in is only for a test sent to yourself.")
    if selection is not None:
        selected = set(selection.matriculas)
        if (dry_run or only_me or not exclude_self or as_user or session is not None or again
                or transport != 'auto' or not selected or not selected.issubset(expected_matriculas)
                or (selection.all_students and selected != set(expected_matriculas))):
            raise MessagingRefused("The confirmed recipient selection is invalid.")

    if not dry_run and settings.dry_run and selection is None:
        raise MessagingRefused(
            "DRY_RUN está activo para los envíos masivos de la herramienta local.")

    started = perf_counter()
    timings = []

    def step(msg: str) -> None:
        timings.append({'step': msg, 'seconds': round(perf_counter() - started, 3)})
        log.step(msg)
        if on_step:
            on_step(msg)

    # Resolved BEFORE a browser exists, so a missing delegate password fails here rather than
    # after a login as the wrong person. Same shape as `restore.py`'s `on_behalf_of`.
    identity = selection.identity if selection else resolve_identity(as_user)

    out: Dict = {"ok": False, "dry_run": dry_run, "only_me": only_me, "idc": idc,
                 "recipients": [], "excluded": [], "moodle_count": None,
                 "expected": len(selection.matriculas) if selection else len(expected_matriculas),
                 "screenshot": "", "sent_at": None,
                 "as_user": identity.username, "acting_for_another": not identity.is_self,
                 "transport": 'ui' if dry_run else transport, "timings": timings}

    manager = (MessagingSession(as_user=as_user, headless=headless, identity=identity)
               if session is None else nullcontext(session))
    with manager as runner:
        ctx = runner.context(username=identity.username, reusable=transport != 'ui' and not dry_run)
        claimed = None
        try:
            page = ctx.new_page()
            step("Entrando a Moodle…")
            if selection:
                host, vpage = selection.host, page
                origin = moodle_direct.open_course(page, host=host, idc=idc, identity=identity)
                transport = 'ajax'
            elif direct_host:
                host, vpage = direct_host, page
                moodle_direct.open_course(page, host=host, idc=idc, identity=identity)
            else:
                vpage, host = enter_course(ctx, page, idc, as_user=as_user)
            if transport == 'auto':
                transport = 'ajax' if host in AJAX_VERIFIED_HOSTS else 'ui'
                if transport == 'ui' and not dry_run:
                    # Decide before dispatch. Never expose a shared Moodle session's
                    # recipient list to the legacy form, including on unverified hosts.
                    runner.release(ctx)
                    ctx = None
                    ctx = runner.context(username=identity.username, reusable=False)
                    if direct_host:
                        vpage = ctx.new_page()
                        moodle_direct.open_course(vpage, host=host, idc=idc, identity=identity)
                    else:
                        vpage, host = enter_course(ctx, ctx.new_page(), idc, as_user=as_user)
            out['transport'] = 'ui' if dry_run else transport
            out['host'] = host

            # `perpage=200`, NOT 5000: Moodle materializes one <tr> per perpage slot.
            step("Leyendo la lista de participantes…")
            per_page = max(200, len(expected_matriculas) + 25) if selection else 200
            roster_url = f"https://{host}/user/index.php?id={idc}&perpage={per_page}"
            if selection:
                moodle_direct.open_page(vpage, roster_url, origin=origin)
                landed = urlsplit(vpage.url)
                if landed.path != "/user/index.php" or parse_qs(landed.query).get("id") != [idc]:
                    raise MessagingRefused("Moodle did not return the selected course roster.")
            else:
                vpage.goto(roster_url, wait_until="domcontentloaded", timeout=60000)
            vpage.locator('input.usercheckbox').first.wait_for(state='attached', timeout=30000)

            raw = vpage.evaluate(_ROSTER_JS)
            cfg = vpage.evaluate(_MESSAGE_CONFIG_JS)
            user_id = _session_user_id(cfg)
            if not raw.get('me') and user_id is not None:
                raw['me'] = str(user_id)
            roster = build_roster(raw, expected_matriculas=expected_matriculas,
                                  exclude_self=exclude_self, only_me=only_me)
            out["recipients"] = [r.__dict__ for r in roster.included]
            out["excluded"] = [r.__dict__ for r in roster.excluded]
            out["me"] = roster.me

            if only_me and not roster.me:
                raise MessagingRefused(
                    "No pude identificar la cuenta que envía, así que el modo sólo-a-mí no "
                    "tiene a quién escribir.")

            if selection:
                if selection.all_students:
                    check_counts(roster, expected=len(expected_matriculas), only_me=False)
                _select_recipients(roster, selection)
                out["recipients"] = [r.__dict__ for r in roster.included]
                out["excluded"] = [r.__dict__ for r in roster.excluded]
            else:
                check_counts(roster, expected=len(expected_matriculas), only_me=only_me)
            step(f"{len(roster.included)} destinatario(s): "
                 + ", ".join(r.full_name or r.moodle_user_id for r in roster.included[:6])
                 + (" …" if len(roster.included) > 6 else ""))

            if transport == 'ajax' and not dry_run:
                endpoint, messages = _ajax_plan(roster, body=body, cfg=cfg, host=host, only_me=only_me)
                try:
                    claimed = attempts.claim(username=identity.username, host=host, idc=idc,
                                             body_hash=body_hash(body), only_me=only_me, again=again,
                                             recipients=[str(m['touserid']) for m in messages] if selection else ())
                except attempts.AttemptRefused as exc:
                    raise MessagingRefused(str(exc)) from exc
                step(f'Enviando directamente a {len(messages)} destinatario(s)…')
                if on_dispatch:
                    on_dispatch()
                out['attempted_at'] = datetime.utcnow().isoformat()
                response = ctx.request.post(endpoint,
                    params={'sesskey': cfg['sesskey'], 'info': 'core_message_send_instant_messages'},
                    data=[{'index': 0, 'methodname': 'core_message_send_instant_messages',
                           'args': {'messages': messages}}],
                    timeout=max(180_000, 6_000 * len(messages)), max_redirects=0)
                try:
                    if not response.ok:
                        raise ValueError('Moodle no confirmó la solicitud de envío.')
                    results = _ajax_results(response.json(), messages)
                finally:
                    response.dispose()
                out.update(delivery_results=results, ok=all(r['ok'] for r in results),
                           moodle_count=sum(r['ok'] for r in results), sent_at=datetime.utcnow().isoformat())
                if not out['ok']:
                    out['error'] = 'Moodle no confirmó todos los mensajes. NO REINTENTAR el grupo completo.'
                attempts.finish(claimed, out)
                step('Enviado.' if out['ok'] else 'Envío parcial o rechazado: revisar los resultados individuales.')
                return out

            # RAIL 2: tick an enumerated list. `#checkallonpage` is never touched.
            for rec in roster.included:
                vpage.locator(f'input.usercheckbox[name="{rec.checkbox}"]').check()

            ticked = set(vpage.evaluate(_TICKED_JS))
            want = {r.checkbox for r in roster.included}
            if ticked != want:
                raise MessagingRefused(
                    f"Las casillas marcadas no son las previstas "
                    f"(marcadas {len(ticked)}, previstas {len(want)}).")

            step("Abriendo el formulario de mensaje…")
            with vpage.expect_navigation(wait_until="domcontentloaded", timeout=60000):
                vpage.select_option("#formactionid", "messageselect.php")
            vpage.locator('textarea[name=messagebody]').wait_for(state='attached', timeout=30000)

            heading = vpage.evaluate(_HEADING_JS)
            out["moodle_count"] = heading.get("count")
            if heading.get("count") != len(want):
                raise MessagingRefused(
                    f"Moodle dice {heading['count']} destinatario(s) y MUS+AI seleccionó "
                    f"{len(want)}. No se envía nada.")

            step("Escribiendo el mensaje…")
            vpage.wait_for_function(_EDITOR_READY_JS, timeout=30000)
            filled = vpage.evaluate(_FILL_JS, to_html(body))
            if filled == "none":
                raise MessagingRefused("No encontré el cuadro del mensaje.")

            step("Abriendo la vista previa de Moodle…")
            with vpage.expect_navigation(wait_until="domcontentloaded", timeout=60000):
                vpage.locator('input[name="preview"]').click()
            vpage.locator('input[name="send"]').wait_for(state='attached', timeout=30000)
            out["screenshot"] = _shot(vpage, f"{group_label or idc}_"
                                             f"{'dryrun' if dry_run else 'live'}")

            if dry_run:
                step("SIMULACRO — se llegó a la vista previa y NO se envió.")
                out["ok"] = True
                return out

            try:
                claimed = attempts.claim(username=identity.username, host=host, idc=idc,
                                         body_hash=body_hash(body), only_me=only_me, again=again)
            except attempts.AttemptRefused as exc:
                raise MessagingRefused(str(exc)) from exc
            step(f"Enviando a {len(want)} destinatario(s)…")
            out['attempted_at'] = datetime.utcnow().isoformat()

            # 🔴 MEASURED 2026-08-12, and it is the whole reason 1MH-B was sent twice.
            #
            # Moodle fans this send out SYNCHRONOUSLY — one message row per recipient, inside
            # the request. 18 recipients took over 30 s; 35 took about 90 s. The old code was
            # `.click()` inside `expect_navigation(timeout=90000)`, and the 90 s never applied:
            # Playwright's own click auto-waits for scheduled navigations with its **default
            # 30 s**, so the click raised long before the outer wait was consulted.
            #
            # The exception then said "Timeout … waiting for scheduled navigations", which was
            # read as *the host died*. It had not: on 2026-08-12 the same timeout fired with
            # the host answering in 1.5 s, and all 18 recipients received the message exactly
            # once. **The send had already succeeded every time.**
            #
            # Two changes, and the second matters more than the first:
            #   1. `no_wait_after=True` so the click returns immediately and the *navigation*
            #      wait is the one that governs, scaled by how many people are being written.
            #   2. A timeout here is **UNKNOWN, never FAILED.** `ok=None` and `delivery
            #      _unknown=True` — because the natural response to "failed" is to retry, and
            #      a retry here delivers a second copy to everyone who already has one.
            wait_s = max(180_000, 6_000 * len(want))
            timed_out = False
            try:
                with vpage.expect_navigation(wait_until="domcontentloaded", timeout=wait_s):
                    vpage.locator('input[name="send"]').click(no_wait_after=True)
            except PWTimeout:
                timed_out = True

            out["sent_at"] = datetime.utcnow().isoformat()
            try:
                out["after_send"] = _shot(vpage, f"{group_label or idc}_sent")
            except Exception:
                out["after_send"] = ""

            if timed_out:
                out["ok"] = None
                out["delivery_unknown"] = True
                out["error"] = (
                    f"Se hizo clic en «Enviar mensaje» a las {out['sent_at']} y la navegación "
                    f"posterior no terminó en {wait_s // 1000}s. ESTO NO SIGNIFICA QUE NO SE "
                    "ENVIÓ — casi siempre sí se envió. NO REINTENTAR: verificar en la bandeja "
                    "de mensajes (scratchpad/audit_drawer_colleague.py) cuántas copias existen.")
                log.warning("⚠ ENVÍO DE RESULTADO DESCONOCIDO — verificar, NO reintentar.")
                attempts.finish(claimed, out)
                return out

            out["ok"] = True
            attempts.finish(claimed, out)
            step("Enviado.")
            return out
        except Exception as exc:
            if claimed is not None:
                # Never fall back to the form or retry after starting a direct request.
                # Do not log request URLs: they contain Moodle's session key.
                out.update(ok=None, delivery_unknown=True,
                           error=f'No pude confirmar el envío ({type(exc).__name__}). NO REINTENTAR: verificar mensajes enviados.')
                attempts.finish(claimed, out)
                return out
            out["error"] = describe_exception(exc)
            raise
        finally:
            # Inside the `with`: an outer finally runs after playwright has stopped and
            # replaces the real error with "Event loop is closed".
            out['elapsed_seconds'] = round(perf_counter() - started, 3)
            if ctx is not None:
                runner.release(ctx)
