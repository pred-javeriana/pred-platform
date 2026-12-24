"""Superficie /datos: carga C1, topología C3 y degradación honesta en DAL."""

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from pred_platform.app.datos import PendingUpload, PendingUploads
from pred_platform.app.main import create_app
from pred_platform.config import Settings
from pred_platform.contract import models
from pred_platform.contract.errors import ArtifactMissing
from pred_platform.contract.loader import parse_as
from pred_platform.contract.resources import read_example
from pred_platform.data.fixtures import FixtureRepository

ACCEPTED = "b1831d4585b72d7c7bcb98ada7bae70e7b229449edf74a8a7a7f39e6552df56e"
REJECTED = "962673a533b53ce2229d5b3947e1f27df2135ef050ce86c835ac7d9dc1d26bb4"
_CSV = (
    "demo.csv",
    b"sku_id,timestamp,demand_qty,lead_time_days\nFIL-0001,2026-01-01,1,7\n",
    "text/csv",
)


class RecordingRepository(FixtureRepository):
    """Envuelve el fixture para afirmar qué se delegó, sin inventar datos."""

    def __init__(self, scenario: str = "normal") -> None:
        super().__init__(scenario)
        self.submit_calls: list[dict[str, object]] = []
        self.topology_calls: list[dict[str, object]] = []
        self.report_calls: list[str] = []

    def submit_ingest(self, file_name: str, content: bytes, *, confirm_overwrite: bool = False):
        self.submit_calls.append(
            {
                "file_name": file_name,
                "content": content,
                "confirm_overwrite": confirm_overwrite,
            }
        )
        return super().submit_ingest(file_name, content, confirm_overwrite=confirm_overwrite)

    def get_ingest_report(self, ingest_id: str):
        self.report_calls.append(ingest_id)
        return super().get_ingest_report(ingest_id)

    def get_topology_report(self, ingest_id: str, **kwargs: object):
        self.topology_calls.append({"ingest_id": ingest_id, **kwargs})
        return super().get_topology_report(ingest_id, **kwargs)  # type: ignore[arg-type]


def _client(tmp_path: Path, scenario: str = "normal") -> tuple[TestClient, RecordingRepository]:
    app = create_app(
        Settings(
            data_root=tmp_path,
            db_path=tmp_path / "pred.db",
            data_source="fixture",
            fixture_scenario=scenario,
        )
    )
    repo = RecordingRepository(scenario)
    app.state.repository = repo
    return TestClient(app), repo


def test_overview_failure_keeps_the_filtered_products(tmp_path: Path, monkeypatch) -> None:
    client, repo = _client(tmp_path)
    read = repo.get_topology_report

    def topology(ingest_id, **kwargs):
        if kwargs.get("size") == 500:
            raise ArtifactMissing("No se pudo leer el mapa completo")
        return read(ingest_id, **kwargs)

    monkeypatch.setattr(repo, "get_topology_report", topology)
    html = client.get(f"/corridas/nueva/datos?ingest_id={ACCEPTED}&q=FIL-0001&size=10").text
    assert "No se pudo leer el mapa completo" in html
    assert "Topología por SKU de la página filtrada" in html
    assert 'class="mono">FIL-0001</span>' in html
    assert 'id="filtros-topologia"' in html


def test_initial_render_replaces_placeholder_and_keeps_navigation(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    response = client.get("/datos")
    html = response.text
    assert response.status_code == 200
    assert "Cargar y validar" in html
    assert 'type="file"' in html
    assert "pred-topbar" in html and "pred-rail" in html
    assert "Aún no se han cargado datos." not in html
    assert "Cuando la carga esté conectada" not in html
    assert "Administración" not in html
    assert "Iniciar sesión" not in html
    assert "Datos de prueba" in html
    # Sin elegir ingesta, el paso ofrece archivos validados y la carga con sus columnas.
    assert 'id="titulo-elegir-datos">¿Qué datos usa este análisis?<' in html
    assert "Cargar un archivo nuevo" in html
    for column in ("sku_id", "timestamp", "demand_qty", "lead_time_days"):
        assert f'<span class="mono">{column}</span>' in html


def test_the_expected_columns_are_open_both_as_first_upload_and_as_another_file(
    tmp_path: Path,
) -> None:
    client, _ = _client(tmp_path)
    first = client.get("/datos").text
    another = client.get(f"/datos?ingest_id={ACCEPTED}#carga").text
    for html in (first, another):
        assert "<summary>Cargar un archivo nuevo</summary>" in html
    # Folded, the list left the right half of the upload card empty.
    for html in (first, another):
        assert re.search(r'<details [^>]*id="columnas-csv" open>', html)


@pytest.mark.parametrize("scenario", ["normal", "vacio", "errores"])
def test_the_visible_text_of_datos_has_no_developer_words(tmp_path: Path, scenario: str) -> None:
    client, repo = _client(tmp_path, scenario)
    ingest = repo.list_ingests().items[0].ingest_id if scenario != "vacio" else None
    for path in ("/corridas/nueva/datos", f"/corridas/nueva/datos?ingest_id={ingest}"):
        if ingest is None and "ingest_id" in path:
            continue
        html = client.get(path).text
        # The technical detail stays one click away, folded: it is not the visible text.
        shown = re.sub(r"<details.*?</details>", " ", html, flags=re.S)
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", shown))
        assert not re.search(r"ingesta|SHA-256", text, re.I), (scenario, path)


def test_the_file_identifier_is_in_a_folded_technical_detail(tmp_path: Path) -> None:
    client, repo = _client(tmp_path)
    ingest = repo.list_ingests().items[0].ingest_id
    html = client.get(f"/corridas/nueva/datos?ingest_id={ingest}").text
    found = re.search(
        r"<details[^>]*><summary>Detalle técnico</summary>.*?SHA-256.*?</details>", html, re.S
    )
    assert found is not None and str(ingest) in found.group(0)


def test_vacio_distinguishes_empty_history_from_missing_topology(tmp_path: Path) -> None:
    client, _ = _client(tmp_path, "vacio")
    html = client.get("/datos").text
    assert "Todavía no hay archivos cargados." in html
    assert 'id="titulo-elegir-datos">¿Qué datos usa este análisis?<' in html
    assert 'id="carga" open' in html
    assert "No hay SKU que coincidan" not in html
    assert "La caracterización todavía no está disponible." not in html
    # El historial no queda como subsección de «Cargar un archivo» en el esquema de títulos.
    headings = re.findall(r"<h([1-4])[^>]*>([^<]*)<", html)
    history = headings.index(("3", "Historial de archivos cargados"))
    assert headings[history - 1] == ("2", "Archivos ya cargados")


def test_accepted_upload_delegates_and_exposes_ingest_id(tmp_path: Path) -> None:
    client, repo = _client(tmp_path, "normal")
    response = client.post("/datos/cargar", files={"archivo": _CSV}, follow_redirects=False)
    assert response.status_code == 303
    location = response.headers["location"]
    assert ACCEPTED in location
    assert repo.submit_calls
    assert repo.submit_calls[0]["confirm_overwrite"] is False
    html = client.get(location).text
    assert "Datos válidos" in html
    assert "Filas validadas" in html
    assert ACCEPTED[:12] in html
    assert "Clases de demanda" in html
    # Siguiente elige el archivo para la corrida nueva y lleva a Ajustes.
    assert '<form method="post" action="/corridas/nueva/datos" class="pred-footnav__form">' in html
    assert f'<input type="hidden" name="ingest_id" value="{ACCEPTED}">' in html
    assert "Continuar a Ajustes" in html


def test_upload_with_exclusions_shows_dropped_products_and_diagnostico_list(
    tmp_path: Path,
) -> None:
    client, _ = _client(tmp_path, "normal")
    response = client.post("/datos/cargar", files={"archivo": _CSV}, follow_redirects=False)
    assert response.status_code == 303
    html = client.get(response.headers["location"]).text
    assert "1 producto quedó fuera: lanzado despues del corte" in html
    assert "Productos que quedaron fuera" in html
    assert "1368480" in html
    assert "lanzado despues del corte" in html


def test_upload_without_exclusions_shows_no_dropped_products_line(tmp_path: Path) -> None:
    client, repo = _client(tmp_path, "normal")
    orig_submit = repo.submit_ingest
    orig_get = repo.get_ingest_report

    def clean_report(report: models.IngestReport) -> models.IngestReport:
        return report.model_copy(update={"excluded_count": 0, "exclusions": []})

    repo.submit_ingest = lambda file_name, content, **kw: clean_report(  # type: ignore[assignment]
        orig_submit(file_name, content, **kw)
    )
    repo.get_ingest_report = lambda ingest_id: clean_report(orig_get(ingest_id))  # type: ignore[assignment]

    response = client.post("/datos/cargar", files={"archivo": _CSV}, follow_redirects=False)
    assert response.status_code == 303
    html = client.get(response.headers["location"]).text
    assert "quedó fuera" not in html
    assert "quedaron fuera" not in html
    assert "Productos que quedaron fuera" not in html
    assert "1368480" not in html


def test_rejected_history_shows_actionable_diagnosis_without_topology(tmp_path: Path) -> None:
    client, repo = _client(tmp_path, "normal")
    html = client.get(f"/datos?ingest_id={REJECTED}").text
    # A file that cannot run is not offered as the step's Siguiente.
    assert 'id="siguiente-motivo">Elija un archivo válido para continuar.' in html
    assert "El archivo necesita correcciones" in html
    assert "demand_qty" in html
    assert "Renombre la columna" in html
    assert "Corrige el archivo" in html or "Corrija el archivo" in html
    assert "Clases de demanda" not in html
    assert repo.topology_calls == []


def test_needs_confirmation_then_confirm_overwrite(tmp_path: Path) -> None:
    client, repo = _client(tmp_path, "errores")
    first = client.post("/datos/cargar", files={"archivo": _CSV}, follow_redirects=False)
    assert first.status_code == 303
    location = first.headers["location"]
    token = parse_qs(urlparse(location).query)["pendiente"][0]
    html = client.get(location).text
    assert "Se requiere confirmación" in html
    assert "Conservar los dos" in html
    assert "Confirmar carga" not in html
    assert "Cancelar" in html
    assert "Clases de demanda" not in html
    assert repo.submit_calls[0]["confirm_overwrite"] is False

    confirmed = client.post(
        "/datos/cargar",
        data={"pendiente": token, "confirm_overwrite": "true"},
        follow_redirects=False,
    )
    assert confirmed.status_code == 303
    assert repo.submit_calls[-1]["confirm_overwrite"] is True
    failed = client.get(confirmed.headers["location"]).text
    assert "No fue posible procesar el archivo" in failed
    assert "ingest.schema_barrier" in failed
    # El error sale en español con la fila y la columna, y con lo que hay que hacer (G6).
    assert "La fila 43 tiene un valor inválido en lead_time_days." in failed
    assert "Corríjalo en el archivo y vuelva a cargarlo." in failed
    assert "Clases de demanda" not in failed


def test_the_same_name_warning_says_that_both_files_are_kept(tmp_path: Path) -> None:
    client, _ = _client(tmp_path, "errores")
    first = client.post("/datos/cargar", files={"archivo": _CSV}, follow_redirects=False)
    html = client.get(first.headers["location"]).text

    assert (
        "Ya hay un archivo cargado con este nombre y otro contenido. Si confirma, se conservan "
        "los dos: el nuevo se guarda con otro nombre." in html
    )
    assert "sobrescrib" not in html.lower()
    button = re.search(r'<button class="([^"]*)"[^>]*>\s*Conservar los dos', html)
    assert button is not None and "danger" not in button.group(1)


def test_an_expired_confirmation_is_not_reported_as_a_missing_artifact(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    html = client.get("/corridas/nueva/datos?pendiente=desconocido").text

    assert "Se requiere confirmar de nuevo." in html
    assert "platform.confirmation_expired" in html
    assert "platform.artifact_missing" not in html


class PublishedRejected(FixtureRepository):
    """Un historial cuyo archivo rechazado también trae la fecha de su carga."""

    def list_ingests(self, **kwargs: Any):
        listing = super().list_ingests(**kwargs)
        stamp = datetime(2026, 11, 14, 18, 42, tzinfo=UTC)
        items = [item.model_copy(update={"published_at": stamp}) for item in listing.items]
        return listing.model_copy(update={"items": items})


def test_the_history_shows_no_publication_date_for_a_rejected_file(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    client.app.state.repository = PublishedRejected("normal")  # type: ignore[attr-defined]
    html = client.get("/datos", follow_redirects=True).text

    rows = {
        re.search(r">([\w.]+\.csv)</a>", row).group(1): row  # type: ignore[union-attr]
        for row in re.findall(r"<tr[^>]*>.*?</tr>", html, re.S)
        if ".csv</a>" in row
    }
    accepted, rejected = rows["demo_canonico.csv"], rows["ventas_2025.csv"]
    assert "<time" in accepted.rsplit("<td", 1)[1]
    assert "<time" not in rejected.rsplit("<td", 1)[1]
    assert "—" in rejected.rsplit("<td", 1)[1]


def test_cancel_drops_the_pending_upload_so_it_can_no_longer_be_confirmed(
    tmp_path: Path,
) -> None:
    client, repo = _client(tmp_path, "errores")
    first = client.post("/datos/cargar", files={"archivo": _CSV}, follow_redirects=False)
    token = parse_qs(urlparse(first.headers["location"]).query)["pendiente"][0]
    assert len(client.app.state.pending_uploads) == 1  # type: ignore[attr-defined]

    cancelled = client.post("/datos/cancelar", data={"pendiente": token}, follow_redirects=False)
    assert (cancelled.status_code, cancelled.headers["location"]) == (303, "/corridas/nueva/datos")
    assert len(client.app.state.pending_uploads) == 0  # type: ignore[attr-defined]

    late = client.post("/datos/cargar", data={"pendiente": token, "confirm_overwrite": "true"})
    assert "La confirmación expiró. Vuelva a cargar el archivo." in late.text
    assert [call["confirm_overwrite"] for call in repo.submit_calls] == [False]


def test_pending_uploads_are_bounded_in_number_and_time() -> None:
    now = [0.0]
    store = PendingUploads(ttl=3600, limit=5, clock=lambda: now[0])
    report = parse_as(models.IngestReport, read_example("ingest_report.accepted"))
    tokens = []
    for index in range(6):
        now[0] = float(index)
        tokens.append(store.put(PendingUpload(f"{index}.csv", b"x" * 10, report)))

    assert len(store) == 5 and store.report(tokens[0]) is None  # the oldest one went first
    held = store.pop(tokens[5])
    assert held is not None and (held.file_name, held.content) == ("5.csv", b"x" * 10)
    assert store.pop(tokens[5]) is None  # a confirmation is used once

    now[0] = 5 + 3601.0
    assert len(store) == 0 and store.report(tokens[1]) is None


def test_local_validation_errors_stay_on_the_form(tmp_path: Path) -> None:
    client, repo = _client(tmp_path)
    empty = client.post("/datos/cargar")
    assert empty.status_code == 200
    assert "Seleccione un archivo CSV." in empty.text
    assert repo.submit_calls == []

    txt = client.post(
        "/datos/cargar",
        files={"archivo": ("notas.txt", b"hola", "text/plain")},
    )
    assert "extensión .csv" in txt.text
    assert repo.submit_calls == []


def test_dal_submit_without_an_engine_is_unavailable_not_500(tmp_path: Path) -> None:
    settings = Settings(
        data_root=tmp_path,
        db_path=tmp_path / "pred.db",
        data_source="dal",
        engine_command=("/no/such/pred-engine",),
    )
    html = TestClient(create_app(settings)).post("/datos/cargar", files={"archivo": _CSV}).text
    assert "El motor no está disponible." in html
    assert "No se pudo lanzar el motor" in html
    assert "Error inesperado" not in html


def test_dal_missing_ingest_report_is_unavailable_not_500(tmp_path: Path) -> None:
    app = create_app(Settings(data_root=tmp_path, db_path=tmp_path / "pred.db", data_source="dal"))
    response = TestClient(app).get(f"/datos?ingest_id={ACCEPTED}")
    assert response.status_code == 200
    assert "No se encontró el resultado esperado." in response.text
    assert "Traceback" not in response.text


def test_topology_filters_are_delegated(tmp_path: Path) -> None:
    client, repo = _client(tmp_path, "normal")
    html = client.get(
        f"/datos?ingest_id={ACCEPTED}&sku_class=smooth&q=FIL-0001&sort=adi&descending=1&page=1"
    ).text
    assert repo.topology_calls
    filtered = [call for call in repo.topology_calls if call.get("q") == "FIL-0001"]
    assert len(filtered) == 1
    call = filtered[0]
    assert call["ingest_id"] == ACCEPTED
    assert call["sku_class"] == "smooth"
    assert call["q"] == "FIL-0001"
    assert call["sort"] == "adi"
    assert call["descending"] is True
    assert "FIL-0001" in html
    assert "Suave" in html
    assert 'role="img"' in html
    assert re.search(r"<title(?:\s[^>]*)?>[^<]+</title>", html)
    assert re.search(r"<desc(?:\s[^>]*)?>[^<]+</desc>", html)


def test_filter_miss_has_specific_empty_message(tmp_path: Path) -> None:
    client, _ = _client(tmp_path, "normal")
    html = client.get(f"/datos?ingest_id={ACCEPTED}&q=NO-EXISTE").text
    assert "No hay SKU que coincidan con los filtros seleccionados." in html
    assert 'id="titulo-carga"' not in html  # la carga está en un desplegable del paso


def test_vacio_accepted_upload_shows_topology_unavailable(tmp_path: Path) -> None:
    client, repo = _client(tmp_path, "vacio")
    response = client.post("/datos/cargar", files={"archivo": _CSV}, follow_redirects=True)
    html = response.text
    assert "Datos válidos" in html
    assert "La caracterización todavía no está disponible." in html
    assert "G1" in html
    assert "Continuar a Ejecución" not in html
    assert repo.topology_calls


def test_unavailable_topology_without_thresholds_hides_threshold_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, repo = _client(tmp_path)
    topology = parse_as(models.TopologyReport, read_example("topology_report.no_aceptada"))
    monkeypatch.setattr(repo, "get_topology_report", lambda *args, **kwargs: topology)
    response = client.get(f"/datos?ingest_id={ACCEPTED}")
    assert response.status_code == 200
    assert "Umbral ADI" not in response.text and "Umbral CV²" not in response.text
    assert "pred-chart__threshold" not in response.text


def test_invalid_sort_is_not_http_500(tmp_path: Path) -> None:
    client, _ = _client(tmp_path, "normal")
    response = client.get(f"/datos?ingest_id={ACCEPTED}&sort=price")
    assert response.status_code == 200
    assert "Traceback" not in response.text


@pytest.mark.parametrize("query", ["sort=price", "page=0", "size=x"])
def test_an_invalid_table_query_warns_and_still_lets_the_file_continue(
    tmp_path: Path, query: str
) -> None:
    client, _ = _client(tmp_path, "normal")
    clean = client.get(f"/corridas/nueva/datos?ingest_id={ACCEPTED}").text
    page = client.get(f"/corridas/nueva/datos?ingest_id={ACCEPTED}&{query}").text

    def next_step(html: str) -> str:
        found = re.search(
            r"<(?:a|button)[^>]*>(?:(?!</(?:a|button)>).)*Continuar a Ajustes", html, re.S
        )
        assert found is not None
        return found.group(0)

    assert "pred-alert--warning" in page and "pred-alert--warning" not in clean
    assert next_step(page) == next_step(clean)
    assert "disabled" not in next_step(page)
    assert "Sin fecha publicada" not in page


def test_router_does_not_import_dal_or_engine() -> None:
    source = Path("src/pred_platform/app/routers/data.py").read_text(encoding="utf-8")
    assert "pred_platform.dal" not in source
    assert "pred-engine" not in source
    assert "sqlite" not in source.lower()
    helpers = Path("src/pred_platform/app/datos.py").read_text(encoding="utf-8")
    assert "pred_platform.dal" not in helpers
