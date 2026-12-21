"""A local SEGA for tests and demos: its grade capture, as read from the live site on December 20, 2026.

Built from SEGA's own page code during a read-only look, when every grading period was already closed.
It reproduces what MUS+AI touches, nothing more:

- the login (/usuarios/sign_in), the home page, the group list (/calificaciones/maestro) and one group's
  page (/calificaciones/materia/<id>): the Evaluación picker, the date box and the grade table;
- GET /obtenerAlumnos/<group>/<evaluation>.json with SEGA's shape: {alumnos, cierre: {acceso, motivo},
  parcial_confirmado, fecha_limite};
- a closed evaluation (cierre.acceso 0): SEGA's notice in a pop-up and under the table, the grades and
  the date as plain text, and no save or confirm button. "fecha_limite": "No" and a confirmed
  evaluation hide the same controls;
- a blank date shows "-", and saving without a date pops "Favor de seleccionar una fecha";
- POST /guardar_calificaciones.json stores the grades and the date;
- a special evaluation (Extraordinario, Título de Suficiencia) lists only the students registered for it
  (`Evaluation.registered`), as SEGA lists only those who registered and paid;
- POST /confirmar_calificaciones.json is recorded in `confirms` and refused. Tests assert it stays empty.

What it can't know is SEGA's server side. This one refuses an incomplete roster, an unknown matrícula,
a grade SEGA doesn't offer and a missing date, which is what SEGA's page messages suggest.

Demo, on a copy of the database (a save here marks the copy's grades as saved):
    python -m devtools.sega_sim --from-db [--closed] [--port 8765]
and start MUS+AI with SEGA_BASE_URL=http://127.0.0.1:8765/usuarios/sign_in. Any SEGA login works.
"""
from __future__ import annotations

import argparse
import json
import secrets
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from html import escape

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from musai.sega_periods import evaluation_label

EVALUATIONS = ((1, "P1", "PARCIAL 1"), (2, "P2", "PARCIAL 2"), (11, "00", "EXAMEN FINAL ORDINARIO"),
               (12, "01", "EXTRAORDINARIO"), (13, "02", "TITULO SUFICIENCIA"))
SPECIAL = (12, 13)
ORDINARY_CLOSED = "Ya se ha realizado el cierre de ordinarios"
SPECIAL_CLOSED = "Ya se realizo el cierre extraordinario"
DATES_OVER = "Ya terminaron las fechas de captura de calificaciones para este grupo."
NO_DATE = "01/01/1900"
GRADES = [f"{n / 10:.1f}" for n in range(100, -1, -1)] + ["NP"]
COOKIE = "sega_sim"


@dataclass
class Evaluation:
    date: str = ""                                          # DD/MM/YYYY; "" for none
    grades: dict[str, str] = field(default_factory=dict)    # matrícula → "9.8"
    closed: str = ""                                        # SEGA's notice; "" while it takes grades
    dates_over: bool = False
    confirmed: bool = False
    registered: list[str] | None = None                     # a special evaluation's matrículas; None for all


@dataclass
class Group:
    id: int
    materia: str
    grupo: str
    students: list[tuple[str, str]]                         # (matrícula, name)
    clave: str = "I000"
    evaluations: dict[int, Evaluation] = field(
        default_factory=lambda: {tipo: Evaluation() for tipo, _, _ in EVALUATIONS})


def tipo_of(description: str) -> int:
    wanted = evaluation_label(description)
    return next(tipo for tipo, _, name in EVALUATIONS if name == wanted)


class Sega:
    """The simulated SEGA: its state and its FastAPI app. `username` None accepts any login."""

    def __init__(self, groups: list[Group], *, username: str | None = None, password: str | None = None):
        self.groups = {g.id: g for g in groups}
        self.username, self.password = username, password
        self.sessions: set[str] = set()
        self.logins: list[str] = []
        self.saves: list[dict] = []      # every stored save: group, evaluation, date, grades
        self.refused: list[dict] = []    # every save SEGA would answer with "Favor de capturar…"
        self.confirms: list[dict] = []   # every confirm request; must stay empty
        self.lock = threading.Lock()
        self.app = self._build()

    @classmethod
    def of(cls, groups, **login) -> "Sega":
        """`[(materia, grupo, [(matrícula, name), …]), …]`, numbered from 542001."""
        return cls([Group(542001 + n, materia, grupo, list(students))
                    for n, (materia, grupo, students) in enumerate(groups)], **login)

    def group(self, grupo: str) -> Group:
        return next(g for g in self.groups.values() if g.grupo == grupo)

    def evaluation(self, grupo: str, description: str) -> Evaluation:
        return self.group(grupo).evaluations[tipo_of(description)]

    def close(self, description: str | None = None) -> None:
        """Close evaluations as SEGA does at the end of a term: all of them, or one by name."""
        for group in self.groups.values():
            for tipo, ev in group.evaluations.items():
                if description is None or tipo == tipo_of(description):
                    ev.closed = SPECIAL_CLOSED if tipo in SPECIAL else ORDINARY_CLOSED

    # ── the server side ──────────────────────────────────────────────────────
    @staticmethod
    def _listed(group: Group, ev: Evaluation) -> list[tuple[str, str]]:
        return [s for s in group.students if ev.registered is None or s[0] in ev.registered]

    def _rows(self, group: Group, ev: Evaluation) -> list[dict]:
        rows = []
        for n, (matricula, name) in enumerate(self._listed(group, ev)):
            grade = ev.grades.get(matricula)
            rows.append({
                "IdInscripcion": 900001 + n, "IddInscripcion": 900001 + n,
                "Matricula": int(matricula) if matricula.isdigit() and not matricula.startswith("0") else matricula,
                "Alumno": name, "AlumnoOrden": name, "Prog. Educ.": "PROGRAMA DE PRUEBA",
                "UnidadAcademica": "FACULTAD DE PRUEBA", "Fecha": ev.date or NO_DATE, "Calificacion": grade,
                "IdSituacionMateria": 0 if grade is None else 4 if grade == "NP" else 1 if float(grade) >= 6 else 2,
                "RegistraCalificacion": True, "TotalFaltas": 0, "Confirmado": None, "MinimaAprobatoria": "6"})
        return rows

    def _save(self, body: dict) -> str:
        """Store one save, or SEGA's refusal text."""
        try:
            group = self.groups.get(int(body.get("id_grupo")))
            ev = group.evaluations.get(int(body.get("tipo_evaluacion"))) if group else None
        except (TypeError, ValueError):
            ev = None
        if ev is None:
            return "Grupo o evaluación desconocidos."
        if ev.closed or ev.confirmed or ev.dates_over:
            return ev.closed or ("Evaluación confirmada" if ev.confirmed else DATES_OVER)
        fecha = str(body.get("fecha") or "").strip()
        try:
            datetime.strptime(fecha, "%d/%m/%Y")
        except ValueError:
            return "Favor de seleccionar una fecha"
        sent = {str(row.get("Matricula")): row.get("Calificacion") for row in body.get("datos") or []}
        if set(sent) != {m for m, _ in self._listed(group, ev)} or any(str(v) not in GRADES for v in sent.values()):
            return "Favor de capturar todas las calificaciones"
        ev.grades, ev.date = {m: str(v) for m, v in sent.items()}, fecha
        self.saves.append({"grupo": group.grupo, "evaluacion": dict((t, d) for t, _, d in EVALUATIONS)[
            int(body["tipo_evaluacion"])], "fecha": fecha, "grades": dict(ev.grades)})
        return ""

    def _build(self) -> FastAPI:
        app = FastAPI(title="SEGA simulator", docs_url=None, redoc_url=None, openapi_url=None)

        def signed_in(request: Request) -> bool:
            return request.cookies.get(COOKIE) in self.sessions

        def to_login():
            return RedirectResponse("/usuarios/sign_in", 303)

        @app.get("/")
        def root():
            return to_login()

        @app.get("/usuarios/sign_in")
        def sign_in_form(request: Request):
            if signed_in(request):
                return RedirectResponse("/docente", 303)
            return HTMLResponse(_page("Iniciar sesión", LOGIN.replace("@@ERROR@@", "")))

        @app.post("/usuarios/sign_in")
        async def sign_in(request: Request):
            form = await request.form()
            user, pwd = str(form.get("usuario[login]") or ""), str(form.get("usuario[password]") or "")
            if not (user and pwd) or (self.username is not None and (user, pwd) != (self.username, self.password)):
                error = '<p class="error">Usuario o contraseña incorrectos.</p>'
                return HTMLResponse(_page("Iniciar sesión", LOGIN.replace("@@ERROR@@", error)), 401)
            token = secrets.token_hex(12)
            with self.lock:
                self.sessions.add(token)
                self.logins.append(user)
            response = RedirectResponse("/docente", 303)
            response.set_cookie(COOKIE, token, httponly=True)
            return response

        @app.get("/docente")
        def home(request: Request):
            return HTMLResponse(_page("Inicio", HOME)) if signed_in(request) else to_login()

        @app.get("/calificaciones/maestro")
        def group_list(request: Request):
            if not signed_in(request):
                return to_login()
            rows = "".join(
                f'<tr class="hoverTable" onclick="location.href=\'/calificaciones/materia/{g.id}\'">'
                f"<td>FACULTAD DE PRUEBA</td><td>SEMESTRE DE PRUEBA</td><td>{escape(g.clave)}</td>"
                f"<td>{escape(g.materia)} </td><td>{escape(g.grupo)}</td><td>TEORIA</td></tr>"
                for g in self.groups.values())
            return HTMLResponse(_page("Calificaciones", GROUPS.replace("@@ROWS@@", rows)))

        @app.get("/calificaciones/materia/{group_id}")
        def materia(group_id: int, request: Request):
            if not signed_in(request):
                return to_login()
            group = self.groups.get(group_id)
            if group is None:
                return HTMLResponse(_page("No encontrado", "<h3>Grupo no encontrado</h3>"), 404)
            options = "".join(f'<option value="{tipo}">{escape(name)}</option>' for tipo, _, name in EVALUATIONS)
            evaluations = [{"IdTipoEvaluacion": t, "Evaluacion": c, "Descripcion": d} for t, c, d in EVALUATIONS]
            script = (SCRIPT.replace("@@GROUP@@", str(group.id)).replace("@@EVALS@@", json.dumps(evaluations))
                      .replace("@@GRADES@@", json.dumps(GRADES)))
            body = (MATERIA.replace("@@MATERIA@@", escape(group.materia)).replace("@@GRUPO@@", escape(group.grupo))
                    .replace("@@OPTIONS@@", options).replace("@@SCRIPT@@", script))
            return HTMLResponse(_page("Calificaciones", body))

        @app.get("/obtenerAlumnos/{group_id}/{tipo}.json")
        def alumnos(group_id: int, tipo: int, request: Request):
            if not signed_in(request):
                return JSONResponse({"error": "Inicia sesión."}, 401)
            group = self.groups.get(group_id)
            ev = group.evaluations.get(tipo) if group else None
            if ev is None:
                return JSONResponse({"error": "No encontrado."}, 404)
            with self.lock:
                return {"alumnos": self._rows(group, ev),
                        "cierre": {"acceso": 0, "motivo": ev.closed} if ev.closed else {"acceso": 1},
                        "parcial_confirmado": ev.confirmed, "fecha_limite": "No" if ev.dates_over else "Si"}

        @app.post("/guardar_calificaciones.json")
        async def guardar(request: Request):
            if not signed_in(request):
                return JSONResponse({"error": "Inicia sesión."}, 401)
            body = await request.json()
            with self.lock:
                error = self._save(body)
                if error:
                    self.refused.append({"body": body, "error": error})
            return JSONResponse({"error": error}, 422) if error else {"ok": True}

        @app.post("/confirmar_calificaciones.json")
        async def confirmar(request: Request):
            try:
                body = await request.json()
            except ValueError:
                body = {}
            with self.lock:
                self.confirms.append(body)
            return JSONResponse({"error": "The simulator never confirms: confirming is the professor's alone."}, 403)

        @app.get("/_sim/state")
        def state():
            with self.lock:
                return {"logins": len(self.logins), "saves": self.saves, "refused": len(self.refused),
                        "confirms": len(self.confirms)}

        return app


def _page(title: str, body: str) -> str:
    return LAYOUT.replace("@@TITLE@@", escape(title)).replace("@@BODY@@", body)


LAYOUT = """<!DOCTYPE html>
<html lang="es"><head><meta charset="utf-8"><title>SEGA (simulador) · @@TITLE@@</title>
<style>
 body{font-family:system-ui,sans-serif;margin:0;background:#eef0f6;color:#333}
 header{background:#3b3f51;color:#fff;padding:12px 24px;display:flex;justify-content:space-between}
 .sim{background:#c59f48;padding:2px 10px;border-radius:10px;font-weight:600}
 main{max-width:1000px;margin:24px auto;background:#fff;padding:24px;border-radius:8px}
 table{width:100%;border-collapse:collapse} th{background:#7a64a8;color:#fff;padding:8px}
 td{padding:6px 8px;border-bottom:1px solid #e3e3ee;text-align:center} tr.hoverTable{cursor:pointer}
 .row{display:flex;gap:24px;margin:16px 0} .col{flex:1} .form-control{display:block;width:100%;padding:6px}
 .btn{display:block;width:100%;padding:10px;margin:8px 0;background:#c59f48;color:#fff;border:0;
      text-align:center;cursor:pointer;font-size:15px}
 .note-info-yw h4{color:#c59f48} .error{color:#b00}
 .swal2-container{position:fixed;inset:0;background:rgba(0,0,0,.4);display:flex;align-items:center;justify-content:center}
 .swal2-modal{background:#fff;padding:24px;border-radius:8px;min-width:320px;text-align:center}
 #Loader{position:fixed;inset:0;background:rgba(255,255,255,.6)}
 .ng-hide{display:none !important}
</style></head>
<body><header><strong>SEGA</strong><span class="sim">SIMULADOR · no es SEGA</span></header>
<main>@@BODY@@</main><div id="Loader" style="display:none"></div></body></html>"""

LOGIN = """<h3>Iniciar sesión</h3>@@ERROR@@
<form method="post" action="/usuarios/sign_in">
 <p><label for="usuario_login">Usuario UACH:</label>
    <input type="text" id="usuario_login" name="usuario[login]" class="form-control" autocomplete="username"></p>
 <p><label for="usuario_password">Contraseña:</label>
    <input type="password" id="usuario_password" name="usuario[password]" class="form-control"
           autocomplete="current-password"></p>
 <button type="submit" class="btn">Entrar</button>
</form>"""

HOME = """<h3>Inicio</h3><p><a href="/calificaciones/maestro">Calificaciones y faltas</a></p>"""

GROUPS = """<h3>Calificaciones</h3>
<table><thead><tr><th>Unidad Academica</th><th>Ciclo Escolar</th><th>Clave</th><th>Materia</th><th>Grupo</th>
<th>Tipo</th></tr></thead><tbody>@@ROWS@@</tbody></table>"""

MATERIA = """<h3>Calificaciones</h3>
<p><strong>Materia</strong> @@MATERIA@@ · <strong>Grupo</strong> @@GRUPO@@</p>
<h4>Calificaciones por Grupo</h4>
<div class="row">
 <div class="col"><label class="col-form-label">Evaluación</label>
  <select name="evaluacion" class="form-control"><option value="">Seleccionar una opción...</option>@@OPTIONS@@</select>
 </div>
 <div class="col"><label class="col-form-label">Fecha</label>
  <label class="form-control ng-hide" id="fecha-texto"></label>
  <div id="datepicker"><input type="text" name="month" id="month" class="form-control"></div>
 </div>
</div>
<table id="alumnos" class="ng-hide"><thead><tr><th>Matrícula</th><th>Nombre</th><th>Unidad Académica</th>
<th>Calificación</th><th id="faltas-th">Faltas</th></tr></thead><tbody></tbody></table>
<div id="vacio" class="note-info ng-hide"><h4>No hay alumnos para este tipo de evaluación o no han pagado.</h4></div>
<div id="guardar" class="ng-hide"><button type="button" class="btn" id="guardar-btn"></button></div>
<div id="cierre" class="note-info note-info-yw ng-hide"><h4></h4></div>
<div id="confirmar" class="ng-hide"><a class="btn" id="confirmar-btn"></a></div>
<script>@@SCRIPT@@</script>"""

# SEGA's ListasGruposController (AngularJS), reduced to what its page shows and sends.
SCRIPT = r"""
const GROUP = @@GROUP@@, EVALS = @@EVALS@@, GRADES = @@GRADES@@, NP = ["AP", "NA", "NP"];
const $ = id => document.getElementById(id);
const pick = document.querySelector('select[name="evaluacion"]'), month = $("month");
const esc = v => String(v).replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
let current = null, students = [], locked = false;

function show(el, on) { el.classList.toggle("ng-hide", !on); }
function loader(on) { $("Loader").style.display = on ? "block" : "none"; }
function swal(title) {
  document.querySelectorAll(".swal2-container").forEach(e => e.remove());
  const box = document.createElement("div");
  box.className = "swal2-container";
  box.innerHTML = '<div class="swal2-modal swal2-show" role="dialog"><h2 class="swal2-title"></h2>' +
                  '<button type="button" class="swal2-confirm">OK</button></div>';
  box.querySelector(".swal2-title").textContent = title;
  box.querySelector("button").onclick = () => box.remove();
  document.body.appendChild(box);
}
function options(values, selected) {  // as SEGA renders them: a "Seleccionar" placeholder, then labelled grades
  const html = values.map(v => `<option label="${v}" value="string:${v}"${v === selected ? ' selected="selected"' : ""}>${v}</option>`);
  return `<option value="" class=""${values.includes(selected) ? "" : ' selected="selected"'}>Seleccionar una opción...</option>` +
         html.join("");
}
function render(data) {
  const ev = EVALS.find(e => e.IdTipoEvaluacion === current), special = current === 12 || current === 13;
  const closed = data.cierre.acceso === 0, over = data.fecha_limite === "No", confirmed = data.parcial_confirmado;
  students = data.alumnos;
  locked = closed || over || confirmed;
  const date = students.length && students[0].Fecha !== "01/01/1900" ? students[0].Fecha : "-";
  month.value = date;
  $("fecha-texto").textContent = date;
  show($("fecha-texto"), locked);
  show($("datepicker"), !locked);
  show($("faltas-th"), !special);
  const body = document.querySelector("#alumnos tbody");
  body.innerHTML = "";
  students.forEach(s => {
    if (s.Calificacion !== null && s.Calificacion !== "" && s.Calificacion !== "NP") {
      s.Calificacion = parseFloat(s.Calificacion).toFixed(1);
    }
    const tr = document.createElement("tr");
    tr.className = "hoverTable";
    tr.innerHTML = `<td>${esc(s.Matricula)}</td><td>${esc(s.Alumno)}</td><td>${esc(s.UnidadAcademica)}</td>` +
      `<td><div class="${locked ? "" : "ng-hide"}"><label class="label-calificacion">${esc(s.Calificacion ?? "")}</label></div>` +
      `<div class="${locked ? "ng-hide" : ""}"><select name="calificacion" class="form-control">${options(GRADES, s.Calificacion)}</select></div></td>` +
      `<td class="ng-hide"><div><select name="calificacion" class="form-control">${options(NP, null)}</select></div></td>` +
      (special ? "" : `<td><input type="number" class="form-control" value="${esc(s.TotalFaltas || 0)}"${locked ? " disabled" : ""}></td>`);
    tr.querySelector("select").onchange = e => { s.Calificacion = e.target.value.replace(/^string:/, ""); };
    body.appendChild(tr);
  });
  show($("alumnos"), students.length > 0);
  show($("vacio"), students.length === 0);
  $("guardar-btn").textContent = "Guardar Cambios de " + ev.Descripcion;
  $("confirmar-btn").textContent = "Confirmar " + ev.Descripcion;
  show($("guardar"), !locked && students.length > 0);
  show($("confirmar"), !locked && students.length > 0);
  $("cierre").querySelector("h4").textContent = closed ? data.cierre.motivo : confirmed ? "Evaluación confirmada" : "";
  show($("cierre"), closed || confirmed);
  if (over) swal("Ya terminaron las fechas de captura de calificaciones para este grupo.");
  if (closed) swal(data.cierre.motivo);
}
async function load(tipo) {
  current = tipo;
  loader(true);
  const response = await fetch(`/obtenerAlumnos/${GROUP}/${tipo}.json`);
  render(await response.json());
  loader(false);
}
async function send(url) {
  loader(true);
  const response = await fetch(url, {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({id_grupo: GROUP, tipo_evaluacion: current, fecha: month.value, datos: students})});
  if (response.ok) { location.href += "?tipo_evaluacion=" + current; return; }
  loader(false);
  swal("Favor de capturar todas las calificaciones");
}
$("guardar-btn").onclick = () => {
  if (locked) return;
  if (month.value.replace(/\s/g, "") === "-") { swal("Favor de seleccionar una fecha"); return; }
  send("/guardar_calificaciones.json");
};
$("confirmar-btn").onclick = () => { if (!locked) send("/confirmar_calificaciones.json"); };
pick.onchange = () => { const tipo = parseInt(pick.value, 10); if (tipo) load(tipo); };
const asked = parseInt(new URLSearchParams(location.search).get("tipo_evaluacion"), 10);
const start = EVALS.find(e => e.IdTipoEvaluacion === asked) || EVALS[0];
pick.value = String(start.IdTipoEvaluacion);
load(start.IdTipoEvaluacion);
"""


@contextmanager
def running(sega: Sega, port: int = 0):
    """Serve `sega` on 127.0.0.1 in a thread; yields the sign-in URL to use as SEGA_BASE_URL."""
    import socket

    import uvicorn

    if not port:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(sega.app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, name="sega-sim", daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            server.should_exit = True
            raise RuntimeError("The SEGA simulator did not start.")
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}/usuarios/sign_in"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def demo() -> Sega:
    """One synthetic group, everything open and blank."""
    return Sega.of([("INGLES I", "1ED-A", [("100001", "ALUMNA PRUEBA UNO"), ("100002", "ALUMNO PRUEBA DOS"),
                                           ("100003", "ALUMNA PRUEBA TRES")])])


def from_database() -> Sega:
    """The active semester's groups and rosters as MUS+AI sees them, everything open and blank."""
    from sqlmodel import Session, select

    from musai.automation.sega import MATERIA_BY_LEVEL
    from musai.db import engine
    from musai.mapping import sega_group_code
    from musai.models import Course, Enrollment, Student
    from musai.semesters import active_semester

    groups = []
    with Session(engine) as sess:
        semester = active_semester(sess)
        courses = sess.exec(select(Course).where(Course.semester_id == semester.id)).all() if semester else []
        for course in courses:
            students = sess.exec(select(Student).join(Enrollment, Enrollment.student_id == Student.id)
                                 .where(Enrollment.course_id == course.id)).all()
            groups.append((MATERIA_BY_LEVEL.get(course.level, course.subject),
                           sega_group_code(course.sega_group_label or course.group_code),
                           sorted((s.matricula, (s.full_name or "").upper()) for s in students)))
    return Sega.of(groups)


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="A local SEGA for tests and demos. Never the real one.")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--from-db", action="store_true",
                        help="the active semester's groups and rosters from MUS+AI's database")
    parser.add_argument("--closed", action="store_true", help="every evaluation closed, as at the end of a term")
    args = parser.parse_args(argv)
    sega = from_database() if args.from_db else demo()
    if args.closed:
        sega.close()
    import uvicorn

    print(f"SEGA simulator with {len(sega.groups)} group(s). "
          f"Use SEGA_BASE_URL=http://127.0.0.1:{args.port}/usuarios/sign_in")
    uvicorn.run(sega.app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
