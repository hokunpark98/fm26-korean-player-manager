from __future__ import annotations

import csv
import json
import os
import shutil
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, TextIO, Tuple

from .paths import safe_project_folder
from .schema import CSV_HEADERS


EXPORT_FIELDS = list(CSV_HEADERS.keys())


def _player_for_export(row: Dict[str, Any]) -> Dict[str, Any]:
    player = {field: row.get(field) for field in EXPORT_FIELDS}
    generated = player.get("is_generated")
    player["is_generated"] = None if generated is None else bool(generated)
    return player


@contextmanager
def _atomic_text_writer(path: Path) -> Iterator[TextIO]:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=".fm26-", dir=str(path.parent))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            yield handle
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
    except Exception:
        try:
            os.unlink(temporary_name)
        except OSError:
            pass
        raise


def _atomic_copy(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=".fm26-", dir=str(destination.parent)
    )
    try:
        with source.open("rb") as source_handle, os.fdopen(descriptor, "wb") as target_handle:
            shutil.copyfileobj(source_handle, target_handle, length=1024 * 1024)
            target_handle.flush()
            os.fsync(target_handle.fileno())
        os.replace(temporary_name, destination)
    except Exception:
        try:
            os.unlink(temporary_name)
        except OSError:
            pass
        raise


def _write_csv(path: Path, players: List[Dict[str, Any]]) -> None:
    with _atomic_text_writer(path) as handle:
        handle.write("\ufeff")
        writer = csv.DictWriter(handle, fieldnames=EXPORT_FIELDS, extrasaction="ignore")
        writer.writerow({field: CSV_HEADERS[field] for field in EXPORT_FIELDS})
        for row in players:
            exported = _player_for_export(row)
            if exported["is_generated"] is True:
                exported["is_generated"] = "예"
            elif exported["is_generated"] is False:
                exported["is_generated"] = "아니오"
            else:
                exported["is_generated"] = ""
            writer.writerow(exported)


def _write_json(
    path: Path,
    project_name: str,
    players: List[Dict[str, Any]],
    metadata: Dict[str, Any],
) -> None:
    exported_at = datetime.now().astimezone().isoformat(timespec="seconds")
    with _atomic_text_writer(path) as handle:
        handle.write("{\n")
        handle.write('  "schema_version": 2,\n')
        handle.write(
            '  "project": {},\n'.format(json.dumps(project_name, ensure_ascii=False))
        )
        handle.write(
            '  "exported_at": {},\n'.format(json.dumps(exported_at, ensure_ascii=False))
        )
        handle.write(
            '  "summary": {},\n'.format(
                json.dumps(metadata, ensure_ascii=False, sort_keys=True)
            )
        )
        handle.write('  "players": [\n')
        for index, row in enumerate(players):
            if index:
                handle.write(",\n")
            handle.write("    ")
            handle.write(
                json.dumps(
                    _player_for_export(row),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )
        handle.write("\n  ]\n}\n")


def export_versioned_players(
    export_root: Path,
    project_name: str,
    players: List[Dict[str, Any]],
    metadata: Dict[str, Any],
) -> Tuple[Path, Path]:
    """Write a unique immutable CSV/JSON pair without touching latest aliases."""
    project_dir = export_root / safe_project_folder(project_name) / "exports"
    timestamp = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S_%f")
    version = "{}-{}".format(timestamp, uuid.uuid4().hex[:12])
    csv_path = project_dir / "{}_players.csv".format(version)
    json_path = project_dir / "{}_players.json".format(version)

    try:
        _write_csv(csv_path, players)
        _write_json(json_path, project_name, players, metadata)
    except Exception:
        for path in (csv_path, json_path):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    return csv_path, json_path


def publish_latest_player_exports(csv_path: Path, json_path: Path) -> None:
    """Best-effort caller hook for aliases after the owning DB commit succeeds."""
    csv_path = Path(csv_path)
    json_path = Path(json_path)
    if csv_path.parent != json_path.parent:
        raise ValueError("CSV와 JSON 버전 파일은 같은 폴더에 있어야 합니다.")
    project_dir = csv_path.parent
    _atomic_copy(csv_path, project_dir / "players_latest.csv")
    _atomic_copy(json_path, project_dir / "players_latest.json")
