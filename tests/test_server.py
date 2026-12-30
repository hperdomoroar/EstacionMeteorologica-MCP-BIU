from __future__ import annotations

import asyncio
from datetime import datetime
from dataclasses import replace
from typing import Any

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from pydantic import ValidationError

import server


def measurement(
    id: int,
    temperature: float = 20,
    humidity: float = 50,
    timestamp: str | None = None,
    sensor_id: str = "SENSOR_001",
) -> dict[str, Any]:
    return {
        "id": id,
        "sensor_id": sensor_id,
        "temperatura": temperature,
        "humedad": humidity,
        "fecha_hora": timestamp or f"2026-12-19T05:{id % 60:02d}:00",
        "fecha_modificacion": None,
    }


def readings(*items: dict[str, Any]) -> list[server.Medicion]:
    return server._parse_mediciones(list(items), "SENSOR_001")


def run(coroutine: Any) -> Any:
    return asyncio.run(coroutine)


def test_medicion_validates_sensor_ranges_and_finite_values() -> None:
    valid = measurement(1)
    assert server.MEDICION_ADAPTER.validate_python(valid).sensor_id == "SENSOR_001"
    for invalid in (
        {**valid, "sensor_id": ""},
        {**valid, "sensor_id": "S" * 51},
        {**valid, "temperatura": 80.1},
        {**valid, "humedad": -0.1},
        {**valid, "temperatura": float("nan")},
        {**valid, "humedad": float("inf")},
        {**valid, "fecha_hora": "no-es-fecha"},
    ):
        with pytest.raises(ValidationError):
            server.MEDICION_ADAPTER.validate_python(invalid)


def test_settings_reject_https_backend_url(monkeypatch) -> None:
    monkeypatch.setenv("API_BASE_URL", "https://16.59.194.13")
    with pytest.raises(ValueError, match="URL HTTP"):
        server.Settings.from_environment()


def test_sensor_and_interval_validation() -> None:
    with pytest.raises(ToolError, match="sensor_id"):
        server._resolve_sensor_id("")
    with pytest.raises(ToolError, match="posterior"):
        server._validate_interval(
            datetime.fromisoformat("2026-12-20T00:00:00"),
            datetime.fromisoformat("2026-12-19T00:00:00"),
        )
    with pytest.raises(ToolError, match="zona horaria"):
        server._validate_interval(
            datetime.fromisoformat("2026-12-19T00:00:00"),
            datetime.fromisoformat("2026-12-20T00:00:00+00:00"),
        )


def test_latest_reading_uses_public_get_and_validates_payload(monkeypatch) -> None:
    requests: list[tuple[str, dict[str, Any]]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, dict(request.url.params)))
        return httpx.Response(200, json=measurement(31, 26.7, 54.2))

    original_client = httpx.AsyncClient
    monkeypatch.setattr(
        server,
        "_create_api_client",
        lambda: original_client(
            base_url="http://test", transport=httpx.MockTransport(handler)
        ),
    )
    result = run(server.obtener_ultima_lectura(sensor_id="SENSOR_001"))
    assert result["medicion"]["id"] == 31
    assert result["fecha"] == "2026-12-19T05:31:00"
    assert requests == [("GET", {"sensor_id": "SENSOR_001"})]


def test_history_tool_returns_measurements_and_query_metadata(monkeypatch) -> None:
    async def fake_page(sensor, limit, offset, start, end):
        assert (sensor, limit, offset) == ("SENSOR_001", 20, 5)
        return [server.MEDICION_ADAPTER.validate_python(measurement(2))]

    monkeypatch.setattr(server, "_fetch_history_page", fake_page)
    result = run(
        server.consultar_historial(
            "SENSOR_001", 20, 5, None, None
        )
    )
    assert result["cantidad_recuperada"] == 1
    assert result["consulta"]["desplazamiento"] == 5


def test_history_rejects_sensor_mismatch_and_invalid_json_model(monkeypatch) -> None:
    with pytest.raises(ToolError, match="sensor distinto"):
        server._parse_mediciones(
            [measurement(1, sensor_id="OTHER_SENSOR")], "SENSOR_001"
        )
    with pytest.raises(ToolError, match="no es una lista válida"):
        server._parse_mediciones({"unexpected": True}, "SENSOR_001")


def test_history_pages_beyond_two_hundred_records(monkeypatch) -> None:
    requested: list[tuple[int, int]] = []

    async def fake_page(sensor, limit, offset, start, end):
        requested.append((limit, offset))
        first = offset + 1
        last = min(offset + limit, 205)
        return [
            server.MEDICION_ADAPTER.validate_python(
                measurement(index, timestamp=f"2026-12-19T05:{index // 60:02d}:{index % 60:02d}")
            )
            for index in range(first, last + 1)
        ]

    monkeypatch.setattr(server, "_fetch_history_page", fake_page)
    result = run(
        server._fetch_paginated(
            "SENSOR_001", None, None, 205, require_complete=False
        )
    )
    assert len(result) == 205
    assert requested == [(200, 0), (5, 200)]


def test_repeated_pages_are_rejected(monkeypatch) -> None:
    repeated = [
        server.MEDICION_ADAPTER.validate_python(measurement(index))
        for index in range(200)
    ]

    async def fake_page(sensor, limit, offset, start, end):
        return repeated

    monkeypatch.setattr(server, "_fetch_history_page", fake_page)
    with pytest.raises(ToolError, match="repetida o inconsistente"):
        run(
            server._fetch_paginated(
                "SENSOR_001", None, None, 400, require_complete=False
            )
        )


def test_full_period_refuses_results_over_safety_limit(monkeypatch) -> None:
    monkeypatch.setattr(
        server, "SETTINGS", replace(server.SETTINGS, max_total_records=2)
    )
    pages = [
        [server.MEDICION_ADAPTER.validate_python(measurement(1)),
         server.MEDICION_ADAPTER.validate_python(measurement(2))],
        [server.MEDICION_ADAPTER.validate_python(measurement(3))],
    ]

    async def fake_page(sensor, limit, offset, start, end):
        return pages[0] if offset == 0 else pages[1]

    monkeypatch.setattr(server, "_fetch_history_page", fake_page)
    with pytest.raises(ToolError, match="supera MAX_TOTAL_RECORDS"):
        run(
            server._fetch_paginated(
                "SENSOR_001", None, None, 2, require_complete=True
            )
        )


def test_statistics_use_correct_min_max_mean_and_period() -> None:
    data = readings(
        measurement(2, 30, 80, "2026-12-19T05:02:00"),
        measurement(1, 10, 20, "2026-12-18T05:01:00"),
        measurement(3, 20, 50, "2026-12-20T05:03:00"),
    )
    result = server._stats(data)
    assert result["cantidad_registros"] == 3
    assert result["temperatura_celsius"] == {
        "minima": 10.0,
        "maxima": 30.0,
        "promedio": 20.0,
    }
    assert result["humedad_porcentaje"]["promedio"] == 50
    assert result["periodo_real"] == {
        "inicio": "2026-12-18T05:01:00",
        "fin": "2026-12-20T05:03:00",
    }


def test_empty_statistics_do_not_return_fake_zeroes() -> None:
    with pytest.raises(ToolError, match="No hay mediciones"):
        server._stats([])


def test_thresholds_count_each_measurement_once() -> None:
    data = readings(
        measurement(1, temperature=10, humidity=10),
        measurement(2, temperature=22, humidity=55),
    )
    result = server._threshold_results(data, 15, 30, 30, 80)
    assert result["cantidad_mediciones_fuera_rango"] == 1
    assert len(result["mediciones_fuera_rango"][0]["incumplimientos"]) == 2
    with pytest.raises(ToolError, match="mínimo de temperatura"):
        server._threshold_results(data, 31, 30, 30, 80)


def test_time_series_are_sorted_ascending() -> None:
    data = readings(
        measurement(2, timestamp="2026-12-20T05:02:00"),
        measurement(1, timestamp="2026-12-19T05:01:00"),
    )
    ordered = server._chronological(data)
    assert [item.id for item in ordered] == [1, 2]


def test_svg_chart_positions_points_by_elapsed_time() -> None:
    data = readings(
        measurement(3, timestamp="2026-12-19T05:04:00"),
        measurement(1, timestamp="2026-12-19T05:00:00"),
        measurement(2, timestamp="2026-12-19T05:01:00"),
    )

    chart = server._svg_chart(data, "temperatura", "Temperatura", "°C", "#c34b3c")

    assert 'points="72.0,134.0 268.0,134.0 856.0,134.0"' in chart


def test_svg_chart_displays_single_and_same_date_measurements() -> None:
    single = server._svg_chart(
        readings(measurement(1)),
        "temperatura",
        "Temperatura",
        "°C",
        "#c34b3c",
    )
    same_date = server._svg_chart(
        readings(
            measurement(1, temperature=20, timestamp="2026-12-19T05:00:00"),
            measurement(2, temperature=25, timestamp="2026-12-19T05:00:00"),
        ),
        "temperatura",
        "Temperatura",
        "°C",
        "#c34b3c",
    )

    assert '<circle cx="464.0" cy="134.0" r="4"' in single
    assert 'points="464.0,244.0 464.0,24.0"' in same_date
    assert same_date.count('<circle cx="464.0"') == 2


def test_report_html_is_self_contained_and_escapes_dynamic_values() -> None:
    data = readings(
        measurement(1, 26.7, 54.2, "2026-12-19T05:02:30"),
        measurement(2, 27.1, 56.0, "2026-12-19T05:03:30"),
    )
    stats = server._stats(data)
    thresholds = server._threshold_results(data, 15, 30, 30, 80)
    content = server._render_report(
        "<script>alert(1)</script>",
        data,
        {"desde": None, "hasta": None},
        stats,
        thresholds,
    )
    assert "<svg" in content
    assert "<polyline" in content
    assert "<script>alert(1)</script>" not in content
    assert "&lt;script&gt;" in content
    assert "No se detectaron mediciones" in content
    assert "Temperatura: 27.10 °C" in content
    assert "Humedad: 56.00 %" in content
    assert "Mínimo: 15.00 °C" in content
    assert "Máximo: 30.00 °C" in content
    assert "Mínimo: 30.00 %" in content
    assert "Máximo: 80.00 %" in content


def test_http_errors_and_invalid_json_are_explicit(monkeypatch) -> None:
    async def error_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"detail": "unavailable"})

    original_client = httpx.AsyncClient
    monkeypatch.setattr(
        server,
        "_create_api_client",
        lambda: original_client(
            base_url="http://test", transport=httpx.MockTransport(error_handler)
        ),
    )
    with pytest.raises(ToolError, match="HTTP 503"):
        run(server._get_json("/api/lecturas", {}))

    async def invalid_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not-json")

    monkeypatch.setattr(
        server,
        "_create_api_client",
        lambda: original_client(
            base_url="http://test", transport=httpx.MockTransport(invalid_handler)
        ),
    )
    with pytest.raises(ToolError, match="no es JSON válido"):
        run(server._get_json("/api/lecturas", {}))


def test_connection_errors_are_explicit(monkeypatch) -> None:
    async def connection_error(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    original_client = httpx.AsyncClient
    monkeypatch.setattr(
        server,
        "_create_api_client",
        lambda: original_client(
            base_url="http://test", transport=httpx.MockTransport(connection_error)
        ),
    )
    with pytest.raises(ToolError, match="No fue posible conectar"):
        run(server._get_json("/api/lecturas", {}))


def test_empty_history_page_is_explicitly_represented(monkeypatch) -> None:
    async def fake_page(sensor, limit, offset, start, end):
        return []

    monkeypatch.setattr(server, "_fetch_history_page", fake_page)
    result = run(
        server.consultar_historial(
            "SENSOR_001", 20, 0, None, None
        )
    )
    assert result["mediciones"] == []
    assert result["cantidad_recuperada"] == 0


def test_mcp_registers_exactly_six_tools_and_reusable_prompt() -> None:
    async def inspect_server() -> None:
        async with Client(server.mcp) as client:
            tools = await client.list_tools()
            prompts = await client.list_prompts()
        assert {tool.name for tool in tools} == {
            "obtener_ultima_lectura",
            "consultar_historial",
            "calcular_estadisticas",
            "detectar_umbrales",
            "obtener_series_temporales",
            "generar_reporte",
        }
        assert len(tools) == 6
        assert [prompt.name for prompt in prompts] == ["dashboard_sensor"]

    run(inspect_server())
