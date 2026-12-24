"""A stand-in for ``pred-engine run`` used by the worker tests.

It accepts the same command line the worker builds and leaves the same files in the run folder
(``progreso.jsonl``, ``unidades.jsonl``, ``corrida.json``), so the worker is tested without the
real engine, its heavy dependencies or its running time. The scenario comes from the
``FAKE_ENGINE_SCENARIO`` environment variable and the SKUs from ``FAKE_ENGINE_SKUS``:

    ok            every unit completes in L2 and L3 (exit 7, like the real engine without L4)
    unit_fails    FIL-0002 / ml fails in L2
    excluded      FIL-0003 is excluded before L2
    excluded_after_l2
                  FIL-0003 delivers only foundation in L2, so the two-family rule excludes it
    crash         dies after the first unit started, without corrida.json
    stage_fails   L3 fails as a whole: no L3 unit, corrida.json says so (exit 1)
    l4_fails      L2 and L3 complete, L4 fails as a whole (exit 1)
    slow          plans and starts one unit, then waits until it is killed
    slow_ok       like ok but each unit takes ~0.3 s, so a poller can see it in flight
    slow_m3       L2 and L3 complete, M3 stores the first SKU, then waits until it is killed
    m3_ok         like ok, but M3 is published (exit 0) without L4 events, as a resume reusing it
    publishes_before_exit
                  like ok, but records the run in the platform database as
                  ``FAKE_ENGINE_TERMINAL_STATE`` (default ``completada``), as M3 does, then waits
                  ``FAKE_ENGINE_PUBLISH_EXIT_DELAY`` seconds (default 0.7) before its final files
    m3_published_then_malformed
                  like m3_ok, but records the run as completada in the platform database before
                  its final files, as M3 does, and writes a progress record without keys after
                  run_finished
    malformed_progress / malformed_after_publication
                  writes a progress record without keys, before or after publishing its state
    malformed_before_run_finished
                  like ok, but after its final files writes a progress record without keys
                  instead of run_finished, then waits until it is killed
    future_schema writes a progress stream of an unsupported major version
    future_schema_after_publication
                  records the run as completada in the platform database, as M3 does, then
                  writes a progress stream of an unsupported major version and waits
    incompatible  refuses the run_id (its stored identity differs) without writing anything
    no_foundation has no ``foundation`` extra: refuses a run that asks for that family, and runs any
                  other like ok

``classify --csv <file> --data-root <root> [--confirm-overwrite]`` plays the ingestion the browser
upload launches: it leaves ``ingestas/<sha256>.json`` (copied from ``tests/fixtures/motor``) chosen
by a marker in the file's content: ``BADHEADER`` (rejected), ``BADVALUE`` (failed), ``CONFLICT``
(needs confirmation, exit 7, accepted keeping both files once confirmed), ``BOOM`` (dies without
a report) and ``SLOW`` (hangs); anything else is accepted.

``FAKE_ENGINE_IGNORE_SIGTERM=1`` ignores SIGTERM, like an engine that outlives the signal the
kernel sends it on Linux when its worker dies; the platform then stops it with SIGKILL.

``FAKE_ENGINE_UNITS=bad_line`` ends ``unidades.jsonl`` with a unit without its keys, so the
platform cannot import the final files.

``FAKE_ENGINE_SUMMARY=truncated`` writes only the first half of ``corrida.json``, and ``missing``
writes none, while the engine still exits as if it had published the run.

``FAKE_ENGINE_SELECTION`` shapes ``seleccion.jsonl`` (contract section 20): ``ok`` (default),
``none`` (an engine that predates it), ``future`` (an unsupported major version) or ``bad_line``
(one unreadable line and one with a family that contradicts its model, between valid ones).
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sqlite3
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

MODELS = {"classical": "sarima", "ml": "lightgbm", "dl": "mlp", "foundation": "chronos2"}
RESERVE = {
    "fraction": 0.2,
    "t_star": "2026-03-13",
    "first_reserved": "2026-03-14",
    "last_observed": "2026-03-31",
    "reserved_days": 18,
}


CLASS_BY_SKU = {"FIL-0001": "smooth", "FIL-0002": "intermittent", "FIL-0003": "lumpy"}
PROFILE_BY_CLASS = {
    "smooth": "dense_stable",
    "intermittent": "sparse_stable",
    "lumpy": "sparse_variable",
    "erratic": "dense_variable",
}
MATRIX = {
    "smooth": ["classical", "ml", "dl", "foundation"],
    "erratic": ["classical", "ml", "dl", "foundation"],
    "intermittent": ["classical", "ml", "foundation"],
    "lumpy": ["classical", "foundation"],
}
ALL_FAMILIES = ["classical", "ml", "dl", "foundation"]
NO_RESERVE = "eligibility.no_reserved_observations"
FEWER_THAN_TWO = "eligibility.fewer_than_two_families"
POLICY = "2.2.0-initial"


def _now() -> str:
    return datetime.now(UTC).isoformat()


class Stream:
    def __init__(self, path: Path) -> None:
        self.path = path

    def emit(self, event: str, **data: Any) -> None:
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"event": event, "t": _now(), **data}) + "\n")


def _selection_family(
    sku: str,
    family: str,
    *,
    configured: list[str],
    excluded: dict[str, tuple[str, str]],
    l2_failed: bool,
    l3_failed: bool,
    index: int,
) -> dict[str, Any]:
    """One family of one SKU as the engine writes it in ``seleccion.jsonl``."""
    sku_class = CLASS_BY_SKU[sku]
    if family not in MATRIX[sku_class]:
        return {
            "family": family,
            "estado": "excluida",
            "exclusion": {
                "reason_code": "not_in_policy_matrix",
                "detail": f"La politica {POLICY} no asigna {family} a la clase {sku_class}.",
            },
        }
    if family not in configured:
        return {
            "family": family,
            "estado": "excluida",
            "exclusion": {
                "reason_code": "not_configured",
                "detail": "La corrida se configuro con otro subconjunto de familias.",
            },
        }
    # A unit that failed in L2 keeps its error even when the two-family rule then
    # excludes its SKU; the other families of an excluded SKU never ran (L3).
    if sku in excluded and not l2_failed:
        cause, code = excluded[sku]
        return {"family": family, "estado": "no_ejecutable", "cause": cause, "code": code}
    model = f"{family}:{MODELS[family]}"
    study = f"{family}-{sku}-fake"
    trials = None
    if family != "foundation":
        trials = [
            {
                "id": f"{study}-0000",
                "configuracion": {"p": 1, "d": 1},
                "estado": "completado" if not l2_failed else "fallido",
                "valor": None if l2_failed else 1.5,
                "n_ventanas": 2,
                "motivo": "ventana=1 ajuste_fallido: AjusteModeloError: no converge"
                if l2_failed
                else None,
                "timestamp": "2026-10-14T16:19:02+00:00",
            },
            {
                "id": f"{study}-0001",
                "configuracion": {"p": 2, "d": 1},
                "estado": "podado",
                "valor": 2.5,
                "n_ventanas": 1,
                "motivo": "escalon=1 valor=2.5 umbral_top_1=1.5",
                "timestamp": "2026-10-14T16:19:03+00:00",
            },
        ]
    if l2_failed:
        return {
            "family": family,
            "estado": "fallida",
            "modelo": model,
            "error": {
                "stage": "L2",
                "text": "AjusteModeloError: el modelo no converge",
                "code": "model.fit_failed",
            },
            "trials": trials,
        }
    value = round(1.0 + 0.5 * list(CLASS_BY_SKU).index(sku) + 0.25 * index, 4)
    if family == "foundation":
        evidence: dict[str, Any] = {
            "family": family,
            "configuracion": {"modelo": "chronos-2", "revision": "fijada"},
            "optimizado": False,
        }
    else:
        evidence = {
            "family": family,
            "metrica_objetivo": "mae",
            "valor": value,
            "n_ventanas": 2,
            "n_trials": 2,
            "n_completados": 1,
            "n_podados": 1,
            "n_fallidos": 0,
            "seed": 17,
            "estudio_hpo": study,
        }
        if family == "classical":
            evidence |= {"order": [1, 1, 1], "seasonal_order": [0, 1, 1, 7]}
        else:
            evidence |= {"hiperparametros": {"learning_rate": 0.1}}
    entry: dict[str, Any] = {
        "family": family,
        "modelo": model,
        "produced_by": f"{family.capitalize()}SelectionStrategy",
        "evidence": evidence,
        "forecast_config": {"m": 7},
        "forecast_seed": 17,
        "trials": trials,
    }
    if l3_failed:
        return entry | {
            "estado": "fallida",
            "error": {
                "stage": "L3",
                "text": "EvaluacionError: ninguna unidad evaluó",
                "code": "evaluation.failed",
            },
        }
    windows = [
        {
            "indice": i,
            "corte": ("2026-02-10", "2026-02-24")[i],
            "inicio_train": 0,
            "fin_train": 40 + 14 * i,
            "inicio_val": 40 + 14 * i,
            "fin_val": 42 + 14 * i,
            "metricas": {"mae": value + i, "rmse": value + 1 + i, "smape": None, "mase": 0.9},
            "duracion_s": 0.25,
            "fallo": None,
        }
        for i in range(2)
    ]
    return entry | {
        "estado": "exitosa",
        "walk_forward": {
            "metrica_objetivo": "mae",
            "valor_agregado": value,
            "completo": True,
            "n_ventanas_evaluadas": 2,
            "n_ventanas_totales": 2,
            "selection_scope": "same_history",
            "statistical_comparison_available": False,
            "windows": windows,
        },
    }


def _selection_lines(
    skus: list[str],
    configured: list[str],
    excluded: dict[str, tuple[str, str]],
    unit_rows: list[dict[str, Any]],
    *,
    l3_fails: bool,
) -> list[dict[str, Any]]:
    failed_l2 = {(u["sku_id"], u["family"]) for u in unit_rows if u["state"] == "fallida"}
    lines = []
    for sku in skus:
        sku_class = CLASS_BY_SKU[sku]
        lines.append(
            {
                "schema": "pred-engine.seleccion/1",
                "run_id": "fake",
                "sku_id": sku,
                "sku_class": sku_class,
                "profile": PROFILE_BY_CLASS[sku_class],
                "policy_version": f"{POLICY}:configured:{','.join(configured)}",
                "families": [
                    _selection_family(
                        sku,
                        family,
                        configured=configured,
                        excluded=excluded,
                        l2_failed=(sku, family) in failed_l2,
                        l3_failed=l3_fails,
                        index=index,
                    )
                    for index, family in enumerate(ALL_FAMILIES)
                ],
            }
        )
    return lines


def _write_selection(folder: Path, lines: list[dict[str, Any]], mode: str) -> None:
    if mode == "none":
        return
    if mode == "future":
        lines = [{**line, "schema": "pred-engine.seleccion/2"} for line in lines]
    out = [json.dumps(line) for line in lines]
    if mode == "bad_line":
        # Unreadable JSON, and a classical family whose model says ml: the contract refuses it.
        broken = json.loads(json.dumps(lines[0]))
        broken["sku_id"] = "FIL-9999"
        broken["families"][0]["modelo"] = "ml:lightgbm"
        out = [out[0], "{esto no es json", json.dumps(broken), *out[1:]]
    (folder / "seleccion.jsonl").write_text("".join(f"{x}\n" for x in out), encoding="utf-8")


_FIXTURES = Path(__file__).parent / "fixtures" / "motor"


def _classify(args: argparse.Namespace) -> int:
    import hashlib

    path = Path(args.csv)
    content = path.read_bytes()
    sha = hashlib.sha256(content).hexdigest()
    root = Path(args.data_root)
    if b"BOOM" in content:
        print("el motor se cayó", file=sys.stderr)
        return 1
    if b"SLOW" in content:
        time.sleep(60)
    conflict = b"CONFLICT" in content
    if b"BADHEADER" in content:
        label, code = "rejected", 3
    elif b"BADVALUE" in content:
        label, code = "failed", 3
    elif conflict and not args.confirm_overwrite:
        label, code = "needs_confirmation", 7
    elif conflict:
        label, code = "accepted_keep_both", 0
    else:
        label, code = "accepted", 0
    report = json.loads((_FIXTURES / f"ingesta.{label}.json").read_text())
    stem = path.stem + (f"-{sha[:8]}" if label == "accepted_keep_both" else "")
    report["ingest_id"] = sha
    report["source_file"] = {
        **report["source_file"],
        "name": path.name,
        "sha256": sha,
        "datos_sinteticos": args.datos_sinteticos,
    }
    report["deposit"]["raw_path"] = f"raw/{stem}{path.suffix}"
    if report.get("published"):
        report["published"]["parquet_path"] = f"processed/{stem}.parquet"
        (root / "processed").mkdir(parents=True, exist_ok=True)
        (root / "processed" / f"{stem}.parquet").write_bytes(b"")
        report["published"]["sha256"] = hashlib.sha256(b"").hexdigest()
    (root / "ingestas").mkdir(parents=True, exist_ok=True)
    (root / "ingestas" / f"{sha}.json").write_text(json.dumps(report), encoding="utf-8")
    return code


def main() -> int:
    if os.environ.get("FAKE_ENGINE_IGNORE_SIGTERM"):
        # Un motor que sobrevive al cierre de su supervisor (el worker lo detiene con SIGTERM).
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    parser = argparse.ArgumentParser()
    parser.add_argument("command")
    parser.add_argument("--ingest-id")
    parser.add_argument("--db-path")
    parser.add_argument("--csv")
    parser.add_argument("--confirm-overwrite", action="store_true")
    parser.add_argument("--parquet")
    provenance = parser.add_mutually_exclusive_group()
    provenance.add_argument(
        "--datos-sinteticos",
        dest="datos_sinteticos",
        action="store_const",
        const=True,
        default=None,
    )
    provenance.add_argument(
        "--datos-reales", dest="datos_sinteticos", action="store_const", const=False
    )
    parser.add_argument("--data-root", required=True)
    parser.add_argument("--run-id")
    parser.add_argument("--families", nargs="+", default=ALL_FAMILIES)
    parser.add_argument("--trials")
    parser.add_argument("--min-train")
    parser.add_argument("--horizon")
    parser.add_argument("--step")
    parser.add_argument("--seasonality")
    parser.add_argument("--metric")
    parser.add_argument("--seed")
    parser.add_argument("--workers")
    args = parser.parse_args()
    if args.command == "classify":
        return _classify(args)
    if args.command == "origen":
        if delay := float(os.environ.get("FAKE_ENGINE_ORIGIN_DELAY", "0")):
            time.sleep(delay)
        code = int(os.environ.get("FAKE_ENGINE_ORIGIN_EXIT", "0"))
        if "FAKE_ENGINE_ORIGIN_OUTPUT" in os.environ:
            print(os.environ["FAKE_ENGINE_ORIGIN_OUTPUT"])
        elif code == 3:
            print(
                json.dumps(
                    {
                        "code": "provenance.origin_conflict",
                        "detail": "origen incompatible del motor",
                    }
                )
            )
        else:
            origin = (
                json.loads(os.environ["FAKE_ENGINE_ORIGIN"])
                if "FAKE_ENGINE_ORIGIN" in os.environ
                else args.datos_sinteticos
            )
            print(json.dumps({"ingest_id": args.ingest_id, "datos_sinteticos": origin}))
        return code

    scenario = os.environ.get("FAKE_ENGINE_SCENARIO", "ok")
    skus = os.environ.get("FAKE_ENGINE_SKUS", "FIL-0001,FIL-0002,FIL-0003").split(",")
    if sku_class := os.environ.get("FAKE_ENGINE_SKU_CLASS"):
        CLASS_BY_SKU["FIL-0003"] = sku_class
    folder = Path(args.data_root) / "runs" / args.run_id
    folder.mkdir(parents=True, exist_ok=True)
    if scenario == "incompatible":
        # The real engine refuses to resume a run whose stored identity (input, settings or code
        # fingerprint) differs, before writing anything.
        print("error: run_id incompatible con la entrada o configuracion previa", file=sys.stderr)
        return 1
    if scenario == "no_foundation" and "foundation" in args.families:
        print(
            "error: el modelo fundacional requiere el extra 'foundation' (uv sync --frozen --extra "
            "dev --extra foundation); para correr sin Chronos-2 use --no-foundation",
            file=sys.stderr,
        )
        return 1
    stream = Stream(folder / "progreso.jsonl")
    if scenario == "future_schema_after_publication":
        # M3 records the run as published before the stream reveals its unsupported version.
        with sqlite3.connect(os.environ["PRED_DB_PATH"]) as conn:
            conn.execute(
                "UPDATE ejecuciones SET estado='completada' WHERE run_id=?", (args.run_id,)
            )
        stream.emit("run_started", schema="pred-engine.progreso/2", run_id=args.run_id, attempt=1)
        time.sleep(60)
        return 0
    attempt = (
        1 + sum(1 for line in stream.path.read_text().splitlines() if '"run_started"' in line)
        if stream.path.exists()
        else 1
    )
    schema = "pred-engine.progreso/2" if scenario == "future_schema" else "pred-engine.progreso/1"
    stream.emit(
        "run_started", schema=schema, run_id=args.run_id, attempt=attempt, workers=args.workers
    )

    if scenario in ("malformed_progress", "malformed_after_publication"):
        if scenario == "malformed_after_publication":
            with sqlite3.connect(os.environ["PRED_DB_PATH"]) as conn:
                conn.execute(
                    "UPDATE ejecuciones SET estado='completada' WHERE run_id=?", (args.run_id,)
                )
        stream.emit("unit_started", stage="L2")
        time.sleep(60)
        return 0

    # Before L2 the engine excludes a SKU that cannot run at all; at the close of L2 the
    # two-family rule excludes one with a single evaluable family.
    before_l2 = (
        {"FIL-0003": ("la serie termina antes de t*: sin reserva", NO_RESERVE)}
        if scenario == "excluded"
        else {}
    )
    runnable = [s for s in skus if s not in before_l2]
    delay = 0.3 if scenario == "slow_ok" else 0.0
    units = [
        (s, f)
        for s in runnable
        for f in args.families
        if not (scenario == "excluded_after_l2" and s == "FIL-0003" and f not in MATRIX["lumpy"])
    ]
    unit_rows: list[dict[str, Any]] = []

    stream.emit("stage_started", stage="L1")
    stream.emit("stage_finished", stage="L1", state="completed")
    stream.emit("stage_started", stage="L2")
    for sku, (cause, code) in before_l2.items():
        stream.emit("excluded", sku_id=sku, cause=cause, code=code)
    stream.emit(
        "planned",
        stage="L2",
        units=[{"sku_id": s, "family": f, "model": MODELS[f]} for s, f in units],
    )

    def run_unit(stage: str, sku: str, family: str, *, fail: bool = False) -> None:
        label = {"stage": stage, "sku_id": sku, "family": family, "model": MODELS[family]}
        started = _now()
        stream.emit("unit_started", **label, pid=os.getpid(), started_at=started)
        time.sleep(delay)
        state = "fallida" if fail else "completada"
        error = "AjusteModeloError: el modelo no converge" if fail else None
        finished = _now()
        row = {
            **label,
            "state": state,
            "pid": os.getpid(),
            "started_at": started,
            "finished_at": finished,
            "seconds": 1.5 if stage == "L2" else 0.5,
            "cpu_s": 1.0,
            "error": error,
            "code": "model.fit_failed" if fail else None,
        }
        stream.emit("unit_finished", **row)
        unit_rows.append(row)

    if scenario == "slow":
        first_sku, first_family = units[0]
        stream.emit("stage_started", stage="L2")
        label = {"stage": "L2", "sku_id": first_sku, "family": first_family}
        stream.emit(
            "unit_started",
            **label,
            model=MODELS[first_family],
            pid=os.getpid(),
            started_at=_now(),
        )
        time.sleep(60)
        return 0

    single = scenario == "excluded_after_l2"
    for index, (sku, family) in enumerate(units):
        if scenario == "crash" and index == 1:
            os._exit(3)
        run_unit(
            "L2",
            sku,
            family,
            fail=(scenario == "unit_fails" and (sku, family) == ("FIL-0002", "ml"))
            or (single and sku == "FIL-0003" and family != "foundation"),
        )
    after_l2 = {}
    if single:
        failed = ", ".join(
            f"{f} (model.fit_failed)" for s, f in units if s == "FIL-0003" and f != "foundation"
        )
        after_l2["FIL-0003"] = (
            f"menos de dos familias evaluables tras L2: evaluable foundation; fallidas {failed}",
            FEWER_THAN_TWO,
        )
    for sku, (cause, code) in after_l2.items():
        stream.emit("excluded", sku_id=sku, cause=cause, code=code)
    excluded = before_l2 | after_l2

    ok_units = [
        (u["sku_id"], u["family"])
        for u in unit_rows
        if u["state"] == "completada" and u["sku_id"] not in excluded
    ]
    stages = [{"id": "L1", "state": "completed"}, {"id": "L2", "state": "completed"}]
    if scenario == "stage_fails":
        stream.emit("stage_started", stage="L3")
        stream.emit("stage_finished", stage="L3", state="failed", message="ninguna unidad evaluó")
        stages.append({"id": "L3", "state": "failed", "message": "ninguna unidad evaluó"})
    else:
        stream.emit("stage_finished", stage="L2", state="completed")
        stream.emit("stage_started", stage="L3")
        stream.emit(
            "planned",
            stage="L3",
            units=[{"sku_id": s, "family": f, "model": MODELS[f]} for s, f in ok_units],
        )
        for sku, family in ok_units:
            run_unit("L3", sku, family)
        stream.emit("stage_finished", stage="L3", state="completed")
        stages.append({"id": "L3", "state": "completed"})
    if scenario == "slow_m3":
        labels = [{"sku_id": s, "family": f, "model": MODELS[f]} for s, f in ok_units]
        stream.emit("stage_started", stage="L4")
        stream.emit("planned", stage="L4", units=labels)
        for label in labels:
            if label["sku_id"] == ok_units[0][0]:
                stream.emit("unit_finished", stage="L4", **label, state="completada")
        time.sleep(60)
        return 0
    if scenario == "l4_fails":
        stream.emit("stage_started", stage="L4")
        stream.emit(
            "stage_finished",
            stage="L4",
            state="failed",
            message="evaluación M3 falló: timeout",
        )
        stages.append({"id": "L4", "state": "failed", "message": "evaluación M3 falló: timeout"})
    elif scenario in ("m3_ok", "m3_published_then_malformed"):
        stages.append({"id": "L4", "state": "completed"})
    else:
        stages.append({"id": "L4", "state": "blocked"})

    if scenario in ("publishes_before_exit", "m3_published_then_malformed"):
        with sqlite3.connect(os.environ["PRED_DB_PATH"]) as conn:
            conn.execute(
                "UPDATE ejecuciones SET estado=? WHERE run_id=?",
                (os.environ.get("FAKE_ENGINE_TERMINAL_STATE", "completada"), args.run_id),
            )
        if scenario == "publishes_before_exit":
            # El motor ya confirmo M3 y aun debe publicar los artefactos de la CLI.
            time.sleep(float(os.environ.get("FAKE_ENGINE_PUBLISH_EXIT_DELAY", "0.7")))

    unit_lines = [json.dumps(r) for r in unit_rows]
    if os.environ.get("FAKE_ENGINE_UNITS") == "bad_line":
        unit_lines.append(json.dumps({"stage": "L3", "state": "completada"}))
    (folder / "unidades.jsonl").write_text(
        "".join(f"{line}\n" for line in unit_lines), encoding="utf-8"
    )
    if scenario in ("excluded", "excluded_after_l2"):
        # Let the follower see exclusions before the final topology exists.
        time.sleep(0.3)
    (folder / "topologia.json").write_text(
        json.dumps(
            {
                "schema": "pred-engine.topologia/1",
                "metrics": [{"sku_id": sku, "sku_class": CLASS_BY_SKU[sku]} for sku in skus],
            }
        )
    )
    _write_selection(
        folder,
        _selection_lines(
            skus,
            args.families,
            excluded,
            unit_rows,
            l3_fails=scenario == "stage_fails",
        ),
        os.environ.get("FAKE_ENGINE_SELECTION", "ok"),
    )
    summary = {
        "complete": False,
        "blocked_stage": "L4",
        "stages": stages,
        "reserve": RESERVE,
        "exclusions": [
            {"sku_id": s, "cause": cause, "code": code} for s, (cause, code) in excluded.items()
        ],
        "failures": [
            {
                "stage": r["stage"],
                "sku_id": r["sku_id"],
                "family": r["family"],
                "error": r["error"],
                "code": r["code"],
            }
            for r in unit_rows
            if r["state"] == "fallida"
        ],
    }
    published = scenario in ("m3_ok", "m3_published_then_malformed")
    if published:
        summary.update(complete=True, blocked_stage=None, m3={"estado": "PUBLICADA"})
    corrida = {"schema": "pred-engine.corrida/1", "run_id": args.run_id, "summary": summary}
    if "FAKE_ENGINE_EVALUATION" in os.environ:
        corrida["evaluation"] = json.loads(os.environ["FAKE_ENGINE_EVALUATION"])
    shape = os.environ.get("FAKE_ENGINE_SUMMARY", "ok")
    if shape != "missing":
        text = json.dumps(corrida)
        (folder / "corrida.json").write_text(
            text[: len(text) // 2] if shape == "truncated" else text, encoding="utf-8"
        )
    if scenario == "malformed_before_run_finished":
        # Los archivos finales ya existen, pero el motor sigue vivo y aún no emite run_finished.
        stream.emit("unit_started", stage="L4")
        time.sleep(60)
        return 0
    failed = scenario in ("stage_fails", "l4_fails")
    failed_stage = "L3" if scenario == "stage_fails" else "L4" if scenario == "l4_fails" else None
    stream.emit(
        "run_finished",
        state="failed" if failed else "completed",
        exit_code=1 if failed else 0 if published else 7,
        failed_stage=failed_stage,
        blocked_stage=None if failed_stage == "L4" or published else "L4",
    )
    if scenario == "m3_published_then_malformed":
        stream.emit("unit_started", stage="L4")
    return 1 if failed else 0 if published else 7


if __name__ == "__main__":
    sys.exit(main())
