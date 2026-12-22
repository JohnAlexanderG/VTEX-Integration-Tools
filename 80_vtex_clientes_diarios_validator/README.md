# 80_vtex_clientes_diarios_validator

Revisa los archivos diarios de clientes (`ClienDDMMYY.csv`) antes de cargarlos a VTEX Master Data (entidad `CL`). No llama a VTEX, no modifica los originales y no corrige datos: solo separa, explica y sugiere. Usa solo la librería estándar de Python.

## Uso

```bash
python3 clientes_diarios_validator.py Clien221226.csv salida   # un archivo
python3 clientes_diarios_validator.py carpeta/ salida          # todos los CSV de la carpeta
```

El CSV debe traer estas columnas: `documentType, document, firstName, lastName, gender, birthDate, email, phone, homePhone, isCorporate, isNewsletterOptIn, localeDefault`.

## Salida

- `{prefijo}_validos.csv`: filas listas para el paso 71, con las columnas originales.
- `{prefijo}_revision.csv`: filas con problemas, más `archivo`, `linea`, `Motivo` y `Sugerencia`.
- `{prefijo}_advertencias.csv`: filas válidas con algún aviso. También están en `_validos.csv`.
- `{prefijo}_REPORT.md`: conteos y números de línea, sin datos personales.

Con una carpeta, además genera el mismo juego por archivo (`{prefijo}_Clien221226_validos.csv`, etc.).

## Reglas

**A revisión:**
- Caracteres dañados: UTF-8 inválido, bytes nulos o caracteres de control. Se muestran como `�`.
- Correo inválido, o con un dominio que parece mal escrito (`gamil.com`, `hotmail.con`).
- Correo de relleno, que no es del cliente. No lleva sugerencia de correo. Son tres casos:
  - empieza por `notiene`, `sincorreo`, `nocorreo` o `noaplica`;
  - se parece a `facturaelectronica`, `facturacionelectronica` o sus versiones con `sentry` (hasta 4 letras de diferencia);
  - es de la empresa (`@homesentry.com`; se configura en `COMPANY_DOMAINS`).
- Correo o documento repetido en la ejecución. Van a revisión todas las filas del grupo.
- `CC` que no sea de 4 a 10 dígitos, `CE` que no sea de 3 a 10 letras o números, u otro tipo de documento.
- Celular que no sea `3` más 9 dígitos.
- Fecha de nacimiento inválida o futura, o edad mayor de 100 años.
- Nombre o apellido vacío, género distinto de `M`/`F`, o número de columnas incorrecto.

**Solo advertencia:** género vacío, nombre o apellido de una letra, celular repetido, menor de edad.

La edad se calcula a la fecha del nombre del archivo; si no la trae, a la de hoy.

## Notas

- Los repetidos solo se detectan entre los archivos de la misma ejecución. Para encontrar correos compartidos entre días, pasa la carpeta completa.
- La lista de dominios se basa en parecido con los más comunes. Si un dominio real cae en revisión, agrégalo a `LEGIT_DOMAINS`.

## Siguiente paso

```bash
python3 69_vtex_masterdata_search_exporter/vtex_masterdata_search_exporter.py -e CL -o CL.csv
python3 71_email_masterdata_diff/email_masterdata_diff.py CL.csv salida_validos.csv diff
python3 72_vtex_masterdata_patch_updater/vtex_masterdata_patch_updater.py diff_coincidencias_actualizar.csv --dry-run
python3 73_vtex_masterdata_document_creator/vtex_masterdata_document_creator.py diff_crear.csv --dry-run
```

Exporta `CL` de nuevo antes de cada carga: repetir el paso 73 con un archivo ya cargado crea duplicados.
