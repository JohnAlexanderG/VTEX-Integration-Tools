# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

This is a collection of Python data transformation utilities for VTEX e-commerce platform integration. The project follows a sequential numbered workflow architecture for converting CSV product data to VTEX-ready format with comprehensive API integration, validation, and full catalog creation workflows.

The repo has two layers:
1. **CLI scripts** (~85 directories, `NN_name/script.py`): independent argparse tools for catalog, prices, inventory, specifications and Master Data.
2. **WebOps** (`webapp/`): multi-tenant web platform (FastAPI + PostgreSQL + React) that wraps the scripts in forms, runs them as subprocesses with per-tenant credentials and streams logs. See [WebOps Webapp](#webops-webapp-webapp).

## Architecture Overview

### Sequential Workflow Design
The codebase implements a microservice-style architecture with numbered directories representing a complete e-commerce catalog creation pipeline:

1. **Data Import & Transformation** (01-03): CSV ingestion, field normalization, category processing
2. **Data Unification & Validation** (04-05): Dataset merging, missing record detection
3. **VTEX API Integration** (06-08): Category mapping, brand ID resolution using VTEX APIs
4. **Validation & Operations** (09-11): Product readiness analysis, bulk updates, VTEX product formatting
5. **Catalog Creation Workflow** (12-15): Complete product and SKU creation in VTEX
6. **Media & Asset Management** (16-18): SKU image handling, file management, content operations
7. **Utility Operations** (19-23): Data filtering, format conversion, specialized transformations
8. **Category Hierarchy Creation** (24): Automated VTEX category structure creation from flat data
9. **Price Management** (22, 28, 29, 45, 76, 77): Price updates, consultation, bulk deletion, diffs, SKU ID ↔ RefId conversion
10. **Inventory** (23, 29_filter_inventory, 44, 47, 67, 68, 74): Uploads (incl. batch/NDJSON), stock diffs, reset, audit, zero-stock filter
11. **Specifications** (30-34, 36-38, 40, 61-66, pum_*): Spec groups, fields, values, product/SKU assignments, deletions, validation
12. **Lookups & Exports** (39, 41-43, 59): SKU getters, SKU ranges, DynamoDB → JSON, SKU/service exporter
13. **Master Data** (69-73, 78, 80): Daily customer file validation, export/backup, personal-data CSV, email diffs, PATCH updates, document create/delete
14. **Catalog Deletion** (75): Product and SKU deletion
15. **Seller Portal** (79): Bulk own-product load (products + SKUs + images + price + stock) for VTEX Seller Portal accounts via the Catalog API - Seller Portal (beta)

Numbering is not strictly sequential: there are two `29_*` directories, `10_deprecated_update_vtex_products`, decimal steps (10.1, 15.2, 16.2) and a gap 48-58. Un-numbered utility directories (`json_to_csv`, `json_to_ndjson`, `ndjson_*_generator`, `to_dynamojson`, `generate_sale_xml`, etc.) live at the root.

### Extended Data Flow Pattern
```
CSV Data → JSON Conversion → Field Transformation → Category Processing → 
Data Unification → VTEX API Mapping → Validation → Product Creation →
SKU Creation → Media Upload → Asset Management → Final Verification
```

## Quick Start for Claude Code

**Most Common Tasks**:
1. **Create category structure**: Use step 24 to create complete category hierarchy before products
2. **Process new CSV data**: Start at step 01 and follow the numbered sequence
3. **Add new products to VTEX**: Use steps 12-15 for complete catalog creation
4. **Upload images**: Use steps 16-17 for media management
5. **Generate reports**: Use step 09 for product readiness analysis

**Essential Commands**:
- `python3 [script] --help` - Get usage help for any script
- Check `.env` file exists and has VTEX credentials before API operations
- All scripts expect UTF-8 encoding and 4-space JSON indentation

## Environment Setup

**Required Environment Variables** (root `.env` file):
- `X-VTEX-API-AppKey`: VTEX API application key
- `X-VTEX-API-AppToken`: VTEX API application token  
- `VTEX_ACCOUNT_NAME`: VTEX account name
- `VTEX_ENVIRONMENT`: VTEX environment (default: vtexcommercestable)

**Python Environment**:
- Python 3.6+ with virtual environment in root `venv/` directory
- Individual components may have separate venv for compatibility (16, 18)
- Main dependencies: `requests`, `python-dotenv`, `unicodedata`
- Additional system dependencies: `fonttools` and `brotli` for font conversion (19+)
- No requirements.txt - dependencies inferred from imports per script

**Virtual Environment Setup**:
```bash
python3 -m venv venv
source venv/bin/activate  # macOS/Linux
# or venv\Scripts\activate on Windows
pip install requests python-dotenv
```

## Command Reference

### Complete Data Processing Workflow
```bash
# Data Preparation Pipeline (01-05)
python3 01_csv_to_json/csv_to_json.py input.csv data.json --indent 4
python3 02_data-transform/transform_json_script.py data.json transformed.json --indent 4
python3 03_transform_json_category/transform_json_category.py transformed.json categorized.json
python3 04_unificar_json/unificar_json.py old_data.json new_data.json unified.json
python3 05_compare_json_to_csv/compare_json_to_csv.py old_data.json new_data.json missing.csv

# VTEX API Integration (06-08)
python3 06_map_category_ids/map_category_ids.py unified.json categorized.json
python3 07_csv_to_json_marca/csv_to_json_marca.py marcas.csv marcas.json
python3 08_vtex_brandid_matcher/vtex_brandid_matcher.py marcas.json categorized.json

# Validation & Formatting (09-11)
python3 09_generate_vtex_report/generate_vtex_report.py final_data.json -o report.md
python3 10._update_vtex_products/update_vtex_products.py data.json
python3 11_vtex_product_format_create/vtex_product_formatter.py data.json

# VTEX Catalog Creation (12-15)
python3 12_vtex_product_create/vtex_product_create.py formatted_products.json
python3 13_extract_json_response/extract_response.py successful_products.json
python3 14_to_vtex_skus/to_vtex_skus.py response_data.json sku_data.json
python3 15_vtex_sku_create/vtex_sku_create.py vtex_skus.json

# Media & Asset Management (16-18)
python3 16_merge_sku_images/merge_sku_images.py products.json images.csv
python3 17_upload_sku_images/upload_sku_images.py sku_images.json
python3 18_delete_sku_files/delete_sku_files.py sku_list.json

# Category Hierarchy Creation (24)
python3 24_vtex_category_creator/vtex_category_creator.py category_data.json --dry-run  # Test first
python3 24_vtex_category_creator/vtex_category_creator.py category_data.json  # Create for real

# Price Management (29)
python3 29_vtex_price_fetcher/vtex_price_fetcher.py reference_codes.csv                          # Fetch prices
python3 29_vtex_price_fetcher/vtex_price_fetcher.py input.csv -o precios.csv -r reporte.md       # Custom output
python3 29_vtex_price_fetcher/vtex_price_fetcher.py input.csv --column SKU --delay 0.5           # Custom column/delay
python3 29_vtex_price_fetcher/vtex_price_deleter.py price_results_20260304_143000.csv --dry-run  # Test deletion
python3 29_vtex_price_fetcher/vtex_price_deleter.py price_results_20260304_143000.csv            # Delete prices
python3 29_vtex_price_fetcher/vtex_price_deleter.py input.csv --delay 1.0 --column referenceCode

# Price export SKU ID -> reference code (ERP price CSV format) (76)
python3 76_vtex_price_skuid_to_refcode/price_skuid_to_refcode.py precios_vtex.xlsx products-and-skus.xlsx output_prefix [--dry-run]

# Filter price xlsx to only the SKUs listed in a CSV (e.g. 76's _skus_sin_precio.csv) (77)
python3 77_price_filter_by_sku_list/filter_prices_by_sku.py skus_sin_precio.csv precios.xlsx output_prefix [--column "SKU ID"]

# Master Data: export (backup) and delete documents (69, 78) — DELETE is irreversible
python3 69_vtex_masterdata_search_exporter/vtex_masterdata_search_exporter.py -e CL --fields _all [--env-file .env.otra] -o respaldo_CL.csv
python3 78_vtex_masterdata_document_deleter/vtex_masterdata_document_deleter.py respaldo_CL.csv -e CL --dry-run
python3 78_vtex_masterdata_document_deleter/vtex_masterdata_document_deleter.py respaldo_CL.csv -e CL --confirm-account <cuenta>  # WebOps: admin-only, uses tenant credentials

# Daily customer files (ClienDDMMYY.csv, VTEX column names): review before Master Data load (80); then 71 -> 72/73
python3 80_vtex_clientes_diarios_validator/clientes_diarios_validator.py carpeta_o_archivo.csv output_prefix

# Seller Portal bulk product load (79) — uses the SELLER account credentials, not the marketplace's
python3 79_vtex_seller_portal_catalog_loader/seller_portal_catalog_loader.py productos.xlsx --check     # read permissions
python3 79_vtex_seller_portal_catalog_loader/seller_portal_catalog_loader.py productos.xlsx --dry-run   # payloads, no writes
python3 79_vtex_seller_portal_catalog_loader/seller_portal_catalog_loader.py productos.xlsx [--update-existing] [--create-missing-brands] [--skip-price] [--skip-stock]
```

### Utility Commands
```bash
# Data conversion utilities
python3 01_csv_to_json/xlsb_to_csv.py input.xlsb output.csv
python3 01_csv_to_json/xlsx_to_xls.py input.xlsx output.xls [--sheet Hoja1]  # All sheets; >65536 rows split into Sheet1..N like VTEX export
python3 translate_keys/translate_keys.py input.json translated.json --indent 4
python3 json_to_csv/json_to_csv.py input.json output.csv
python3 19_csv_json_status_filter/csv_json_status_filter.py input.csv output.json

# Specialized extraction and mapping
python3 extract_refid_ean/extract_refid_ean.py data.json sku_ean.json
python3 16.2_refid_to_skuid/refid_to_skuid_mapper.py data.json mapping.json

# Font conversion utility
python3 tranform_font-ttf-woff/ttf2woff2_converter.py fonts/ woff2-fonts/

# SKU filtering utility
python3 filtrar_sku/filtrar_sku.py archivo1.json archivo2.json  # Filters pricing data based on existing SKU references

# DynamoDB CSV to JSON conversion
python3 43_dynamodb_to_json/dynamodb_to_json.py input.csv output.json --indent 4
python3 43_dynamodb_to_json/dynamodb_to_json.py input.csv output.json --vtex-data-column my_column  # Custom column name
cat export.csv | python3 43_dynamodb_to_json/dynamodb_to_json.py - - -i 4  # Pipeline mode
```

### Testing and Validation
```bash
# Test single image upload before batch processing
python3 17_upload_sku_images/test_single_upload.py sku_id image_url

# Validate environment setup
python3 -c "from dotenv import load_dotenv; import os; load_dotenv(); print('✓ Environment loaded' if all([os.getenv('X-VTEX-API-AppKey'), os.getenv('X-VTEX-API-AppToken'), os.getenv('VTEX_ACCOUNT_NAME')]) else '✗ Missing VTEX credentials')"

# Check JSON file structure
python3 -c "import json, sys; data=json.load(open(sys.argv[1])); print(f'Records: {len(data)}, Keys: {list(data[0].keys()) if data else []}')" file.json
```

## Key Architectural Patterns

### Data Transformation Patterns
- **Composite Key Splitting**: `"Field1, Field2": "Value1, Value2"` → separate normalized fields
- **Unicode Normalization**: Removes accents using unicodedata for accurate matching
- **Field Name Normalization**: Spanish → English with camelCase and regex patterns
- **Category Path Transformation**: `"Category>Subcategory"` → `"Category/Subcategory"` for VTEX format

### API Integration Architecture
- **Centralized Credentials**: All VTEX API tools read from root `.env` automatically
- **Endpoint Construction**: Dynamic URLs using account name and environment variables
- **Rate Limiting Control**: 1-second delays, exponential backoff, retry mechanisms
- **Error Resilience**: Comprehensive error reporting with markdown logs and CSV exports
- **Unicode Text Matching**: Accent removal and case normalization for API lookups

### VTEX Catalog Creation Pipeline
- **Product Creation**: `/api/catalog/pvt/product` endpoint with formatted product data
- **Response Extraction**: Parse successful creation responses for Product IDs
- **SKU Generation**: Transform product responses into VTEX SKU format
- **SKU Creation**: `/api/catalog/pvt/stockkeepingunit` endpoint for individual SKUs
- **Media Upload**: `/api/catalog/pvt/stockkeepingunit/{sku}/file` for image associations

### Error Handling & Validation
- **Multi-Format Exports**: Failed cases exported to both JSON and CSV formats
- **Timestamped Reports**: Markdown logs with creation timestamps and batch tracking
- **Detailed Logging**: Emoji indicators, grouped error analysis, success statistics
- **Data Reconciliation**: SKU vs RefId comparison with conflict resolution
- **Product Classification**: Three-tier readiness analysis for VTEX catalog creation
- **Graceful Failures**: Scripts continue processing after individual record failures
- **Retry Logic**: Exponential backoff for API rate limiting and temporary failures

## Data Structure Evolution

### Product Data Lifecycle
1. **Raw CSV**: Spanish field names, composite values, category hierarchies
2. **Normalized JSON**: English fields, split values, cleaned data
3. **Categorized JSON**: Added CategoryPath with "/" separators, problematic entries flagged
4. **Unified JSON**: Merged old/new datasets, duplicate resolution, missing records identified
5. **VTEX-Ready JSON**: DepartmentId, CategoryId, BrandId mapped from VTEX APIs
6. **Classification Report**: Products categorized as ready/requires-creation/cannot-create
7. **VTEX Product Format**: Formatted for VTEX product creation API endpoint
8. **Created Products**: VTEX API responses with ProductId assignments
9. **SKU Generation**: Product responses transformed to SKU creation format
10. **Created SKUs**: VTEX SKU creation responses with SkuId assignments
11. **Media Integration**: SKU images merged and uploaded to VTEX catalog

### Key Field Mappings
- `SKU` → `RefId` (VTEX product identifier)
- `Categoría` → `CategoryPath` (hierarchical path with "/" separators)
- `Descripción` → `Description` + `Name` (formatted from UPPERCASE to Title Case)
- Category hierarchy → `DepartmentId` + `CategoryId` (via VTEX API)
- Brand name → `BrandId` (via VTEX API)

## VTEX Integration Logic

### Category Mapping Process
- Input format: `"Department>Category>Subcategory"`
- Unicode normalization for matching with VTEX catalog
- ID assignment priority: Subcategory ID > Category ID > Department ID
- Output format: `"Department/Category/Subcategory"` with existing "/" → "|"

### Brand Matching Process  
1. `RefId` → lookup SKU in marcas.json
2. SKU → extract brand name
3. Brand name → match with VTEX brand catalog (case-insensitive, normalized)
4. VTEX brand → assign BrandId or null if not found

### Product Readiness Classification
- **Ready to Create**: Has DepartmentId, CategoryId, and BrandId (all non-null)
- **Requires Category Creation**: Missing CategoryId but has category name
- **Cannot Create**: Missing BrandId (critical VTEX requirement)

## Extended Workflow Operations

### Category Hierarchy Creation (24)
- **Automated 3-Level Structure**: Creates Departments → Categories → Subcategories/Lines from flat JSON
- **Idempotent Design**: Re-executions skip existing categories without errors
- **Pre-Verification**: Fetches existing VTEX category tree before creating to avoid duplicates
- **Sequential Processing**: Creates level 1 (departments) first, then level 2, then level 3 to ensure parent categories exist
- **Unicode Normalization**: Robust name matching by removing accents (e.g., "Decoración" matches "decoracion")
- **Dry-Run Mode**: Test mode that simulates operations without making actual API calls
- **Comprehensive Reporting**: Exports created/skipped/failed categories with detailed markdown reports
- **Rate Limiting**: 1-second delays between creations, no delays for skipped categories
- **Input Format**: Flat JSON with `CATEGORIA` (dept), `SUBCATEGORIA` (cat), `LINEA` (subcat) fields
- **Use Case**: Run BEFORE product creation to establish complete category structure in VTEX
- **Performance**: ~27 minutes for 1632 new categories, ~3 minutes if all exist (idempotent re-run)

### Catalog Creation Workflow (12-15)
- **Product Formatting** (11): Transform classified products to VTEX API format
- **Product Creation** (12): Batch create products via VTEX API with rate limiting
- **Response Extraction** (13): Parse successful creation responses for Product IDs
- **SKU Transformation** (14): Convert product data to SKU format with dimensions and EAN
- **SKU Creation** (15): Batch create SKUs via VTEX API with comprehensive error handling

### Media & Asset Management (16-18)
- **SKU Image Merging** (16): Combine product data with image URLs from external sources
- **Media Validation** (16.2): RefId to SkuId mapping for accurate image associations
- **Image Upload** (17): Batch upload images to VTEX SKUs with URL validation
- **File Cleanup** (18): Remove obsolete SKU files and manage catalog assets

### Price Management (29)
- **Price Fetching** (`vtex_price_fetcher.py`): Queries the VTEX Pricing API (`GET /pricing/prices/{itemId}`) for each `referenceCode` in an input CSV. Exports a CSV with found prices (HTTP 200) including `basePrice`, `costPrice`, `listPrice`, `markup`, and per-`tradePolicyId` fixed prices. Generates a Markdown report with stats. Handles rate limiting (delay + retry on HTTP 429).
- **Price Deletion** (`vtex_price_deleter.py`): Reads the CSV output from `vtex_price_fetcher.py`, deduplicates by `referenceCode`, and executes `DELETE /pricing/prices/{itemId}` for each unique item. Supports `--dry-run` mode to simulate without real deletions. Exports an errors CSV and a Markdown report. Designed as a two-step workflow: fetch first to verify, then delete.
- **Typical workflow**: Run fetcher → review output CSV → run deleter with `--dry-run` → run deleter for real
- **Output files**: `price_results_{timestamp}.csv`, `price_report_{timestamp}.md`, `price_delete_report_{timestamp}.md`, `price_delete_errors_{timestamp}.csv`
- **CSV output columns**: `referenceCode`, `basePrice`, `costPrice`, `listPrice`, `markup`, `tradePolicyId`, `fixedPrice`, `fixedListPrice`, `minQuantity`, `dateRange_from`, `dateRange_to`

### Data Processing Extensions (19+)
- **Status Filtering** (19): Filter datasets based on status conditions and criteria
- **RefId-EAN Extraction**: Extract SKU and EAN mappings from unified datasets
- **Font Conversion**: TTF to WOFF2 conversion for web optimization
- **SKU Filtering** (filtrar_sku): Compare two JSON files by _SKUReferenceCode, outputs matches as JSON with _SkuId field, non-matches as CSV

## File Organization Patterns

### Input/Output Conventions
- **Input files**: `input.csv`, `data.csv`, `marcas.csv`, `images.csv`
- **Intermediate files**: `data.json`, `transformed.json`, `categorized.json`, `sku_images.json`
- **Output files**: `final_data.json`, `report.md`, timestamp-based creation logs
- **Error exports**: `_problematicos.json/csv`, `_no_unificados.csv`, `no_brandid_found.csv`
- **Creation outputs**: `{timestamp}_vtex_creation_successful.json`, `{timestamp}_vtex_creation_failed.json`
- **API responses**: `responses.json` files organized by date folders

### Generated Reports & Logs
- **Creation Reports**: Timestamped markdown reports with batch statistics and error analysis
- **Upload Reports**: Media upload logs with success rates and failure details
- **API Response Logs**: Comprehensive logging of VTEX API interactions
- **Markdown logs**: Emoji indicators, grouped errors, success statistics
- **CSV exports**: All failed cases with original data for manual review
- **JSON exports**: Structured data for programmatic processing

## Working with This Codebase

### Development Patterns
- **CLI-First Design**: All tools expect argparse-based invocation with `--help`
- **Consistent JSON Formatting**: 4-space indentation standard throughout
- **UTF-8 Encoding**: Critical for Spanish character handling
- **Environment-Driven**: VTEX credentials and configuration from root `.env`

### Testing & Validation
- **Single Upload Testing**: Use `test_single_upload.py` (17) for media upload validation
- **Rate Limiting Testing**: Scripts include `--delay` and `--timeout` parameters
- **API Response Validation**: Check timestamped JSON logs for successful operations
- **Error Tracking**: Failed operations exported to CSV for manual inspection

### Extension Guidelines
- Add new numbered directories for workflow extensions
- Follow docstring pattern with usage examples in module headers
- Implement comprehensive error handling with CSV/JSON exports
- Generate both data outputs and human-readable reports
- Use Unicode normalization for any text matching operations
- Include rate limiting for VTEX API operations (1-second minimum delays)
- Provide timestamped outputs for batch operation tracking

### Common Debugging Patterns
- **Environment Issues**: Check `.env` file for VTEX credentials and proper variable names
- **Text Matching**: Verify Unicode normalization for text matching issues  
- **API Failures**: Review generated markdown logs for API mapping and creation failures
- **Data Problems**: Examine CSV exports for problematic data requiring manual review
- **Format Issues**: Validate JSON indentation and encoding consistency (UTF-8, 4-space indent)
- **Rate Limiting**: Monitor API rate limits and adjust delays if necessary
- **Batch Operations**: Check timestamp folders for organized batch operation results
- **File Not Found**: Ensure input files exist and paths are correct (scripts don't create missing directories)
- **Permission Errors**: Verify venv activation and package installation in correct environment

## WebOps Webapp (`webapp/`)

**Start**: `./webapp/start.sh` — creates `webapp/backend/venv`, installs `requirements.txt`, runs uvicorn on http://localhost:8000 and Vite on http://localhost:5173.

**Webapp environment variables** (read from root `.env`):
- `DATABASE_URL`: PostgreSQL async URL (default `postgresql+asyncpg://vtex_app:password@localhost:5432/vtex_integration`)
- `JWT_SECRET_KEY`, `JWT_ALGORITHM` (HS256), `JWT_EXPIRE_MINUTES` (480)
- `FERNET_KEY`: encrypts tenant secrets in DB. If missing, secrets are stored unencrypted and the JWT secret falls back to an insecure default — always set both in real deployments.

### Backend (`webapp/backend/`, FastAPI async)
- `main.py`: single file with the `TOOLS` registry (`TOOLS_BY_ID` lookup) and all endpoints
- `models.py` / `database.py`: SQLAlchemy async (asyncpg). Tables are created on startup via `Base.metadata.create_all` (only creates missing tables — new columns need a manual migration)
  - `Tenant`, `User` (roles: `superadmin` = Laburu, full access; `admin` = manages own tenant; `operator` = runs tools)
  - `Tenant.tenant_type`: `standard` | `seller_portal`. A Seller Portal seller (e.g. a marketplace seller with its own VTEX account) is its own tenant with its own credentials, not a role; creating one seeds permissions with only the `SELLER_PORTAL_TOOL_IDS` tools (`step_79`) enabled; standard tenants get those tools disabled (startup migration `_migrate_seller_portal_tool_permissions` covers existing tenants)
  - `TenantConfig`: VTEX, FTP and Lambda/AWS credentials per tenant (token and FTP password encrypted with Fernet)
  - `TenantModulePermission`: which tools each tenant may use
  - `Job`: execution history
- `auth.py`: bcrypt password hashing, JWT creation/decoding, Fernet encrypt/decrypt

**Login flow (email + password)**: a person = one `User` row per tenant sharing the same email (email is required and unique per tenant, stored lowercase). `POST /auth/login {email, password}` matches all active users/tenants whose password verifies: 1 match → session JWT; 2+ → short-lived `selection_token` (type `account_select`, 10 min) + account list, completed via `POST /auth/select-account`. The session JWT carries `acct` (eligible user_ids) so `GET /auth/accounts` / `POST /auth/switch-account` change tenant without re-entering the password. `change-password` updates every same-email account that shared the current password.
- `templates/`: downloadable sample input files, named `step_NN_{input_name}.{ext}` (ext: csv, json or xlsx; `*.xlsx` is gitignored repo-wide except in this folder)

**Endpoints**: `/auth/*` (login, select-account, accounts, switch-account, me, change-password), `/api/users`, `/api/tenants`, `/api/access/{tenant_id}`, `/api/tools[/{id}[/readme|/template/{input}|/run]]`, `/api/jobs[/{id}[/files/{name}|/ftp-deploy]]`, `/api/jobs/reconcile`, `/api/config`, `/api/vtex-status`, `/api/ftp-status`, WebSocket `/ws/{job_id}`.

### Job execution flow (`POST /api/tools/{id}/run`)
1. Validate JWT and the tenant's module permission (superadmin bypasses)
2. Load `TenantConfig` → `_build_tenant_env()`; reject if `requires_vtex` and the tenant has no VTEX credentials
3. `destructive` tools: real mode only for admin/superadmin and requires typing the tenant account name; the script re-validates `--confirm-account`
4. Save uploads (multipart field `file__{field_name}`) into `/tmp/vtex_webapp/{tenant_id}/{job_id}/` and persist the `Job`
5. `_run_job()` runs the script with `asyncio.create_subprocess_exec` from `PROJECT_ROOT`; tenant env vars override the global `.env`. stdout/stderr are streamed over WebSocket; lines with the step 67 progress prefix become progress events (`_parse_progress_line`)
6. Output files in the job dir are collected, status (`completed`/`failed`) persisted and broadcast

Job files live in `/tmp`, so they are lost on reboot (DB records remain).

**FTP deploy** (`/api/jobs/{id}/ftp-deploy`): uploads a stock-diff NDJSON to the tenant FTP and invokes the tenant Lambda via boto3.

### Frontend (`webapp/frontend/src/`, React + TypeScript + Tailwind + Vite)
- Pages: `Login`, `ToolsCatalog` (`/tools`), `ToolDetail` (`/tools/:toolId`), `JobHistory` (`/jobs`), `Config` (admin), `Users`, `AccessManagement`; `/pipeline` redirects to `/tools`
- Components: `tools/ToolRunPanel` (form + run + logs + downloads), `tools/ToolDocsPanel` (README), `tools/ToolCatalogCard`, `LogPanel`, and a `ui/` kit (Button, Modal, ConfirmDialog, Toast…)
- `context/AuthContext` + `ProtectedRoute` (role-gated routes), `api/client.ts` for HTTP calls

### Adding a new tool (current pattern)
1. Create `NN_name/` with the argparse script and a README
2. Register it in `TOOLS` in `webapp/backend/main.py` (set `requires_vtex` / `destructive` as needed); optionally add a template in `webapp/backend/templates/`
3. Document the command in this file and `README.md`
4. One feature branch + PR per tool (`feat/<name>`)

## Dependencies

**Webapp backend**: pinned in `webapp/backend/requirements.txt` (fastapi, uvicorn, sqlalchemy[asyncio], asyncpg, alembic, passlib/bcrypt, python-jose, cryptography, boto3, pandas, openpyxl, xlwt).

**Core Libraries**:
- `json`, `csv`, `argparse`, `sys` (standard library)
- `requests` (VTEX API calls)
- `python-dotenv` (environment management)
- `unicodedata` (text normalization)

Dependencies are imported directly in scripts - no centralized requirements management.