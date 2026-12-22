#!/usr/bin/env python3
"""
clientes_diarios_validator.py

Revisa los archivos diarios de clientes (ClienDDMMYY.csv) antes de cargarlos a
VTEX Master Data (entidad CL). No llama a VTEX ni modifica los originales.

Funcionalidad:
- Recibe un CSV o una carpeta con varios. Las columnas ya vienen con nombres de VTEX:
  documentType, document, firstName, lastName, gender, birthDate, email, phone,
  homePhone, isCorporate, isNewsletterOptIn, localeDefault
- Separa cada fila en _validos.csv o _revision.csv (con archivo, linea, motivo y
  sugerencia). Las sugerencias nunca se aplican.
- Los correos, cedulas y celulares repetidos se buscan entre TODOS los archivos
  de la ejecucion, no solo dentro de cada uno.
- Los avisos que no bloquean la fila van a _advertencias.csv.
- Los reportes .md solo llevan conteos y numeros de linea, sin datos personales.

Dependencias:
- Solo libreria estandar

Ejecucion:
    python3 clientes_diarios_validator.py Clien221226.csv salida
    python3 clientes_diarios_validator.py carpeta/ salida

Ejemplo:
    python3 80_vtex_clientes_diarios_validator/clientes_diarios_validator.py \\
        ~/Downloads/factor_sorpresa revision/clientes
    # Genera clientes_{validos,revision,advertencias}.csv y clientes_REPORT.md,
    # mas el mismo juego por archivo: clientes_Clien221226_validos.csv, etc.
"""
import argparse
import csv
import io
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import date, datetime

FIELDNAMES = [
    "documentType", "document", "firstName", "lastName", "gender", "birthDate",
    "email", "phone", "homePhone", "isCorporate", "isNewsletterOptIn", "localeDefault",
]
REVISION_FIELDS = ["archivo", "linea"] + FIELDNAMES + ["Motivo", "Sugerencia"]
ADVERTENCIA_FIELDS = ["archivo", "linea"] + FIELDNAMES + ["Advertencia"]

# Marca que dejan los bytes que no son UTF-8 valido y los bytes nulos
DAMAGED = "\ufffd"
# Tambien se consideran danados los caracteres de control
DAMAGED_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\ufffd]")

# Mismas reglas de documento y celular que el paso 70
DOCUMENT_RES = {
    "CC": re.compile(r"\d{4,10}"),
    "CE": re.compile(r"[A-Za-z0-9]{3,10}"),
}
PHONE_RE = re.compile(r"3\d{9}")
EMAIL_RE = re.compile(
    r"[A-Za-z0-9_%+'-]+(?:\.[A-Za-z0-9_%+'-]+)*"
    r"@(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,}"
)
FILE_DATE_RE = re.compile(r"(\d{6})$")

COMMON_DOMAINS = [
    "gmail.com", "hotmail.com", "outlook.com", "yahoo.com", "icloud.com", "live.com",
    "hotmail.es", "outlook.es", "yahoo.es", "yahoo.com.co", "msn.com",
]
# Dominios reales que se parecen a uno comun: no son errores de escritura
LEGIT_DOMAINS = {"mail.com", "ymail.com", "email.com", "gmx.com", "live.co", "me.com", "live.cl"}
TLD_FIXES = {"con": "com", "comm": "com", "cim": "com", "vom": "com", "cmo": "com", "ocm": "com"}

# Correos de relleno: los escribe la caja cuando el cliente no da el suyo
PLACEHOLDER_PREFIXES = ("notiene", "sincorreo", "nocorreo", "noaplica")
STORE_INVOICE_NAMES = (
    "facturaelectronica", "facturacionelectronica",
    "facturaelectronicasentry", "facturacionelectronicasentry",
)
STORE_INVOICE_MAX_TYPOS = 4
COMPANY_DOMAINS = {"homesentry.com"}

MAX_AGE = 100


def edit_distance(a, b):
    """Distancia de edicion; dos letras vecinas intercambiadas cuentan como 1."""
    rows = [list(range(len(b) + 1))]
    for i in range(1, len(a) + 1):
        row = [i]
        for j in range(1, len(b) + 1):
            cost = min(
                rows[i - 1][j] + 1,
                row[j - 1] + 1,
                rows[i - 1][j - 1] + (a[i - 1] != b[j - 1]),
            )
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                cost = min(cost, rows[i - 2][j - 2] + 1)
            row.append(cost)
        rows.append(row)
    return rows[-1][-1]


def suggest_domain(domain):
    """Retorna el dominio que probablemente se quiso escribir, o None si no hay sospecha."""
    domain = domain.lower()
    if domain in COMMON_DOMAINS or domain in LEGIT_DOMAINS:
        return None
    for common in COMMON_DOMAINS:
        # Texto pegado al final: gmail.com3001234567. Un punto si es otro dominio real.
        if domain.startswith(common) and not domain[len(common):].startswith("."):
            return common
    distance, best = min((edit_distance(domain, c), c) for c in COMMON_DOMAINS)
    if distance <= (2 if len(best) >= 9 else 1):
        return best
    name, _, tld = domain.rpartition(".")
    if name and tld in TLD_FIXES:
        return f"{name}.{TLD_FIXES[tld]}"
    return None


def is_placeholder_email(local, domain):
    """True si el correo no es del cliente: 'no tiene', facturacion de la tienda o de la empresa."""
    if domain.lower() in COMPANY_DOMAINS:
        return True
    name = re.sub(r"[^a-zñ]", "", local.lower())
    if name.startswith(PLACEHOLDER_PREFIXES):
        return True
    return any(
        # Si el largo ya difiere mas que el limite, no hace falta calcular la distancia
        abs(len(name) - len(known)) <= STORE_INVOICE_MAX_TYPOS
        and edit_distance(name, known) <= STORE_INVOICE_MAX_TYPOS
        for known in STORE_INVOICE_NAMES
    )


def reference_date(path):
    """Fecha del nombre del archivo (ClienDDMMYY.csv); si no la trae, hoy."""
    match = FILE_DATE_RE.search(os.path.splitext(os.path.basename(path))[0])
    if match:
        try:
            return datetime.strptime(match.group(1), "%d%m%y").date()
        except ValueError:
            pass
    return date.today()


def age_on(birth, today):
    return today.year - birth.year - ((today.month, today.day) < (birth.month, birth.day))


def read_records(path):
    """Lee un archivo y retorna sus filas, con la linea fisica del original."""
    with open(path, "rb") as f:
        text = f.read().decode("utf-8-sig", errors="replace").replace("\0", DAMAGED)
    # StringIO corta solo en saltos de linea; splitlines tambien lo haria en caracteres de control
    reader = csv.reader(io.StringIO(text, newline=""))
    header = [h.strip() for h in next(reader, [])]
    missing = [c for c in FIELDNAMES if c not in header]
    if missing:
        raise ValueError(f"{os.path.basename(path)}: faltan columnas {missing}. Encontradas: {header}")

    records = []
    for values in reader:
        if not values:
            continue
        padded = values + [""] * (len(header) - len(values))
        records.append({
            "archivo": os.path.basename(path),
            "linea": reader.line_num,
            "row": {k: v for k, v in zip(header, padded) if k in FIELDNAMES},
            "bad_width": len(values) != len(header),
            "today": reference_date(path),
            "motivos": [],
            "sugerencias": [],
            "advertencias": [],
        })
    return records


def check_record(record):
    """Valida una fila por si sola (sin compararla con las demas)."""
    row = record["row"]
    motivos, sugerencias, avisos = record["motivos"], record["sugerencias"], record["advertencias"]

    if record["bad_width"]:
        motivos.append("Número de columnas incorrecto")
    if any(DAMAGED_RE.search(v) for v in row.values()):
        motivos.append("Caracteres dañados")

    doc_type, document = row["documentType"], row["document"]
    if doc_type not in DOCUMENT_RES:
        motivos.append("Tipo de documento no soportado")
    elif not DOCUMENT_RES[doc_type].fullmatch(document):
        motivos.append(f"{doc_type} inválida")
        cleaned = re.sub(r"[^A-Za-z0-9]", "", document)
        if cleaned != document and DOCUMENT_RES[doc_type].fullmatch(cleaned):
            sugerencias.append(f"document: {cleaned}")

    email = row["email"].strip()
    local, _, domain = email.rpartition("@")
    suggested = suggest_domain(domain) if local else None
    if not EMAIL_RE.fullmatch(email):
        motivos.append("Correo inválido")
    elif suggested:
        motivos.append("Dominio de correo sospechoso")
    placeholder = is_placeholder_email(local, domain)
    if placeholder:
        motivos.append("Correo de relleno")
    # Corregir el dominio de un correo de relleno no lo vuelve real
    if suggested and not placeholder and EMAIL_RE.fullmatch(f"{local}@{suggested}"):
        sugerencias.append(f"email: {local}@{suggested}")

    if not PHONE_RE.fullmatch(row["homePhone"]):
        motivos.append("Celular inválido")

    try:
        birth = datetime.strptime(row["birthDate"], "%Y-%m-%dT%H:%M:%SZ").date()
    except ValueError:
        motivos.append("Fecha de nacimiento inválida")
    else:
        age = age_on(birth, record["today"])
        if age < 0:
            motivos.append("Fecha de nacimiento futura")
        elif age > MAX_AGE:
            motivos.append(f"Edad mayor de {MAX_AGE}")
        elif age < 18:
            avisos.append("Menor de edad")

    for field, label in (("firstName", "Nombre"), ("lastName", "Apellido")):
        length = len(row[field].strip())
        if length == 0:
            motivos.append(f"{label} vacío")
        elif length == 1:
            avisos.append(f"{label} de una letra")

    if not row["gender"].strip():
        avisos.append("Género vacío")
    elif row["gender"] not in ("M", "F"):
        motivos.append("Género no reconocido")


def check_repeated(records):
    """Marca correos y documentos repetidos (revision) y celulares repetidos (aviso)."""
    checks = (
        ("email", "Correo compartido", "motivos"),
        ("document", "Documento repetido", "motivos"),
        ("homePhone", "Celular repetido", "advertencias"),
    )
    for field, label, target in checks:
        groups = defaultdict(list)
        for record in records:
            value = record["row"][field].strip().lower()
            if value:
                groups[value].append(record)
        for group in groups.values():
            if len(group) > 1:
                for record in group:
                    record[target].append(f"{label} ({len(group)} filas)")


def write_csv(path, rows, fieldnames):
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def count_labels(records, key):
    """Cuenta por motivo, sin el tamano del grupo de repetidos."""
    counts, lines = Counter(), defaultdict(list)
    for record in records:
        for label in record[key]:
            label = re.sub(r" \(\d+ filas\)$", "", label)
            counts[label] += 1
            lines[label].append(record)
    return counts, lines


def report_section(title, records, key, show_lines):
    counts, lines = count_labels(records, key)
    out = [f"## {title}", ""]
    for label, count in counts.most_common():
        detail = f" (líneas {', '.join(str(r['linea']) for r in lines[label])})" if show_lines else ""
        out.append(f"- {label}: {count}{detail}")
    if not counts:
        out.append("- (ninguno)")
    return out + [""]


def write_outputs(prefix, records, per_file=None):
    """Escribe los tres CSV y el reporte. per_file agrega el desglose por archivo."""
    validos = [r for r in records if not r["motivos"]]
    revision = [r for r in records if r["motivos"]]
    con_aviso = [r for r in validos if r["advertencias"]]

    def origin(record):
        return {"archivo": record["archivo"], "linea": record["linea"], **record["row"]}

    write_csv(f"{prefix}_validos.csv", [r["row"] for r in validos], FIELDNAMES)
    write_csv(
        f"{prefix}_revision.csv",
        [{**origin(r), "Motivo": "; ".join(r["motivos"]), "Sugerencia": "; ".join(r["sugerencias"])}
         for r in revision],
        REVISION_FIELDS,
    )
    write_csv(
        f"{prefix}_advertencias.csv",
        [{**origin(r), "Advertencia": "; ".join(r["advertencias"])} for r in con_aviso],
        ADVERTENCIA_FIELDS,
    )

    lines = [
        "# Reporte de revisión de clientes diarios",
        "",
        f"**Fecha de ejecución:** {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        f"- Total de filas: {len(records)}",
        f"- Válidas: {len(validos)} (de ellas, con advertencia: {len(con_aviso)})",
        f"- A revisión: {len(revision)}",
        "",
    ]
    if per_file:
        lines += ["## Por archivo", "", "| Archivo | Filas | Válidas | A revisión |", "|---|---|---|---|"]
        for name, group in per_file.items():
            bad = sum(1 for r in group if r["motivos"])
            lines.append(f"| {name} | {len(group)} | {len(group) - bad} | {bad} |")
        lines.append("")
    show_lines = not per_file
    lines += ["Una fila puede tener varios motivos.", ""]
    lines += report_section("Motivos de revisión", revision, "motivos", show_lines)
    lines += report_section("Advertencias en filas válidas", con_aviso, "advertencias", False)
    with open(f"{prefix}_REPORT.md", "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return len(validos), len(revision)


def main():
    parser = argparse.ArgumentParser(
        description="Revisa los archivos diarios de clientes antes de cargarlos a VTEX Master Data (no llama a VTEX).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Ejemplos:
  python3 clientes_diarios_validator.py Clien221226.csv salida
  python3 clientes_diarios_validator.py carpeta/ salida
""",
    )
    parser.add_argument("input_path", help="CSV de clientes, o carpeta con varios CSV")
    parser.add_argument(
        "output_prefix",
        help="Prefijo de salida (genera _validos.csv, _revision.csv, _advertencias.csv y _REPORT.md)",
    )
    args = parser.parse_args()

    if os.path.isdir(args.input_path):
        paths = sorted(
            os.path.join(args.input_path, n) for n in os.listdir(args.input_path)
            if n.lower().endswith(".csv") and not n.startswith(".")
        )
    else:
        paths = [args.input_path]
    if not paths:
        print(f"✗ No hay archivos CSV en {args.input_path}", file=sys.stderr)
        sys.exit(1)

    per_file = {}
    try:
        for path in paths:
            per_file[os.path.basename(path)] = read_records(path)
    except (OSError, ValueError, csv.Error) as exc:
        print(f"✗ {exc}", file=sys.stderr)
        sys.exit(1)

    records = [r for group in per_file.values() for r in group]
    for record in records:
        check_record(record)
    check_repeated(records)

    os.makedirs(os.path.dirname(os.path.abspath(args.output_prefix)), exist_ok=True)
    if len(per_file) > 1:
        for name, group in per_file.items():
            ok, bad = write_outputs(f"{args.output_prefix}_{os.path.splitext(name)[0]}", group)
            print(f"  {name}: {len(group)} filas, {ok} válidas, {bad} a revisión")
    ok, bad = write_outputs(args.output_prefix, records, per_file if len(per_file) > 1 else None)
    print(f"✓ Filas procesadas: {len(records)}")
    print(f"✓ Válidas: {ok} -> {args.output_prefix}_validos.csv")
    print(f"⚠ A revisión: {bad} -> {args.output_prefix}_revision.csv")
    print(f"✓ Reporte: {args.output_prefix}_REPORT.md")


if __name__ == "__main__":
    main()
