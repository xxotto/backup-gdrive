# Comparar Google Drive contra Google Takeout de Photos

Este script hace dos cosas:

1. Recorre una carpeta de `Google Drive` y exporta un inventario CSV.
2. Compara ese inventario contra un directorio local descomprimido de `Google Takeout`.
3. Descarga desde Drive los archivos marcados como faltantes.
4. Compara una carpeta local contra `Takeout` y copia los faltantes a otra carpeta.

## 1. Preparar credenciales de Google Drive

Necesitas un `OAuth Client ID` de tipo `Desktop app`:

1. Entra a `Google Cloud Console`.
2. Crea o elige un proyecto.
3. Habilita `Google Drive API`.
4. Configura la pantalla de consentimiento OAuth si aún no existe.
5. Crea credenciales `OAuth client ID` de tipo `Desktop app`.
6. Descarga el JSON y guárdalo como `credentials.json` en esta carpeta.

El script usa solo el scope:

- `https://www.googleapis.com/auth/drive.readonly`

## 2. Instalar dependencias

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## 3. Exportar inventario de Drive

Puedes indicar la carpeta por ID:

```bash
python3 compare_drive_takeout.py export-drive \
  --folder-id TU_FOLDER_ID \
  --output drive_inventory.csv
```

O por ruta bajo `My Drive`:

```bash
python3 compare_drive_takeout.py export-drive \
  --folder-path "Fotos/2024/Viaje" \
  --output drive_inventory.csv
```

En el primer arranque se abrirá el flujo OAuth y se guardará `token.json`.

## 4. Comparar con Takeout

```bash
python3 compare_drive_takeout.py compare-takeout \
  --drive-inventory drive_inventory.csv \
  --takeout-dir /ruta/al/takeout_descomprimido \
  --report compare_report.csv
```

Si quieres permitir coincidencia por `nombre+tamaño` cuando Drive no tenga `md5`:

```bash
python3 compare_drive_takeout.py compare-takeout \
  --drive-inventory drive_inventory.csv \
  --takeout-dir /ruta/al/takeout_descomprimido \
  --report compare_report.csv \
  --fallback-name-size
```

Si solo quieres ver conteos y no generar todavía el CSV:

```bash
python3 compare_drive_takeout.py compare-takeout \
  --drive-inventory drive_inventory.csv \
  --takeout-dir /ruta/al/takeout_descomprimido \
  --summary-only
```

## Notas

- El `Takeout` se indexa ignorando `*.json`, `*.xmp`, `*.aae`, `*.thm`, `*.ini`, `*.db`, `.DS_Store` y `Thumbs.db`.
- La comparación principal se hace por `size + md5`.
- Si un archivo de Drive no tiene `md5Checksum`, queda como `unverifiable` salvo que uses `--fallback-name-size`.
- Archivos nativos de Google Workspace no suelen tener `md5Checksum` útil para este flujo.

## 5. Descargar faltantes

Una vez generado `compare_report.csv`, puedes descargar solo los archivos con estado `missing`:

```bash
python3 compare_drive_takeout.py download-missing \
  --report compare_report.csv \
  --output-dir /ruta/para_subir
```

Notas:

- El reporte debe haber sido generado con la versión actual del script, porque ahora incluye `file_id`.
- Los archivos se guardan respetando la ruta relativa de Drive debajo de `output-dir`.
- Si un archivo no se puede descargar, se reporta como error y el resto continúa.

## 6. Comparar carpeta local contra Takeout

Resumen sin generar CSV:

```bash
python3 compare_drive_takeout.py compare-local-takeout \
  --source-dir /ruta/a/tus_archivos_locales \
  --takeout-dir /ruta/al/takeout_descomprimido \
  --summary-only
```

Si quieres ver avance en consola más frecuente:

```bash
python3 compare_drive_takeout.py compare-local-takeout \
  --source-dir /ruta/a/tus_archivos_locales \
  --takeout-dir /ruta/al/takeout_descomprimido \
  --summary-only \
  --progress-every 100
```

Generando además un reporte CSV:

```bash
python3 compare_drive_takeout.py compare-local-takeout \
  --source-dir /ruta/a/tus_archivos_locales \
  --takeout-dir /ruta/al/takeout_descomprimido \
  --report local_compare_report.csv
```

El reporte incluye:

- `found`: archivo local hallado en el `Takeout`
- `missing`: archivo local que no aparece en el `Takeout`

## 7. Copiar faltantes locales

Después de generar `local_compare_report.csv`, copia solo los `missing`:

```bash
python3 compare_drive_takeout.py copy-missing-local \
  --report local_compare_report.csv \
  --output-dir /ruta/para_subir
```

Notas:

- Se conserva la ruta relativa de la carpeta local origen debajo de `output-dir`.
- La comparación local contra `Takeout` usa `size + md5`.
