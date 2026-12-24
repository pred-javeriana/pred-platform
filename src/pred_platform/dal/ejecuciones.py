"""Writes for the run orchestration (G3): launches, tasks and their state.

The worker is the only writer of ``ejecuciones`` and ``tareas``; every statement lives here so the
SQL stays in the DAL (SRS 3.6). All functions take an open connection and commit nothing by
themselves unless they say so: callers use ``with conn:`` to make one change atomic.

Task formats follow decisions D5 and D6: ``modelo`` is ``familia:algoritmo``, ``corte`` is the
reserve cut t* as ``AAAA-MM-DD`` and ``detalle_error`` is the JSON of an ``ErrorInfo``.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Unit states a task can be in; mirrors the CHECK of ``tareas.estado``.
PENDIENTE = "pendiente"
EJECUTANDO = "ejecutando"
EXITOSA = "exitosa"
FALLIDA = "fallida"
NO_EJECUTABLE = "no_ejecutable"


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def connect(db_path: Path) -> sqlite3.Connection:
    """A connection for one thread: foreign keys on, waits for locks, autocommit off by ``with``."""
    conn = sqlite3.connect(db_path, timeout=30)
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@dataclass(frozen=True, slots=True)
class Ejecucion:
    """A run to launch or follow, with what the worker needs about its ingestion."""

    id: int
    run_id: str
    estado: str
    seed: int
    intento: int
    pid: int | None
    parametros: dict[str, Any]
    ingest_sha256: str
    ruta_parquet: str | None
    t_star: str | None


class RunRequestError(Exception):
    """The run cannot be created (unknown or unaccepted ingestion)."""


# Los errores con que reanudar la misma corrida fallaría igual: la identidad guardada ya no
# coincide, o el motor no tiene el modelo de una familia pedida. Lanzar otra vez abre una
# corrida nueva.
DEAD_RUN_CODES = ("run.incompatible_config", "run.foundation_unavailable")


class EngineNotReaped(RunRequestError):
    """The run cannot be resumed yet: the engine of its last attempt may still be running."""

    def __init__(self, estado: str) -> None:
        why = (
            "todavía se está deteniendo: el worker aún no confirma que su motor terminó"
            if estado == "detenida"
            else "todavía se está cerrando: el worker aún no importa el resultado de su motor"
        )
        super().__init__(
            f"La ejecución {why}. Vuelva a reanudarla en unos segundos; si no hay un worker en "
            "marcha, arránquelo primero."
        )


def _row_to_run(row: tuple[Any, ...]) -> Ejecucion:
    return Ejecucion(
        id=row[0],
        run_id=row[1],
        estado=row[2],
        seed=row[3],
        intento=row[4],
        pid=row[5],
        parametros=json.loads(row[6]),
        ingest_sha256=row[7],
        ruta_parquet=row[8],
        t_star=row[9],
    )


_SELECT_RUN = (
    "SELECT e.id, e.run_id, e.estado, e.seed, e.intento, e.pid, c.parametros, "
    "i.sha256, i.ruta_parquet, i.t_star "
    "FROM ejecuciones e JOIN configuraciones c ON c.id = e.configuracion_id "
    "JOIN ingestas i ON i.id = e.ingesta_id"
)


def _unimported(table: str = "") -> str:
    """SQL condition of a run the engine published whose final files are not imported yet.

    The engine records ``completada`` or ``completada_con_fallos`` before the worker imports its
    files, and a failed import is recorded as ``detenida`` with ``platform.result_import_failed``.
    Both keep their recorded process as the mark that the next worker start runs them again.
    """
    t = f"{table}." if table else ""
    return (
        f"({t}pid IS NOT NULL AND ({t}estado IN ('completada', 'completada_con_fallos') OR "
        f"({t}estado = 'detenida' AND "
        f"json_extract({t}error_json, '$.code') = 'platform.result_import_failed')))"
    )


def _unconfirmed_stop(table: str = "") -> str:
    """SQL condition of a run the operator stopped whose engine the worker has not reaped yet.

    ``request_stop`` keeps the recorded process of a running run; the worker that follows it, or
    the next worker start when none does, stops that engine and only then releases the process
    (``stop_claimed``). Until then the run is still owned: it is not resumed, and recovery finds it.
    """
    t = f"{table}." if table else ""
    return (
        f"({t}estado = 'detenida' AND {t}pid IS NOT NULL AND "
        f"json_extract({t}error_json, '$.code') = 'platform.run_stopped')"
    )


def _engine_not_reaped(table: str = "") -> str:
    """SQL condition of a run whose recorded engine no worker has reaped yet.

    Two cases: an operator's stop not confirmed (``_unconfirmed_stop``), and a run the engine
    published before the worker imported its files (the engine may still be writing them and
    exiting). A worker settles both: the one following the engine, or the next one that starts.
    A ``platform.result_import_failed`` run keeps its process only as the mark to import again;
    its engine was reaped before the import.
    """
    t = f"{table}." if table else ""
    return (
        f"({_unconfirmed_stop(table)} OR ({t}pid IS NOT NULL AND "
        f"{t}estado IN ('completada', 'completada_con_fallos')))"
    )


def _begin_immediate(conn: sqlite3.Connection) -> None:
    """Take the write lock now, so a read-then-write is atomic against another worker."""
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")


def get_run(conn: sqlite3.Connection, ejecucion_id: int) -> Ejecucion | None:
    row = conn.execute(f"{_SELECT_RUN} WHERE e.id = ?", (ejecucion_id,)).fetchone()
    return None if row is None else _row_to_run(row)


def accepted_ingestion_id(conn: sqlite3.Connection, ingest_sha256: str) -> int:
    """Exige una ingesta aceptada antes de fijar parametros o procedencia."""
    ingest = conn.execute(
        "SELECT id, estado FROM ingestas WHERE sha256 = ?", (ingest_sha256,)
    ).fetchone()
    if ingest is None:
        raise RunRequestError(f"no existe la ingesta {ingest_sha256[:12]}…")
    if ingest[1] != "accepted":
        raise RunRequestError(
            f"la ingesta {ingest_sha256[:12]}… no fue aceptada; elija un archivo aceptado en Datos"
        )
    return int(ingest[0])


def create_run(
    conn: sqlite3.Connection,
    *,
    ingest_sha256: str,
    parametros: dict[str, Any],
    seed: int,
    run_id: str,
) -> tuple[int, bool]:
    """Queue a run for an accepted ingestion. Returns ``(ejecucion_id, queued)``.

    The engine's ``run_id`` is unique: asking again for the same one returns the existing run.
    An existing run is left alone (``queued`` is False), whatever its state. Only an explicit
    ``resume_run`` queues a stopped run or one that finished with failures again.
    """
    with conn:
        _begin_immediate(conn)
        existing = conn.execute(
            "SELECT id, estado FROM ejecuciones WHERE run_id = ?", (run_id,)
        ).fetchone()
        if existing is not None:
            return int(existing[0]), False

        ingest_id = accepted_ingestion_id(conn, ingest_sha256)
        version = conn.execute("SELECT COALESCE(MAX(version), 0) + 1 FROM configuraciones")
        configuracion_id = conn.execute(
            "INSERT INTO configuraciones (version, descripcion, parametros) VALUES (?, ?, ?)",
            (version.fetchone()[0], f"run {run_id}", json.dumps(parametros, sort_keys=True)),
        ).lastrowid
        cursor = conn.execute(
            "INSERT INTO ejecuciones (ingesta_id, configuracion_id, seed, estado, run_id) "
            "VALUES (?, ?, ?, 'pendiente', ?)",
            (ingest_id, configuracion_id, seed, run_id),
        )
        return int(cursor.lastrowid or 0), True


def current_run_id(conn: sqlite3.Connection, run_id: str) -> str:
    """El run_id que corresponde hoy a la identidad ``run_id`` de la plataforma.

    Es el de su última generación (``run_id``, ``run_id-2``…). Toca una nueva si esa generación se
    detuvo con un error de ``DEAD_RUN_CODES`` (por ejemplo, el motor la rechazó por otra huella de
    su código), o si ya empezó con datos sintéticos o un origen sin declarar: la plataforma solo
    ejecuta datos reales y el origen de una corrida empezada no cambia, así que reanudarla
    fallaría siempre.
    """
    rows = conn.execute(
        "SELECT e.run_id, json_extract(e.error_json, '$.code'), e.estado, "
        "json_extract(c.parametros, '$.datos_sinteticos') "
        "FROM ejecuciones e JOIN configuraciones c ON c.id = e.configuracion_id "
        "WHERE e.run_id = ? OR e.run_id LIKE ? ORDER BY e.id",
        (run_id, f"{run_id}-%"),
    ).fetchall()
    if not rows:
        return run_id
    last, code, estado, origen = rows[-1]
    dead = code in DEAD_RUN_CODES or (origen != 0 and estado != "pendiente")
    return f"{run_id}-{len(rows) + 1}" if dead else str(last)


def _resume(conn: sqlite3.Connection, ejecucion_id: int) -> bool:
    """Queue again a run that was stopped or ended with failures (inside a transaction).

    A run whose engine is not reaped yet (``_engine_not_reaped``) is not queued: clearing its
    process would let a second engine start beside one that may still run.

    The tasks that ended badly (``fallida`` or ``no_ejecutable``, including the ones the stop or
    the failure closed) go back to ``pendiente``: the engine starts them again, and until it does
    the screen must not show them as finished. Successful tasks keep their result, and the ones
    in ``finalizo_m2`` keep M2: the engine restores it and only M3 is left to run.
    """
    # Una corrida detenida por un error de DEAD_RUN_CODES fallaría igual otra vez.
    queued = (
        conn.execute(
            "UPDATE ejecuciones SET estado = 'pendiente', error_json = NULL, "
            "finalizada_en = NULL, pid = NULL WHERE id = ? "
            "AND estado IN ('detenida', 'completada_con_fallos') "
            "AND COALESCE(json_extract(error_json, '$.code'), '') "
            f"NOT IN ({', '.join('?' * len(DEAD_RUN_CODES))}) "
            f"AND NOT {_engine_not_reaped()}",
            (ejecucion_id, *DEAD_RUN_CODES),
        ).rowcount
        == 1
    )
    if queued:
        conn.execute(
            "UPDATE tareas SET estado = 'pendiente', detalle_error = NULL, finalizada_en = NULL "
            "WHERE ejecucion_id = ? AND estado IN ('fallida', 'no_ejecutable')",
            (ejecucion_id,),
        )
    return queued


def resume_run(conn: sqlite3.Connection, ejecucion_id: int) -> bool:
    """Resume a run: only a ``detenida`` or ``completada_con_fallos`` one goes back to the queue.

    It keeps its parameters and engine ``run_id``, so the engine reuses its stored HPO studies and
    the same task rows are updated. Returns whether the run was queued.

    Raises:
        EngineNotReaped: the engine of its last attempt is not reaped yet.
    """
    with conn:
        _begin_immediate(conn)
        if _resume(conn, ejecucion_id):
            return True
        owned = conn.execute(
            f"SELECT estado FROM ejecuciones WHERE id = ? AND {_engine_not_reaped()}",
            (ejecucion_id,),
        ).fetchone()
    if owned is not None:
        raise EngineNotReaped(str(owned[0]))
    return False


def request_stop(conn: sqlite3.Connection, ejecucion_id: int, *, error: dict[str, Any]) -> bool:
    """Ask a run that is queued or running to stop. Returns whether it was still in progress.

    The run becomes ``detenida`` right away. A running one keeps its engine process: the worker
    following it sees the new state on its next look (``run_estado``), terminates the process and
    closes the open tasks with the same ``error``; with no worker following it, the next worker
    start does the same (``interrupted_runs``). Until then it cannot be resumed. A queued one has
    no worker, and a retry keeps the tasks it was resumed with, so they are closed here, in the
    same step, with the same ``error``. A run that has just finished is left alone (the ``WHERE``
    makes the check and the change one step).
    """
    with conn:
        _begin_immediate(conn)
        row = conn.execute(
            "SELECT estado FROM ejecuciones WHERE id = ?", (ejecucion_id,)
        ).fetchone()
        stopped = (
            conn.execute(
                "UPDATE ejecuciones SET estado = 'detenida', finalizada_en = ?, error_json = ? "
                "WHERE id = ? AND estado IN ('pendiente', 'ejecutando')",
                (now_iso(), json.dumps(error, ensure_ascii=False), ejecucion_id),
            ).rowcount
            == 1
        )
        if stopped and row is not None and row[0] == "pendiente":
            _close_open_tasks(conn, ejecucion_id, interrupted=error, skipped=error)
        return stopped


def run_estado(conn: sqlite3.Connection, ejecucion_id: int) -> tuple[str, dict[str, Any] | None]:
    """The run's current state and its error, as another connection has left them."""
    row = conn.execute(
        "SELECT estado, error_json FROM ejecuciones WHERE id = ?", (ejecucion_id,)
    ).fetchone()
    if row is None:
        return "detenida", None
    return str(row[0]), json.loads(row[1]) if row[1] else None


def claim_pending(conn: sqlite3.Connection) -> Ejecucion | None:
    """Atomically take the oldest pending run (two workers never take the same one)."""
    with conn:
        _begin_immediate(conn)
        row = conn.execute(
            "SELECT id FROM ejecuciones WHERE estado = 'pendiente' ORDER BY id LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            "UPDATE ejecuciones SET estado = 'ejecutando', intento = intento + 1, "
            "iniciada_en = COALESCE(iniciada_en, ?), finalizada_en = NULL, error_json = NULL "
            "WHERE id = ? AND estado = 'pendiente'",
            (now_iso(), row[0]),
        )
    return get_run(conn, int(row[0]))


def interrupted_runs(conn: sqlite3.Connection) -> list[Ejecucion]:
    """Claims left unfinished: runs left ``ejecutando``, published runs whose final files are not
    imported, and operator stops whose engine nobody reaped (``_unconfirmed_stop``)."""
    rows = conn.execute(
        f"{_SELECT_RUN} WHERE e.estado = 'ejecutando' OR {_unimported('e')} "
        f"OR {_unconfirmed_stop('e')} ORDER BY e.id"
    ).fetchall()
    return [_row_to_run(r) for r in rows]


def requeue(conn: sqlite3.Connection, ejecucion_id: int) -> bool:
    with conn:
        _begin_immediate(conn)
        queued = (
            conn.execute(
                "UPDATE ejecuciones SET estado = 'pendiente', pid = NULL, "
                "finalizada_en = NULL, error_json = NULL WHERE id = ? "
                f"AND (estado = 'ejecutando' OR {_unimported()})",
                (ejecucion_id,),
            ).rowcount
            == 1
        )
        if queued:
            conn.execute(
                "UPDATE tareas SET estado = 'pendiente', detalle_error = NULL, "
                "finalizada_en = NULL WHERE ejecucion_id = ? AND estado != 'exitosa'",
                (ejecucion_id,),
            )
        return queued


def stop_claimed(
    conn: sqlite3.Connection,
    ejecucion_id: int,
    *,
    intento: int,
    error: dict[str, Any],
    unimported: dict[str, Any],
) -> bool:
    """Stop the claim (``intento``) a worker could not settle and close its tasks, in one step.

    A claim still ``ejecutando`` becomes ``detenida`` with ``error``. One the operator stopped in
    the meantime keeps its own error and time; both release the recorded process, which the worker
    has already reaped. One the engine already published (``completada`` or
    ``completada_con_fallos``) before the worker imported its final files becomes ``detenida``
    with ``unimported`` (a ``platform.result_import_failed`` error), so it never shows as
    finished without its results. It keeps its recorded process: ``interrupted_runs`` finds it,
    so the next worker start runs it again with the same files and imports them. A later attempt
    or a fully settled run is left alone. Returns whether the run was a published one left
    without its results.
    """
    with conn:
        _begin_immediate(conn)
        row = conn.execute(
            "SELECT estado, error_json, intento, pid FROM ejecuciones WHERE id = ?",
            (ejecucion_id,),
        ).fetchone()
        if row is None or row[2] != intento:
            return False
        published = row[0] in ("completada", "completada_con_fallos") and row[3] is not None
        if published:
            error = unimported
            conn.execute(
                "UPDATE ejecuciones SET estado = 'detenida', finalizada_en = ?, error_json = ? "
                "WHERE id = ?",
                (now_iso(), json.dumps(error, ensure_ascii=False), ejecucion_id),
            )
        elif row[0] == "ejecutando":
            conn.execute(
                "UPDATE ejecuciones SET estado = 'detenida', finalizada_en = ?, pid = NULL, "
                "error_json = ? WHERE id = ?",
                (now_iso(), json.dumps(error, ensure_ascii=False), ejecucion_id),
            )
        elif row[0] == "detenida":
            conn.execute("UPDATE ejecuciones SET pid = NULL WHERE id = ?", (ejecucion_id,))
            if row[1]:
                error = json.loads(row[1])
        else:
            return False
        _close_open_tasks(conn, ejecucion_id, interrupted=error, skipped=error)
        return published


def set_launch(
    conn: sqlite3.Connection, ejecucion_id: int, *, intento: int, pid: int, ruta_corrida: str
) -> bool:
    """Record the engine of the claim ``intento``. Returns whether that claim still holds the run.

    It holds it while it is ``ejecutando``, or ``detenida`` by the operator (the worker then stops
    the engine it records). A run the operator stopped and resumed before this, back in the queue,
    is no longer this claim's.
    """
    with conn:
        return (
            conn.execute(
                "UPDATE ejecuciones SET pid = ?, ruta_corrida = ? WHERE id = ? AND intento = ? "
                "AND estado IN ('ejecutando', 'detenida')",
                (pid, ruta_corrida, ejecucion_id, intento),
            ).rowcount
            == 1
        )


def finish_run(
    conn: sqlite3.Connection,
    ejecucion_id: int,
    *,
    estado: str,
    error: dict[str, Any] | None = None,
    reserva: dict[str, Any] | None = None,
) -> None:
    with conn:
        conn.execute(
            "UPDATE ejecuciones SET estado = ?, finalizada_en = ?, pid = NULL, error_json = ?, "
            "reserva_json = COALESCE(?, reserva_json) WHERE id = ?",
            (
                estado,
                now_iso(),
                json.dumps(error, ensure_ascii=False) if error else None,
                json.dumps(reserva) if reserva else None,
                ejecucion_id,
            ),
        )


# ----------------------------------------------------------------------------- tasks
def _ensure_task(
    conn: sqlite3.Connection, ejecucion_id: int, sku: str, modelo: str, corte: str, seed: int
) -> None:
    conn.execute(
        "INSERT INTO tareas (ejecucion_id, sku, modelo, corte, estado, seed) "
        "VALUES (?, ?, ?, ?, 'pendiente', ?) "
        "ON CONFLICT (ejecucion_id, sku, modelo, corte) DO NOTHING",
        (ejecucion_id, sku, modelo, corte, seed),
    )


def plan_tasks(
    conn: sqlite3.Connection,
    ejecucion_id: int,
    *,
    corte: str,
    seed: int,
    units: list[tuple[str, str]],
) -> None:
    """Create the planned units as ``pendiente`` (existing rows are left as they are)."""
    with conn:
        for sku, modelo in units:
            _ensure_task(conn, ejecucion_id, sku, modelo, corte, seed)


def task_started(
    conn: sqlite3.Connection,
    ejecucion_id: int,
    *,
    sku: str,
    modelo: str,
    corte: str,
    seed: int,
    iniciada_en: str,
    running: bool = True,
) -> None:
    # A unit that already finished M2 or M3 is not in flight again: a replayed start, or the start
    # of its M3 evaluation, cannot take it back to ``ejecutando`` (every CASE reads the row before
    # the update).
    en_curso = "? AND estado NOT IN ('finalizo_m2', 'exitosa')"
    with conn:
        _ensure_task(conn, ejecucion_id, sku, modelo, corte, seed)
        conn.execute(
            f"UPDATE tareas SET estado = CASE WHEN {en_curso} THEN 'ejecutando' ELSE estado END, "
            "iniciada_en = COALESCE(iniciada_en, ?), "
            f"finalizada_en = CASE WHEN {en_curso} THEN NULL ELSE finalizada_en END, "
            f"detalle_error = CASE WHEN {en_curso} THEN NULL ELSE detalle_error END "
            "WHERE ejecucion_id = ? AND sku = ? AND modelo = ? AND corte = ?",
            (running, iniciada_en, running, running, ejecucion_id, sku, modelo, corte),
        )


def task_stage_finished(
    conn: sqlite3.Connection,
    ejecucion_id: int,
    *,
    sku: str,
    modelo: str,
    corte: str,
    seed: int,
    stage: str,
    completed: bool,
    seconds: float | None,
    finished_at: str,
    error: dict[str, Any] | None,
) -> None:
    """Apply the end of one stage (L2, L3 or L4) of a unit; replaying it changes nothing.

    The end of L3 records the M2 time and leaves the unit in ``finalizo_m2``; it is ``exitosa``
    only when M3 (L4) has stored its candidate.
    """
    with conn:
        _ensure_task(conn, ejecucion_id, sku, modelo, corte, seed)
        key = (ejecucion_id, sku, modelo, corte)
        where = "WHERE ejecucion_id = ? AND sku = ? AND modelo = ? AND corte = ?"
        if not completed:
            conn.execute(
                "UPDATE tareas SET estado = 'fallida', detalle_error = ?, finalizada_en = ?, "
                f"tiempo_pared_s = ROUND(COALESCE(tiempo_l2_s, 0) + COALESCE(?, 0), 3) {where}"
                if stage == "L3"
                else "UPDATE tareas SET estado = 'fallida', detalle_error = ?, "
                f"finalizada_en = ?, tiempo_l2_s = ?, tiempo_pared_s = ? {where}",
                (
                    json.dumps(error, ensure_ascii=False) if error else None,
                    finished_at,
                    *((seconds,) if stage == "L3" else (seconds, seconds)),
                    *key,
                ),
            )
        elif stage == "L2":
            conn.execute(
                "UPDATE tareas SET tiempo_l2_s = ?, "
                "tiempo_pared_s = CASE WHEN estado = 'exitosa' THEN tiempo_pared_s ELSE ? END, "
                "estado = CASE WHEN estado = 'pendiente' THEN 'ejecutando' ELSE estado END "
                f"{where}",
                (seconds, seconds, *key),
            )
        elif stage == "L3":
            conn.execute(
                "UPDATE tareas SET estado = CASE WHEN estado IN ('pendiente', 'ejecutando') "
                "THEN 'finalizo_m2' ELSE estado END, "
                f"tiempo_pared_s = ROUND(COALESCE(tiempo_l2_s, 0) + COALESCE(?, 0), 3) {where}",
                (seconds, *key),
            )
        else:
            conn.execute(
                "UPDATE tareas SET estado = 'exitosa', finalizada_en = ?, detalle_error = NULL "
                f"{where}",
                (finished_at, *key),
            )


def task_excluded(
    conn: sqlite3.Connection,
    ejecucion_id: int,
    *,
    sku: str,
    modelo: str,
    corte: str,
    seed: int,
    error: dict[str, Any],
) -> None:
    """The task of a SKU the engine excluded is ``no_ejecutable``, unless its unit failed.

    The engine excludes a SKU before L2 (nothing ran) or at the close of L2, when only one
    family delivered a candidate. A unit that already failed in L2 keeps ``fallida`` and its
    error.
    """
    with conn:
        _ensure_task(conn, ejecucion_id, sku, modelo, corte, seed)
        conn.execute(
            "UPDATE tareas SET estado = 'no_ejecutable', detalle_error = ? "
            "WHERE ejecucion_id = ? AND sku = ? AND modelo = ? AND corte = ? "
            "AND estado <> 'fallida'",
            (json.dumps(error, ensure_ascii=False), ejecucion_id, sku, modelo, corte),
        )
        reconcile_task_exclusions(conn, ejecucion_id, sku)


def reconcile_task_exclusions(conn: sqlite3.Connection, ejecucion_id: int, sku: str) -> None:
    """Give excluded tasks the engine's family reason once its selection is available."""
    rows = conn.execute(
        "SELECT t.id, f.exclusion_codigo, f.exclusion_detalle "
        "FROM tareas t JOIN seleccion_familias f ON f.tarea_id = t.id "
        "JOIN selecciones s ON s.id = f.seleccion_id "
        "WHERE t.ejecucion_id = ? AND t.sku = ? AND t.estado = 'no_ejecutable' "
        "AND s.ejecucion_id = t.ejecucion_id AND s.sku = t.sku "
        "AND f.exclusion_codigo IS NOT NULL",
        (ejecucion_id, sku),
    ).fetchall()
    for task_id, code, detail in rows:
        conn.execute(
            "UPDATE tareas SET detalle_error = "
            "json_set(detalle_error, '$.code', ?, '$.detail', ?) WHERE id = ?",
            (code, detail, task_id),
        )


def close_open_tasks(
    conn: sqlite3.Connection,
    ejecucion_id: int,
    *,
    interrupted: dict[str, Any],
    skipped: dict[str, Any],
) -> int:
    """After the engine is gone, no task may stay in flight.

    ``ejecutando`` becomes ``fallida`` (the unit was cut off) and ``pendiente`` becomes
    ``no_ejecutable`` (it never started). Returns how many rows changed.
    """
    with conn:
        return _close_open_tasks(conn, ejecucion_id, interrupted=interrupted, skipped=skipped)


def _close_open_tasks(
    conn: sqlite3.Connection,
    ejecucion_id: int,
    *,
    interrupted: dict[str, Any],
    skipped: dict[str, Any],
) -> int:
    a = conn.execute(
        "UPDATE tareas SET estado = 'fallida', detalle_error = ?, finalizada_en = ? "
        "WHERE ejecucion_id = ? AND estado = 'ejecutando'",
        (json.dumps(interrupted, ensure_ascii=False), now_iso(), ejecucion_id),
    ).rowcount
    b = conn.execute(
        "UPDATE tareas SET estado = 'no_ejecutable', detalle_error = ? "
        "WHERE ejecucion_id = ? AND estado = 'pendiente'",
        (json.dumps(skipped, ensure_ascii=False), ejecucion_id),
    ).rowcount
    return int(a) + int(b)


def task_counts(conn: sqlite3.Connection, ejecucion_id: int) -> dict[str, int]:
    rows = conn.execute(
        "SELECT estado, COUNT(*) FROM tareas WHERE ejecucion_id = ? GROUP BY estado",
        (ejecucion_id,),
    ).fetchall()
    return {estado: int(n) for estado, n in rows}
