#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import os
import sys
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Tuple

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload


SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
FOLDER_MIME = "application/vnd.google-apps.folder"
IGNORED_SUFFIXES = {
    ".json",
    ".xmp",
    ".aae",
    ".thm",
    ".ini",
    ".db",
}
IGNORED_NAMES = {
    ".ds_store",
    "thumbs.db",
}
DEFAULT_PROGRESS_EVERY = 250


@dataclass
class DriveFile:
    file_id: str
    drive_path: str
    name: str
    mime_type: str
    size: Optional[int]
    md5_checksum: str


@dataclass
class LocalFile:
    local_path: str
    relative_path: str
    name: str
    size: int
    md5_checksum: str


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Exporta archivos de una carpeta de Google Drive y los compara contra un Google Takeout."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    export_parser = subparsers.add_parser(
        "export-drive", help="Recorre una carpeta de Drive y exporta un inventario CSV."
    )
    add_google_args(export_parser)
    group = export_parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--folder-id", help="ID de la carpeta raíz en Google Drive.")
    group.add_argument(
        "--folder-path",
        help="Ruta de carpetas bajo My Drive, por ejemplo 'Fotos/2024/Viaje'.",
    )
    export_parser.add_argument("--output", required=True, help="CSV de salida.")

    compare_parser = subparsers.add_parser(
        "compare-takeout",
        help="Compara el inventario exportado de Drive contra un directorio local de Takeout.",
    )
    compare_parser.add_argument("--drive-inventory", required=True, help="CSV generado por export-drive.")
    compare_parser.add_argument("--takeout-dir", required=True, help="Ruta al directorio descomprimido de Takeout.")
    compare_parser.add_argument("--report", help="CSV de salida con el resultado de la comparación.")
    compare_parser.add_argument(
        "--fallback-name-size",
        action="store_true",
        help="Si no hay md5 en Drive, intenta coincidir por nombre+tamaño.",
    )
    compare_parser.add_argument(
        "--summary-only",
        action="store_true",
        help="Solo muestra totales de la comparación; no escribe CSV.",
    )
    compare_parser.add_argument(
        "--progress-every",
        type=int,
        default=DEFAULT_PROGRESS_EVERY,
        help="Imprime avance cada N archivos procesados.",
    )

    local_compare_parser = subparsers.add_parser(
        "compare-local-takeout",
        help="Compara una carpeta local contra un directorio local de Takeout.",
    )
    local_compare_parser.add_argument("--source-dir", required=True, help="Carpeta local origen a comparar.")
    local_compare_parser.add_argument("--takeout-dir", required=True, help="Ruta al directorio descomprimido de Takeout.")
    local_compare_parser.add_argument("--report", help="CSV de salida con el resultado de la comparación.")
    local_compare_parser.add_argument(
        "--summary-only",
        action="store_true",
        help="Solo muestra totales de la comparación; no escribe CSV.",
    )
    local_compare_parser.add_argument(
        "--progress-every",
        type=int,
        default=DEFAULT_PROGRESS_EVERY,
        help="Imprime avance cada N archivos procesados.",
    )

    copy_local_parser = subparsers.add_parser(
        "copy-missing-local",
        help="Copia a otra carpeta los archivos locales marcados como missing en el reporte.",
    )
    copy_local_parser.add_argument("--report", required=True, help="CSV generado por compare-local-takeout.")
    copy_local_parser.add_argument(
        "--output-dir",
        required=True,
        help="Carpeta donde se copiarán los archivos faltantes.",
    )

    download_parser = subparsers.add_parser(
        "download-missing",
        help="Descarga desde Drive los archivos marcados como missing en el reporte.",
    )
    add_google_args(download_parser)
    download_parser.add_argument("--report", required=True, help="CSV generado por compare-takeout.")
    download_parser.add_argument(
        "--output-dir",
        required=True,
        help="Carpeta donde se descargarán los archivos faltantes.",
    )

    return parser.parse_args()


def add_google_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--credentials",
        default="credentials.json",
        help="Ruta al OAuth client JSON descargado desde Google Cloud.",
    )
    parser.add_argument(
        "--token",
        default="token.json",
        help="Ruta donde guardar/leer el token OAuth del usuario.",
    )


def authenticate(credentials_path: str, token_path: str):
    creds = None
    token_file = Path(token_path)
    if token_file.exists():
        creds = Credentials.from_authorized_user_file(str(token_file), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(credentials_path, SCOPES)
            creds = flow.run_local_server(port=0)
        token_file.write_text(creds.to_json(), encoding="utf-8")

    return build("drive", "v3", credentials=creds, cache_discovery=False)


def export_drive_inventory(args: argparse.Namespace) -> int:
    service = authenticate(args.credentials, args.token)
    folder_id = args.folder_id or resolve_drive_path(service, args.folder_path)
    root_name = get_file_name(service, folder_id)
    rows = list(iter_drive_files(service, folder_id, root_name))
    write_drive_inventory(args.output, rows)
    print(f"Inventario exportado: {args.output}")
    print(f"Archivos encontrados: {len(rows)}")
    return 0


def resolve_drive_path(service, folder_path: str) -> str:
    current_id = "root"
    clean_path = folder_path.strip("/ ")
    if not clean_path:
        return current_id

    for segment in clean_path.split("/"):
        query = (
            f"'{current_id}' in parents and trashed = false and "
            f"mimeType = '{FOLDER_MIME}' and name = '{escape_drive_query(segment)}'"
        )
        response = service.files().list(
            q=query,
            fields="files(id,name)",
            pageSize=10,
            includeItemsFromAllDrives=True,
            supportsAllDrives=True,
        ).execute()
        files = response.get("files", [])
        if not files:
            raise SystemExit(f"No se encontró la carpeta '{segment}' dentro de '{folder_path}'.")
        if len(files) > 1:
            raise SystemExit(
                f"La ruta '{folder_path}' es ambigua: hay varias carpetas llamadas '{segment}'. Usa --folder-id."
            )
        current_id = files[0]["id"]

    return current_id


def get_file_name(service, file_id: str) -> str:
    metadata = service.files().get(
        fileId=file_id,
        fields="id,name",
        supportsAllDrives=True,
    ).execute()
    return metadata["name"]


def iter_drive_files(service, folder_id: str, root_name: str) -> Iterator[DriveFile]:
    folders: List[Tuple[str, str]] = [(folder_id, root_name)]

    while folders:
        current_folder_id, current_path = folders.pop()
        page_token = None
        while True:
            response = service.files().list(
                q=f"'{current_folder_id}' in parents and trashed = false",
                fields="nextPageToken, files(id,name,mimeType,size,md5Checksum)",
                pageToken=page_token,
                pageSize=1000,
                includeItemsFromAllDrives=True,
                supportsAllDrives=True,
            ).execute()

            for item in response.get("files", []):
                item_path = f"{current_path}/{item['name']}"
                if item["mimeType"] == FOLDER_MIME:
                    folders.append((item["id"], item_path))
                    continue

                size = int(item["size"]) if "size" in item else None
                yield DriveFile(
                    file_id=item["id"],
                    drive_path=item_path,
                    name=item["name"],
                    mime_type=item["mimeType"],
                    size=size,
                    md5_checksum=item.get("md5Checksum", ""),
                )

            page_token = response.get("nextPageToken")
            if not page_token:
                break


def write_drive_inventory(output_path: str, rows: Iterable[DriveFile]) -> None:
    with open(output_path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=["file_id", "drive_path", "name", "mime_type", "size", "md5_checksum"],
        )
        writer.writeheader()
        for row in rows:
            writer.writerow(
                {
                    "file_id": row.file_id,
                    "drive_path": row.drive_path,
                    "name": row.name,
                    "mime_type": row.mime_type,
                    "size": row.size if row.size is not None else "",
                    "md5_checksum": row.md5_checksum,
                }
            )


def compare_takeout(args: argparse.Namespace) -> int:
    if not args.summary_only and not args.report:
        raise SystemExit("--report es obligatorio salvo que uses --summary-only.")

    drive_rows = read_drive_inventory(args.drive_inventory)
    print(f"Cargado inventario de Drive: {len(drive_rows)} archivos")
    takeout_index, takeout_stats = build_takeout_index(
        args.takeout_dir,
        progress_every=args.progress_every,
        progress_label="Takeout",
    )
    takeout_total = count_indexed_takeout_files(takeout_index)
    found = 0
    missing = 0
    unverifiable = 0
    total = 0

    writer = None
    output_file = None
    if args.report:
        output_file = open(args.report, "w", newline="", encoding="utf-8")
        writer = csv.DictWriter(
            output_file,
            fieldnames=[
                "file_id",
                "status",
                "reason",
                "drive_path",
                "name",
                "size",
                "md5_checksum",
                "matched_takeout_path",
            ],
        )
        writer.writeheader()

    try:
        for row in drive_rows:
            total += 1
            status, reason, matched_path = match_drive_file(row, takeout_index, args.fallback_name_size)
            if writer is not None:
                writer.writerow(
                    {
                        "file_id": row.file_id,
                        "status": status,
                        "reason": reason,
                        "drive_path": row.drive_path,
                        "name": row.name,
                        "size": row.size if row.size is not None else "",
                        "md5_checksum": row.md5_checksum,
                        "matched_takeout_path": matched_path,
                    }
                )
            if status == "found":
                found += 1
            elif status == "missing":
                missing += 1
            else:
                unverifiable += 1
            maybe_print_progress(
                label="Comparando Drive vs Takeout",
                current=total,
                total_count=len(drive_rows),
                every=args.progress_every,
            )
    finally:
        if output_file is not None:
            output_file.close()

    if args.report:
        print(f"Reporte generado: {args.report}")
    print(f"Takeout archivos físicos: {takeout_stats['physical_files']}")
    print(f"Takeout ignorados: {takeout_stats['ignored_files']}")
    print(f"Total Takeout indexado: {takeout_total}")
    print(f"Total Drive: {total}")
    print(f"Encontrados: {found}")
    print(f"Faltantes: {missing}")
    print(f"No verificables: {unverifiable}")
    return 0


def compare_local_takeout(args: argparse.Namespace) -> int:
    if not args.summary_only and not args.report:
        raise SystemExit("--report es obligatorio salvo que uses --summary-only.")

    source_rows, source_stats = build_local_inventory(
        args.source_dir,
        progress_every=args.progress_every,
        progress_label="Origen local",
    )
    print(f"Total origen local listo para comparar: {len(source_rows)}")
    takeout_index, takeout_stats = build_takeout_index(
        args.takeout_dir,
        progress_every=args.progress_every,
        progress_label="Takeout",
    )
    takeout_total = count_indexed_takeout_files(takeout_index)
    found = 0
    missing = 0
    total = 0

    writer = None
    output_file = None
    if args.report:
        output_file = open(args.report, "w", newline="", encoding="utf-8")
        writer = csv.DictWriter(
            output_file,
            fieldnames=[
                "status",
                "reason",
                "local_path",
                "relative_path",
                "name",
                "size",
                "md5_checksum",
                "matched_takeout_path",
            ],
        )
        writer.writeheader()

    try:
        for row in source_rows:
            total += 1
            matches = takeout_index["by_md5"].get((row.size, row.md5_checksum), [])
            if matches:
                status = "found"
                reason = "matched_by_md5"
                matched_path = matches[0]
                found += 1
            else:
                status = "missing"
                reason = "md5_not_found_in_takeout"
                matched_path = ""
                missing += 1

            if writer is not None:
                writer.writerow(
                    {
                        "status": status,
                        "reason": reason,
                        "local_path": row.local_path,
                        "relative_path": row.relative_path,
                        "name": row.name,
                        "size": row.size,
                        "md5_checksum": row.md5_checksum,
                        "matched_takeout_path": matched_path,
                    }
                )
            maybe_print_progress(
                label="Comparando local vs Takeout",
                current=total,
                total_count=len(source_rows),
                every=args.progress_every,
            )
    finally:
        if output_file is not None:
            output_file.close()

    if args.report:
        print(f"Reporte generado: {args.report}")
    print(f"Origen local archivos físicos: {source_stats['physical_files']}")
    print(f"Origen local ignorados: {source_stats['ignored_files']}")
    print(f"Total origen local indexado: {total}")
    print(f"Takeout archivos físicos: {takeout_stats['physical_files']}")
    print(f"Takeout ignorados: {takeout_stats['ignored_files']}")
    print(f"Total Takeout indexado: {takeout_total}")
    print(f"Encontrados: {found}")
    print(f"Faltantes: {missing}")
    return 0


def download_missing(args: argparse.Namespace) -> int:
    service = authenticate(args.credentials, args.token)
    missing_rows = read_missing_rows(args.report)
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    downloaded = 0
    skipped = 0

    for row in missing_rows:
        file_id = row.get("file_id", "").strip()
        if not file_id:
            print(f"Saltando sin file_id: {row.get('drive_path', '')}")
            skipped += 1
            continue

        relative_path = sanitize_drive_path(row.get("drive_path", row.get("name", file_id)))
        destination = output_dir / relative_path
        destination.parent.mkdir(parents=True, exist_ok=True)

        try:
            download_drive_file(service, file_id, destination)
            downloaded += 1
            print(f"Descargado: {destination}")
        except Exception as exc:
            print(f"Error descargando {row.get('drive_path', file_id)}: {exc}")
            skipped += 1

    print(f"Descargados: {downloaded}")
    print(f"Saltados/Error: {skipped}")
    return 0


def copy_missing_local(args: argparse.Namespace) -> int:
    missing_rows = read_missing_rows(args.report)
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    copied = 0
    skipped = 0

    for row in missing_rows:
        local_path = row.get("local_path", "").strip()
        relative_path = row.get("relative_path", "").strip()
        if not local_path:
            print("Saltando fila sin local_path")
            skipped += 1
            continue

        source = Path(local_path)
        if not source.is_file():
            print(f"No existe el archivo local: {local_path}")
            skipped += 1
            continue

        destination = output_dir / sanitize_local_relative_path(relative_path or source.name)
        destination.parent.mkdir(parents=True, exist_ok=True)
        copy_file(source, destination)
        copied += 1
        print(f"Copiado: {destination}")

    print(f"Copiados: {copied}")
    print(f"Saltados/Error: {skipped}")
    return 0


def read_drive_inventory(path: str) -> List[DriveFile]:
    rows: List[DriveFile] = []
    with open(path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        for raw in reader:
            rows.append(
                DriveFile(
                    file_id=raw["file_id"],
                    drive_path=raw["drive_path"],
                    name=raw["name"],
                    mime_type=raw["mime_type"],
                    size=int(raw["size"]) if raw["size"] else None,
                    md5_checksum=raw["md5_checksum"],
                )
            )
    return rows


def read_missing_rows(path: str) -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    with open(path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            if row.get("status") == "missing":
                rows.append(row)
    return rows


def build_local_inventory(
    root_dir: str,
    progress_every: int = DEFAULT_PROGRESS_EVERY,
    progress_label: str = "Origen local",
) -> Tuple[List[LocalFile], Dict[str, int]]:
    rows: List[LocalFile] = []
    stats = {
        "physical_files": 0,
        "ignored_files": 0,
    }
    root_path = Path(root_dir)
    started_at = time.time()

    for path in root_path.rglob("*"):
        if not path.is_file():
            continue
        stats["physical_files"] += 1
        maybe_print_progress(
            label=f"Escaneando {progress_label}",
            current=stats["physical_files"],
            every=progress_every,
            started_at=started_at,
        )
        if should_ignore(path):
            stats["ignored_files"] += 1
            continue

        rows.append(
            LocalFile(
                local_path=str(path),
                relative_path=str(path.relative_to(root_path)),
                name=path.name,
                size=path.stat().st_size,
                md5_checksum=file_md5(path),
            )
        )

    return rows, stats


def build_takeout_index(
    root_dir: str,
    progress_every: int = DEFAULT_PROGRESS_EVERY,
    progress_label: str = "Takeout",
) -> Tuple[Dict[str, Dict[Tuple[object, ...], List[str]]], Dict[str, int]]:
    by_md5: Dict[Tuple[int, str], List[str]] = defaultdict(list)
    by_name_size: Dict[Tuple[str, int], List[str]] = defaultdict(list)
    stats = {
        "physical_files": 0,
        "ignored_files": 0,
    }

    root_path = Path(root_dir)
    started_at = time.time()
    for path in root_path.rglob("*"):
        if not path.is_file():
            continue

        stats["physical_files"] += 1
        maybe_print_progress(
            label=f"Escaneando {progress_label}",
            current=stats["physical_files"],
            every=progress_every,
            started_at=started_at,
        )
        if should_ignore(path):
            stats["ignored_files"] += 1
            continue

        size = path.stat().st_size
        by_name_size[(path.name.casefold(), size)].append(str(path))
        by_md5[(size, file_md5(path))].append(str(path))

    return (
        {
            "by_md5": by_md5,
            "by_name_size": by_name_size,
        },
        stats,
    )


def count_indexed_takeout_files(
    takeout_index: Dict[str, Dict[Tuple[object, ...], List[str]]]
) -> int:
    return sum(len(paths) for paths in takeout_index["by_md5"].values())


def maybe_print_progress(
    label: str,
    current: int,
    total_count: Optional[int] = None,
    every: int = DEFAULT_PROGRESS_EVERY,
    started_at: Optional[float] = None,
) -> None:
    if every <= 0:
        return
    if current == 1 or current % every == 0:
        if total_count:
            message = f"{label}: {current}/{total_count}"
        else:
            message = f"{label}: {current}"
        if started_at:
            elapsed = max(time.time() - started_at, 0.001)
            rate = current / elapsed
            message += f" | {rate:.1f} archivos/s"
        print(message, flush=True)


def should_ignore(path: Path) -> bool:
    if path.name.casefold() in IGNORED_NAMES:
        return True
    return path.suffix.casefold() in IGNORED_SUFFIXES


def file_md5(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.md5()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def match_drive_file(
    row: DriveFile,
    takeout_index: Dict[str, Dict[Tuple[object, ...], List[str]]],
    fallback_name_size: bool,
) -> Tuple[str, str, str]:
    if row.size is None:
        return ("unverifiable", "drive_file_without_size", "")

    if row.md5_checksum:
        matches = takeout_index["by_md5"].get((row.size, row.md5_checksum), [])
        if matches:
            return ("found", "matched_by_md5", matches[0])
        return ("missing", "md5_not_found_in_takeout", "")

    if fallback_name_size:
        matches = takeout_index["by_name_size"].get((row.name.casefold(), row.size), [])
        if matches:
            return ("found", "matched_by_name_size", matches[0])
        return ("missing", "name_size_not_found_in_takeout", "")

    return ("unverifiable", "drive_file_without_md5", "")


def download_drive_file(service, file_id: str, destination: Path) -> None:
    request = service.files().get_media(fileId=file_id, supportsAllDrives=True)
    buffer = io.BytesIO()
    downloader = MediaIoBaseDownload(buffer, request)

    done = False
    while not done:
        _, done = downloader.next_chunk()

    destination.write_bytes(buffer.getvalue())


def copy_file(source: Path, destination: Path, chunk_size: int = 1024 * 1024) -> None:
    with source.open("rb") as src, destination.open("wb") as dst:
        while True:
            chunk = src.read(chunk_size)
            if not chunk:
                break
            dst.write(chunk)


def sanitize_drive_path(raw_path: str) -> Path:
    parts = [segment for segment in Path(raw_path).parts if segment not in ("", ".", "/")]
    if not parts:
        return Path("unnamed_file")
    return Path(*parts)


def sanitize_local_relative_path(raw_path: str) -> Path:
    parts = [segment for segment in Path(raw_path).parts if segment not in ("", ".", "/")]
    if not parts:
        return Path("unnamed_file")
    return Path(*parts)


def escape_drive_query(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def main() -> int:
    args = parse_args()
    if args.command == "export-drive":
        return export_drive_inventory(args)
    if args.command == "compare-takeout":
        return compare_takeout(args)
    if args.command == "compare-local-takeout":
        return compare_local_takeout(args)
    if args.command == "copy-missing-local":
        return copy_missing_local(args)
    if args.command == "download-missing":
        return download_missing(args)
    raise SystemExit(f"Comando desconocido: {args.command}")


if __name__ == "__main__":
    sys.exit(main())
