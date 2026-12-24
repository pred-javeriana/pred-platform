"""Close a run: take the engine's final files as the truth and settle every task and the run.

``corrida.json`` and ``unidades.jsonl`` are written when the engine ends, so they win over what
the live progress stream said. Anything still in flight is closed: a unit cut off is ``fallida``
and one that never started is ``no_ejecutable``. Then the selection per SKU the engine left in
``seleccion.jsonl`` (G4) is imported.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any, get_args

from pred_platform.contract.models import ErrorInfo, RunSettings
from pred_platform.dal import ejecuciones as dal
from pred_platform.dal.ejecuciones import Ejecucion
from pred_platform.worker.engine import log_tail, model_id
from pred_platform.worker.errores import error_info, exclusion_info, platform_error
from pred_platform.worker.progreso import exclude_sku, read_sku_classes
from pred_platform.worker.seleccion import import_selection

# El mensaje con que el motor rechaza un run_id cuya identidad guardada cambió (run_artifacts.py).
INCOMPATIBLE_RUN = "run_id incompatible con la entrada o configuracion previa"
# El mensaje con que el motor sin el extra ``foundation`` se niega a correr Fundacional, antes de
# empezar ninguna unidad (``_modelo_fundacional_ausente`` en su cli.py).
FOUNDATION_MISSING = "requiere el extra 'foundation'"
# The engine stages an ``ErrorInfo`` may name (the contract's ``stage`` without "platform").
_ENGINE_STAGES = tuple(
    s for s in get_args(ErrorInfo.model_fields["stage"].annotation) if s != "platform"
)


# The exit codes with which the engine reports a published run (``_exit_code`` in its cli.py):
# 0 complete, 7 blocked before L4, 8 with failures.
PUBLISHED_EXIT_CODES = (0, 7, 8)


def final_result_rejected(error: dict[str, Any] | None, returncode: int | None) -> bool:
    """Whether ``finalize`` stopped the run, with ``error``, by rejecting its final result.

    A ``corrida.json`` that breaks the contract is always a rejected result. A missing one is
    only when the engine exited reporting a published run: an engine that crashed or was killed
    without publishing is an engine failure, recorded as such.
    """
    code = (error or {}).get("code")
    return code == "platform.contract_invalid" or (
        code == "platform.artifact_missing" and returncode in PUBLISHED_EXIT_CODES
    )


def _read_units(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    units: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                units.append(value)
    return units


def fresh_summary(run_dir: Path, previous_summary: os.stat_result | None) -> bool:
    """Whether ``corrida.json`` is this attempt's own, not one an earlier attempt left."""
    corrida_path = run_dir / "corrida.json"
    if not corrida_path.is_file():
        return False
    if previous_summary is None:
        return True
    current = corrida_path.stat()
    return (current.st_ino, current.st_mtime_ns, current.st_size) != (
        previous_summary.st_ino,
        previous_summary.st_mtime_ns,
        previous_summary.st_size,
    )


def finalize(
    conn: sqlite3.Connection,
    run: Ejecucion,
    *,
    run_dir: Path,
    returncode: int | None,
    corte: str,
    families: list[str],
    log_path: Path,
    previous_summary: os.stat_result | None = None,
) -> str:
    """Settle ``run`` after its engine process ended and return its final ``estado``."""
    corrida_path = run_dir / "corrida.json"
    interrupted = platform_error(
        "pipeline.stage_failed", "La unidad quedó a medias: el análisis terminó antes de acabarla."
    )
    skipped = platform_error(
        "pipeline.stage_failed", "La unidad no llegó a empezar: una etapa anterior falló."
    )
    if not fresh_summary(run_dir, previous_summary):
        # La salida cruda del motor queda en motor.log; el detalle que ve la página es una frase.
        output = log_tail(log_path)
        if INCOMPATIBLE_RUN in output:
            # El motor rechaza reanudar una corrida cuya identidad guardada (entrada, ajustes o
            # huella del código) ya no coincide: no es un artefacto perdido.
            code = "run.incompatible_config"
            cause = f"el motor rechazó el run_id ({INCOMPATIBLE_RUN})"
            detail = f"error: {INCOMPATIBLE_RUN}"
        elif returncode and FOUNDATION_MISSING in output:
            code = "run.foundation_unavailable"
            cause = "este equipo no tiene el modelo Chronos-2"
            detail = (
                "Este equipo no tiene el modelo Chronos-2; desmarque Fundacional y lance de nuevo."
            )
        else:
            code = "platform.artifact_missing"
            exit_code = "" if returncode is None else f" con código {returncode}"
            cause = f"el motor terminó{exit_code} sin publicar corrida.json de este intento"
            detail = (
                f"El motor terminó{exit_code} sin publicar corrida.json de este intento. "
                f"Su salida está en {log_path.name}, en la carpeta del análisis."
            )

        # Un motor que murió sin publicar (OOM, kill, caída) se puede reanudar: el motor retoma
        # sus unidades confirmadas. Un error de ``DEAD_RUN_CODES`` fallaría igual.
        def stopped(text: str) -> dict[str, Any]:
            return platform_error(code, text, retryable=code not in dal.DEAD_RUN_CODES)

        # Ninguna etapa falló: las tareas abiertas dicen lo mismo que la corrida.
        dal.close_open_tasks(
            conn,
            run.id,
            interrupted=stopped(f"La unidad quedó a medias: {cause}."),
            skipped=stopped(f"La unidad no llegó a empezar: {cause}."),
        )
        dal.finish_run(conn, run.id, estado="detenida", error=stopped(detail))
        return "detenida"

    try:
        corrida = json.loads(corrida_path.read_text(encoding="utf-8"))
        if not isinstance(corrida, dict):
            raise ValueError("corrida.json no es un objeto")
        summary = corrida.get("summary", {})
        if not isinstance(summary, dict):
            raise ValueError("summary no es un objeto")
        evaluation = corrida.get("evaluation")
        if "evaluation" in corrida:
            if not isinstance(evaluation, dict):
                raise ValueError("evaluation no es un objeto")
            if (
                not isinstance(evaluation.get("aggregation"), str)
                or type(evaluation.get("trim")) is not float
            ):
                raise ValueError("evaluation exige aggregation y trim (float)")
            RunSettings.model_validate(
                {
                    **{
                        key: value
                        for key, value in run.parametros.items()
                        if key in RunSettings.model_fields
                    },
                    "aggregation": evaluation["aggregation"],
                    "trim": evaluation["trim"],
                }
            )
    except (ValueError, OSError) as exc:
        error = platform_error("platform.contract_invalid", f"corrida.json inválido: {exc}")
        dal.close_open_tasks(conn, run.id, interrupted=error, skipped=error)
        return _stop(conn, run, None, error)

    # The unit trace is final: reapplying it is idempotent and corrects any missed event.
    m2_completas: list[tuple[str, str, str]] = []
    for unit in _read_units(run_dir / "unidades.jsonl"):
        modelo = model_id(str(unit["family"]), str(unit.get("model") or unit["family"]))
        stage, sku = str(unit.get("stage", "L2")), str(unit["sku_id"])
        if unit.get("started_at"):
            dal.task_started(
                conn,
                run.id,
                sku=sku,
                modelo=modelo,
                corte=corte,
                seed=run.seed,
                iniciada_en=str(unit["started_at"]),
                running=False,
            )
        completed = unit.get("state") == "completada"
        dal.task_stage_finished(
            conn,
            run.id,
            sku=sku,
            modelo=modelo,
            corte=corte,
            seed=run.seed,
            stage=stage,
            completed=completed,
            seconds=unit.get("seconds"),
            finished_at=str(unit.get("finished_at") or ""),
            error=None
            if completed
            else error_info(stage, unit.get("error"), unit.get("code"), unit.get("facts")),
        )
        if stage == "L3" and completed:
            m2_completas.append((sku, modelo, str(unit.get("finished_at") or "")))
    # unidades.jsonl stops at L3; without M3 in the run (L4 blocked), L3 is the unit's last stage.
    # A published M3 stored every candidate, even when it was reused and sent no L4 events.
    l4 = next((s for s in summary.get("stages", []) if s.get("id") == "L4"), {})
    if l4.get("state") == "blocked" or summary.get("m3", {}).get("estado") == "PUBLICADA":
        for sku, modelo, finished_at in m2_completas:
            dal.task_stage_finished(
                conn,
                run.id,
                sku=sku,
                modelo=modelo,
                corte=corte,
                seed=run.seed,
                stage="L4",
                completed=True,
                seconds=None,
                finished_at=finished_at,
                error=None,
            )
    classes = read_sku_classes(run_dir)
    for exclusion in summary.get("exclusions", []):
        exclude_sku(
            conn,
            run,
            sku=str(exclusion["sku_id"]),
            corte=corte,
            families=families,
            sku_class=classes.get(str(exclusion["sku_id"])),
            error=exclusion_info(
                str(exclusion.get("cause", "")), exclusion.get("code"), exclusion.get("facts")
            ),
        )

    dal.close_open_tasks(conn, run.id, interrupted=interrupted, skipped=skipped)
    # The selection per SKU (G4) links its families to the tasks settled just above. A bad line
    # only loses its SKU: it never changes how the run ended.
    import_selection(conn, run, run_dir=run_dir, corte=corte)
    counts = dal.task_counts(conn, run.id)
    if evaluation is not None:
        # finish_run confirma esta actualización junto con el estado final de la corrida.
        conn.execute(
            "UPDATE configuraciones SET parametros="
            "json_set(parametros, '$.aggregation', ?, '$.trim', ?) "
            "WHERE id=(SELECT configuracion_id FROM ejecuciones WHERE id=?)",
            (evaluation["aggregation"], evaluation["trim"], run.id),
        )
    reserve = summary.get("reserve")
    failed = [s for s in summary.get("stages", []) if s.get("state") == "failed"]

    if failed:
        stage = failed[0]
        message = str(stage.get("message") or "").strip()
        if stage.get("id") in _ENGINE_STAGES:
            # The page titles the error with its stage («La etapa L2 falló.»), so the detail is
            # the engine's message alone.
            error = platform_error("pipeline.stage_failed", message or "Sin mensaje del motor.")
            error["stage"] = stage["id"]
        else:
            error = platform_error(
                "pipeline.stage_failed", f"La etapa {stage.get('id')} falló: {message}".strip()
            )
        return _stop(conn, run, reserve, error)
    if not counts:
        return _stop(
            conn,
            run,
            reserve,
            platform_error("pipeline.stage_failed", "El análisis no produjo ninguna tarea."),
        )
    estado = (
        "completada_con_fallos"
        if counts.get("fallida", 0) or counts.get("no_ejecutable", 0)
        else "completada"
    )
    dal.finish_run(conn, run.id, estado=estado, reserva=reserve)
    return estado


def _stop(
    conn: sqlite3.Connection, run: Ejecucion, reserve: dict[str, Any] | None, error: dict[str, Any]
) -> str:
    dal.finish_run(conn, run.id, estado="detenida", error=error, reserva=reserve)
    return "detenida"
