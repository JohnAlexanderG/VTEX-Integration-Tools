"""
VTEX Integration Tools — FastAPI Backend

Run with:
    uvicorn main:app --reload --port 8000
"""

import asyncio
import ftplib
import json
import os
import re
import sys
import shutil
import subprocess
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import aiofiles
from dotenv import dotenv_values, load_dotenv, set_key
from fastapi import Depends, FastAPI, File, Form, Request, UploadFile, WebSocket, WebSocketDisconnect
from starlette.datastructures import UploadFile as StarletteUploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import func, select, text, update as sa_update
from sqlalchemy.ext.asyncio import AsyncSession

# Cargar .env desde la raíz del proyecto (3 niveles arriba de webapp/backend/)
load_dotenv(Path(__file__).parent.parent.parent / ".env")

from database import AsyncSessionLocal, Base, engine, get_db                 # noqa: E402
from models import (                                                           # noqa: E402
    Job,
    Tenant,
    TenantConfig,
    TenantModulePermission,
    User,
    UserRole,
)
from jose import JWTError                                                      # noqa: E402
from auth import (                                                             # noqa: E402
    SELECTION_TOKEN_TYPE, create_access_token, create_selection_token,
    decode_token, decrypt_value, encrypt_value, hash_password, verify_password,
)
from dependencies import (                                                     # noqa: E402
    get_current_user, get_token_payload, require_admin, require_superadmin,
)

# ─────────────────────────────────────────────────────────────────────────────
# Paths
# ─────────────────────────────────────────────────────────────────────────────

# webapp/backend/main.py → project root is 2 levels up
PROJECT_ROOT = Path(__file__).parent.parent.parent
ENV_FILE = PROJECT_ROOT / ".env"

# Jobs are stored under /tmp/vtex_webapp/{tenant_id}/{job_id}/.
# Older deployments used /tmp/vtex_webapp/{job_id}/; reconciliation still
# adopts that legacy layout so old output files remain downloadable.
JOBS_BASE = Path("/tmp/vtex_webapp")
JOBS_BASE.mkdir(exist_ok=True)
LEGACY_JOB_TENANT_ID = 1

TEMPLATES_DIR = Path(__file__).parent / "templates"

# Reuse the same interpreter that is running the backend so tool subprocesses
# see the same installed dependencies in every environment.
PYTHON_EXEC = sys.executable or "python3"
STEP_67_PROGRESS_PREFIX = "__VTEX_JOB_PROGRESS__"
STEP_67_PROGRESS_FIELDS = {
    "tool_id",
    "phase",
    "phase_label",
    "part_number",
    "batch_id",
    "rows",
    "bytes",
    "status_name",
    "http_status",
    "percent",
    "completed_parts",
    "failed_parts",
    "elapsed_seconds",
    "attempt",
    "message",
    "status_metrics",
}

# ─────────────────────────────────────────────────────────────────────────────
# App
# ─────────────────────────────────────────────────────────────────────────────

app = FastAPI(title="VTEX Integration Tools", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
async def _startup():
    """Crear tablas si no existen al iniciar la aplicación."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await _migrate_user_schema()
    await _migrate_tenant_schema()
    await _migrate_jobs_schema()
    await _migrate_legacy_pipeline_permissions()
    await _migrate_seller_portal_tool_permissions()
    await _reconcile_orphaned_jobs()

# ─────────────────────────────────────────────────────────────────────────────
# In-memory state
# ─────────────────────────────────────────────────────────────────────────────

# job_id → job dict
jobs: Dict[str, Dict[str, Any]] = {}

# job_id → list of connected WebSockets
ws_clients: Dict[str, List[WebSocket]] = {}

# Buffered log messages per job for late-connecting clients
# job_id → list of message dicts
log_buffer: Dict[str, List[Dict]] = {}

# ─────────────────────────────────────────────────────────────────────────────
# Tools Configuration
# ─────────────────────────────────────────────────────────────────────────────
#
# Each tool defines:
#   id          – unique string
#   name        – full display name
#   shortName   – short label
#   description – help text
#   category    – "tools"
#   step        – optional integer order for historical tools
#   script      – path relative to PROJECT_ROOT
#   requires_vtex – bool: needs .env VTEX credentials
#   inputs      – list of form field definitions (see below)
#
# Input field definition:
#   name      – parameter name (used as key in form data)
#   type      – "file" | "text" | "number" | "checkbox" | "select"
#   label     – display label
#   required  – bool
#   accept    – MIME/extension filter for file inputs
#   default   – default value
#   flag      – CLI flag string (e.g. "--indent"). If absent → positional.
#   position  – positional index (0-based). Used when flag is absent.
#   role      – "input_file" | "output_file" | "output_dir" | "param" (default)
#   options   – list of strings for select type

TOOLS: List[Dict[str, Any]] = [
    # ── Herramientas históricas ───────────────────────────────────────────────
    {
        "id": "step_01",
        "name": "Convertir archivo a JSON",
        "shortName": "Convertir a JSON",
        "description": "Convierte archivos CSV, XLS, XLSX o XLSB a formato JSON.",
        "category": "tools",
        "step": 1,
        "script": "01_csv_to_json/csv_to_json.py",
        "requires_vtex": False,
        "inputs": [
            {"name": "input_file", "type": "file", "label": "Archivo de entrada", "required": True,
             "accept": ".csv,.xls,.xlsx,.xlsb", "position": 0, "role": "input_file"},
            {"name": "output", "type": "text", "label": "Archivo de salida", "default": "output.json",
             "position": 1, "role": "output_file"},
            {"name": "indent", "type": "number", "label": "Indentación JSON", "default": 4, "flag": "--indent"},
        ],
    },
    {
        "id": "step_02",
        "name": "Transformar campos JSON",
        "shortName": "Transformar campos",
        "description": "Normaliza nombres de campos. Separa claves compuestas en campos independientes.",
        "category": "tools",
        "step": 2,
        "script": "02_data-transform/transform_json_script.py",
        "requires_vtex": False,
        "inputs": [
            {"name": "input_file", "type": "file", "label": "Archivo JSON de entrada", "required": True,
             "accept": ".json", "position": 0, "role": "input_file"},
            {"name": "output", "type": "text", "label": "Archivo de salida", "default": "transformed.json",
             "position": 1, "role": "output_file"},
            {"name": "indent", "type": "number", "label": "Indentación JSON", "default": 4, "flag": "--indent"},
        ],
    },
    {
        "id": "step_03",
        "name": "Procesar jerarquía de categorías",
        "shortName": "Procesar categorías",
        "description": "Combina CATEGORIA, SUBCATEGORIA y LINEA en una jerarquía unificada con separador '>'.",
        "category": "tools",
        "step": 3,
        "script": "03_transform_json_category/transform_json_category.py",
        "requires_vtex": False,
        "inputs": [
            {"name": "input_file", "type": "file", "label": "Archivo JSON de entrada", "required": True,
             "accept": ".json", "position": 0, "role": "input_file"},
            {"name": "output", "type": "text", "label": "Archivo de salida", "default": "categorized.json",
             "position": 1, "role": "output_file"},
            {"name": "indent", "type": "number", "label": "Indentación JSON", "default": 4, "flag": "--indent"},
            {"name": "csv_export", "type": "checkbox", "label": "Exportar CSV adicional", "flag": "--csv-export"},
        ],
    },
    {
        "id": "step_04",
        "name": "Unificar datasets",
        "shortName": "Unificar datasets",
        "description": "Fusiona datos antiguos (campo SKU) con datos nuevos (campo MECA).",
        "category": "tools",
        "step": 4,
        "script": "04_unificar_json/unificar_json.py",
        "requires_vtex": False,
        "inputs": [
            {"name": "old_data", "type": "file", "label": "Datos antiguos (.json, campo SKU)", "required": True,
             "accept": ".json", "position": 0, "role": "input_file"},
            {"name": "new_data", "type": "file", "label": "Datos nuevos (.json, campo MECA)", "required": True,
             "accept": ".json", "position": 1, "role": "input_file"},
            {"name": "output", "type": "text", "label": "Archivo de salida", "default": "unified.json",
             "position": 2, "role": "output_file"},
        ],
    },
    {
        "id": "step_05",
        "name": "Comparar datasets (detectar faltantes)",
        "shortName": "Detectar faltantes",
        "description": "Identifica registros en el dataset antiguo ausentes en el nuevo (SKU vs RefId).",
        "category": "tools",
        "step": 5,
        "script": "05_compare_json_to_csv/compare_json_to_csv.py",
        "requires_vtex": False,
        "inputs": [
            {"name": "old_data", "type": "file", "label": "Datos antiguos (.json)", "required": True,
             "accept": ".json", "position": 0, "role": "input_file"},
            {"name": "new_data", "type": "file", "label": "Datos nuevos (.json)", "required": True,
             "accept": ".json", "position": 1, "role": "input_file"},
            {"name": "output_csv", "type": "text", "label": "CSV de salida", "default": "missing_records.csv",
             "position": 2, "role": "output_file"},
        ],
    },
    {
        "id": "step_06",
        "name": "Mapear IDs de categorías VTEX",
        "shortName": "Mapear categorías",
        "description": "Consulta API VTEX y asigna DepartmentId y CategoryId a los productos.",
        "category": "tools",
        "step": 6,
        "script": "06_map_category_ids/map_category_ids.py",
        "requires_vtex": True,
        "inputs": [
            {"name": "input_file", "type": "file", "label": "JSON con campo CategoryPath", "required": True,
             "accept": ".json", "position": 0, "role": "input_file"},
            {"name": "output_file", "type": "text", "label": "Archivo de salida",
             "default": "categorized_with_ids.json", "position": 1, "role": "output_file"},
            {"name": "indent", "type": "number", "label": "Indentación JSON", "default": 4, "flag": "--indent"},
        ],
    },
    {
        "id": "step_07",
        "name": "Extraer marcas de CSV",
        "shortName": "Extraer marcas",
        "description": "Extrae marcas de CSV (columnas TIPO, SKU, OPCIONES). Crea lookup SKU → Marca.",
        "category": "tools",
        "step": 7,
        "script": "07_csv_to_json_marca/csv_to_json_marca.py",
        "requires_vtex": False,
        "inputs": [
            {"name": "input_csv", "type": "file", "label": "CSV de marcas (columnas: TIPO, SKU, OPCIONES)",
             "required": True, "accept": ".csv", "position": 0, "role": "input_file"},
            {"name": "output_json", "type": "text", "label": "JSON de salida", "default": "marcas.json",
             "position": 1, "role": "output_file"},
        ],
    },
    {
        "id": "step_08",
        "name": "Resolver BrandId de VTEX",
        "shortName": "Resolver BrandId",
        "description": "Resuelve BrandId VTEX desde SKU y marcas.json mediante matching normalizado.",
        "category": "tools",
        "step": 8,
        "script": "08_vtex_brandid_matcher/vtex_brandid_matcher.py",
        "requires_vtex": True,
        "inputs": [
            {"name": "marcas_file", "type": "file", "label": "JSON de marcas (salida paso 07)", "required": True,
             "accept": ".json", "position": 0, "role": "input_file"},
            {"name": "data_file", "type": "file", "label": "JSON de productos (salida paso 06)", "required": True,
             "accept": ".json", "position": 1, "role": "input_file"},
            {"name": "output_json", "type": "text", "label": "JSON de salida", "default": "data_brandid.json",
             "flag": "--output_json", "role": "output_file"},
            {"name": "output_csv", "type": "text", "label": "CSV de no-encontrados",
             "default": "no_brandid_found.csv", "flag": "--output_csv", "role": "output_file"},
            {"name": "output_report", "type": "text", "label": "Reporte Markdown",
             "default": "brand_matching_report.md", "flag": "--output_report", "role": "output_file"},
        ],
    },
    {
        "id": "step_09",
        "name": "Generar reporte de preparación",
        "shortName": "Reporte VTEX",
        "description": "Clasifica productos: listos / requieren categoría / no se pueden crear.",
        "category": "tools",
        "step": 9,
        "script": "09_generate_vtex_report/generate_vtex_report.py",
        "requires_vtex": False,
        "inputs": [
            {"name": "input_file", "type": "file", "label": "JSON de productos (salida paso 08)", "required": True,
             "accept": ".json", "position": 0, "role": "input_file"},
            {"name": "output", "type": "text", "label": "Reporte Markdown", "default": "vtex_report.md",
             "flag": "--output", "role": "output_file"},
        ],
    },
    {
        "id": "step_11",
        "name": "Formatear productos para VTEX",
        "shortName": "Formatear productos",
        "description": "Da formato final para la API de creación VTEX. Genera LinkId SEO-friendly.",
        "category": "tools",
        "step": 11,
        "script": "11_vtex_product_format_create/vtex_product_formatter.py",
        "requires_vtex": False,
        "inputs": [
            {"name": "input_file", "type": "file", "label": "JSON listos para crear (salida paso 09)",
             "required": True, "accept": ".json", "position": 0, "role": "input_file"},
            {"name": "output_file", "type": "text", "label": "Archivo de salida",
             "default": "vtex_formatted.json", "position": 1, "role": "output_file"},
            {"name": "indent", "type": "number", "label": "Indentación JSON", "default": 4, "flag": "--indent"},
            {"name": "include_not_ready", "type": "checkbox", "label": "Incluir productos no listos",
             "flag": "--include-not-ready"},
        ],
    },
    {
        "id": "step_12",
        "name": "Crear productos en VTEX",
        "shortName": "Crear productos",
        "description": "Creación masiva de productos via API VTEX. Rate limiting 1s, reintentos con backoff.",
        "category": "tools",
        "step": 12,
        "script": "12_vtex_product_create/vtex_product_create.py",
        "requires_vtex": True,
        "inputs": [
            {"name": "input_file", "type": "file", "label": "JSON formateado (salida paso 11)", "required": True,
             "accept": ".json", "position": 0, "role": "input_file"},
            {"name": "delay", "type": "number", "label": "Delay entre requests (seg)", "default": 1.0,
             "flag": "--delay"},
            {"name": "timeout", "type": "number", "label": "Timeout por request (seg)", "default": 30,
             "flag": "--timeout"},
        ],
    },
    {
        "id": "step_13",
        "name": "Extraer respuestas de creación",
        "shortName": "Extraer respuestas",
        "description": "Extrae el campo 'response' de los resultados de creación de productos.",
        "category": "tools",
        "step": 13,
        "script": "13_extract_json_response/extract_response.py",
        "requires_vtex": False,
        "inputs": [
            {"name": "input_file", "type": "file", "label": "JSON de productos exitosos (salida paso 12)",
             "required": True, "accept": ".json", "position": 0, "role": "input_file"},
            {"name": "output_file", "type": "text", "label": "Archivo de salida",
             "default": "extracted_responses.json", "position": 1, "role": "output_file"},
            {"name": "indent", "type": "number", "label": "Indentación JSON", "default": 4, "flag": "--indent"},
        ],
    },
    {
        "id": "step_14",
        "name": "Transformar a formato SKU",
        "shortName": "Formato SKU",
        "description": "Convierte respuestas de productos al formato SKU VTEX con dimensiones y EAN.",
        "category": "tools",
        "step": 14,
        "script": "14_to_vtex_skus/to_vtex_skus.py",
        "requires_vtex": False,
        "inputs": [
            {"name": "input_file", "type": "file", "label": "JSON de respuestas (salida paso 13)",
             "required": True, "accept": ".json", "position": 0, "role": "input_file"},
            {"name": "dimensions", "type": "file", "label": "JSON con dimensiones (Height, Length, Width, WeightKg)",
             "required": True, "accept": ".json", "position": 1, "role": "input_file"},
            {"name": "ean", "type": "file", "label": "JSON con lookup EAN por RefId", "required": True,
             "accept": ".json", "position": 2, "role": "input_file"},
            {"name": "output", "type": "text", "label": "Archivo de salida", "default": "vtex_skus.json",
             "position": 3, "role": "output_file"},
        ],
    },
    {
        "id": "step_15",
        "name": "Crear SKUs en VTEX",
        "shortName": "Crear SKUs",
        "description": "Creación masiva de SKUs en VTEX. Rate limiting 1s, reintentos con backoff.",
        "category": "tools",
        "step": 15,
        "script": "15_vtex_sku_create/vtex_sku_create.py",
        "requires_vtex": True,
        "inputs": [
            {"name": "input_file", "type": "file", "label": "JSON de SKUs (salida paso 14)", "required": True,
             "accept": ".json", "position": 0, "role": "input_file"},
            {"name": "delay", "type": "number", "label": "Delay entre requests (seg)", "default": 1.0,
             "flag": "--delay"},
            {"name": "timeout", "type": "number", "label": "Timeout por request (seg)", "default": 30,
             "flag": "--timeout"},
        ],
    },
    {
        "id": "step_16",
        "name": "Combinar imágenes con SKUs",
        "shortName": "Combinar imágenes",
        "description": "Combina datos de SKUs con URLs de imágenes desde CSV externo.",
        "category": "tools",
        "step": 16,
        "script": "16_merge_sku_images/merge_sku_images.py",
        "requires_vtex": False,
        "inputs": [
            {"name": "json_input", "type": "file", "label": "JSON con productos y RefId", "required": True,
             "accept": ".json", "flag": "--json-input", "role": "input_file"},
            {"name": "csv_input", "type": "file", "label": "CSV con columnas SKU, PRODUCTO, URL",
             "required": True, "accept": ".csv", "flag": "--csv-input", "role": "input_file"},
            {"name": "output_json", "type": "text", "label": "JSON de salida", "default": "sku_images.json",
             "flag": "--output-json", "role": "output_file"},
            {"name": "validate_urls", "type": "checkbox", "label": "Validar URLs via HTTP HEAD",
             "flag": "--validate-urls"},
            {"name": "url_timeout", "type": "number", "label": "Timeout de validación (seg)", "default": 5,
             "flag": "--url-timeout"},
        ],
    },
    {
        "id": "step_17",
        "name": "Subir imágenes a VTEX",
        "shortName": "Subir imágenes",
        "description": "Carga masiva de imágenes a SKUs VTEX desde URLs.",
        "category": "tools",
        "step": 17,
        "script": "17_upload_sku_images/upload_sku_images.py",
        "requires_vtex": True,
        "inputs": [
            {"name": "input_file", "type": "file", "label": "JSON de imágenes (salida paso 16)", "required": True,
             "accept": ".json", "position": 0, "role": "input_file"},
            {"name": "delay", "type": "number", "label": "Delay entre uploads (seg)", "default": 1.0,
             "flag": "--delay"},
            {"name": "timeout", "type": "number", "label": "Timeout por upload (seg)", "default": 30,
             "flag": "--timeout"},
        ],
    },
    {
        "id": "step_18",
        "name": "Eliminar archivos de SKU",
        "shortName": "Eliminar archivos",
        "description": "Elimina archivos/imágenes asociados a SKUs en VTEX.",
        "category": "tools",
        "step": 18,
        "script": "18_delete_sku_files/delete_sku_files_by_refid.py",
        "requires_vtex": True,
        "inputs": [
            {"name": "mapping_file", "type": "file", "label": "Maestro referenceCode → skuId", "required": True,
             "accept": ".csv,.xlsx,.json", "position": 0, "role": "input_file"},
            {"name": "references_file", "type": "file", "label": "Referencias objetivo", "required": True,
             "accept": ".csv,.json", "position": 1, "role": "input_file"},
            {"name": "output_prefix", "type": "text", "label": "Prefijo de salida",
             "default": "sku_file_deletion", "flag": "--output-prefix", "role": "output_file"},
            {"name": "mapping_ref_column", "type": "text", "label": "Columna referenceCode del maestro",
             "flag": "--mapping-ref-column"},
            {"name": "mapping_sku_column", "type": "text", "label": "Columna skuId del maestro",
             "flag": "--mapping-sku-column"},
            {"name": "references_column", "type": "text", "label": "Columna referenceCode de referencias",
             "flag": "--references-column"},
            {"name": "limit", "type": "number", "label": "Límite de referencias",
             "flag": "--limit"},
            {"name": "delay", "type": "number", "label": "Delay entre requests (seg)", "default": 1.0,
             "flag": "--delay"},
            {"name": "timeout", "type": "number", "label": "Timeout por request (seg)", "default": 30,
             "flag": "--timeout"},
            {"name": "retries", "type": "number", "label": "Reintentos HTTP 429/5xx", "default": 3,
             "flag": "--retries"},
            {"name": "dry_run", "type": "checkbox", "label": "Simular sin ejecutar (dry-run)",
             "flag": "--dry-run"},
        ],
    },
    {
        "id": "step_24",
        "name": "Crear jerarquía de categorías",
        "shortName": "Crear categorías",
        "description": "Crea estructura 3 niveles en VTEX (Dept→Cat→Subcat). Idempotente. Ejecutar antes del mapeo de categorías.",
        "category": "tools",
        "step": 24,
        "script": "24_vtex_category_creator/vtex_category_creator.py",
        "requires_vtex": True,
        "inputs": [
            {"name": "input_file", "type": "file", "label": "JSON con campos CATEGORIA, SUBCATEGORIA, LINEA",
             "required": True, "accept": ".json", "position": 0, "role": "input_file"},
            {"name": "dry_run", "type": "checkbox",
             "label": "Simular sin crear (recomendado ejecutar primero)", "flag": "--dry-run"},
            {"name": "delay", "type": "number", "label": "Delay entre creaciones (seg)", "default": 1.0,
             "flag": "--delay"},
            {"name": "timeout", "type": "number", "label": "Timeout por request (seg)", "default": 30,
             "flag": "--timeout"},
        ],
    },
    # ── Utility Tools ─────────────────────────────────────────────────────────
    {
        "id": "tool_xlsb_to_csv",
        "name": "Convertir XLSB a CSV",
        "shortName": "XLSB → CSV",
        "description": "Convierte archivos XLSB a formato CSV.",
        "category": "tools",
        "script": "01_csv_to_json/xlsb_to_csv.py",
        "requires_vtex": False,
        "inputs": [
            {"name": "input_file", "type": "file", "label": "Archivo XLSB", "required": True,
             "accept": ".xlsb", "position": 0, "role": "input_file"},
            {"name": "output_file", "type": "text", "label": "Archivo CSV de salida", "default": "output.csv",
             "position": 1, "role": "output_file"},
            {"name": "header_row", "type": "number", "label": "Fila de cabeceras (0-based)", "default": 0,
             "flag": "--header-row"},
        ],
    },
    {
        "id": "tool_xlsx_to_csv",
        "name": "Convertir XLSX/XLS a CSV",
        "shortName": "XLSX → CSV",
        "description": "Convierte archivos XLSX o XLS a formato CSV.",
        "category": "tools",
        "script": "01_csv_to_json/xlsx_to_csv.py",
        "requires_vtex": False,
        "inputs": [
            {"name": "input_file", "type": "file", "label": "Archivo XLSX/XLS", "required": True,
             "accept": ".xlsx,.xls", "position": 0, "role": "input_file"},
            {"name": "output_file", "type": "text", "label": "Archivo CSV de salida", "default": "output.csv",
             "position": 1, "role": "output_file"},
            {"name": "header_row", "type": "number", "label": "Fila de cabeceras (0-based)", "default": 0,
             "flag": "--header-row"},
        ],
    },
    {
        "id": "tool_csv_to_xlsx",
        "name": "Convertir CSV a XLS/XLSX",
        "shortName": "CSV → XLS",
        "description": "Convierte archivos CSV a Excel (.xls clásico o .xlsx). Detecta el separador automáticamente.",
        "category": "tools",
        "script": "01_csv_to_json/csv_to_xlsx.py",
        "requires_vtex": False,
        "inputs": [
            {"name": "input_file", "type": "file", "label": "Archivo CSV", "required": True,
             "accept": ".csv", "position": 0, "role": "input_file"},
            {"name": "output_file", "type": "text", "label": "Archivo Excel de salida", "default": "output.xls",
             "position": 1, "role": "output_file"},
            {"name": "format", "type": "select", "label": "Formato de salida", "default": "xls",
             "flag": "--format", "options": ["xls", "xlsx"]},
            {"name": "delimiter", "type": "text", "label": "Separador (vacío = autodetectar)", "default": "",
             "flag": "--delimiter"},
            {"name": "encoding", "type": "text", "label": "Codificación", "default": "utf-8-sig",
             "flag": "--encoding"},
        ],
    },
    {
        "id": "tool_xlsx_to_xls",
        "name": "Convertir XLSX a XLS",
        "shortName": "XLSX → XLS",
        "description": "Convierte archivos .xlsx a Excel clásico (.xls) conservando hojas y tipos de celda. Igual que la exportación de inventario de VTEX, las hojas de más de 65536 filas se reparten en Sheet1…SheetN con la cabecera repetida.",
        "category": "tools",
        "script": "01_csv_to_json/xlsx_to_xls.py",
        "requires_vtex": False,
        "inputs": [
            {"name": "input_file", "type": "file", "label": "Archivo XLSX", "required": True,
             "accept": ".xlsx", "position": 0, "role": "input_file"},
            {"name": "output_file", "type": "text", "label": "Archivo XLS de salida", "default": "output.xls",
             "position": 1, "role": "output_file"},
            {"name": "sheet", "type": "text", "label": "Hoja (vacío = todas)", "default": "",
             "flag": "--sheet"},
        ],
    },
    {
        "id": "tool_status_filter",
        "name": "Filtrar por estado",
        "shortName": "Filtrar estado",
        "description": "Filtra registros de CSV o JSON por valor del campo de estado.",
        "category": "tools",
        "script": "19_csv_json_status_filter/csv_json_status_filter.py",
        "requires_vtex": False,
        "inputs": [
            {"name": "input_file", "type": "file", "label": "Archivo de entrada (.csv o .json)", "required": True,
             "accept": ".csv,.json", "position": 0, "role": "input_file"},
            {"name": "status", "type": "text", "label": "Valor de estado a filtrar", "flag": "--status"},
            {"name": "output", "type": "text", "label": "Archivo de salida", "flag": "--output",
             "role": "output_file"},
        ],
    },
    {
        "id": "tool_update_sku_csv",
        "name": "Actualizar SKUs desde CSV",
        "shortName": "Actualizar SKUs",
        "description": "Actualiza SKUs existentes en VTEX desde un CSV con datos actualizados.",
        "category": "tools",
        "script": "20_vtex_update_sku_from_csv/vtex_update_sku_from_csv.py",
        "requires_vtex": True,
        "inputs": [
            {"name": "input_file", "type": "file", "label": "CSV con datos a actualizar", "required": True,
             "accept": ".csv", "position": 0, "role": "input_file"},
        ],
    },
    {
        "id": "tool_sku_no_image",
        "name": "Encontrar SKUs sin imagen",
        "shortName": "SKUs sin imagen",
        "description": "Identifica SKUs en VTEX que no tienen imágenes asociadas.",
        "category": "tools",
        "script": "21_vtex_sku_no_image_finder/vtex_sku_no_image_finder.py",
        "requires_vtex": True,
        "inputs": [],
    },
    {
        "id": "tool_price_updater",
        "name": "Actualizar precios",
        "shortName": "Actualizar precios",
        "description": "Actualiza precios (costo y venta) de productos en VTEX.",
        "category": "tools",
        "script": "22_vtex_price_updater/vtex_price_updater_cost_optional.py",
        "requires_vtex": True,
        "inputs": [
            {"name": "input_file", "type": "file", "label": "Archivo con datos de precios", "required": True,
             "flag": "--input", "role": "input_file"},
            {"name": "concurrency", "type": "number", "label": "Concurrencia (workers paralelos)",
             "default": 3, "flag": "--concurrency"},
            {"name": "batch_size", "type": "number", "label": "Tamaño de lote",
             "default": 50, "flag": "--batch-size"},
            {"name": "max_retries", "type": "number", "label": "Máx. reintentos",
             "default": 3, "flag": "--max-retries"},
            {"name": "retry_backoff_ms", "type": "number", "label": "Backoff inicial (ms)",
             "default": 750, "flag": "--retry-backoff-ms"},
            {"name": "dry_run", "type": "checkbox", "label": "Dry-run (simular sin llamar a la API)",
             "flag": "--dry-run"},
            {"name": "infer_cost_from_base", "type": "checkbox",
             "label": "Inferir costPrice desde basePrice si falta", "flag": "--infer-cost-from-base"},
            {"name": "output_dir", "type": "text", "label": "Directorio de salida",
             "default": "price_update_output", "flag": "--output-dir", "role": "output_dir"},
        ],
    },
    {
        "id": "tool_inventory_uploader",
        "name": "Subir inventario",
        "shortName": "Subir inventario",
        "description": "Carga datos de stock/inventario a VTEX.",
        "category": "tools",
        "script": "23_vtex_inventory_uploader/vtex_inventory_uploader.py",
        "requires_vtex": True,
        "inputs": [
            {"name": "input_file", "type": "file", "label": "Archivo con datos de inventario", "required": True,
             "flag": "--input", "role": "input_file"},
            {"name": "failures", "type": "text", "label": "CSV de registros fallidos",
             "default": "failures.csv", "flag": "--failures", "role": "output_file"},
            {"name": "summary", "type": "text", "label": "Resumen (Markdown)",
             "default": "summary.md", "flag": "--summary", "role": "output_file"},
        ],
    },
    {
        "id": "tool_price_fetcher",
        "name": "Consultar precios VTEX (Price Fetcher)",
        "shortName": "Consultar precios",
        "description": "Consulta la API de pricing VTEX para cada referenceCode en un CSV. Exporta un CSV con precios encontrados y un reporte Markdown con estadísticas.",
        "category": "tools",
        "script": "29_vtex_price_fetcher/vtex_price_fetcher.py",
        "requires_vtex": True,
        "inputs": [
            {"name": "input_file", "type": "file", "label": "CSV con referenceCodes", "required": True,
             "accept": ".csv", "position": 0, "role": "input_file"},
            {"name": "output", "type": "text", "label": "CSV de salida (precios encontrados)",
             "default": "price_results.csv", "flag": "--output", "role": "output_file"},
            {"name": "report", "type": "text", "label": "Reporte Markdown",
             "default": "price_report.md", "flag": "--report", "role": "output_file"},
            {"name": "column", "type": "text", "label": "Columna de referenceCodes en el CSV",
             "default": "referenceCode", "flag": "--column"},
            {"name": "delay", "type": "number", "label": "Delay entre requests (seg)", "default": 0.2,
             "flag": "--delay"},
            {"name": "timeout", "type": "number", "label": "Timeout por request (seg)", "default": 30,
             "flag": "--timeout"},
        ],
    },
    {
        "id": "tool_price_deleter",
        "name": "Eliminar precios VTEX (Price Deleter)",
        "shortName": "Eliminar precios",
        "description": "Ejecuta DELETE en la API de pricing VTEX para cada referenceCode único del CSV generado por el Price Fetcher. Soporta modo dry-run para simular sin eliminar.",
        "category": "tools",
        "script": "29_vtex_price_fetcher/vtex_price_deleter.py",
        "requires_vtex": True,
        "inputs": [
            {"name": "input_file", "type": "file", "label": "CSV de precios (salida del Price Fetcher)",
             "required": True, "accept": ".csv", "position": 0, "role": "input_file"},
            {"name": "report", "type": "text", "label": "Reporte Markdown",
             "default": "price_delete_report.md", "flag": "--report", "role": "output_file"},
            {"name": "column", "type": "text", "label": "Columna de referenceCodes en el CSV",
             "default": "referenceCode", "flag": "--column"},
            {"name": "delay", "type": "number", "label": "Delay entre requests (seg)", "default": 0.5,
             "flag": "--delay"},
            {"name": "timeout", "type": "number", "label": "Timeout por request (seg)", "default": 30,
             "flag": "--timeout"},
            {"name": "dry_run", "type": "checkbox", "label": "Simular sin eliminar (dry-run)",
             "flag": "--dry-run"},
        ],
    },
    {
        "id": "tool_product_sku_deleter",
        "name": "Eliminar Productos y SKUs VTEX",
        "shortName": "Eliminar Productos/SKUs",
        "description": "Elimina masivamente SKUs (DELETE .../stockkeepingunit/{skuId}) y luego Productos (DELETE .../product/{productId}) en VTEX a partir de un CSV con columnas SkuId/ProductId. Un producto solo se borra si todos sus SKUs fueron eliminados. Soporta modo dry-run.",
        "category": "tools",
        "script": "75_vtex_product_sku_deleter/vtex_product_sku_deleter.py",
        "requires_vtex": True,
        "disabled": True,
        "disabled_reason": (
            "No funcional: se confirmo mediante una consulta OPTIONS directa a VTEX que "
            "DELETE /api/catalog/pvt/stockkeepingunit/{skuId} responde HTTP 405 Method Not "
            "Allowed (Allow: GET, PUT) en la cuenta probada. VTEX no permite el borrado por "
            "esta via a pesar de lo indicado por VTEX Soporte. No usar hasta confirmar con "
            "VTEX que el metodo DELETE esta habilitado para la cuenta."
        ),
        "inputs": [
            {"name": "input_csv", "type": "file", "label": "CSV con columnas SkuId y ProductId", "required": True,
             "accept": ".csv", "position": 0, "role": "input_file"},
            {"name": "confirm_delete", "type": "checkbox", "label": "Confirmar borrado real (requerido si no es dry-run)",
             "flag": "--confirm-delete"},
            {"name": "dry_run", "type": "checkbox", "label": "Simular sin eliminar (dry-run)", "default": True,
             "flag": "--dry-run"},
            {"name": "workers", "type": "number", "label": "Workers concurrentes", "default": 5,
             "flag": "--workers"},
            {"name": "rps", "type": "number", "label": "Requests por segundo", "default": 5.0,
             "flag": "--rps"},
            {"name": "timeout", "type": "number", "label": "Timeout por request (seg)", "default": 30,
             "flag": "--timeout"},
            {"name": "limit", "type": "number", "label": "Límite de filas a procesar (opcional)",
             "flag": "--limit"},
            {"name": "output_dir", "type": "text", "label": "Directorio de salida",
             "default": "product_sku_deletion_output", "flag": "--output-dir", "role": "output_dir"},
        ],
    },
    {
        "id": "tool_price_diff",
        "name": "Comparar diferencias de precios",
        "shortName": "Diff de precios",
        "description": "Compara precios entre ERP y VTEX para identificar actualizaciones necesarias.",
        "category": "tools",
        "script": "45_price_diff_filter/price_diff_filter.py",
        "readme": "45_price_diff_filter/precios.md",
        "requires_vtex": False,
        "inputs": [
            {"name": "vtex_skus_file", "type": "file", "label": "Referencia de SKUs VTEX", "required": True,
             "position": 0, "role": "input_file"},
            {"name": "erp_prices_file", "type": "file", "label": "Precios ERP (.csv/.xlsx)", "required": True,
             "accept": ".csv,.xlsx", "position": 1, "role": "input_file"},
            {"name": "vtex_prices_file", "type": "file", "label": "Precios VTEX (.csv/.xlsx)", "required": True,
             "accept": ".csv,.xlsx", "position": 2, "role": "input_file"},
            {"name": "output_prefix", "type": "text", "label": "Prefijo para archivos de salida",
             "default": "price_diff", "position": 3, "role": "output_file"},
            {"name": "dry_run", "type": "checkbox", "label": "Simular sin ejecutar", "flag": "--dry-run"},
        ],
    },
    {
        "id": "tool_price_skuid_to_refcode",
        "name": "Precios VTEX: SKU ID → Código de referencia (formato ERP)",
        "shortName": "Precios SKU ID → RefCode",
        "description": "Convierte la exportación de precios de VTEX (SKU ID, Cost/Base/List Price) al CSV de precios en formato ERP (codigo producto, Costo, Precio Venta, % IVA, Precio Lista) cruzando con el export products-and-skus (requiere columna SKU reference code). También genera {prefix}_actualizar_precios.json listo para la herramienta 'Actualizar precios'. Omite automáticamente la fila 'Learn how to fill out this spreadsheet here'.",
        "category": "tools",
        "script": "76_vtex_price_skuid_to_refcode/price_skuid_to_refcode.py",
        "readme": "76_vtex_price_skuid_to_refcode/README.md",
        "requires_vtex": False,
        "inputs": [
            {"name": "prices_file", "type": "file", "label": "Precios VTEX (.xlsx)", "required": True,
             "accept": ".xlsx", "position": 0, "role": "input_file"},
            {"name": "skus_file", "type": "file", "label": "Products and SKUs (.xlsx, con SKU reference code)",
             "required": True, "accept": ".xlsx", "position": 1, "role": "input_file"},
            {"name": "output_prefix", "type": "text", "label": "Prefijo para archivos de salida",
             "default": "precios_erp", "position": 2, "role": "output_file"},
            {"name": "dry_run", "type": "checkbox", "label": "Simular sin escribir archivos", "flag": "--dry-run"},
        ],
    },
    {
        "id": "tool_price_filter_by_sku",
        "name": "Filtrar precios por listado de SKUs (CSV → XLSX)",
        "shortName": "Precios por lista de SKUs",
        "description": "Exporta a .xlsx solo los precios de los SKUs listados en un CSV (p. ej. {prefix}_skus_sin_precio.csv de 'Precios SKU ID → RefCode'), tomándolos de un xlsx de precios en formato VTEX. Celdas como texto, listo para importar en VTEX. Genera también {prefix}_no_encontrados.csv y un reporte.",
        "category": "tools",
        "script": "77_price_filter_by_sku_list/filter_prices_by_sku.py",
        "readme": "77_price_filter_by_sku_list/README.md",
        "requires_vtex": False,
        "inputs": [
            {"name": "skus_file", "type": "file", "label": "Listado de SKUs (.csv)", "required": True,
             "accept": ".csv", "position": 0, "role": "input_file"},
            {"name": "prices_file", "type": "file", "label": "Precios VTEX (.xlsx)", "required": True,
             "accept": ".xlsx", "position": 1, "role": "input_file"},
            {"name": "output_prefix", "type": "text", "label": "Prefijo para archivos de salida",
             "default": "precios_filtrados", "position": 2, "role": "output_file"},
            {"name": "column", "type": "text", "label": "Columna del CSV con el SKU ID (default: SKU ID)",
             "flag": "--column"},
        ],
    },
    {
        "id": "tool_xlsx_diff",
        "name": "Comparar archivos XLSX",
        "shortName": "Diff XLSX",
        "description": "Extrae registros nuevos entre dos archivos Excel (headers en fila 2).",
        "category": "tools",
        "script": "46_xlsx_diff_filter/xlsx_diff_filter.py",
        "requires_vtex": False,
        "inputs": [
            {"name": "base_file", "type": "file", "label": "Archivo base (.xlsx)", "required": True,
             "accept": ".xlsx", "position": 0, "role": "input_file"},
            {"name": "new_file", "type": "file", "label": "Archivo nuevo (.xlsx)", "required": True,
             "accept": ".xlsx", "position": 1, "role": "input_file"},
            {"name": "output_file", "type": "text", "label": "Archivo de salida",
             "default": "new_records.xlsx", "position": 2, "role": "output_file"},
            {"name": "key_column", "type": "text", "label": "Columna clave de comparación",
             "flag": "--key-column"},
            {"name": "sheet", "type": "text", "label": "Nombre de la hoja", "flag": "--sheet"},
            {"name": "verbose", "type": "checkbox", "label": "Logs detallados", "flag": "--verbose"},
        ],
    },
    {
        "id": "tool_dynamodb_to_json",
        "name": "Convertir DynamoDB CSV a JSON",
        "shortName": "DynamoDB → JSON",
        "description": "Deserializa formato AttributeValue de DynamoDB exportado como CSV a JSON plano.",
        "category": "tools",
        "script": "43_dynamodb_to_json/dynamodb_to_json.py",
        "requires_vtex": False,
        "inputs": [
            {"name": "input_file", "type": "file", "label": "CSV con columna de datos DynamoDB",
             "required": True, "accept": ".csv", "position": 0, "role": "input_file"},
            {"name": "output_file", "type": "text", "label": "JSON de salida", "default": "output.json",
             "position": 1, "role": "output_file"},
            {"name": "indent", "type": "number", "label": "Indentación JSON", "default": 4, "flag": "--indent"},
            {"name": "vtex_data_column", "type": "text", "label": "Nombre de columna de datos",
             "default": "data", "flag": "--vtex-data-column"},
        ],
    },
    {
        "id": "tool_to_dynamojson",
        "name": "Generar JSON para DynamoDB",
        "shortName": "CSV → DynamoDB",
        "description": "Genera JSON formato DynamoDB batch-write desde CSV o Excel. Inferencia automática de tipos.",
        "category": "tools",
        "script": "to_dynamojson/dynamojson_from_tabular.py",
        "requires_vtex": False,
        "inputs": [
            {"name": "input_file", "type": "file", "label": "Archivo de entrada (.csv, .xlsx, .xls)",
             "required": True, "accept": ".csv,.xlsx,.xls", "position": 0, "role": "input_file"},
            {"name": "table_name", "type": "text", "label": "Nombre de la tabla DynamoDB",
             "flag": "--table-name"},
            {"name": "output", "type": "text", "label": "Archivo de salida", "flag": "--output",
             "role": "output_file"},
            {"name": "ndjson", "type": "checkbox", "label": "Formato NDJSON", "flag": "--ndjson"},
            {"name": "all_as_string", "type": "checkbox", "label": "Todo como String",
             "flag": "--all-as-string"},
            {"name": "exclude_cols", "type": "text", "label": "Columnas a excluir (separadas por coma)",
             "flag": "--exclude-cols"},
            {"name": "vtex_data_column", "type": "text", "label": "Columna de datos VTEX",
             "flag": "--vtex-data-column"},
        ],
    },
    {
        "id": "tool_filtrar_sku",
        "name": "Filtrar SKUs por referencia",
        "shortName": "Filtrar SKUs",
        "description": "Compara dos JSON por _SKUReferenceCode. Outputs: coincidencias (JSON) y no-encontrados (CSV).",
        "category": "tools",
        "script": "filtrar_sku/filtrar_sku.py",
        "requires_vtex": False,
        "inputs": [
            {"name": "archivo1", "type": "file", "label": "Referencia con _SkuId (.json)", "required": True,
             "accept": ".json", "position": 0, "role": "input_file"},
            {"name": "archivo2", "type": "file", "label": "Datos a filtrar (.json)", "required": True,
             "accept": ".json", "position": 1, "role": "input_file"},
            {"name": "tipo", "type": "select", "label": "Tipo de datos", "default": "precios",
             "flag": "--tipo", "options": ["precios", "inventario"]},
        ],
    },
    {
        "id": "tool_translate_keys",
        "name": "Traducir campos a inglés",
        "shortName": "Traducir campos",
        "description": "Traduce campos en español a inglés en un JSON. Elimina duplicados.",
        "category": "tools",
        "script": "translate_keys/translate_keys.py",
        "requires_vtex": False,
        "inputs": [
            {"name": "input_file", "type": "file", "label": "Archivo JSON de entrada", "required": True,
             "accept": ".json", "position": 0, "role": "input_file"},
            {"name": "output_file", "type": "text", "label": "JSON de salida", "default": "translated.json",
             "position": 1, "role": "output_file"},
            {"name": "indent", "type": "number", "label": "Indentación JSON", "default": 4, "flag": "--indent"},
        ],
    },
    {
        "id": "tool_extract_refid_ean",
        "name": "Extraer RefId y EAN",
        "shortName": "Extraer RefId/EAN",
        "description": "Extrae solo los campos RefId y EAN de un JSON de productos.",
        "category": "tools",
        "script": "extract_refid_ean/extract_refid_ean.py",
        "requires_vtex": False,
        "inputs": [
            {"name": "input_file", "type": "file", "label": "JSON de productos", "required": True,
             "accept": ".json", "position": 0, "role": "input_file"},
            {"name": "output_file", "type": "text", "label": "JSON de salida", "default": "refid_ean.json",
             "position": 1, "role": "output_file"},
            {"name": "indent", "type": "number", "label": "Indentación JSON", "default": 4, "flag": "--indent"},
        ],
    },
    {
        "id": "tool_json_to_csv",
        "name": "JSON a CSV",
        "shortName": "JSON → CSV",
        "description": "Convierte un array JSON a CSV usando las claves del objeto como cabeceras.",
        "category": "tools",
        "script": "json_to_csv/json_to_csv.py",
        "requires_vtex": False,
        "inputs": [
            {"name": "input_file", "type": "file", "label": "Archivo JSON de entrada", "required": True,
             "accept": ".json", "position": 0, "role": "input_file"},
            {"name": "output_file", "type": "text", "label": "Archivo CSV de salida", "default": "output.csv",
             "position": 1, "role": "output_file"},
        ],
    },
    {
        "id": "step_44",
        "name": "Filtrar diferencias de inventario",
        "shortName": "Diferencias de inventario",
        "description": "Compara inventario ERP completo vs inventario VTEX actual. Exporta CSV/NDJSON con actualizaciones y CSV con SKUs no encontrados en VTEX.",
        "category": "tools",
        "script": "44_stock_diff_filter/stock_diff_filter.py",
        "requires_vtex": False,
        "inputs": [
            {"name": "vtex_file", "type": "file",
             "label": "SKUs VTEX (.xls/.xlsx/.csv — cols: _SKUReferenceCode, _SkuId)",
             "required": True, "accept": ".xls,.xlsx,.csv", "position": 0, "role": "input_file"},
            {"name": "complete_file", "type": "file",
             "label": "Inventario completo ERP (.csv — cols: CODIGO SKU, CODIGO SUCURSAL, EXISTENCIA)",
             "required": True, "accept": ".csv", "position": 1, "role": "input_file"},
            {"name": "vtex_inventory_file", "type": "file",
             "label": "Inventario actual VTEX (.xls/.xlsx/.csv — cols: RefId, WarehouseId, TotalQuantity)",
             "required": True, "accept": ".xls,.xlsx,.csv", "position": 2, "role": "input_file"},
            {"name": "output_prefix", "type": "text",
             "label": "Prefijo de archivos de salida",
             "default": "nivelej_", "position": 3, "role": "output_file"},
            {"name": "processed", "type": "file",
             "label": "Inventario ya procesado (opcional, CSV — deduplicación extra)",
             "required": False, "accept": ".csv", "flag": "--processed", "role": "input_file"},
            {"name": "dry_run", "type": "checkbox",
             "label": "Dry run (analizar sin escribir archivos de salida)",
             "flag": "--dry-run"},
            {"name": "verbose", "type": "checkbox",
             "label": "Verbose (logs detallados con muestras de datos)",
             "flag": "--verbose"},
        ],
    },
    {
        "id": "step_67",
        "name": "Batch inventory",
        "shortName": "Batch inventory",
        "description": "Genera partes CSV para VTEX Logistics batch inventory desde inventario ERP y mapa de SKUs VTEX. Por defecto ejecuta en dry-run.",
        "category": "tools",
        "step": 67,
        "script": "67_vtex_batch_inventory_uploader/vtex_batch_inventory_uploader.py",
        "requires_vtex": True,
        "inputs": [
            {"name": "input_csv", "type": "file",
             "label": "Inventario ERP (.csv — cols: CODIGO SKU, CODIGO SUCURSAL, EXISTENCIA)",
             "required": True, "accept": ".csv", "position": 0, "role": "input_file"},
            {"name": "sku_map", "type": "file",
             "label": "Mapa VTEX SKU (.csv/.xlsx — cols: _SKUReferenceCode, _SkuId)",
             "required": True, "accept": ".csv,.xlsx", "flag": "--sku-map", "role": "input_file"},
            {"name": "warehouse_mode", "type": "select",
             "label": "Normalización de sucursal",
             "default": "zfill3", "flag": "--warehouse-mode", "options": ["zfill3", "raw"]},
            {"name": "sku_ref_column", "type": "text",
             "label": "Columna referencia SKU",
             "default": "_SKUReferenceCode", "flag": "--sku-ref-column"},
            {"name": "sku_id_column", "type": "text",
             "label": "Columna SkuId",
             "default": "_SkuId", "flag": "--sku-id-column"},
            {"name": "sku_map_header_row", "type": "number",
             "label": "Fila de encabezados del mapa SKU",
             "default": 2, "flag": "--sku-map-header-row"},
            {"name": "max_part_mb", "type": "number",
             "label": "Tamaño máximo por parte (MB)",
             "default": 450.0, "flag": "--max-part-mb"},
            {"name": "lead_time", "type": "text",
             "label": "Lead time",
             "default": "1.00:00:00", "flag": "--lead-time"},
            {"name": "unlimited", "type": "checkbox",
             "label": "Enviar unlimited=true",
             "flag": "--unlimited"},
            {"name": "dry_run", "type": "checkbox",
             "label": "Dry run (generar archivos sin requests a VTEX)",
             "default": True, "flag": "--dry-run"},
            {"name": "output_dir", "type": "text",
             "label": "Directorio de salida",
             "default": "batch_inventory_output", "flag": "--output-dir", "role": "output_dir"},
            {"name": "encoding", "type": "text",
             "label": "Encoding CSV",
             "default": "utf-8-sig", "flag": "--encoding"},
            {"name": "poll_interval", "type": "number",
             "label": "Intervalo de consulta de status (segundos)",
             "default": 10.0, "flag": "--poll-interval"},
            {"name": "max_status_wait_minutes", "type": "number",
             "label": "Espera máxima de status por parte (minutos)",
             "default": 60.0, "flag": "--max-status-wait-minutes"},
            {"name": "timeout", "type": "number",
             "label": "Timeout HTTP por request (segundos)",
             "default": 60, "flag": "--timeout"},
            {"name": "min_upload_window_seconds", "type": "number",
             "label": "Ventana mínima restante de URL prefirmada (segundos)",
             "default": 300, "flag": "--min-upload-window-seconds"},
        ],
    },
    {
        "id": "step_68",
        "name": "Auditoría de bodegas en NDJSON",
        "shortName": "Auditoría bodegas",
        "description": "Compara el CSV de inventario origen contra el NDJSON generado por el middleware para detectar bodegas y registros que no se están enviando a VTEX.",
        "category": "tools",
        "step": 68,
        "script": "68_inventory_ndjson_audit/inventory_ndjson_audit.py",
        "requires_vtex": False,
        "inputs": [
            {"name": "source_csv", "type": "file",
             "label": "CSV origen (cols: CODIGO SKU, CODIGO SUCURSAL, EXISTENCIA)",
             "required": True, "accept": ".csv", "position": 0, "role": "input_file"},
            {"name": "ndjson_file", "type": "file",
             "label": "NDJSON generado por el middleware",
             "required": True, "accept": ".ndjson,.jsonl", "position": 1, "role": "input_file"},
            {"name": "output_prefix", "type": "text",
             "label": "Prefijo de archivos de salida",
             "default": "bodega_audit", "position": 2, "role": "output_file"},
            {"name": "sku_column", "type": "text", "label": "Columna SKU (CSV)",
             "default": "CODIGO SKU", "flag": "--sku-column"},
            {"name": "warehouse_column", "type": "text", "label": "Columna bodega (CSV)",
             "default": "CODIGO SUCURSAL", "flag": "--warehouse-column"},
            {"name": "quantity_column", "type": "text", "label": "Columna cantidad (CSV)",
             "default": "EXISTENCIA", "flag": "--quantity-column"},
            {"name": "dry_run", "type": "checkbox",
             "label": "Dry run (analizar sin escribir archivos de salida)",
             "flag": "--dry-run"},
            {"name": "verbose", "type": "checkbox",
             "label": "Verbose (logs detallados)",
             "flag": "--verbose"},
        ],
    },
    {
        "id": "step_69",
        "name": "Exportar Master Data (scroll)",
        "shortName": "Exportar Master Data",
        "description": "Consulta VTEX Master Data (dataentities/scroll) con autopaginación y exporta todos los registros de una entidad a CSV + reporte Markdown.",
        "category": "tools",
        "step": 69,
        "script": "69_vtex_masterdata_search_exporter/vtex_masterdata_search_exporter.py",
        "requires_vtex": True,
        "inputs": [
            {"name": "data_entity_name", "type": "text", "label": "Data Entity (ej. CL)",
             "required": True, "default": "CL", "flag": "--data-entity-name"},
            {"name": "output", "type": "text", "label": "Archivo CSV de salida",
             "default": "export.csv", "flag": "--output", "role": "output_file"},
            {"name": "report", "type": "text", "label": "Reporte Markdown",
             "default": "reporte.md", "flag": "--report", "role": "output_file"},
            {"name": "fields", "type": "text",
             "label": "Campos a exportar (_fields; separados por coma, _all = todos, vacío = set por defecto)",
             "flag": "--fields"},
            {"name": "page_size", "type": "number", "label": "Tamaño de página (_size)",
             "default": 1000, "flag": "--page-size"},
            {"name": "schema", "type": "text",
             "label": "Nombre del schema (_schema, solo si la cuenta lo exige)",
             "flag": "--schema"},
            {"name": "delay", "type": "number", "label": "Delay entre páginas (seg)",
             "default": 0.5, "flag": "--delay"},
            {"name": "timeout", "type": "number", "label": "Timeout por request (seg)",
             "default": 30, "flag": "--timeout"},
            {"name": "retries", "type": "number", "label": "Reintentos (429/5xx/timeout)",
             "default": 3, "flag": "--retries"},
        ],
    },
    {
        "id": "step_70",
        "name": "Limpiar y formatear datos personales (CO)",
        "shortName": "Datos personales CO",
        "description": "Limpia, valida y formatea un CSV de datos personales de clientes colombianos (cédula, celular, fecha de nacimiento). Filas inválidas van a un CSV de revisión aparte.",
        "category": "tools",
        "step": 70,
        "script": "70_csv_datos_personales_co/csv_datos_personales_co.py",
        "requires_vtex": False,
        "inputs": [
            {"name": "input_csv", "type": "file",
             "label": "CSV de datos personales (Nombres, Apellidos, Cedula, Celular, Fecha Nacimiento, Correo, Genero, Ciudad, Tipo Documento, Sucursal)",
             "required": True, "accept": ".csv", "position": 0, "role": "input_file"},
            {"name": "output_prefix", "type": "text", "label": "Prefijo de archivos de salida",
             "default": "resultado", "position": 1, "role": "output_file"},
            {"name": "encoding", "type": "text", "label": "Encoding CSV",
             "default": "utf-8", "flag": "--encoding"},
        ],
    },
    {
        "id": "step_80",
        "name": "Revisar clientes diarios (Master Data)",
        "shortName": "Revisar clientes diarios",
        "description": "Revisa un archivo diario de clientes (ClienDDMMYY.csv, columnas de VTEX) antes de cargarlo a Master Data. Separa las filas válidas de las que hay que revisar, con motivo y sugerencia de corrección. No llama a VTEX.",
        "category": "tools",
        "step": 80,
        "script": "80_vtex_clientes_diarios_validator/clientes_diarios_validator.py",
        "requires_vtex": False,
        "inputs": [
            {"name": "input_path", "type": "file",
             "label": "CSV diario de clientes (documentType, document, firstName, lastName, gender, birthDate, email, ...)",
             "required": True, "accept": ".csv", "position": 0, "role": "input_file"},
            {"name": "output_prefix", "type": "text", "label": "Prefijo de archivos de salida",
             "default": "resultado", "position": 1, "role": "output_file"},
        ],
    },
    {
        "id": "step_71",
        "name": "Comparar correos vs Master Data",
        "shortName": "Diff correos Master Data",
        "description": "Compara un CSV de datos nuevos contra un export de Master Data por correo (case-insensitive). Clasifica en coincidencias a actualizar, sin cambios, y a crear, armando patch_payload/create_payload listos para los pasos de PATCH/POST.",
        "category": "tools",
        "step": 71,
        "script": "71_email_masterdata_diff/email_masterdata_diff.py",
        "requires_vtex": False,
        "inputs": [
            {"name": "archivo1", "type": "file",
             "label": "Export actual de Master Data (.csv, requiere columnas id + email)",
             "required": True, "accept": ".csv", "position": 0, "role": "input_file"},
            {"name": "archivo2", "type": "file",
             "label": "Datos nuevos a evaluar (.csv, ej. salida de 'Datos personales CO' o 'Revisar clientes diarios')",
             "required": True, "accept": ".csv", "position": 1, "role": "input_file"},
            {"name": "output_prefix", "type": "text", "label": "Prefijo de archivos de salida",
             "default": "resultado", "position": 2, "role": "output_file"},
            {"name": "email_col1", "type": "text", "label": "Columna de correo en archivo1",
             "default": "email", "flag": "--email-col1"},
            {"name": "email_col2", "type": "text", "label": "Columna de correo en archivo2",
             "default": "Correo", "flag": "--email-col2"},
            {"name": "encoding", "type": "text", "label": "Encoding CSV",
             "default": "utf-8", "flag": "--encoding"},
        ],
    },
    {
        "id": "step_72",
        "name": "Actualizar Master Data (PATCH)",
        "shortName": "PATCH Master Data",
        "description": "Ejecuta PATCH real contra VTEX Master Data para actualizar documentos existentes, a partir de un CSV con columnas id y patch_payload (salida de 'Comparar correos vs Master Data'). Por defecto ejecuta en dry-run.",
        "category": "tools",
        "step": 72,
        "script": "72_vtex_masterdata_patch_updater/vtex_masterdata_patch_updater.py",
        "requires_vtex": True,
        "inputs": [
            {"name": "input_csv", "type": "file",
             "label": "CSV con columnas id y patch_payload",
             "required": True, "accept": ".csv", "position": 0, "role": "input_file"},
            {"name": "data_entity_name", "type": "text", "label": "Data Entity",
             "default": "CL", "flag": "--data-entity-name"},
            {"name": "id_col", "type": "text", "label": "Columna con el id del documento",
             "default": "id", "flag": "--id-col"},
            {"name": "payload_col", "type": "text", "label": "Columna con el JSON del patch",
             "default": "patch_payload", "flag": "--payload-col"},
            {"name": "dry_run", "type": "checkbox",
             "label": "Dry run (simular sin hacer PATCH reales)",
             "default": True, "flag": "--dry-run"},
            {"name": "delay", "type": "number", "label": "Delay entre requests (seg)",
             "default": 0.5, "flag": "--delay"},
            {"name": "timeout", "type": "number", "label": "Timeout por request (seg)",
             "default": 30, "flag": "--timeout"},
            {"name": "retries", "type": "number", "label": "Reintentos (429/5xx/timeout)",
             "default": 3, "flag": "--retries"},
            {"name": "encoding", "type": "text", "label": "Encoding CSV",
             "default": "utf-8", "flag": "--encoding"},
            {"name": "output", "type": "text", "label": "CSV de errores",
             "default": "errores.csv", "flag": "--output", "role": "output_file"},
            {"name": "report", "type": "text", "label": "Reporte Markdown",
             "default": "reporte.md", "flag": "--report", "role": "output_file"},
            {"name": "log", "type": "text", "label": "Log incremental (progreso fila por fila)",
             "default": "log.csv", "flag": "--log", "role": "output_file"},
        ],
    },
    {
        "id": "step_73",
        "name": "Crear documentos Master Data (POST)",
        "shortName": "POST Master Data",
        "description": "Ejecuta POST real contra VTEX Master Data para crear documentos nuevos, a partir de un CSV con columna create_payload (salida de 'Comparar correos vs Master Data'). Por defecto ejecuta en dry-run. Cuidado: re-ejecutar sobre filas ya creadas genera duplicados.",
        "category": "tools",
        "step": 73,
        "script": "73_vtex_masterdata_document_creator/vtex_masterdata_document_creator.py",
        "requires_vtex": True,
        "inputs": [
            {"name": "input_csv", "type": "file",
             "label": "CSV con columna create_payload",
             "required": True, "accept": ".csv", "position": 0, "role": "input_file"},
            {"name": "data_entity_name", "type": "text", "label": "Data Entity",
             "default": "CL", "flag": "--data-entity-name"},
            {"name": "payload_col", "type": "text", "label": "Columna con el JSON del documento a crear",
             "default": "create_payload", "flag": "--payload-col"},
            {"name": "dry_run", "type": "checkbox",
             "label": "Dry run (simular sin hacer POST reales)",
             "default": True, "flag": "--dry-run"},
            {"name": "delay", "type": "number", "label": "Delay entre requests (seg)",
             "default": 0.5, "flag": "--delay"},
            {"name": "timeout", "type": "number", "label": "Timeout por request (seg)",
             "default": 30, "flag": "--timeout"},
            {"name": "retries", "type": "number", "label": "Reintentos (429/5xx/timeout)",
             "default": 3, "flag": "--retries"},
            {"name": "encoding", "type": "text", "label": "Encoding CSV",
             "default": "utf-8", "flag": "--encoding"},
            {"name": "output", "type": "text", "label": "CSV de errores",
             "default": "errores.csv", "flag": "--output", "role": "output_file"},
            {"name": "report", "type": "text", "label": "Reporte Markdown",
             "default": "reporte.md", "flag": "--report", "role": "output_file"},
            {"name": "log", "type": "text", "label": "Log incremental (progreso fila por fila)",
             "default": "log.csv", "flag": "--log", "role": "output_file"},
        ],
    },
    {
        "id": "step_78",
        "name": "Eliminar documentos Master Data (DELETE)",
        "shortName": "DELETE Master Data",
        "description": "Elimina documentos de Master Data en la cuenta VTEX configurada para tu tenant, a partir de un CSV con columna id (salida de 'Exportar Master Data'). IRREVERSIBLE: exporta primero la entidad completa como respaldo. Por defecto ejecuta en dry-run; el borrado real solo lo pueden ejecutar administradores y exige escribir el nombre de la cuenta.",
        "category": "tools",
        "step": 78,
        "script": "78_vtex_masterdata_document_deleter/vtex_masterdata_document_deleter.py",
        "requires_vtex": True,
        "destructive": True,
        "inputs": [
            {"name": "input_csv", "type": "file",
             "label": "CSV con columna id (export de Master Data)",
             "required": True, "accept": ".csv", "position": 0, "role": "input_file"},
            {"name": "data_entity_name", "type": "text", "label": "Data Entity (sigla, ej. CL)",
             "required": True, "flag": "--data-entity-name"},
            {"name": "id_col", "type": "text", "label": "Columna con el id del documento",
             "default": "id", "flag": "--id-col"},
            {"name": "dry_run", "type": "checkbox",
             "label": "Dry run (simular sin hacer DELETE reales)",
             "default": True, "flag": "--dry-run"},
            {"name": "confirm_account", "type": "text",
             "label": "Nombre de la cuenta VTEX (obligatorio para el borrado real)",
             "flag": "--confirm-account"},
            {"name": "delay", "type": "number", "label": "Delay entre requests (seg)",
             "default": 0.2, "flag": "--delay"},
            {"name": "timeout", "type": "number", "label": "Timeout por request (seg)",
             "default": 30, "flag": "--timeout"},
            {"name": "retries", "type": "number", "label": "Reintentos (429/5xx/timeout)",
             "default": 3, "flag": "--retries"},
            {"name": "encoding", "type": "text", "label": "Encoding CSV",
             "default": "utf-8", "flag": "--encoding"},
            {"name": "output", "type": "text", "label": "CSV de errores",
             "default": "errores.csv", "flag": "--output", "role": "output_file"},
            {"name": "report", "type": "text", "label": "Reporte Markdown",
             "default": "reporte.md", "flag": "--report", "role": "output_file"},
            {"name": "log", "type": "text", "label": "Log incremental (progreso fila por fila)",
             "default": "log.csv", "flag": "--log", "role": "output_file"},
        ],
    },
    {
        "id": "step_79",
        "name": "Carga masiva de productos Seller Portal",
        "shortName": "Carga Seller Portal",
        "description": "Crea productos propios con sus SKUs, imágenes, precio y stock en una cuenta VTEX Seller Portal desde un Excel (una fila por SKU), usando la Catalog API - Seller Portal. Las categorías las define el marketplace. Ejecuta primero 'Solo verificar credenciales' y luego un dry-run.",
        "category": "tools",
        "step": 79,
        "script": "79_vtex_seller_portal_catalog_loader/seller_portal_catalog_loader.py",
        "requires_vtex": True,
        "inputs": [
            {"name": "input_file", "type": "file", "label": "Excel o CSV de productos (una fila por SKU)",
             "required": True, "accept": ".xlsx,.csv", "position": 0, "role": "input_file"},
            {"name": "check", "type": "checkbox",
             "label": "Solo verificar credenciales y permisos (no lee el archivo)", "flag": "--check"},
            {"name": "dry_run", "type": "checkbox",
             "label": "Dry run (validar y simular sin crear nada)", "default": True, "flag": "--dry-run"},
            {"name": "update_existing", "type": "checkbox",
             "label": "Actualizar productos que ya existen (por product_external_id)", "flag": "--update-existing"},
            {"name": "create_missing_brands", "type": "checkbox",
             "label": "Crear marcas que no existan", "flag": "--create-missing-brands"},
            {"name": "skip_price", "type": "checkbox", "label": "No aplicar precios", "flag": "--skip-price"},
            {"name": "skip_stock", "type": "checkbox", "label": "No aplicar stock", "flag": "--skip-stock"},
            {"name": "warehouse_id", "type": "text",
             "label": "Warehouse para stock (vacío = el primero activo)", "flag": "--warehouse-id"},
            {"name": "sheet", "type": "text", "label": "Hoja del Excel (vacío = la primera)", "flag": "--sheet"},
            {"name": "delay", "type": "number", "label": "Delay entre escrituras (seg)",
             "default": 1.0, "flag": "--delay"},
            {"name": "timeout", "type": "number", "label": "Timeout por request (seg)",
             "default": 30, "flag": "--timeout"},
            {"name": "output_dir", "type": "text", "label": "Directorio de salida",
             "default": "seller_portal_output", "flag": "--output-dir", "role": "output_dir"},
        ],
    },
]

TOOLS_BY_ID: Dict[str, Dict] = {t["id"]: t for t in TOOLS}

TENANT_TYPES = ("standard", "seller_portal")

# Herramientas habilitadas por defecto al crear un tenant Seller Portal: el resto
# usa la API clásica de catálogo, que no aplica a cuentas seller.
SELLER_PORTAL_TOOL_IDS = {"step_79"}


def _resolve_tool_readme(tool: Dict[str, Any]) -> Optional[Path]:
    """Resolve a tool's documentation file, or None when it has none.

    Uses the optional "readme" key (relative to PROJECT_ROOT) and falls back to
    README.md inside the tool's script directory. Several tools legitimately
    share a directory — and therefore a README — which is fine: the README
    documents the whole directory.
    """
    rel = tool.get("readme") or str(Path(tool["script"]).parent / "README.md")
    base = PROJECT_ROOT.resolve()
    path = (base / rel).resolve()
    try:
        path.relative_to(base)
    except ValueError:
        return None
    if not path.is_file() or path.suffix.lower() != ".md":
        return None
    return path


# Resolved once at import so /api/tools does not stat 43 files per request.
TOOL_README_PATHS: Dict[str, Optional[Path]] = {
    t["id"]: _resolve_tool_readme(t) for t in TOOLS
}
LEGACY_PIPELINE_TOOL_IDS = {
    "step_01",
    "step_02",
    "step_03",
    "step_04",
    "step_05",
    "step_06",
    "step_07",
    "step_08",
    "step_09",
    "step_11",
    "step_12",
    "step_13",
    "step_14",
    "step_15",
    "step_16",
    "step_17",
    "step_18",
    "step_24",
}

SECTION_CATALOG: List[Dict[str, str]] = [
    {"id": "tools", "label": "Herramientas", "description": "Operaciones disponibles del proyecto."},
    {"id": "config", "label": "Configuración", "description": "Credenciales y ajustes del tenant."},
    {"id": "users", "label": "Usuarios", "description": "Gestión de usuarios del tenant."},
]

DEFAULT_SECTION_ACCESS: Dict[str, bool] = {
    section["id"]: True for section in SECTION_CATALOG
}

# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────


def _section_permission_key(section_id: str) -> str:
    return f"section:{section_id}"


def _tool_permission_key(tool_id: str) -> str:
    return f"tool:{tool_id}"


def _permission_denied_message(label: str) -> str:
    return f"No tienes permisos para acceder a {label.lower()} en esta cuenta."


async def _migrate_legacy_pipeline_permissions() -> None:
    """Preserve tenants that disabled the former sequential workflow section."""
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(TenantModulePermission).where(
                TenantModulePermission.module_key == _section_permission_key("pipeline"),
                TenantModulePermission.enabled.is_(False),
            )
        )
        legacy_rows = list(result.scalars().all())
        if not legacy_rows:
            return

        for legacy_row in legacy_rows:
            permission_map = await _get_tenant_permission_map(legacy_row.tenant_id, db)
            for tool_id in LEGACY_PIPELINE_TOOL_IDS:
                key = _tool_permission_key(tool_id)
                if key not in permission_map:
                    db.add(TenantModulePermission(
                        tenant_id=legacy_row.tenant_id,
                        module_key=key,
                        enabled=False,
                    ))
        await db.commit()


async def _migrate_seller_portal_tool_permissions() -> None:
    """Hide Seller Portal tools from standard tenants (a missing row means enabled)."""
    async with AsyncSessionLocal() as db:
        tenants = (await db.execute(select(Tenant).where(Tenant.tenant_type != "seller_portal"))).scalars().all()
        for tenant in tenants:
            permission_map = await _get_tenant_permission_map(tenant.id, db)
            for tool_id in SELLER_PORTAL_TOOL_IDS:
                key = _tool_permission_key(tool_id)
                if key not in permission_map:
                    db.add(TenantModulePermission(tenant_id=tenant.id, module_key=key, enabled=False))
        await db.commit()


async def _migrate_user_schema() -> None:
    """Keep older PostgreSQL installs compatible with the current User model."""
    if engine.dialect.name != "postgresql":
        return

    async with engine.begin() as conn:
        await conn.execute(text("""
            DO $$
            BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'user_role') THEN
                    CREATE TYPE user_role AS ENUM ('superadmin', 'admin', 'operator');
                END IF;
            END $$;
        """))
        await conn.execute(text("""
            ALTER TABLE users
                ADD COLUMN IF NOT EXISTS email VARCHAR(150),
                ADD COLUMN IF NOT EXISTS role user_role NOT NULL DEFAULT 'operator',
                ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT TRUE,
                ADD COLUMN IF NOT EXISTS created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW()
        """))


async def _migrate_tenant_schema() -> None:
    """Add tenant_type to tenants created before Seller Portal support."""
    if engine.dialect.name != "postgresql":
        return

    async with engine.begin() as conn:
        await conn.execute(text("""
            ALTER TABLE tenants
                ADD COLUMN IF NOT EXISTS tenant_type VARCHAR(30) NOT NULL DEFAULT 'standard'
        """))


async def _migrate_jobs_schema() -> None:
    """
    Keep older PostgreSQL installs compatible with the current Job model.
    `Base.metadata.create_all()` only creates tables that don't exist yet — it never
    alters an existing one, so an install where `jobs` was created with an earlier
    (incomplete) version of the model would otherwise stay broken forever.
    """
    if engine.dialect.name != "postgresql":
        return

    async with engine.begin() as conn:
        await conn.execute(text("""
            ALTER TABLE jobs
                ADD COLUMN IF NOT EXISTS tenant_id INTEGER,
                ADD COLUMN IF NOT EXISTS user_id INTEGER,
                ADD COLUMN IF NOT EXISTS tool_id VARCHAR(100) NOT NULL DEFAULT 'unknown',
                ADD COLUMN IF NOT EXISTS tool_name VARCHAR(200) NOT NULL DEFAULT 'unknown',
                ADD COLUMN IF NOT EXISTS status VARCHAR(20) NOT NULL DEFAULT 'pending',
                ADD COLUMN IF NOT EXISTS created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
                ADD COLUMN IF NOT EXISTS finished_at TIMESTAMP WITHOUT TIME ZONE,
                ADD COLUMN IF NOT EXISTS exit_code INTEGER,
                ADD COLUMN IF NOT EXISTS command TEXT,
                ADD COLUMN IF NOT EXISTS output_files JSON,
                ADD COLUMN IF NOT EXISTS job_dir TEXT NOT NULL DEFAULT ''
        """))
        await conn.execute(text("ALTER TABLE jobs ALTER COLUMN user_id DROP NOT NULL"))

    # tenant_id must be NOT NULL + FK per the Job model (models.py). An install
    # where `jobs` was created before that constraint existed would otherwise have
    # a bare nullable column, which silently lets bad rows through instead of
    # failing fast. Best-effort and isolated in its own try/except: it must never
    # block startup or reconciliation if the server's data doesn't allow it yet.
    try:
        async with engine.begin() as conn:
            await conn.execute(text("UPDATE jobs SET tenant_id = 1 WHERE tenant_id IS NULL"))
            await conn.execute(text("ALTER TABLE jobs ALTER COLUMN tenant_id SET NOT NULL"))
            await conn.execute(text("""
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM information_schema.table_constraints
                        WHERE table_name = 'jobs' AND constraint_name = 'jobs_tenant_id_fkey'
                    ) THEN
                        ALTER TABLE jobs
                            ADD CONSTRAINT jobs_tenant_id_fkey
                            FOREIGN KEY (tenant_id) REFERENCES tenants(id) ON DELETE CASCADE;
                    END IF;
                END $$;
            """))
    except Exception as exc:  # noqa: BLE001
        print(f"[jobs] No se pudo alinear la constraint de tenant_id en jobs: {exc}")


def _permission_catalog() -> Dict[str, Any]:
    return {
        "sections": [
            {
                **section,
                "permission_key": _section_permission_key(section["id"]),
            }
            for section in SECTION_CATALOG
        ],
        "tools": [
            {
                "id": tool["id"],
                "name": tool["name"],
                "shortName": tool["shortName"],
                "category": tool["category"],
                "step": tool.get("step"),
                "permission_key": _tool_permission_key(tool["id"]),
            }
            for tool in TOOLS
        ],
    }


async def _get_tenant_permission_rows(
    tenant_id: int,
    db: AsyncSession,
) -> List[TenantModulePermission]:
    result = await db.execute(
        select(TenantModulePermission).where(TenantModulePermission.tenant_id == tenant_id)
    )
    return list(result.scalars().all())


async def _get_tenant_permission_map(tenant_id: int, db: AsyncSession) -> Dict[str, bool]:
    rows = await _get_tenant_permission_rows(tenant_id, db)
    return {row.module_key: row.enabled for row in rows}


def _serialize_permissions(permission_map: Dict[str, bool]) -> Dict[str, Dict[str, bool]]:
    section_permissions = {
        section["id"]: permission_map.get(_section_permission_key(section["id"]), True)
        for section in SECTION_CATALOG
    }
    tool_permissions = {
        tool["id"]: permission_map.get(_tool_permission_key(tool["id"]), True)
        for tool in TOOLS
    }
    return {"sections": section_permissions, "tools": tool_permissions}


def _all_enabled_permissions() -> Dict[str, Dict[str, bool]]:
    return {
        "sections": dict(DEFAULT_SECTION_ACCESS),
        "tools": {tool["id"]: True for tool in TOOLS},
    }


def _tool_with_access(tool: Dict[str, Any], permission_map: Dict[str, bool], is_superadmin: bool) -> Dict[str, Any]:
    tool_data = dict(tool)
    if is_superadmin:
        tool_data["enabled"] = True
        tool_data["blocked_reason"] = None
        return tool_data

    section_id = "tools"
    section_enabled = permission_map.get(_section_permission_key(section_id), True)
    tool_enabled = permission_map.get(_tool_permission_key(tool["id"]), True)
    enabled = section_enabled and tool_enabled

    if not section_enabled:
        blocked_reason = _permission_denied_message("Herramientas")
    elif not tool_enabled:
        blocked_reason = _permission_denied_message(tool["shortName"])
    else:
        blocked_reason = None

    tool_data["enabled"] = enabled
    tool_data["blocked_reason"] = blocked_reason
    return tool_data


def _visible_tools_for_user(
    tools: List[Dict[str, Any]],
    permission_map: Dict[str, bool],
    is_superadmin: bool,
) -> List[Dict[str, Any]]:
    visible_tools: List[Dict[str, Any]] = []
    for tool in tools:
        tool_access = _tool_with_access(tool, permission_map, is_superadmin)
        if not tool_access["enabled"]:
            continue
        tool_data = dict(tool)
        tool_data["enabled"] = True
        tool_data["has_readme"] = TOOL_README_PATHS.get(tool["id"]) is not None
        visible_tools.append(tool_data)
    return visible_tools


async def _ensure_section_access(section_id: str, user: User, db: AsyncSession) -> Optional[JSONResponse]:
    if user.role == UserRole.superadmin:
        return None
    permission_map = await _get_tenant_permission_map(user.tenant_id, db)
    enabled = permission_map.get(_section_permission_key(section_id), True)
    if enabled:
        return None
    section = next((item for item in SECTION_CATALOG if item["id"] == section_id), None)
    label = section["label"] if section else section_id
    return JSONResponse(
        status_code=403,
        content={"error": _permission_denied_message(label)},
    )

def _send_to_buffer(job_id: str, msg: Dict) -> None:
    log_buffer.setdefault(job_id, []).append(msg)


async def _broadcast(job_id: str, msg: Dict) -> None:
    """Broadcast a message to all WebSocket clients watching this job."""
    _send_to_buffer(job_id, msg)
    dead = []
    for ws in ws_clients.get(job_id, []):
        try:
            await ws.send_json(msg)
        except Exception:
            dead.append(ws)
    for ws in dead:
        ws_clients.get(job_id, []).remove(ws)


def _parse_progress_line(text: str) -> Optional[Dict[str, Any]]:
    if not text.startswith(STEP_67_PROGRESS_PREFIX):
        return None
    raw_payload = text[len(STEP_67_PROGRESS_PREFIX):].strip()
    try:
        parsed = json.loads(raw_payload)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    return {
        key: value
        for key, value in parsed.items()
        if key in STEP_67_PROGRESS_FIELDS
    }


def _get_env() -> Dict[str, str]:
    if ENV_FILE.exists():
        return dict(dotenv_values(str(ENV_FILE)))
    return {}


def _vtex_configured() -> bool:
    env = _get_env()
    return all(env.get(k) for k in ["X-VTEX-API-AppKey", "X-VTEX-API-AppToken", "VTEX_ACCOUNT_NAME"])


def _build_command(tool: Dict, params: Dict[str, str], file_paths: Dict[str, str]) -> List[str]:
    """
    Build the subprocess command list for a tool execution.

    params: field_name → value string
    file_paths: field_name → absolute path of uploaded file
    """
    # Merge all values: file paths take precedence for file inputs
    values: Dict[str, Any] = {}
    for inp in tool["inputs"]:
        name = inp["name"]
        if inp["type"] == "file":
            if name in file_paths:
                values[name] = file_paths[name]
        elif inp["type"] == "checkbox":
            values[name] = name in params and params[name] in ("true", "1", "on", "yes")
        elif inp["type"] == "number":
            raw = params.get(name)
            if raw is not None and raw != "":
                values[name] = raw
            elif "default" in inp:
                values[name] = str(inp["default"])
        else:
            raw = params.get(name)
            if raw is not None and raw != "":
                values[name] = raw
            elif "default" in inp:
                values[name] = str(inp["default"])

    cmd = [PYTHON_EXEC, str(PROJECT_ROOT / tool["script"])]

    # Collect positional args sorted by position
    positional: Dict[int, str] = {}
    for inp in tool["inputs"]:
        name = inp["name"]
        if "position" in inp and "flag" not in inp:
            if name in values and values[name] is not None:
                positional[inp["position"]] = str(values[name])

    for pos in sorted(positional.keys()):
        cmd.append(positional[pos])

    # Flagged args
    for inp in tool["inputs"]:
        name = inp["name"]
        flag = inp.get("flag")
        if not flag:
            continue
        if inp["type"] == "checkbox":
            if values.get(name):
                cmd.append(flag)
        else:
            val = values.get(name)
            if val is not None and str(val) != "":
                cmd.extend([flag, str(val)])

    return cmd


async def _persist_job(job: Dict[str, Any]) -> None:
    """
    Write-through de un job en memoria hacia la tabla `jobs` en Postgres.

    Se llama en cada transición de estado (creación, running, terminal) para que
    el job siga siendo consultable/descargable después de un reinicio del proceso
    backend, aunque `jobs`/`log_buffer` (solo en memoria) se hayan vaciado.
    Defensivo a propósito: un fallo de persistencia no debe interrumpir la
    ejecución del job ni el broadcast de logs en curso.
    """
    try:
        async with AsyncSessionLocal() as session:
            existing = await session.get(Job, job["id"])
            finished_at = job.get("finished_at")
            if isinstance(finished_at, str):
                finished_at = datetime.fromisoformat(finished_at)
            created_at = job.get("created_at")
            if isinstance(created_at, str):
                created_at = datetime.fromisoformat(created_at)

            if existing is None:
                existing = Job(id=job["id"])
                session.add(existing)

            existing.tenant_id = job.get("tenant_id")
            existing.user_id = job.get("user_id")
            existing.tool_id = job.get("tool_id")
            existing.tool_name = job.get("tool_name")
            existing.status = job.get("status")
            if created_at is not None:
                existing.created_at = created_at
            existing.finished_at = finished_at
            existing.exit_code = job.get("exit_code")
            existing.command = json.dumps(job.get("command")) if job.get("command") else None
            existing.output_files = job.get("output_files") or []
            existing.job_dir = job.get("job_dir")

            await session.commit()
    except Exception as exc:  # noqa: BLE001
        print(f"[jobs] No se pudo persistir el job {job.get('id')} en DB: {exc}")


async def _get_job_from_db(job_id: str, db: AsyncSession) -> Optional[Dict[str, Any]]:
    """
    Fallback de lectura para cuando `jobs.get(job_id)` es None — típicamente
    porque el proceso backend se reinició (deploy) y perdió el estado en memoria,
    pero el job y sus archivos de salida siguen intactos en disco/DB.
    """
    row = await db.get(Job, job_id)
    if row is None:
        return None
    return {
        "id": row.id,
        "tenant_id": row.tenant_id,
        "user_id": row.user_id,
        "tool_id": row.tool_id,
        "tool_name": row.tool_name,
        "status": row.status,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "finished_at": row.finished_at.isoformat() if row.finished_at else None,
        "exit_code": row.exit_code,
        "command": json.loads(row.command) if row.command else None,
        "output_files": row.output_files or [],
        "job_dir": row.job_dir,
    }


def _collect_output_files(job_dir: Path) -> List[str]:
    """Return generated files as relative POSIX paths, excluding uploaded inputs."""
    output_files = []
    for path in job_dir.rglob("*"):
        if not path.is_file():
            continue
        rel_path = path.relative_to(job_dir)
        if rel_path.parts and rel_path.parts[0].startswith("_input_"):
            continue
        output_files.append(rel_path.as_posix())
    return sorted(output_files)


def _iter_orphan_job_dirs(existing_ids: set[str]) -> List[Tuple[int, Path, bool]]:
    """Return job directories from current and legacy on-disk layouts."""
    candidates: List[Tuple[int, Path, bool]] = []
    if not JOBS_BASE.exists():
        return candidates

    for entry in JOBS_BASE.iterdir():
        if not entry.is_dir():
            continue

        if entry.name.isdigit():
            tenant_id = int(entry.name)
            for job_dir in entry.iterdir():
                if job_dir.is_dir() and job_dir.name not in existing_ids:
                    candidates.append((tenant_id, job_dir, False))
            continue

        # Legacy layout before tenant isolation: /tmp/vtex_webapp/{job_id}/.
        if entry.name not in existing_ids:
            candidates.append((LEGACY_JOB_TENANT_ID, entry, True))

    return candidates


async def _reconcile_orphaned_jobs(
    fallback_tenant_id: Optional[int] = None,
    fallback_user_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Recupera directorios de job en `/tmp/vtex_webapp/{tenant_id}/{job_id}/` y en
    el layout antiguo `/tmp/vtex_webapp/{job_id}/` que no tienen fila en la tabla
    `jobs` — típicamente porque corrieron con una versión del backend anterior a
    la persistencia en DB, o porque un reinicio del backend (deploy) mató el
    proceso antes de que terminara y nunca llegó a persistirse.
    Los archivos ya están en disco; esto solo los hace visibles/descargables/
    borrables de nuevo desde la UI. Una carpeta sin archivos de salida generados
    (solo el `_input_*` subido) se recupera igual, marcada como `failed`, para que
    al menos sea visible y se pueda borrar desde la UI en vez de solo por SSH.

    Corre una vez en cada arranque (y bajo demanda vía POST /api/jobs/reconcile).
    Cada carpeta se persiste en su propia transacción para que una fila
    problemática no descarte las demás recuperadas en la misma corrida; es
    defensiva y no debe impedir que el backend levante si algo falla.
    """
    recovered = 0
    failed = 0
    errors: List[Dict[str, str]] = []
    try:
        async with AsyncSessionLocal() as session:
            existing_ids = set((await session.execute(select(Job.id))).scalars().all())
            tenant_ids = set((await session.execute(select(Tenant.id))).scalars().all())
            default_tenant_id = fallback_tenant_id if fallback_tenant_id in tenant_ids else None
            if default_tenant_id is None and tenant_ids:
                default_tenant_id = min(tenant_ids)

            for tenant_id, job_dir, is_legacy in _iter_orphan_job_dirs(existing_ids):
                try:
                    resolved_tenant_id = tenant_id if tenant_id in tenant_ids else default_tenant_id
                    if resolved_tenant_id is None:
                        raise ValueError("No hay tenants registrados para asociar el job recuperado")

                    output_files = _collect_output_files(job_dir)
                    has_output = bool(output_files)
                    mtime = datetime.fromtimestamp(job_dir.stat().st_mtime)
                    session.add(Job(
                        id=job_dir.name,
                        tenant_id=resolved_tenant_id,
                        user_id=fallback_user_id,
                        tool_id="unknown",
                        tool_name="Job recuperado legado" if is_legacy else (
                            "Job recuperado" if has_output else "Job recuperado (sin salida)"
                        ),
                        status="completed" if has_output else "failed",
                        created_at=mtime,
                        finished_at=mtime,
                        exit_code=None,
                        command=None,
                        output_files=output_files,
                        job_dir=str(job_dir),
                    ))
                    await session.commit()
                    existing_ids.add(job_dir.name)
                    recovered += 1
                except Exception as exc:  # noqa: BLE001
                    await session.rollback()
                    failed += 1
                    message = str(exc)
                    if len(errors) < 5:
                        errors.append({"path": str(job_dir), "error": message})
                    print(f"[jobs] No se pudo recuperar el job huérfano {job_dir}: {message}")

            if recovered:
                print(f"[jobs] Recuperados {recovered} job(s) huérfanos desde disco.")
    except Exception as exc:  # noqa: BLE001
        message = str(exc)
        errors.append({"path": str(JOBS_BASE), "error": message})
        print(f"[jobs] Reconciliación de jobs huérfanos falló: {message}")
    return {"recovered": recovered, "failed": failed, "errors": errors}


async def _run_job(
    job_id: str,
    tool: Dict,
    cmd: List[str],
    job_dir: Path,
    tenant_env: Optional[Dict[str, str]] = None,
) -> None:
    """Run the script as a subprocess and stream output to WebSocket clients."""
    job = jobs[job_id]
    job["status"] = "running"
    job["command"] = cmd
    await _persist_job(job)

    await _broadcast(job_id, {"type": "status", "status": "running"})
    await _broadcast(job_id, {"type": "log", "stream": "system",
                               "text": f"$ {' '.join(cmd)}\n"})
    if tool.get("destructive"):
        target = (tenant_env or {}).get("VTEX_ACCOUNT_NAME", "(desconocida)")
        await _broadcast(job_id, {"type": "log", "stream": "system",
                                   "text": f"⚠️  Cuenta VTEX destino: {target}\n"})

    # Las credenciales del tenant sobreescriben las del entorno global
    subprocess_env = {**os.environ, "PYTHONUNBUFFERED": "1", **(tenant_env or {})}

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(PROJECT_ROOT),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=subprocess_env,
        )
        job["pid"] = proc.pid

        async def read_stream(stream, stream_name: str):
            while True:
                line = await stream.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace")
                if stream_name == "stdout":
                    progress = _parse_progress_line(text)
                    if progress is not None:
                        await _broadcast(job_id, {"type": "progress", "progress": progress})
                        continue
                await _broadcast(job_id, {"type": "log", "stream": stream_name, "text": text})

        await asyncio.gather(
            read_stream(proc.stdout, "stdout"),
            read_stream(proc.stderr, "stderr"),
        )
        await proc.wait()
        exit_code = proc.returncode
    except Exception as exc:
        await _broadcast(job_id, {"type": "log", "stream": "stderr",
                                   "text": f"\n[ERROR] {exc}\n"})
        exit_code = -1

    # Collect output files from job_dir, including nested tool output folders.
    output_files = _collect_output_files(job_dir)

    job["exit_code"] = exit_code
    job["status"] = "completed" if exit_code == 0 else "failed"
    job["finished_at"] = datetime.utcnow().isoformat()
    job["output_files"] = output_files
    await _persist_job(job)

    await _broadcast(job_id, {"type": "outputs", "files": output_files})
    await _broadcast(job_id, {
        "type": "status",
        "status": job["status"],
        "exit_code": exit_code,
    })


# ─────────────────────────────────────────────────────────────────────────────
# Helpers internos para tenant config
# ─────────────────────────────────────────────────────────────────────────────

async def _get_tenant_config(tenant_id: int, db: AsyncSession) -> Optional[TenantConfig]:
    result = await db.execute(
        select(TenantConfig).where(TenantConfig.tenant_id == tenant_id)
    )
    return result.scalar_one_or_none()


def _build_tenant_env(tc: Optional[TenantConfig]) -> Dict[str, str]:
    """Construye el dict de env vars para el subprocess a partir del TenantConfig."""
    env: Dict[str, str] = {}
    if not tc:
        return env
    mapping = {
        "X-VTEX-API-AppKey":     tc.vtex_api_key,
        "X-VTEX-API-AppToken":   tc.vtex_api_token,
        "VTEX_ACCOUNT_NAME":     tc.vtex_account_name,
        "VTEX_ENVIRONMENT":      tc.vtex_environment,
        "FTP_SERVER":            tc.ftp_server,
        "FTP_USER":              tc.ftp_user,
        "FTP_PASSWORD":          tc.ftp_password,
        "FTP_PORT":              str(tc.ftp_port) if tc.ftp_port else None,
        "LAMBDA1_FUNCTION_NAME": tc.lambda_function,
        "AWS_REGION":            tc.aws_region,
    }
    # Campos que van cifrados con Fernet
    encrypted_fields = {"X-VTEX-API-AppToken", "FTP_PASSWORD"}
    for key, value in mapping.items():
        if value:
            env[key] = decrypt_value(value) if key in encrypted_fields else value
    return env


def _tenant_vtex_configured(tc: Optional[TenantConfig]) -> bool:
    return bool(tc and tc.vtex_api_key and tc.vtex_api_token and tc.vtex_account_name)


def _tenant_ftp_configured(tc: Optional[TenantConfig]) -> bool:
    return bool(tc and tc.ftp_server and tc.ftp_user and tc.ftp_password)


# ─────────────────────────────────────────────────────────────────────────────
# Auth endpoints  (públicos — sin JWT requerido)
# ─────────────────────────────────────────────────────────────────────────────

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _normalize_email(value: Optional[str]) -> str:
    return (value or "").strip().lower()


async def _email_taken(email: str, tenant_id: int, exclude_user_id: Optional[int], db: AsyncSession) -> bool:
    """El email identifica al usuario en el login, así que es único dentro de cada tenant."""
    query = select(User.id).where(User.tenant_id == tenant_id, func.lower(func.trim(User.email)) == _normalize_email(email))
    if exclude_user_id is not None:
        query = query.where(User.id != exclude_user_id)
    return (await db.execute(query)).first() is not None


async def _session_payload(user: User, tenant: Optional[Tenant], db: AsyncSession) -> Dict[str, Any]:
    """Datos de sesión que consume el frontend (login, me, cambio de cuenta)."""
    if user.role == UserRole.superadmin:
        permissions = _all_enabled_permissions()
    else:
        permissions = _serialize_permissions(await _get_tenant_permission_map(user.tenant_id, db))
    return {
        "id":          user.id,
        "username":    user.username,
        "email":       user.email,
        "role":        user.role.value,
        "tenant_id":   user.tenant_id,
        "tenant_slug": tenant.slug if tenant else None,
        "tenant_name": tenant.name if tenant else None,
        "tenant_type": tenant.tenant_type if tenant else None,
        "permissions": permissions,
    }


def _account_summary(user: User, tenant: Tenant) -> Dict[str, Any]:
    return {
        "user_id":     user.id,
        "username":    user.username,
        "role":        user.role.value,
        "tenant_id":   tenant.id,
        "tenant_slug": tenant.slug,
        "tenant_name": tenant.name,
    }


async def _active_accounts(user_ids: List[int], db: AsyncSession) -> List[Tuple[User, Tenant]]:
    """Usuarios activos (de tenants activos) dentro de user_ids, ordenados por tenant."""
    if not user_ids:
        return []
    result = await db.execute(
        select(User, Tenant)
        .join(Tenant, Tenant.id == User.tenant_id)
        .where(User.id.in_(user_ids), User.is_active == True, Tenant.is_active == True)
        .order_by(Tenant.name)
    )
    return [(row.User, row.Tenant) for row in result.all()]


async def _issue_session(user: User, tenant: Tenant, accounts: List[int], db: AsyncSession) -> Dict[str, Any]:
    token = create_access_token(user.id, user.tenant_id, user.role.value, accounts=accounts)
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": await _session_payload(user, tenant, db),
    }


@app.post("/auth/login")
async def login(body: Dict[str, str], db: AsyncSession = Depends(get_db)):
    """
    Login con email + password.
    El mismo email puede existir en varios tenants (una fila User por tenant):
      - 1 cuenta válida  → retorna el JWT de sesión directamente.
      - 2+ cuentas       → retorna un selection_token + la lista de cuentas para elegir.
    """
    email    = _normalize_email(body.get("email"))
    password = body.get("password") or ""
    if not email or not password:
        return JSONResponse(status_code=401, content={"error": "Credenciales incorrectas"})

    result = await db.execute(
        select(User, Tenant)
        .join(Tenant, Tenant.id == User.tenant_id)
        .where(func.lower(func.trim(User.email)) == email, User.is_active == True, Tenant.is_active == True)
        .order_by(Tenant.name)
    )
    accounts = [
        (row.User, row.Tenant) for row in result.all()
        if verify_password(password, row.User.hashed_password)
    ]
    if not accounts:
        return JSONResponse(status_code=401, content={"error": "Credenciales incorrectas"})

    account_ids = [u.id for u, _ in accounts]
    if len(accounts) == 1:
        user, tenant = accounts[0]
        return await _issue_session(user, tenant, account_ids, db)

    return {
        "requires_account_selection": True,
        "selection_token": create_selection_token(account_ids),
        "accounts": [_account_summary(u, t) for u, t in accounts],
    }


@app.post("/auth/select-account")
async def select_account(body: Dict[str, Any], db: AsyncSession = Depends(get_db)):
    """Completa el login eligiendo una de las cuentas devueltas por /auth/login."""
    try:
        payload  = decode_token(str(body.get("selection_token") or ""))
        user_ids = [int(uid) for uid in payload["user_ids"]]
        user_id  = int(body.get("user_id"))
        if payload.get("type") != SELECTION_TOKEN_TYPE:
            raise ValueError("type")
    except (JWTError, KeyError, TypeError, ValueError):
        return JSONResponse(status_code=401, content={"error": "La selección expiró, vuelve a iniciar sesión"})

    if user_id not in user_ids:
        return JSONResponse(status_code=403, content={"error": "Cuenta no disponible"})
    accounts = await _active_accounts(user_ids, db)
    match = next(((u, t) for u, t in accounts if u.id == user_id), None)
    if not match:
        return JSONResponse(status_code=403, content={"error": "Cuenta no disponible"})
    return await _issue_session(match[0], match[1], [u.id for u, _ in accounts], db)


@app.get("/auth/me")
async def me(current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    t_result = await db.execute(select(Tenant).where(Tenant.id == current_user.tenant_id))
    return await _session_payload(current_user, t_result.scalar_one_or_none(), db)


@app.get("/auth/accounts")
async def my_accounts(
    payload: Dict[str, Any] = Depends(get_token_payload),
    db: AsyncSession = Depends(get_db),
):
    """Cuentas a las que el usuario puede cambiar sin volver a ingresar la contraseña."""
    accounts = await _active_accounts([int(uid) for uid in payload.get("acct", [])], db)
    return {"accounts": [_account_summary(u, t) for u, t in accounts]}


@app.post("/auth/switch-account")
async def switch_account(
    body: Dict[str, Any],
    payload: Dict[str, Any] = Depends(get_token_payload),
    db: AsyncSession = Depends(get_db),
):
    try:
        user_id = int(body.get("user_id"))
    except (TypeError, ValueError):
        return JSONResponse(status_code=400, content={"error": "user_id inválido"})
    allowed  = [int(uid) for uid in payload.get("acct", [])]
    if user_id not in allowed:
        return JSONResponse(status_code=403, content={"error": "Cuenta no disponible"})
    accounts = await _active_accounts(allowed, db)
    match = next(((u, t) for u, t in accounts if u.id == user_id), None)
    if not match:
        return JSONResponse(status_code=403, content={"error": "Cuenta no disponible"})
    return await _issue_session(match[0], match[1], [u.id for u, _ in accounts], db)


@app.post("/auth/change-password")
async def change_password(
    body: Dict[str, str],
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    current  = body.get("current_password", "")
    new_pass = body.get("new_password", "")
    if not verify_password(current, current_user.hashed_password):
        return JSONResponse(status_code=400, content={"error": "Contraseña actual incorrecta"})
    if len(new_pass) < 8:
        return JSONResponse(status_code=400, content={"error": "La contraseña debe tener al menos 8 caracteres"})

    # Mantener una sola contraseña por persona: se actualizan también las otras
    # cuentas con el mismo email que compartían la contraseña actual.
    target_ids = [current_user.id]
    email = _normalize_email(current_user.email)
    if email:
        result = await db.execute(
            select(User).where(func.lower(func.trim(User.email)) == email, User.id != current_user.id)
        )
        target_ids += [u.id for u in result.scalars().all() if verify_password(current, u.hashed_password)]

    await db.execute(
        sa_update(User).where(User.id.in_(target_ids)).values(hashed_password=hash_password(new_pass))
    )
    await db.commit()
    return {"ok": True}


# ─────────────────────────────────────────────────────────────────────────────
# Gestión de usuarios  (admin de su tenant / superadmin global)
# ─────────────────────────────────────────────────────────────────────────────

@app.get("/api/users")
async def list_users(
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Admin ve usuarios de su tenant. Superadmin puede ver todos."""
    denied = await _ensure_section_access("users", current_user, db)
    if denied:
        return denied
    query = select(User, Tenant.slug, Tenant.name).join(Tenant, User.tenant_id == Tenant.id)
    if current_user.role != UserRole.superadmin:
        query = query.where(User.tenant_id == current_user.tenant_id)
    rows = (await db.execute(query)).all()
    return {
        "users": [
            {
                "id":          r.User.id,
                "username":    r.User.username,
                "email":       r.User.email,
                "role":        r.User.role.value,
                "is_active":   r.User.is_active,
                "tenant_id":   r.User.tenant_id,
                "tenant_slug": r.slug,
                "tenant_name": r.name,
                "created_at":  r.User.created_at.isoformat(),
            }
            for r in rows
        ]
    }


@app.get("/api/access")
async def access_overview(
    _: User = Depends(require_superadmin),
    db: AsyncSession = Depends(get_db),
):
    tenants = (await db.execute(select(Tenant).order_by(Tenant.name.asc()))).scalars().all()
    user_rows = (
        await db.execute(
            select(User, Tenant.slug, Tenant.name)
            .join(Tenant, User.tenant_id == Tenant.id)
            .order_by(Tenant.name.asc(), User.username.asc())
        )
    ).all()
    permission_rows = (
        await db.execute(select(TenantModulePermission))
    ).scalars().all()

    permissions_by_tenant: Dict[int, Dict[str, bool]] = {}
    for row in permission_rows:
        permissions_by_tenant.setdefault(row.tenant_id, {})[row.module_key] = row.enabled

    users_by_tenant: Dict[int, List[Dict[str, Any]]] = {}
    for row in user_rows:
        users_by_tenant.setdefault(row.User.tenant_id, []).append({
            "id": row.User.id,
            "username": row.User.username,
            "email": row.User.email,
            "role": row.User.role.value,
            "is_active": row.User.is_active,
            "tenant_id": row.User.tenant_id,
            "tenant_slug": row.slug,
            "tenant_name": row.name,
            "created_at": row.User.created_at.isoformat(),
        })

    return {
        "catalog": _permission_catalog(),
        "tenants": [
            {
                "id": tenant.id,
                "name": tenant.name,
                "slug": tenant.slug,
                "tenant_type": tenant.tenant_type,
                "is_active": tenant.is_active,
                "users": users_by_tenant.get(tenant.id, []),
                "permissions": _serialize_permissions(permissions_by_tenant.get(tenant.id, {})),
            }
            for tenant in tenants
        ],
    }


@app.put("/api/access/{tenant_id}")
async def update_tenant_access(
    tenant_id: int,
    body: Dict[str, Any],
    _: User = Depends(require_superadmin),
    db: AsyncSession = Depends(get_db),
):
    tenant = (
        await db.execute(select(Tenant).where(Tenant.id == tenant_id))
    ).scalar_one_or_none()
    if not tenant:
        return JSONResponse(status_code=404, content={"error": "Tenant no encontrado"})

    permission_updates = body.get("permissions")
    if not isinstance(permission_updates, dict):
        return JSONResponse(status_code=400, content={"error": "permissions debe ser un objeto"})

    valid_keys = {
        _section_permission_key(section["id"]) for section in SECTION_CATALOG
    } | {
        _tool_permission_key(tool["id"]) for tool in TOOLS
    }
    bool_updates = {
        key: bool(value)
        for key, value in permission_updates.items()
        if key in valid_keys
    }

    existing_rows = await _get_tenant_permission_rows(tenant_id, db)
    rows_by_key = {row.module_key: row for row in existing_rows}

    for key, enabled in bool_updates.items():
        row = rows_by_key.get(key)
        if row:
            row.enabled = enabled
            row.updated_at = datetime.utcnow()
        else:
            db.add(TenantModulePermission(
                tenant_id=tenant_id,
                module_key=key,
                enabled=enabled,
            ))

    await db.commit()
    permission_map = await _get_tenant_permission_map(tenant_id, db)
    return {"ok": True, "permissions": _serialize_permissions(permission_map)}


@app.post("/api/users")
async def create_user(
    body: Dict[str, Any],
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    denied = await _ensure_section_access("users", current_user, db)
    if denied:
        return denied
    username = (body.get("username") or "").strip()
    password = body.get("password") or ""
    email    = _normalize_email(body.get("email"))
    role_str = body.get("role", "operator")

    # Validaciones
    if not username or not password or not email:
        return JSONResponse(status_code=400, content={"error": "username, email y password son requeridos"})
    if not _EMAIL_RE.match(email):
        return JSONResponse(status_code=400, content={"error": "Email inválido"})
    if len(password) < 8:
        return JSONResponse(status_code=400, content={"error": "La contraseña debe tener al menos 8 caracteres"})

    # Rol: admin solo puede crear operator/admin dentro de su tenant
    try:
        role = UserRole(role_str)
    except ValueError:
        return JSONResponse(status_code=400, content={"error": f"Rol inválido: {role_str}"})
    if current_user.role == UserRole.admin and role == UserRole.superadmin:
        return JSONResponse(status_code=403, content={"error": "No puedes crear un superadmin"})

    # Tenant: admin usa el suyo, superadmin puede especificar tenant_id
    tenant_id = current_user.tenant_id
    if current_user.role == UserRole.superadmin and "tenant_id" in body:
        tenant_id = int(body["tenant_id"])

    # Verificar duplicado
    dup = await db.execute(
        select(User).where(User.tenant_id == tenant_id, User.username == username)
    )
    if dup.scalar_one_or_none():
        return JSONResponse(status_code=409, content={"error": "El usuario ya existe en este tenant"})
    if await _email_taken(email, tenant_id, None, db):
        return JSONResponse(status_code=409, content={"error": "Ese email ya existe en esta cuenta"})

    new_user = User(
        tenant_id=tenant_id,
        username=username,
        email=email,
        hashed_password=hash_password(password),
        role=role,
    )
    db.add(new_user)
    await db.commit()
    await db.refresh(new_user)
    return {"ok": True, "id": new_user.id}


def _can_manage_credentials(current_user: User, target: User) -> bool:
    """Superadmin: cualquiera. Admin: operadores de su tenant y él mismo (no otros admins)."""
    if current_user.role == UserRole.superadmin:
        return True
    return target.role == UserRole.operator or target.id == current_user.id


def _can_manage_user(current_user: User, target: User) -> bool:
    """Activar/desactivar y cambiar rol. Superadmin: cualquiera. Admin: solo operadores (no a sí mismo)."""
    if current_user.role == UserRole.superadmin:
        return True
    return target.role == UserRole.operator and target.id != current_user.id


@app.put("/api/users/{user_id}")
async def update_user(
    user_id: int,
    body: Dict[str, Any],
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    denied = await _ensure_section_access("users", current_user, db)
    if denied:
        return denied
    result = await db.execute(select(User).where(User.id == user_id))
    target = result.scalar_one_or_none()
    if not target:
        return JSONResponse(status_code=404, content={"error": "Usuario no encontrado"})
    # Admin solo puede modificar usuarios de su tenant
    if current_user.role == UserRole.admin and target.tenant_id != current_user.tenant_id:
        return JSONResponse(status_code=403, content={"error": "Sin permisos"})

    if "is_active" in body:
        if target.id == current_user.id:
            return JSONResponse(status_code=400, content={"error": "No puedes desactivar tu propio usuario"})
        if not _can_manage_user(current_user, target):
            return JSONResponse(status_code=403, content={"error": "Solo puedes activar o desactivar operadores"})
        target.is_active = bool(body["is_active"])
    if "email" in body:
        if not _can_manage_credentials(current_user, target):
            return JSONResponse(status_code=403, content={"error": "Solo puedes editar el email de operadores o el tuyo"})
        new_email = _normalize_email(body["email"])
        if not new_email:
            return JSONResponse(status_code=400, content={"error": "El email es obligatorio"})
        if not _EMAIL_RE.match(new_email):
            return JSONResponse(status_code=400, content={"error": "Email inválido"})
        if await _email_taken(new_email, target.tenant_id, target.id, db):
            return JSONResponse(status_code=409, content={"error": "Ese email ya existe en esta cuenta"})
        target.email = new_email
    if "role" in body:
        if target.id == current_user.id:
            return JSONResponse(status_code=400, content={"error": "No puedes cambiar tu propio rol"})
        if not _can_manage_user(current_user, target):
            return JSONResponse(status_code=403, content={"error": "Solo puedes cambiar el rol de operadores"})
        try:
            new_role = UserRole(body["role"])
        except ValueError:
            return JSONResponse(status_code=400, content={"error": "Rol inválido"})
        if current_user.role == UserRole.admin and new_role == UserRole.superadmin:
            return JSONResponse(status_code=403, content={"error": "No puedes asignar superadmin"})
        target.role = new_role
    if "tenant_id" in body:
        if current_user.role != UserRole.superadmin:
            return JSONResponse(status_code=403, content={"error": "Solo superadmin puede mover usuarios entre tenants"})
        if target.id == current_user.id:
            return JSONResponse(status_code=400, content={"error": "No puedes mover tu propio usuario"})
        try:
            new_tenant_id = int(body["tenant_id"])
        except (TypeError, ValueError):
            return JSONResponse(status_code=400, content={"error": "tenant_id inválido"})
        tenant = (
            await db.execute(select(Tenant).where(Tenant.id == new_tenant_id))
        ).scalar_one_or_none()
        if not tenant:
            return JSONResponse(status_code=404, content={"error": "Tenant destino no encontrado"})
        duplicate = (
            await db.execute(
                select(User).where(
                    User.tenant_id == new_tenant_id,
                    User.username == target.username,
                    User.id != target.id,
                )
            )
        ).scalar_one_or_none()
        if duplicate:
            return JSONResponse(status_code=409, content={"error": "Ya existe un usuario con ese nombre en el tenant destino"})
        if target.email and await _email_taken(target.email, new_tenant_id, target.id, db):
            return JSONResponse(status_code=409, content={"error": "Ya existe un usuario con ese email en el tenant destino"})
        target.tenant_id = new_tenant_id
    if "password" in body and body["password"]:
        # La propia se cambia en /auth/change-password, que exige la contraseña actual
        if target.id == current_user.id and current_user.role != UserRole.superadmin:
            return JSONResponse(status_code=400, content={"error": "Usa cambiar contraseña (requiere la actual)"})
        if not _can_manage_credentials(current_user, target):
            return JSONResponse(status_code=403, content={"error": "Solo puedes cambiar la contraseña de operadores"})
        if len(body["password"]) < 8:
            return JSONResponse(status_code=400, content={"error": "Contraseña muy corta"})
        target.hashed_password = hash_password(body["password"])

    await db.commit()
    return {"ok": True}


# ─────────────────────────────────────────────────────────────────────────────
# Gestión de tenants  (solo superadmin)
# ─────────────────────────────────────────────────────────────────────────────

@app.get("/api/tenants")
async def list_tenants(
    _: User = Depends(require_superadmin),
    db: AsyncSession = Depends(get_db),
):
    rows = (await db.execute(select(Tenant))).scalars().all()
    return {
        "tenants": [
            {
                "id":         t.id,
                "name":       t.name,
                "slug":       t.slug,
                "tenant_type": t.tenant_type,
                "is_active":  t.is_active,
                "created_at": t.created_at.isoformat(),
            }
            for t in rows
        ]
    }


@app.post("/api/tenants")
async def create_tenant(
    body: Dict[str, Any],
    _: User = Depends(require_superadmin),
    db: AsyncSession = Depends(get_db),
):
    name = (body.get("name") or "").strip()
    slug = (body.get("slug") or "").strip().lower()
    if not name or not slug:
        return JSONResponse(status_code=400, content={"error": "name y slug son requeridos"})
    tenant_type = (body.get("tenant_type") or "standard").strip()
    if tenant_type not in TENANT_TYPES:
        return JSONResponse(status_code=400, content={"error": "tenant_type inválido"})
    dup = await db.execute(select(Tenant).where(Tenant.slug == slug))
    if dup.scalar_one_or_none():
        return JSONResponse(status_code=409, content={"error": "El slug ya existe"})
    tenant = Tenant(name=name, slug=slug, tenant_type=tenant_type)
    db.add(tenant)
    # Un seller solo opera la carga Seller Portal y un tenant estándar no la ve;
    # cualquier herramienta se puede volver a habilitar en Accesos
    await db.flush()
    for tool in TOOLS:
        if (tool["id"] in SELLER_PORTAL_TOOL_IDS) != (tenant_type == "seller_portal"):
            db.add(TenantModulePermission(
                tenant_id=tenant.id,
                module_key=_tool_permission_key(tool["id"]),
                enabled=False,
            ))
    await db.commit()
    await db.refresh(tenant)
    return {"ok": True, "id": tenant.id}


@app.put("/api/tenants/{tenant_id}")
async def update_tenant(
    tenant_id: int,
    body: Dict[str, Any],
    _: User = Depends(require_superadmin),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(Tenant).where(Tenant.id == tenant_id))
    tenant = result.scalar_one_or_none()
    if not tenant:
        return JSONResponse(status_code=404, content={"error": "Tenant no encontrado"})
    if "name" in body:
        tenant.name = body["name"]
    if "is_active" in body:
        tenant.is_active = bool(body["is_active"])
    if "tenant_type" in body:
        if body["tenant_type"] not in TENANT_TYPES:
            return JSONResponse(status_code=400, content={"error": "tenant_type inválido"})
        tenant.tenant_type = body["tenant_type"]
    await db.commit()
    return {"ok": True}


# ─────────────────────────────────────────────────────────────────────────────
# REST Endpoints — Tools y Jobs (protegidos por JWT)
# ─────────────────────────────────────────────────────────────────────────────

@app.get("/api/tools")
async def get_tools(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return tools visible to the current user."""
    permission_map = await _get_tenant_permission_map(current_user.tenant_id, db)
    tools = _visible_tools_for_user(
        TOOLS,
        permission_map,
        current_user.role == UserRole.superadmin,
    )
    return {"tools": tools}


@app.get("/api/tools/{tool_id}")
async def get_tool(
    tool_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    tool = TOOLS_BY_ID.get(tool_id)
    if not tool:
        return JSONResponse(status_code=404, content={"error": "Tool not found"})
    permission_map = await _get_tenant_permission_map(current_user.tenant_id, db)
    visible_tools = _visible_tools_for_user(
        [tool],
        permission_map,
        current_user.role == UserRole.superadmin,
    )
    if not visible_tools:
        return JSONResponse(status_code=404, content={"error": "Tool not found"})
    return visible_tools[0]


@app.get("/api/tools/{tool_id}/readme")
async def get_tool_readme(
    tool_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return a tool's README as markdown.

    A tool without documentation returns 200 with readme=None; 404 is reserved
    for "you cannot see this tool", so the client can tell the two apart.
    """
    tool = TOOLS_BY_ID.get(tool_id)
    if not tool:
        return JSONResponse(status_code=404, content={"error": "Tool not found"})
    permission_map = await _get_tenant_permission_map(current_user.tenant_id, db)
    if not _visible_tools_for_user([tool], permission_map, current_user.role == UserRole.superadmin):
        return JSONResponse(status_code=404, content={"error": "Tool not found"})

    path = TOOL_README_PATHS.get(tool_id)
    if path is None or not path.is_file():
        return {"readme": None, "source": None}
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return JSONResponse(status_code=500, content={"error": "No se pudo leer la documentación"})
    return {"readme": content, "source": str(path.relative_to(PROJECT_ROOT.resolve()))}


@app.get("/api/tools/{tool_id}/template/{input_name}")
async def download_template(
    tool_id: str,
    input_name: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return a downloadable template file for a tool's file input."""
    tool = TOOLS_BY_ID.get(tool_id)
    if not tool:
        return JSONResponse(status_code=404, content={"error": "Template not found"})
    permission_map = await _get_tenant_permission_map(current_user.tenant_id, db)
    if not _visible_tools_for_user([tool], permission_map, current_user.role == UserRole.superadmin):
        return JSONResponse(status_code=404, content={"error": "Template not found"})

    # input_name lands in a filesystem path, so accept only names this tool
    # actually declares instead of interpolating the raw path segment.
    if input_name not in {i["name"] for i in tool.get("inputs", [])}:
        return JSONResponse(status_code=404, content={"error": "Template not found"})

    filename_base = f"{tool_id}_{input_name}"
    for ext in (".csv", ".json", ".xlsx"):
        path = TEMPLATES_DIR / (filename_base + ext)
        if path.exists():
            return FileResponse(path, filename=path.name, media_type="application/octet-stream")
    return JSONResponse(status_code=404, content={"error": "Template not found"})


@app.post("/api/tools/{tool_id}/run")
async def run_tool(
    tool_id: str,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Start executing a tool.

    Multipart form data:
      params         – JSON string: {field_name: value}
      file__{name}   – uploaded file for field `name` (e.g. file__input_file)
    """
    tool = TOOLS_BY_ID.get(tool_id)
    if not tool:
        return JSONResponse(status_code=404, content={"error": "Tool not found"})

    if tool.get("disabled"):
        return JSONResponse(
            status_code=409,
            content={"error": tool.get("disabled_reason") or "Esta herramienta esta deshabilitada."},
        )

    if current_user.role != UserRole.superadmin:
        permission_map = await _get_tenant_permission_map(current_user.tenant_id, db)
        tool_access = _tool_with_access(tool, permission_map, False)
        if not tool_access["enabled"]:
            return JSONResponse(
                status_code=403,
                content={"error": tool_access["blocked_reason"] or "Sin permisos"},
            )

    # Obtener config del tenant actual
    tc = await _get_tenant_config(current_user.tenant_id, db)
    tenant_env = _build_tenant_env(tc)

    if tool.get("requires_vtex") and not _tenant_vtex_configured(tc):
        return JSONResponse(
            status_code=400,
            content={"error": "Credenciales VTEX no configuradas. Ve a Configuración."},
        )

    form = await request.form()

    # Parse params JSON
    try:
        params_dict: Dict[str, str] = json.loads(form.get("params", "{}"))  # type: ignore
    except Exception:
        params_dict = {}

    # Herramientas destructivas: el modo real solo para admins y con la cuenta
    # del tenant escrita a mano. El script vuelve a validar --confirm-account.
    is_real_destructive_run = tool.get("destructive") and str(
        params_dict.get("dry_run", "")
    ).lower() not in ("true", "1", "on", "yes")
    if is_real_destructive_run:
        if current_user.role not in (UserRole.admin, UserRole.superadmin):
            return JSONResponse(
                status_code=403,
                content={"error": "Solo administradores pueden ejecutar el borrado real. Usa dry-run."},
            )
        account = tc.vtex_account_name if tc else ""
        if str(params_dict.get("confirm_account", "")).strip() != account:
            return JSONResponse(
                status_code=400,
                content={"error": f"El nombre de cuenta no coincide con la cuenta configurada ({account})."},
            )

    job_id  = str(uuid.uuid4())
    # Jobs aislados por tenant: /tmp/vtex_webapp/{tenant_id}/{job_id}/
    job_dir = JOBS_BASE / str(current_user.tenant_id) / job_id
    job_dir.mkdir(parents=True)

    # Save uploaded files — they arrive as file__{field_name}
    file_paths: Dict[str, str] = {}
    for key, value in form.multi_items():
        if key.startswith("file__") and isinstance(value, StarletteUploadFile):
            field_name = key[6:]  # strip "file__"
            filename   = value.filename or field_name
            safe_name  = f"_input_{filename}"
            dest       = job_dir / safe_name
            content    = await value.read()
            dest.write_bytes(content)
            file_paths[field_name] = str(dest)

    # Validate required file inputs are present
    for inp in tool["inputs"]:
        if inp.get("type") == "file" and inp.get("required") and inp["name"] not in file_paths:
            return JSONResponse(
                status_code=400,
                content={"error": f"El archivo requerido '{inp['label']}' no fue recibido. Por favor vuelve a seleccionar el archivo e intenta de nuevo."},
            )

    # For output files/directories: redirect them into job_dir
    for inp in tool["inputs"]:
        if inp.get("role") == "output_file":
            name     = inp["name"]
            filename = params_dict.get(name) or inp.get("default", f"{name}_output")
            out_path = job_dir / Path(filename).name
            params_dict[name] = str(out_path)
        elif inp.get("role") == "output_dir":
            name     = inp["name"]
            dirname  = params_dict.get(name) or inp.get("default", f"{name}_output")
            out_path = job_dir / Path(dirname).name
            params_dict[name] = str(out_path)

    cmd = _build_command(tool, params_dict, file_paths)

    # Create job record (incluye tenant_id y user_id para aislamiento)
    jobs[job_id] = {
        "id":          job_id,
        "tenant_id":   current_user.tenant_id,
        "user_id":     current_user.id,
        "tool_id":     tool_id,
        "tool_name":   tool["name"],
        "status":      "pending",
        "created_at":  datetime.utcnow().isoformat(),
        "finished_at": None,
        "exit_code":   None,
        "command":     cmd,
        "output_files": [],
        "job_dir":     str(job_dir),
    }
    log_buffer[job_id] = []
    await _persist_job(jobs[job_id])

    # Run in background con las credenciales del tenant
    asyncio.create_task(_run_job(job_id, tool, cmd, job_dir, tenant_env))

    return {"job_id": job_id}


@app.get("/api/jobs")
async def list_jobs(
    tool_id: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Lista jobs desde DB (fuente de verdad, sobrevive reinicios del backend).
    Superadmin ve todos; los demás solo los de su tenant.

    El filtro opcional tool_id es necesario porque el LIMIT es global: sin él,
    una herramienta poco usada no encuentra su última corrida.

    Incluye tenant_name/tenant_slug via join: superadmin ve jobs de todos los
    tenants mezclados en una sola lista y necesita distinguir a cuál pertenece
    cada uno."""
    query = (
        select(Job, Tenant.name, Tenant.slug)
        .join(Tenant, Job.tenant_id == Tenant.id)
        .order_by(Job.created_at.desc())
        .limit(50)
    )
    if tool_id:
        query = query.where(Job.tool_id == tool_id)
    if current_user.role != UserRole.superadmin:
        query = query.where(Job.tenant_id == current_user.tenant_id)
    result = await db.execute(query)
    rows = result.all()
    visible = [
        {
            "id": row.Job.id,
            "tenant_id": row.Job.tenant_id,
            "tenant_name": row.name,
            "tenant_slug": row.slug,
            "user_id": row.Job.user_id,
            "tool_id": row.Job.tool_id,
            "tool_name": row.Job.tool_name,
            "status": row.Job.status,
            "created_at": row.Job.created_at.isoformat() if row.Job.created_at else None,
            "finished_at": row.Job.finished_at.isoformat() if row.Job.finished_at else None,
            "exit_code": row.Job.exit_code,
            "output_files": row.Job.output_files or [],
            "job_dir": row.Job.job_dir,
        }
        for row in rows
    ]
    return {"jobs": visible}


@app.post("/api/jobs/reconcile")
async def reconcile_jobs(
    current_user: User = Depends(require_superadmin),
):
    """Re-ejecuta la recuperación de jobs huérfanos bajo demanda, sin esperar a un
    deploy que reinicie el backend (que es lo único que la dispara normalmente)."""
    await _migrate_jobs_schema()
    return await _reconcile_orphaned_jobs(
        fallback_tenant_id=current_user.tenant_id,
        fallback_user_id=current_user.id,
    )


@app.get("/api/jobs/{job_id}")
async def get_job(
    job_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    job = jobs.get(job_id)
    if not job:
        # El proceso backend pudo haberse reiniciado (deploy) desde que el job
        # terminó; el registro sigue vivo en DB aunque no esté en memoria.
        job = await _get_job_from_db(job_id, db)
    if not job:
        return JSONResponse(status_code=404, content={"error": "Job not found"})
    # Verificar que el job pertenece al tenant del usuario
    if current_user.role != UserRole.superadmin and job.get("tenant_id") != current_user.tenant_id:
        return JSONResponse(status_code=403, content={"error": "Sin permisos"})
    return job


@app.delete("/api/jobs/{job_id}")
async def delete_job(
    job_id: str,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    job = jobs.get(job_id)
    if not job:
        job = await _get_job_from_db(job_id, db)
    if not job:
        return {"ok": True}
    if current_user.role != UserRole.superadmin and job.get("tenant_id") != current_user.tenant_id:
        return JSONResponse(status_code=403, content={"error": "Sin permisos"})
    jobs.pop(job_id, None)
    job_dir = Path(job["job_dir"])
    if job_dir.exists():
        shutil.rmtree(job_dir, ignore_errors=True)
    log_buffer.pop(job_id, None)
    row = await db.get(Job, job_id)
    if row is not None:
        await db.delete(row)
        await db.commit()
    return {"ok": True}


@app.get("/api/jobs/{job_id}/files/{filename:path}")
async def download_file(
    job_id: str,
    filename: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    job = jobs.get(job_id)
    if not job:
        job = await _get_job_from_db(job_id, db)
    if not job:
        return JSONResponse(status_code=404, content={"error": "Job not found"})
    if current_user.role != UserRole.superadmin and job.get("tenant_id") != current_user.tenant_id:
        return JSONResponse(status_code=403, content={"error": "Sin permisos"})
    job_dir = Path(job["job_dir"]).resolve()
    path = (job_dir / filename).resolve()
    try:
        path.relative_to(job_dir)
    except ValueError:
        return JSONResponse(status_code=400, content={"error": "Invalid file path"})
    if not path.exists() or not path.is_file():
        return JSONResponse(status_code=404, content={"error": "File not found"})
    return FileResponse(path=str(path), filename=path.name)


# Config ──────────────────────────────────────────────────────────────────────

@app.get("/api/config")
async def get_config(
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Devuelve la config VTEX/FTP del tenant del usuario logueado."""
    denied = await _ensure_section_access("config", current_user, db)
    if denied:
        return denied
    tc = await _get_tenant_config(current_user.tenant_id, db)
    values: Dict[str, Any] = {}
    if tc:
        token = tc.vtex_api_token or ""
        values = {
            "X-VTEX-API-AppKey":     tc.vtex_api_key    or "",
            "X-VTEX-API-AppToken":   (token[:4] + "●●●●●●●●") if len(token) > 4 else ("●●●●●●●●" if token else ""),
            "VTEX_ACCOUNT_NAME":     tc.vtex_account_name or "",
            "VTEX_ENVIRONMENT":      tc.vtex_environment  or "vtexcommercestable",
            "FTP_SERVER":            tc.ftp_server         or "",
            "FTP_USER":              tc.ftp_user           or "",
            "FTP_PASSWORD":          "●●●●●●●●"           if tc.ftp_password else "",
            "FTP_PORT":              str(tc.ftp_port)      if tc.ftp_port else "21",
            "LAMBDA1_FUNCTION_NAME": tc.lambda_function    or "",
            "AWS_REGION":            tc.aws_region         or "us-east-1",
        }
    return {"configured": _tenant_vtex_configured(tc), "values": values}


@app.put("/api/config")
async def update_config(
    body: Dict[str, str],
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Actualiza la config VTEX/FTP del tenant. Cifra tokens sensibles con Fernet."""
    denied = await _ensure_section_access("config", current_user, db)
    if denied:
        return denied
    tc = await _get_tenant_config(current_user.tenant_id, db)
    if not tc:
        tc = TenantConfig(tenant_id=current_user.tenant_id)
        db.add(tc)

    field_map = {
        "X-VTEX-API-AppKey":     ("vtex_api_key",      False),
        "X-VTEX-API-AppToken":   ("vtex_api_token",    True),
        "VTEX_ACCOUNT_NAME":     ("vtex_account_name", False),
        "VTEX_ENVIRONMENT":      ("vtex_environment",  False),
        "FTP_SERVER":            ("ftp_server",        False),
        "FTP_USER":              ("ftp_user",          False),
        "FTP_PASSWORD":          ("ftp_password",      True),
        "FTP_PORT":              ("ftp_port",          False),
        "LAMBDA1_FUNCTION_NAME": ("lambda_function",   False),
        "AWS_REGION":            ("aws_region",        False),
    }
    for env_key, value in body.items():
        if env_key not in field_map:
            continue
        attr, should_encrypt = field_map[env_key]
        # No sobreescribir con placeholder de máscara
        if value and "●" not in value:
            if env_key == "FTP_PORT":
                setattr(tc, attr, int(value) if value.isdigit() else 21)
            else:
                setattr(tc, attr, encrypt_value(value) if should_encrypt else value)

    tc.updated_at = datetime.utcnow()
    await db.commit()
    tc = await _get_tenant_config(current_user.tenant_id, db)
    return {"ok": True, "configured": _tenant_vtex_configured(tc)}


# ─────────────────────────────────────────────────────────────────────────────
# FTP Deploy — Stock Diff → envío de inventario
# ─────────────────────────────────────────────────────────────────────────────

@app.get("/api/vtex-status")
async def vtex_status(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Whether VTEX credentials are configured for the caller's tenant.

    Unlike /api/config (admin only) this is readable by operators, who need to
    know whether a VTEX tool can run.
    """
    tc = await _get_tenant_config(current_user.tenant_id, db)
    return {
        "configured": _tenant_vtex_configured(tc),
        "account_name": (tc.vtex_account_name if tc else None) or None,
        "environment": (tc.vtex_environment if tc else None) or "vtexcommercestable",
    }


@app.get("/api/ftp-status")
async def ftp_status(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Check whether FTP + AWS credentials are configured for inventory delivery."""
    tc = await _get_tenant_config(current_user.tenant_id, db)
    return {
        "ftp_configured":  _tenant_ftp_configured(tc),
        "lambda_function": tc.lambda_function if tc else "demo-lambda",
        "aws_region":      tc.aws_region      if tc else "us-east-1",
    }


@app.post("/api/jobs/{job_id}/ftp-deploy")
async def ftp_deploy(
    job_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Upload the stock-diff NDJSON output to FTP then invoke Lambda1 (demo-lambda)
    so the inventory delivery job runs automatically.

    Steps:
      1. Find *_to_update.ndjson in the job output dir
      2. Rename to nivelej_YYYYMMDD_HHmmss.ndjson  (matches Lambda1 + S3 trigger patterns)
      3. Upload to FTP root via ftplib
      4. Invoke demo-lambda via boto3 with {"include": "<exact-filename>", "exclude": ""}
    """
    import boto3
    import botocore.exceptions

    job = jobs.get(job_id)
    if not job:
        return JSONResponse(status_code=404, content={"error": "Job no encontrado"})
    if current_user.role != UserRole.superadmin and job.get("tenant_id") != current_user.tenant_id:
        return JSONResponse(status_code=403, content={"error": "Sin permisos"})
    if job["status"] != "completed":
        return JSONResponse(status_code=400, content={"error": "El job todavía no ha completado"})

    # ── 1. Locate NDJSON output ───────────────────────────────────────────────
    job_dir = Path(job["job_dir"])
    ndjson_candidates = sorted(job_dir.glob("*_to_update.ndjson"))
    if not ndjson_candidates:
        return JSONResponse(
            status_code=404,
            content={"error": "No se encontró archivo *_to_update.ndjson en los outputs del job"},
        )
    ndjson_path = ndjson_candidates[0]

    # ── 2. Build remote filename ──────────────────────────────────────────────
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    remote_filename = f"nivelej_{timestamp}.ndjson"

    # ── 3. FTP credentials (desde tenant_config en BD) ───────────────────────
    tc = await _get_tenant_config(current_user.tenant_id, db)
    tenant_env_ftp = _build_tenant_env(tc)
    ftp_server      = tenant_env_ftp.get("FTP_SERVER", "")
    ftp_user        = tenant_env_ftp.get("FTP_USER", "")
    ftp_password    = tenant_env_ftp.get("FTP_PASSWORD", "")
    ftp_port        = int(tenant_env_ftp.get("FTP_PORT", "21"))
    lambda_function = tenant_env_ftp.get("LAMBDA1_FUNCTION_NAME", "demo-lambda")
    aws_region      = tenant_env_ftp.get("AWS_REGION", "us-east-1")

    if not all([ftp_server, ftp_user, ftp_password]):
        return JSONResponse(
            status_code=400,
            content={
                "error": (
                    "Credenciales FTP no configuradas. "
                    "Agrega FTP_SERVER, FTP_USER y FTP_PASSWORD al archivo .env"
                )
            },
        )

    # ── 4. Upload to FTP ──────────────────────────────────────────────────────
    try:
        with ftplib.FTP() as ftp:
            ftp.connect(ftp_server, ftp_port, timeout=30)
            ftp.login(ftp_user, ftp_password)
            ftp.set_pasv(True)
            with open(ndjson_path, "rb") as f:
                ftp.storbinary(f"STOR {remote_filename}", f)
    except ftplib.all_errors as exc:
        return JSONResponse(status_code=500, content={"error": f"Error FTP: {exc}"})

    # ── 5. Invoke Lambda1 ─────────────────────────────────────────────────────
    lambda_invoked = False
    lambda_response: dict | None = None
    lambda_error: str | None = None
    try:
        lambda_client = boto3.client("lambda", region_name=aws_region)
        payload = {"include": remote_filename, "exclude": ""}
        response = lambda_client.invoke(
            FunctionName=lambda_function,
            InvocationType="RequestResponse",
            Payload=json.dumps(payload).encode(),
        )
        raw = response["Payload"].read()
        lambda_response = json.loads(raw) if raw else {}
        lambda_invoked = True
    except botocore.exceptions.NoCredentialsError:
        lambda_error = "AWS sin credenciales. Configura ~/.aws/credentials o variables de entorno AWS."
    except botocore.exceptions.ClientError as exc:
        lambda_error = str(exc)
    except Exception as exc:  # noqa: BLE001
        lambda_error = str(exc)

    return {
        "ok": True,
        "source_file": ndjson_path.name,
        "remote_filename": remote_filename,
        "ftp_server": ftp_server,
        "lambda_invoked": lambda_invoked,
        "lambda_function": lambda_function,
        "lambda_response": lambda_response,
        "lambda_error": lambda_error,
    }


# ─────────────────────────────────────────────────────────────────────────────
# WebSocket
# ─────────────────────────────────────────────────────────────────────────────

@app.websocket("/ws/{job_id}")
async def websocket_endpoint(
    websocket: WebSocket,
    job_id: str,
    token: str = "",
    db: AsyncSession = Depends(get_db),
):
    """
    WebSocket para streaming de logs.
    El token JWT se pasa como query param: /ws/{job_id}?token=xxx
    """
    from jose import JWTError
    from auth import decode_token as _decode

    # Validar token
    try:
        payload  = _decode(token)
        tid      = int(payload["tenant_id"])
        role_str = payload.get("role", "operator")
    except (JWTError, KeyError, ValueError):
        await websocket.close(code=4001)
        return

    # El job pudo haber terminado (o el proceso backend reiniciarse) antes de
    # que este cliente se conectara — cae a DB si no está en memoria.
    job = jobs.get(job_id)
    if not job:
        job = await _get_job_from_db(job_id, db)

    if not job:
        # No existe en memoria ni en DB: no hay nada que transmitir.
        await websocket.close(code=4004)
        return

    if role_str != UserRole.superadmin.value and job.get("tenant_id") != tid:
        await websocket.close(code=4003)
        return

    await websocket.accept()
    ws_clients.setdefault(job_id, []).append(websocket)

    # Replay buffered messages for this job (vacío si el job vino del fallback a DB)
    for msg in log_buffer.get(job_id, []):
        try:
            await websocket.send_json(msg)
        except Exception:
            break

    # Re-leer el estado más fresco disponible (puede haber cambiado desde el fetch inicial)
    job = jobs.get(job_id) or job

    if job["status"] in ("completed", "failed"):
        # Job terminal: no habrá más eventos que transmitir. Mandamos `outputs`
        # explícitamente porque el buffer en memoria puede estar vacío (job
        # reconstruido desde DB tras un reinicio del backend), y el frontend
        # limpia `outputFiles` en cada conexión nueva confiando en este mensaje.
        try:
            await websocket.send_json({"type": "outputs", "files": job.get("output_files") or []})
            await websocket.send_json({"type": "status", "status": job["status"],
                                        "exit_code": job.get("exit_code")})
        except Exception:
            pass
        clients = ws_clients.get(job_id, [])
        if websocket in clients:
            clients.remove(websocket)
        await websocket.close(code=1000)
        return

    try:
        while True:
            # Keep connection alive; client may send pings
            await asyncio.sleep(30)
            await websocket.send_json({"type": "ping"})
    except (WebSocketDisconnect, Exception):
        pass
    finally:
        clients = ws_clients.get(job_id, [])
        if websocket in clients:
            clients.remove(websocket)


# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
