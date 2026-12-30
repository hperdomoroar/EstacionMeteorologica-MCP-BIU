# BIU — Servidor MCP de la Estación Meteorológica

Servidor MCP local para consultar y analizar mediciones reales de temperatura y
humedad de la estación meteorológica BIU. El servidor obtiene los datos del
backend FastAPI mediante sus endpoints REST públicos de solo lectura; no se
conecta directamente a MySQL ni genera mediciones ficticias.

La implementación es propia y está adaptada al contrato REST existente. El
ejemplo presentado por el profesor se reconoce como referencia conceptual.

## Arquitectura

```text
Cliente MCP ── Streamable HTTP (/mcp) ── server.py ── HTTP GET ── Backend FastAPI
```

`server.py` concentra el servidor FastMCP, la validación Pydantic, el cliente
HTTPX asíncrono, los análisis con la biblioteca estándar y la generación del
reporte HTML. No se modifican el backend, el frontend, el firmware ni AWS.

## Tecnologías y estructura

- Python 3.12
- FastMCP, HTTPX asíncrono, Pydantic y python-dotenv
- Pytest para las pruebas automatizadas

```text
.
├── server.py
├── requirements.txt
├── requirements-dev.txt
├── .env.example
├── .gitignore
├── README.md
└── tests/
    └── test_server.py
```

## Preparación e instalación

Desde la raíz de este repositorio:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
cp .env.example .env
```

`requirements.txt` y `requirements-dev.txt` fijan versiones exactas de las
dependencias directas. `.env` es local y está excluido de Git.

## Configuración

```env
API_BASE_URL=http://16.59.194.13
DEFAULT_SENSOR_ID=SENSOR_001
API_TIMEOUT=30
MCP_HOST=127.0.0.1
MCP_PORT=8000
MAX_TOTAL_RECORDS=5000
```

`MAX_TOTAL_RECORDS` limita las consultas completas y evita análisis
silenciosamente parciales. Si existen más registros que el límite, el servidor
rechaza el análisis completo con un error explícito. Las llamadas individuales
al historial aceptan como máximo 200 registros, según el backend.

## Ejecución y pruebas

```bash
python server.py
```

El servidor usa el transporte Streamable HTTP de FastMCP en
`http://127.0.0.1:8000/mcp`. Para inspeccionarlo y probar sus herramientas,
conéctese con un cliente compatible con FastMCP/MCP configurado para esa URL.

Ejecute las pruebas locales con:

```bash
pytest -q
```

Las pruebas simulan HTTP únicamente dentro de la suite; no necesitan el backend
remoto.

## Herramientas y prompt MCP

El servidor registra exactamente estas seis herramientas:

1. `obtener_ultima_lectura`: última lectura disponible; no implica tiempo real.
2. `consultar_historial`: historial con sensor, intervalo, límite y
   desplazamiento.
3. `calcular_estadisticas`: mínimos, máximos, promedios y período real, sobre
   las últimas N mediciones o el período completo.
4. `detectar_umbrales`: lecturas fuera de los umbrales operativos configurados.
5. `obtener_series_temporales`: series de temperatura y humedad ordenadas
   cronológicamente para elaborar gráficas.
6. `generar_reporte`: reporte HTML autocontenido con tablas y gráficas SVG
   integradas. Retorna contenido; no guarda ni descarga un archivo.

También se registra el prompt reutilizable `dashboard_sensor`, que orienta al
cliente a consultar estadísticas, umbrales, series y reportes.

Ejemplos de consultas en lenguaje natural:

- «¿Cuál es la última lectura disponible de SENSOR_001 y cuándo se tomó?»
- «Consulta las últimas 50 lecturas de SENSOR_001.»
- «Calcula la estadística completa de SENSOR_001 entre estas fechas.»
- «Detecta lecturas fuera de 15–30 °C o 30–80 % de humedad.»
- «Genera un reporte HTML de temperatura y humedad de SENSOR_001 para este
  período.»

Los valores predeterminados de umbral (15 °C, 30 °C, 30 % y 80 %) son
referencias operativas configurables para el laboratorio, no alertas
meteorológicas oficiales.

## Limitaciones conocidas

- El backend se consulta por HTTP sin credenciales, exclusivamente mediante
  endpoints públicos GET. No se intenta habilitar HTTPS ni se realizan cambios
  de infraestructura.
- El backend devuelve `fecha_hora` sin zona horaria explícita; la última lectura
  conocida fue `2026-12-19T05:02:30`. Por ello, no se presenta como información
  en tiempo real.
- Las fechas de respuesta se conservan sin conversiones ni interpretación como
  hora local de Colombia. Los filtros se envían como ISO 8601 tal como los
  proporciona el cliente. Si ambos extremos incluyen zona horaria, deben ser
  comparables; no se mezclan silenciosamente fechas con y sin zona.
- Un análisis del período completo puede abarcar como máximo
  `MAX_TOTAL_RECORDS`; al excederlo se rechaza en vez de reportar estadísticas
  parciales como completas.
- Las gráficas se construyen solo con los puntos recuperados; no interpolan ni
  inventan mediciones faltantes.
