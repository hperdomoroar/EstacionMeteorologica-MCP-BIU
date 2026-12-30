from __future__ import annotations

import html
import os
import re
import statistics
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

import httpx
from dotenv import load_dotenv
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

load_dotenv(Path(__file__).with_name(".env"), override=False)


@dataclass(frozen=True)
class Settings:
    api_base_url: str
    default_sensor_id: str
    api_timeout: float
    mcp_host: str
    mcp_port: int
    max_total_records: int

    @classmethod
    def from_environment(cls) -> Settings:
        api_base_url = os.getenv("API_BASE_URL", "http://16.59.194.13").rstrip("/")
        parsed_url = urlsplit(api_base_url)
        if parsed_url.scheme != "http" or not parsed_url.netloc:
            raise ValueError("API_BASE_URL debe ser una URL HTTP válida.")

        try:
            api_timeout = float(os.getenv("API_TIMEOUT", "30"))
            mcp_port = int(os.getenv("MCP_PORT", "8000"))
            max_total_records = int(os.getenv("MAX_TOTAL_RECORDS", "5000"))
        except ValueError as exc:
            raise ValueError(
                "API_TIMEOUT, MCP_PORT y MAX_TOTAL_RECORDS deben ser numéricos."
            ) from exc

        if api_timeout <= 0:
            raise ValueError("API_TIMEOUT debe ser mayor que cero.")
        if not 1 <= mcp_port <= 65535:
            raise ValueError("MCP_PORT debe estar entre 1 y 65535.")
        if max_total_records < 1:
            raise ValueError("MAX_TOTAL_RECORDS debe ser al menos 1.")

        return cls(
            api_base_url=api_base_url,
            default_sensor_id=os.getenv("DEFAULT_SENSOR_ID", "SENSOR_001"),
            api_timeout=api_timeout,
            mcp_host=os.getenv("MCP_HOST", "127.0.0.1"),
            mcp_port=mcp_port,
            max_total_records=max_total_records,
        )


SETTINGS = Settings.from_environment()
PAGE_SIZE = 200


class Medicion(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    id: int
    sensor_id: str = Field(min_length=1, max_length=50)
    temperatura: float = Field(ge=-40, le=80)
    humedad: float = Field(ge=0, le=100)
    fecha_hora: datetime
    fecha_modificacion: datetime | None = None


MEDICION_ADAPTER = TypeAdapter(Medicion)
MEDICIONES_ADAPTER = TypeAdapter(list[Medicion])
LECTURA = {"readOnlyHint": True, "destructiveHint": False}

mcp = FastMCP(
    name="BIU - Estación Meteorológica",
    instructions=(
        "Consulta las herramientas antes de responder sobre mediciones y utiliza "
        "exclusivamente los datos recuperados. Informa las fechas de las "
        "mediciones y no presentes la última lectura disponible como una lectura "
        "en tiempo real. No inventes datos, sensores ni eventos meteorológicos. "
        "Utiliza las series temporales recuperadas para generar gráficas y la "
        "herramienta de reportes para generar informes visuales."
    ),
)


def _resolve_sensor_id(sensor_id: str | None) -> str:
    selected = sensor_id if sensor_id is not None else SETTINGS.default_sensor_id
    if not isinstance(selected, str) or not 1 <= len(selected) <= 50:
        raise ToolError("sensor_id debe tener entre 1 y 50 caracteres.")
    return selected


def _validate_interval(
    desde: datetime | None, hasta: datetime | None
) -> None:
    if desde is None or hasta is None:
        return
    desde_has_zone = desde.utcoffset() is not None
    hasta_has_zone = hasta.utcoffset() is not None
    if desde_has_zone != hasta_has_zone:
        raise ToolError(
            "desde y hasta deben incluir zona horaria ambos o ninguno; "
            "no se convierten fechas silenciosamente."
        )
    if desde > hasta:
        raise ToolError("desde no puede ser posterior a hasta.")


def _date_parameter(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _create_api_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=SETTINGS.api_base_url,
        timeout=SETTINGS.api_timeout,
    )


async def _get_json(path: str, params: dict[str, Any]) -> Any:
    try:
        async with _create_api_client() as client:
            response = await client.get(path, params=params)
    except httpx.TimeoutException as exc:
        raise ToolError("Se agotó el tiempo de espera al consultar el backend.") from exc
    except httpx.RequestError as exc:
        raise ToolError(f"No fue posible conectar con el backend: {exc}.") from exc

    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        if response.status_code == 404:
            raise ToolError("El backend no encontró mediciones para la consulta.") from exc
        raise ToolError(
            f"El backend respondió con el estado HTTP {response.status_code}."
        ) from exc

    try:
        return response.json()
    except ValueError as exc:
        raise ToolError("El backend devolvió una respuesta que no es JSON válido.") from exc


def _parse_medicion(payload: Any) -> Medicion:
    try:
        return MEDICION_ADAPTER.validate_python(payload)
    except ValidationError as exc:
        raise ToolError("La respuesta del backend no cumple el modelo Medicion.") from exc


def _parse_mediciones(payload: Any, sensor_id: str) -> list[Medicion]:
    try:
        readings = MEDICIONES_ADAPTER.validate_python(payload)
    except ValidationError as exc:
        raise ToolError(
            "La respuesta del backend no es una lista válida de mediciones."
        ) from exc
    for reading in readings:
        if reading.sensor_id != sensor_id:
            raise ToolError(
                "El backend devolvió una medición de un sensor distinto al solicitado."
            )
    return readings


def _measurement_dict(reading: Medicion) -> dict[str, Any]:
    return reading.model_dump(mode="json")


async def _fetch_history_page(
    sensor_id: str,
    limite: int,
    desplazamiento: int,
    desde: datetime | None,
    hasta: datetime | None,
) -> list[Medicion]:
    params: dict[str, Any] = {
        "sensor_id": sensor_id,
        "limite": limite,
        "desplazamiento": desplazamiento,
    }
    if desde is not None:
        params["desde"] = _date_parameter(desde)
    if hasta is not None:
        params["hasta"] = _date_parameter(hasta)
    payload = await _get_json("/api/lecturas", params)
    readings = _parse_mediciones(payload, sensor_id)
    if len(readings) > limite:
        raise ToolError("El backend devolvió más mediciones que el límite solicitado.")
    return readings


async def _fetch_paginated(
    sensor_id: str,
    desde: datetime | None,
    hasta: datetime | None,
    record_limit: int,
    require_complete: bool,
) -> list[Medicion]:
    readings: list[Medicion] = []
    seen_ids: set[int] = set()
    seen_pages: set[tuple[int, ...]] = set()
    offset = 0

    while len(readings) < record_limit:
        request_limit = min(PAGE_SIZE, record_limit - len(readings))
        page = await _fetch_history_page(
            sensor_id, request_limit, offset, desde, hasta
        )
        if not page:
            return readings

        page_ids = tuple(reading.id for reading in page)
        if len(set(page_ids)) != len(page_ids):
            raise ToolError("El backend repitió mediciones dentro de una página.")
        if page_ids in seen_pages or seen_ids.intersection(page_ids):
            raise ToolError(
                "La paginación del backend devolvió una página repetida o inconsistente."
            )
        seen_pages.add(page_ids)
        seen_ids.update(page_ids)
        readings.extend(page)

        if len(page) < request_limit:
            return readings
        offset += len(page)

    if require_complete:
        extra = await _fetch_history_page(sensor_id, 1, offset, desde, hasta)
        if extra:
            raise ToolError(
                "El período supera MAX_TOTAL_RECORDS; se rechaza el análisis "
                "para no presentar resultados parciales como completos."
            )
    return readings


def _ensure_compatible_timestamps(readings: list[Medicion]) -> None:
    awareness = {reading.fecha_hora.utcoffset() is not None for reading in readings}
    if len(awareness) > 1:
        raise ToolError(
            "El backend devolvió fechas con zonas horarias inconsistentes; "
            "no se ordenarán mediante conversiones implícitas."
        )


def _chronological(readings: list[Medicion]) -> list[Medicion]:
    _ensure_compatible_timestamps(readings)
    return sorted(readings, key=lambda reading: (reading.fecha_hora, reading.id))


def _period_dict(readings: list[Medicion]) -> dict[str, str] | None:
    if not readings:
        return None
    ordered = _chronological(readings)
    return {
        "inicio": ordered[0].fecha_hora.isoformat(),
        "fin": ordered[-1].fecha_hora.isoformat(),
    }


def _stats(readings: list[Medicion]) -> dict[str, Any]:
    if not readings:
        raise ToolError("No hay mediciones para calcular estadísticas.")
    temperatures = [reading.temperatura for reading in readings]
    humidities = [reading.humedad for reading in readings]
    return {
        "cantidad_registros": len(readings),
        "temperatura_celsius": {
            "minima": min(temperatures),
            "maxima": max(temperatures),
            "promedio": statistics.fmean(temperatures),
        },
        "humedad_porcentaje": {
            "minima": min(humidities),
            "maxima": max(humidities),
            "promedio": statistics.fmean(humidities),
        },
        "periodo_real": _period_dict(readings),
    }


async def _analysis_readings(
    sensor_id: str,
    desde: datetime | None,
    hasta: datetime | None,
    cantidad: int | None = None,
) -> tuple[list[Medicion], str]:
    _validate_interval(desde, hasta)
    if cantidad is not None:
        if not 1 <= cantidad <= SETTINGS.max_total_records:
            raise ToolError(
                "cantidad debe estar entre 1 y MAX_TOTAL_RECORDS "
                f"({SETTINGS.max_total_records})."
            )
        readings = await _fetch_paginated(
            sensor_id, desde, hasta, cantidad, require_complete=False
        )
        readings = _chronological(readings)[-cantidad:]
        return readings, f"últimas_{cantidad}_mediciones"

    readings = await _fetch_paginated(
        sensor_id,
        desde,
        hasta,
        SETTINGS.max_total_records,
        require_complete=True,
    )
    return _chronological(readings), "periodo_completo"


def _threshold_results(
    readings: list[Medicion],
    temperatura_minima: float,
    temperatura_maxima: float,
    humedad_minima: float,
    humedad_maxima: float,
) -> dict[str, Any]:
    if temperatura_minima > temperatura_maxima:
        raise ToolError("El umbral mínimo de temperatura supera al máximo.")
    if humedad_minima > humedad_maxima:
        raise ToolError("El umbral mínimo de humedad supera al máximo.")

    results: list[dict[str, Any]] = []
    for reading in _chronological(readings):
        violations: list[dict[str, Any]] = []
        if reading.temperatura < temperatura_minima:
            violations.append(
                {
                    "tipo": "temperatura_baja",
                    "valor_observado": reading.temperatura,
                    "umbral": temperatura_minima,
                    "unidad": "°C",
                }
            )
        if reading.temperatura > temperatura_maxima:
            violations.append(
                {
                    "tipo": "temperatura_alta",
                    "valor_observado": reading.temperatura,
                    "umbral": temperatura_maxima,
                    "unidad": "°C",
                }
            )
        if reading.humedad < humedad_minima:
            violations.append(
                {
                    "tipo": "humedad_baja",
                    "valor_observado": reading.humedad,
                    "umbral": humedad_minima,
                    "unidad": "%",
                }
            )
        if reading.humedad > humedad_maxima:
            violations.append(
                {
                    "tipo": "humedad_alta",
                    "valor_observado": reading.humedad,
                    "umbral": humedad_maxima,
                    "unidad": "%",
                }
            )
        if violations:
            results.append(
                {
                    "sensor_id": reading.sensor_id,
                    "fecha": reading.fecha_hora.isoformat(),
                    "medicion_id": reading.id,
                    "incumplimientos": violations,
                }
            )

    return {
        "umbrales": {
            "temperatura_celsius": {
                "minimo": temperatura_minima,
                "maximo": temperatura_maxima,
            },
            "humedad_porcentaje": {
                "minimo": humedad_minima,
                "maximo": humedad_maxima,
            },
            "nota": (
                "Referencias operativas configurables para el laboratorio; "
                "no son alertas meteorológicas oficiales."
            ),
        },
        "cantidad_registros_analizados": len(readings),
        "cantidad_mediciones_fuera_rango": len(results),
        "mediciones_fuera_rango": results,
    }


def _svg_chart(
    readings: list[Medicion], field: str, label: str, unit: str, color: str
) -> str:
    ordered = _chronological(readings)
    values = [float(getattr(reading, field)) for reading in ordered]
    width, height = 880, 300
    left, right, top, bottom = 72, 24, 24, 56
    plot_width = width - left - right
    plot_height = height - top - bottom
    minimum, maximum = min(values), max(values)
    span = maximum - minimum
    first_date = ordered[0].fecha_hora
    elapsed_span = (ordered[-1].fecha_hora - first_date).total_seconds()

    def y_position(value: float) -> float:
        ratio = (value - minimum) / span if span else 0.5
        return top + plot_height * (1 - ratio)

    points: list[str] = []
    markers: list[str] = []
    for reading, value in zip(ordered, values):
        elapsed = (reading.fecha_hora - first_date).total_seconds()
        x = (
            left + plot_width * elapsed / elapsed_span
            if elapsed_span
            else left + plot_width / 2
        )
        y = y_position(value)
        points.append(f"{x:.1f},{y:.1f}")
        markers.append(
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4" fill="{color}"/>'
        )

    grid: list[str] = []
    for index in range(5):
        value = maximum - (span * index / 4 if span else 0)
        y = top + plot_height * index / 4
        grid.append(
            f'<line x1="{left}" y1="{y:.1f}" x2="{width-right}" '
            f'y2="{y:.1f}" class="grid"/>'
            f'<text x="{left-10}" y="{y+4:.1f}" text-anchor="end">'
            f"{value:.1f}</text>"
        )

    first_date_label = html.escape(first_date.isoformat(sep=" "))
    last_date = html.escape(ordered[-1].fecha_hora.isoformat(sep=" "))
    polyline_points = " ".join(points)
    return (
        f'<figure class="chart"><figcaption>{html.escape(label)} ({unit})'
        f"</figcaption><svg viewBox=\"0 0 {width} {height}\" role=\"img\" "
        f'aria-label="{html.escape(label)} en el período">'
        + "".join(grid)
        + f'<polyline points="{polyline_points}" fill="none" '
        f'stroke="{color}" stroke-width="3" stroke-linejoin="round" '
        f'stroke-linecap="round"/>'
        + "".join(markers)
        + f'<text x="{left}" y="{height-18}">{first_date_label}</text>'
        f'<text x="{width-right}" y="{height-18}" text-anchor="end">'
        f"{last_date}</text></svg></figure>"
    )


def _render_report(
    sensor_id: str,
    readings: list[Medicion],
    requested_period: dict[str, str | None],
    stats: dict[str, Any],
    thresholds: dict[str, Any],
) -> str:
    ordered = _chronological(readings)
    last_reading = ordered[-1]
    rows = "".join(
        "<tr>"
        f"<td>{html.escape(reading.fecha_hora.isoformat(sep=' '))}</td>"
        f"<td>{reading.temperatura:.2f}</td>"
        f"<td>{reading.humedad:.2f}</td>"
        f"<td>{reading.id}</td>"
        "</tr>"
        for reading in ordered
    )
    violation_rows = "".join(
        "<li>"
        f"{html.escape(item['fecha'])} — medición {item['medicion_id']}: "
        + "; ".join(
            f"{html.escape(event['tipo'])} "
            f"({event['valor_observado']} {html.escape(event['unidad'])})"
            for event in item["incumplimientos"]
        )
        + "</li>"
        for item in thresholds["mediciones_fuera_rango"]
    ) or "<li>No se detectaron mediciones fuera de los umbrales.</li>"

    temperature = stats["temperatura_celsius"]
    humidity = stats["humedad_porcentaje"]
    actual_period = stats["periodo_real"]
    bounds = thresholds["umbrales"]
    temperature_bounds = bounds["temperatura_celsius"]
    humidity_bounds = bounds["humedad_porcentaje"]
    return f"""<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Reporte meteorológico — {html.escape(sensor_id)}</title>
<style>
:root {{ color-scheme: light; font-family: system-ui, -apple-system, sans-serif;
  color: #18304b; background: #f2f6fa; }}
body {{ margin: 0; padding: clamp(1rem, 4vw, 3rem); }}
main {{ max-width: 1100px; margin: auto; }}
header, section {{ background: #fff; border: 1px solid #dce5ee;
  border-radius: 14px; padding: clamp(1rem, 3vw, 2rem); margin-bottom: 1rem; }}
h1, h2 {{ margin-top: 0; color: #123d63; }}
.muted {{ color: #536b82; }}
.cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 1rem; }}
.metric {{ background: #f4f8fb; border-radius: 10px; padding: 1rem; }}
.chart {{ margin: 1rem 0 0; }}
svg {{ display: block; width: 100%; height: auto; overflow: visible;
  font: 12px system-ui, sans-serif; fill: #536b82; }}
.grid {{ stroke: #dce5ee; stroke-width: 1; }}
table {{ width: 100%; border-collapse: collapse; display: block; overflow-x: auto; }}
th, td {{ text-align: left; padding: .65rem; border-bottom: 1px solid #e4ebf1;
  white-space: nowrap; }}
th {{ color: #123d63; background: #f4f8fb; }}
@media (max-width: 560px) {{ body {{ padding: .75rem; }} }}
</style>
</head>
<body><main>
<header>
<p class="muted">Estación Meteorológica BIU · Reporte basado en mediciones recuperadas</p>
<h1>Reporte meteorológico</h1>
<p><strong>Sensor:</strong> {html.escape(sensor_id)}</p>
<p><strong>Período solicitado:</strong>
{html.escape(str(requested_period["desde"] or "sin límite inferior"))} — 
{html.escape(str(requested_period["hasta"] or "sin límite superior"))}</p>
<p><strong>Período real:</strong> {html.escape(actual_period["inicio"])} — 
{html.escape(actual_period["fin"])}</p>
<p><strong>Registros:</strong> {len(ordered)} ·
<strong>Última medición del conjunto:</strong>
{html.escape(last_reading.fecha_hora.isoformat(sep=" "))}</p>
</header>
<section><h2>Estadísticas descriptivas</h2><div class="cards">
<div class="metric"><strong>Temperatura</strong><br>
Mín. {temperature["minima"]:.2f} °C · Máx. {temperature["maxima"]:.2f} °C ·
Prom. {temperature["promedio"]:.2f} °C</div>
<div class="metric"><strong>Humedad relativa</strong><br>
Mín. {humidity["minima"]:.2f} % · Máx. {humidity["maxima"]:.2f} % ·
Prom. {humidity["promedio"]:.2f} %</div>
<div class="metric"><strong>Última medición del conjunto</strong><br>
Temperatura: {last_reading.temperatura:.2f} °C ·
Humedad: {last_reading.humedad:.2f} %</div>
</div></section>
<section><h2>Umbrales utilizados</h2><div class="cards">
<div class="metric"><strong>Temperatura</strong><br>
Mínimo: {temperature_bounds["minimo"]:.2f} °C ·
Máximo: {temperature_bounds["maximo"]:.2f} °C</div>
<div class="metric"><strong>Humedad relativa</strong><br>
Mínimo: {humidity_bounds["minimo"]:.2f} % ·
Máximo: {humidity_bounds["maximo"]:.2f} %</div>
</div></section>
<section><h2>Eventos fuera de umbral</h2>
<p>Mediciones fuera de rango: {thresholds["cantidad_mediciones_fuera_rango"]}</p>
<ul>{violation_rows}</ul></section>
<section><h2>Temperatura</h2>
{_svg_chart(ordered, "temperatura", "Temperatura", "°C", "#c34b3c")}
</section>
<section><h2>Humedad relativa</h2>
{_svg_chart(ordered, "humedad", "Humedad relativa", "%", "#197d9c")}
</section>
<section><h2>Mediciones</h2><table>
<thead><tr><th>Fecha y hora</th><th>Temperatura (°C)</th>
<th>Humedad (%)</th><th>ID</th></tr></thead>
<tbody>{rows}</tbody></table></section>
<p class="muted">Las fechas se conservan como las entrega el backend; no se
asume una zona horaria no indicada. La última medición no implica tiempo real.</p>
</main></body></html>"""


@mcp.tool(annotations=LECTURA)
async def obtener_ultima_lectura(
    sensor_id: Annotated[str, Field(min_length=1, max_length=50)] = (
        SETTINGS.default_sensor_id
    ),
) -> dict[str, Any]:
    """Obtiene la última lectura disponible; puede ser histórica, no en tiempo real."""
    selected_sensor = _resolve_sensor_id(sensor_id)
    payload = await _get_json(
        "/api/lecturas/ultima", {"sensor_id": selected_sensor}
    )
    reading = _parse_medicion(payload)
    if reading.sensor_id != selected_sensor:
        raise ToolError("El backend devolvió una medición de otro sensor.")
    return {
        "medicion": _measurement_dict(reading),
        "sensor_id": selected_sensor,
        "fecha": reading.fecha_hora.isoformat(),
        "unidades": {"temperatura": "°C", "humedad": "%"},
        "nota": "Es la última lectura disponible y puede ser histórica.",
    }


@mcp.tool(annotations=LECTURA)
async def consultar_historial(
    sensor_id: Annotated[str, Field(min_length=1, max_length=50)] = (
        SETTINGS.default_sensor_id
    ),
    limite: Annotated[int, Field(ge=1, le=PAGE_SIZE)] = 20,
    desplazamiento: Annotated[int, Field(ge=0)] = 0,
    desde: datetime | None = None,
    hasta: datetime | None = None,
) -> dict[str, Any]:
    """Consulta una página del historial real de temperatura y humedad."""
    selected_sensor = _resolve_sensor_id(sensor_id)
    _validate_interval(desde, hasta)
    readings = await _fetch_history_page(
        selected_sensor, limite, desplazamiento, desde, hasta
    )
    return {
        "sensor_id": selected_sensor,
        "mediciones": [_measurement_dict(reading) for reading in readings],
        "cantidad_recuperada": len(readings),
        "consulta": {
            "desde": _date_parameter(desde),
            "hasta": _date_parameter(hasta),
            "limite": limite,
            "desplazamiento": desplazamiento,
            "orden_observado": "descendente por fecha",
        },
    }


@mcp.tool(annotations=LECTURA)
async def calcular_estadisticas(
    sensor_id: Annotated[str, Field(min_length=1, max_length=50)] = (
        SETTINGS.default_sensor_id
    ),
    desde: datetime | None = None,
    hasta: datetime | None = None,
    cantidad: Annotated[int | None, Field(ge=1)] = None,
) -> dict[str, Any]:
    """Calcula estadísticas de las últimas N mediciones o del período completo."""
    selected_sensor = _resolve_sensor_id(sensor_id)
    readings, scope = await _analysis_readings(
        selected_sensor, desde, hasta, cantidad
    )
    if not readings:
        raise ToolError("No se encontraron mediciones en el período solicitado.")
    return {
        "sensor_id": selected_sensor,
        "alcance": scope,
        "periodo_solicitado": {
            "desde": _date_parameter(desde),
            "hasta": _date_parameter(hasta),
        },
        "estadisticas": _stats(readings),
    }


@mcp.tool(annotations=LECTURA)
async def detectar_umbrales(
    sensor_id: Annotated[str, Field(min_length=1, max_length=50)] = (
        SETTINGS.default_sensor_id
    ),
    desde: datetime | None = None,
    hasta: datetime | None = None,
    temperatura_minima: Annotated[
        float, Field(ge=-40, le=80, allow_inf_nan=False)
    ] = 15,
    temperatura_maxima: Annotated[
        float, Field(ge=-40, le=80, allow_inf_nan=False)
    ] = 30,
    humedad_minima: Annotated[
        float, Field(ge=0, le=100, allow_inf_nan=False)
    ] = 30,
    humedad_maxima: Annotated[
        float, Field(ge=0, le=100, allow_inf_nan=False)
    ] = 80,
) -> dict[str, Any]:
    """Detecta mediciones que incumplen umbrales operativos configurables."""
    selected_sensor = _resolve_sensor_id(sensor_id)
    readings, scope = await _analysis_readings(selected_sensor, desde, hasta)
    if not readings:
        raise ToolError("No se encontraron mediciones para analizar umbrales.")
    result = _threshold_results(
        readings,
        temperatura_minima,
        temperatura_maxima,
        humedad_minima,
        humedad_maxima,
    )
    return {
        "sensor_id": selected_sensor,
        "alcance": scope,
        "periodo_solicitado": {
            "desde": _date_parameter(desde),
            "hasta": _date_parameter(hasta),
        },
        **result,
    }


@mcp.tool(annotations=LECTURA)
async def obtener_series_temporales(
    sensor_id: Annotated[str, Field(min_length=1, max_length=50)] = (
        SETTINGS.default_sensor_id
    ),
    desde: datetime | None = None,
    hasta: datetime | None = None,
) -> dict[str, Any]:
    """Retorna las mediciones reales ordenadas cronológicamente para graficar."""
    selected_sensor = _resolve_sensor_id(sensor_id)
    readings, scope = await _analysis_readings(selected_sensor, desde, hasta)
    ordered = _chronological(readings)
    period = _period_dict(ordered)
    return {
        "sensor_id": selected_sensor,
        "fechas": [reading.fecha_hora.isoformat() for reading in ordered],
        "temperaturas": [reading.temperatura for reading in ordered],
        "humedades": [reading.humedad for reading in ordered],
        "unidades": {"temperatura": "°C", "humedad": "%"},
        "cantidad_registros": len(ordered),
        "periodo_solicitado": {
            "desde": _date_parameter(desde),
            "hasta": _date_parameter(hasta),
        },
        "periodo_real": period,
        "alcance": scope,
        "nota": "No se interpolan mediciones faltantes.",
    }


@mcp.tool(annotations=LECTURA)
async def generar_reporte(
    sensor_id: Annotated[str, Field(min_length=1, max_length=50)] = (
        SETTINGS.default_sensor_id
    ),
    desde: datetime | None = None,
    hasta: datetime | None = None,
    temperatura_minima: Annotated[
        float, Field(ge=-40, le=80, allow_inf_nan=False)
    ] = 15,
    temperatura_maxima: Annotated[
        float, Field(ge=-40, le=80, allow_inf_nan=False)
    ] = 30,
    humedad_minima: Annotated[
        float, Field(ge=0, le=100, allow_inf_nan=False)
    ] = 30,
    humedad_maxima: Annotated[
        float, Field(ge=0, le=100, allow_inf_nan=False)
    ] = 80,
) -> dict[str, Any]:
    """Genera un reporte HTML/SVG con estadísticas y datos reales del backend."""
    selected_sensor = _resolve_sensor_id(sensor_id)
    readings, scope = await _analysis_readings(selected_sensor, desde, hasta)
    if not readings:
        raise ToolError("No se puede generar un reporte sin mediciones.")

    stats = _stats(readings)
    thresholds = _threshold_results(
        readings,
        temperatura_minima,
        temperatura_maxima,
        humedad_minima,
        humedad_maxima,
    )
    requested_period = {
        "desde": _date_parameter(desde),
        "hasta": _date_parameter(hasta),
    }
    content = _render_report(
        selected_sensor, readings, requested_period, stats, thresholds
    )
    safe_sensor = re.sub(r"[^A-Za-z0-9_-]", "_", selected_sensor)
    summary = {
        "sensor_id": selected_sensor,
        "alcance": scope,
        "periodo_solicitado": requested_period,
        "periodo_real": stats["periodo_real"],
        "cantidad_registros": len(readings),
        "ultima_medicion_del_conjunto": _measurement_dict(
            _chronological(readings)[-1]
        ),
        "estadisticas": stats,
        "cantidad_mediciones_fuera_rango": thresholds[
            "cantidad_mediciones_fuera_rango"
        ],
    }
    return {
        "nombre_sugerido": f"reporte_{safe_sensor}.html",
        "contenido_html": content,
        "resumen": summary,
        "nota": "El contenido se retorna al cliente; no se guardó ni descargó un archivo.",
    }


@mcp.prompt
def dashboard_sensor(
    sensor_id: str = SETTINGS.default_sensor_id,
    desde: str | None = None,
    hasta: str | None = None,
) -> str:
    """Instrucciones reutilizables para crear un informe visual de un sensor."""
    return (
        f"Elabora un informe meteorológico visual para el sensor {sensor_id}. "
        f"Período solicitado: desde={desde or 'sin límite inferior'}, "
        f"hasta={hasta or 'sin límite superior'}. Consulta primero los datos "
        "reales con calcular_estadisticas, detectar_umbrales y "
        "obtener_series_temporales; luego utiliza generar_reporte para producir "
        "el informe HTML. Informa las fechas tal como las devuelve el backend, "
        "no interpretes fechas sin zona horaria, no presentes la última lectura "
        "como tiempo real y no inventes datos ni mediciones faltantes."
    )


if __name__ == "__main__":
    mcp.run(
        transport="streamable-http",
        host=SETTINGS.mcp_host,
        port=SETTINGS.mcp_port,
        path="/mcp",
    )
