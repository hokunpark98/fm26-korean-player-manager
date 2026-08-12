from __future__ import annotations

import sqlite3
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from .schema import FM_SNAPSHOT_FIELDS, StandardPlayer


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


@dataclass(frozen=True)
class Project:
    id: int
    name: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class ProjectStats:
    total: int = 0
    generated: int = 0
    generated_missing_gender: int = 0
    new: int = 0
    changed: int = 0


@dataclass
class ApplyResult:
    new_count: int
    changed_count: int
    unchanged_count: int


@dataclass(frozen=True)
class FMSnapshotIdentity:
    parser_version: Optional[int]
    import_hash: Optional[str]


@dataclass
class FMImportCommitResult:
    applied: ApplyResult
    players: List[Dict[str, Any]]
    import_id: int
    output_csv: Path
    output_json: Path


@dataclass(frozen=True)
class FMImportSkipResult:
    import_id: int
    total_count: int
    output_csv: str
    output_json: str
    encoding: str


@dataclass(frozen=True)
class ProjectDataRemovalResult:
    """Counts of SQLite rows removed for one project.

    These counts cover only records stored inside the application database.  Save
    files and exported CSV/JSON files referenced by import rows are deliberately
    outside the responsibility of the storage layer and are never removed.
    """

    project_id: int
    players_removed: int
    imports_removed: int
    snapshot_states_removed: int
    local_states_removed: int
    project_removed: bool = False

    @property
    def data_rows_removed(self) -> int:
        return (
            self.players_removed
            + self.imports_removed
            + self.snapshot_states_removed
            + self.local_states_removed
        )


class Database:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            schema_version = int(
                connection.execute("PRAGMA user_version").fetchone()[0]
            )
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS projects (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS players (
                    project_id INTEGER NOT NULL,
                    unique_id TEXT NOT NULL,
                    original_name TEXT NOT NULL DEFAULT '',
                    korean_name TEXT NOT NULL DEFAULT '',
                    nationality TEXT NOT NULL DEFAULT '',
                    gender_code INTEGER,
                    ethnicity_code INTEGER,
                    is_generated INTEGER,
                    face_image TEXT NOT NULL DEFAULT '',
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (project_id, unique_id),
                    FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS imports (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL,
                    file_path TEXT NOT NULL,
                    file_name TEXT NOT NULL,
                    file_hash TEXT NOT NULL,
                    file_size INTEGER NOT NULL DEFAULT 0,
                    file_format TEXT NOT NULL DEFAULT '',
                    encoding TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    total_count INTEGER NOT NULL DEFAULT 0,
                    new_count INTEGER NOT NULL DEFAULT 0,
                    changed_count INTEGER NOT NULL DEFAULT 0,
                    unchanged_count INTEGER NOT NULL DEFAULT 0,
                    output_csv TEXT NOT NULL DEFAULT '',
                    output_json TEXT NOT NULL DEFAULT '',
                    error_message TEXT NOT NULL DEFAULT '',
                    imported_at TEXT NOT NULL,
                    FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_imports_project_date
                    ON imports(project_id, imported_at DESC);
                CREATE INDEX IF NOT EXISTS idx_imports_hash_status
                    ON imports(project_id, file_hash, status);

                CREATE TABLE IF NOT EXISTS fm_snapshot_state (
                    project_id INTEGER PRIMARY KEY,
                    parser_version INTEGER NOT NULL,
                    import_hash TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS player_local_state (
                    project_id INTEGER NOT NULL,
                    unique_id TEXT NOT NULL,
                    korean_name TEXT NOT NULL DEFAULT '',
                    face_image TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (project_id, unique_id),
                    FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS name_dictionary (
                    original_name TEXT NOT NULL,
                    nationality TEXT NOT NULL DEFAULT '',
                    korean_name TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT '',
                    confidence REAL NOT NULL DEFAULT 0,
                    use_count INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (original_name, nationality)
                );
                """
            )
            player_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(players)")
            }
            additions = {
                "gender_code": "INTEGER",
                "ethnicity_code": "INTEGER",
            }
            for column, declaration in additions.items():
                if column not in player_columns:
                    connection.execute(
                        "ALTER TABLE players ADD COLUMN {} {}".format(column, declaration)
                    )
            if schema_version < 8:
                # Version 8 physically removes the old list-import payload instead
                # of retaining dormant columns.  Rebuilding keeps the migration
                # transactional and preserves only direct-save/local feature data.
                player_columns = {
                    row["name"]
                    for row in connection.execute("PRAGMA table_info(players)")
                }
                removed_player_columns = {
                    "second_nationality", "age", "date_of_birth", "height_cm",
                    "position", "preferred_foot", "club", "ability",
                    "current_ability", "potential_ability", "attributes", "wage",
                    "value", "contract_expiry", "raw_json", "source_fingerprint",
                }
                if player_columns & removed_player_columns:
                    connection.execute("ALTER TABLE players RENAME TO players_v7_legacy")
                    connection.execute(
                        """
                        CREATE TABLE players (
                            project_id INTEGER NOT NULL,
                            unique_id TEXT NOT NULL,
                            original_name TEXT NOT NULL DEFAULT '',
                            korean_name TEXT NOT NULL DEFAULT '',
                            nationality TEXT NOT NULL DEFAULT '',
                            gender_code INTEGER,
                            ethnicity_code INTEGER,
                            is_generated INTEGER,
                            face_image TEXT NOT NULL DEFAULT '',
                            first_seen_at TEXT NOT NULL,
                            last_seen_at TEXT NOT NULL,
                            updated_at TEXT NOT NULL,
                            PRIMARY KEY (project_id, unique_id),
                            FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
                        )
                        """
                    )
                    connection.execute(
                        "INSERT INTO players("
                        "project_id, unique_id, original_name, korean_name, nationality, "
                        "gender_code, ethnicity_code, is_generated, face_image, first_seen_at, "
                        "last_seen_at, updated_at) "
                        "SELECT project_id, unique_id, original_name, "
                        "CASE WHEN is_generated = 1 THEN korean_name ELSE '' END, "
                        "nationality, gender_code, ethnicity_code, is_generated, "
                        "CASE WHEN is_generated = 1 THEN face_image ELSE '' END, "
                        "first_seen_at, last_seen_at, updated_at FROM players_v7_legacy"
                    )
                    connection.execute("DROP TABLE players_v7_legacy")

                import_columns = {
                    row["name"]
                    for row in connection.execute("PRAGMA table_info(imports)")
                }
                if {"duplicate_count", "invalid_count"} & import_columns:
                    connection.execute("DROP INDEX IF EXISTS idx_imports_project_date")
                    connection.execute("DROP INDEX IF EXISTS idx_imports_hash_status")
                    connection.execute("ALTER TABLE imports RENAME TO imports_v7_legacy")
                    connection.execute(
                        """
                        CREATE TABLE imports (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            project_id INTEGER NOT NULL,
                            file_path TEXT NOT NULL,
                            file_name TEXT NOT NULL,
                            file_hash TEXT NOT NULL,
                            file_size INTEGER NOT NULL DEFAULT 0,
                            file_format TEXT NOT NULL DEFAULT '',
                            encoding TEXT NOT NULL DEFAULT '',
                            status TEXT NOT NULL,
                            total_count INTEGER NOT NULL DEFAULT 0,
                            new_count INTEGER NOT NULL DEFAULT 0,
                            changed_count INTEGER NOT NULL DEFAULT 0,
                            unchanged_count INTEGER NOT NULL DEFAULT 0,
                            output_csv TEXT NOT NULL DEFAULT '',
                            output_json TEXT NOT NULL DEFAULT '',
                            error_message TEXT NOT NULL DEFAULT '',
                            imported_at TEXT NOT NULL,
                            FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
                        )
                        """
                    )
                    connection.execute(
                        "INSERT INTO imports("
                        "id, project_id, file_path, file_name, file_hash, file_size, "
                        "file_format, encoding, status, total_count, new_count, changed_count, "
                        "unchanged_count, output_csv, output_json, error_message, imported_at) "
                        "SELECT id, project_id, file_path, file_name, file_hash, file_size, "
                        "file_format, encoding, status, total_count, new_count, changed_count, "
                        "unchanged_count, output_csv, output_json, error_message, imported_at "
                        "FROM imports_v7_legacy"
                    )
                    connection.execute("DROP TABLE imports_v7_legacy")
                    connection.execute(
                        "CREATE INDEX idx_imports_project_date "
                        "ON imports(project_id, imported_at DESC)"
                    )
                    connection.execute(
                        "CREATE INDEX idx_imports_hash_status "
                        "ON imports(project_id, file_hash, status)"
                    )

                # Local restoration data is valid only for generated players.
                # Older builds exposed an unrestricted local-field update helper,
                # so scrub any values attached to real or unclassified players.
                connection.execute(
                    "UPDATE players SET korean_name = '', face_image = '' "
                    "WHERE is_generated IS NOT 1"
                )
                connection.execute("DELETE FROM player_local_state")
                connection.execute(
                    "INSERT INTO player_local_state("
                    "project_id, unique_id, korean_name, face_image, updated_at) "
                    "SELECT project_id, unique_id, korean_name, face_image, updated_at "
                    "FROM players WHERE is_generated = 1 "
                    "AND (korean_name <> '' OR face_image <> '')"
                )
                connection.execute("PRAGMA user_version = 8")

            if schema_version < 9:
                # Version 9 keeps only fields consumed by save localization or
                # face assignment and removes the unread detailed-change table.
                player_columns = {
                    row["name"]
                    for row in connection.execute("PRAGMA table_info(players)")
                }
                redundant_player_columns = {
                    "nationality_code",
                    "gender",
                    "ethnicity",
                    "skin_tone",
                    "skin_tone_code",
                }
                if player_columns & redundant_player_columns:
                    connection.execute("ALTER TABLE players RENAME TO players_v8_legacy")
                    connection.execute(
                        """
                        CREATE TABLE players (
                            project_id INTEGER NOT NULL,
                            unique_id TEXT NOT NULL,
                            original_name TEXT NOT NULL DEFAULT '',
                            korean_name TEXT NOT NULL DEFAULT '',
                            nationality TEXT NOT NULL DEFAULT '',
                            gender_code INTEGER,
                            ethnicity_code INTEGER,
                            is_generated INTEGER,
                            face_image TEXT NOT NULL DEFAULT '',
                            first_seen_at TEXT NOT NULL,
                            last_seen_at TEXT NOT NULL,
                            updated_at TEXT NOT NULL,
                            PRIMARY KEY (project_id, unique_id),
                            FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
                        )
                        """
                    )
                    connection.execute(
                        "INSERT INTO players("
                        "project_id, unique_id, original_name, korean_name, nationality, "
                        "gender_code, ethnicity_code, is_generated, face_image, first_seen_at, "
                        "last_seen_at, updated_at) "
                        "SELECT project_id, unique_id, original_name, korean_name, nationality, "
                        "gender_code, ethnicity_code, is_generated, face_image, first_seen_at, "
                        "last_seen_at, updated_at FROM players_v8_legacy"
                    )
                    connection.execute("DROP TABLE players_v8_legacy")
                connection.execute("DROP TABLE IF EXISTS player_changes")
                connection.execute("PRAGMA user_version = 9")

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.path), timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA journal_mode = WAL")
        return connection

    def ensure_project(self, name: str) -> Project:
        name = " ".join(name.split()).strip()
        if not name:
            raise ValueError("프로젝트 이름을 입력해 주세요.")
        timestamp = now_iso()
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO projects(name, created_at, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(name) DO UPDATE SET updated_at = excluded.updated_at",
                (name, timestamp, timestamp),
            )
            row = connection.execute(
                "SELECT id, name, created_at, updated_at FROM projects WHERE name = ? COLLATE NOCASE",
                (name,),
            ).fetchone()
        return Project(**dict(row))

    def list_projects(self) -> List[Project]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id, name, created_at, updated_at FROM projects ORDER BY updated_at DESC, name"
            ).fetchall()
        return [Project(**dict(row)) for row in rows]

    def get_project(self, project_id: int) -> Project:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT id, name, created_at, updated_at FROM projects WHERE id = ?", (project_id,)
            ).fetchone()
        if row is None:
            raise ValueError("프로젝트를 찾을 수 없습니다.")
        return Project(**dict(row))

    def reset_project_data(self, project_id: int) -> ProjectDataRemovalResult:
        """Clear all imported data for one project while retaining the project.

        This operation is intentionally limited to SQLite rows.  In particular,
        paths saved in ``imports.file_path``, ``output_csv`` and ``output_json``
        are metadata only; their files are never opened, changed, or deleted.
        The global name dictionary is retained so learned transliterations remain
        reusable after a project reset.
        """
        timestamp = now_iso()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            result = self._project_data_removal_counts(connection, project_id)

            # Delete explicitly instead of relying on the project cascade because
            # the project itself must remain available for a fresh import.
            connection.execute("DELETE FROM imports WHERE project_id = ?", (project_id,))
            connection.execute(
                "DELETE FROM fm_snapshot_state WHERE project_id = ?", (project_id,)
            )
            connection.execute(
                "DELETE FROM player_local_state WHERE project_id = ?", (project_id,)
            )
            connection.execute("DELETE FROM players WHERE project_id = ?", (project_id,))
            connection.execute(
                "UPDATE projects SET updated_at = ? WHERE id = ?", (timestamp, project_id)
            )

        return result

    def delete_project(self, project_id: int) -> ProjectDataRemovalResult:
        """Delete one project and its database rows using foreign-key cascades.

        No source save or exported file is deleted.  ``name_dictionary`` has no
        project ownership and therefore remains intact.
        """
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            counts = self._project_data_removal_counts(connection, project_id)
            cursor = connection.execute("DELETE FROM projects WHERE id = ?", (project_id,))
            if cursor.rowcount != 1:
                # The existence check in _project_data_removal_counts happens in
                # this same write transaction, so this would signal corruption or
                # an unexpected trigger rather than a normal race.
                raise RuntimeError("프로젝트를 삭제하지 못했습니다.")

        return ProjectDataRemovalResult(
            project_id=counts.project_id,
            players_removed=counts.players_removed,
            imports_removed=counts.imports_removed,
            snapshot_states_removed=counts.snapshot_states_removed,
            local_states_removed=counts.local_states_removed,
            project_removed=True,
        )

    @staticmethod
    def _project_data_removal_counts(
        connection: sqlite3.Connection, project_id: int
    ) -> ProjectDataRemovalResult:
        project = connection.execute(
            "SELECT 1 FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
        if project is None:
            raise ValueError("프로젝트를 찾을 수 없습니다.")

        def count(table: str) -> int:
            # Table names are fixed literals owned by this module; only the value
            # is user supplied and is parameterized.
            row = connection.execute(
                "SELECT COUNT(*) AS count FROM {} WHERE project_id = ?".format(table),
                (project_id,),
            ).fetchone()
            return int(row["count"])

        return ProjectDataRemovalResult(
            project_id=project_id,
            players_removed=count("players"),
            imports_removed=count("imports"),
            snapshot_states_removed=count("fm_snapshot_state"),
            local_states_removed=count("player_local_state"),
        )

    @staticmethod
    def _fm_snapshot_identity_on_connection(
        connection: sqlite3.Connection, project_id: int
    ) -> FMSnapshotIdentity:
        row = connection.execute(
            "SELECT parser_version, import_hash FROM fm_snapshot_state "
            "WHERE project_id = ?",
            (project_id,),
        ).fetchone()
        if row is None:
            return FMSnapshotIdentity(None, None)
        return FMSnapshotIdentity(int(row["parser_version"]), str(row["import_hash"]))

    def capture_fm_snapshot_identity(self, project_id: int) -> FMSnapshotIdentity:
        """Capture the snapshot identity that a later parsed import must replace."""
        with self._connect() as connection:
            project = connection.execute(
                "SELECT 1 FROM projects WHERE id = ?", (project_id,)
            ).fetchone()
            if project is None:
                raise ValueError("프로젝트를 찾을 수 없습니다.")
            return self._fm_snapshot_identity_on_connection(connection, project_id)

    @classmethod
    def _require_fm_snapshot_identity(
        cls,
        connection: sqlite3.Connection,
        project_id: int,
        expected: FMSnapshotIdentity,
    ) -> None:
        current = cls._fm_snapshot_identity_on_connection(connection, project_id)
        if current != expected:
            raise RuntimeError(
                "FM 세이브를 해석하는 동안 프로젝트 스냅샷이 변경되었습니다."
            )

    def record_identical_fm_import_if_current(
        self,
        *,
        project_id: int,
        parser_version: int,
        file_path: str,
        file_name: str,
        file_hash: str,
        file_size: int,
        imported_at: str,
    ) -> Optional[FMImportSkipResult]:
        """Atomically revalidate and record an identical current-save skip."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            identity = self._fm_snapshot_identity_on_connection(connection, project_id)
            if identity != FMSnapshotIdentity(parser_version, file_hash):
                return None
            previous = connection.execute(
                "SELECT encoding, output_csv, output_json FROM imports "
                "WHERE project_id = ? AND file_hash = ? AND status = 'success' "
                "AND file_format = 'fm26-save' "
                "ORDER BY imported_at DESC, id DESC LIMIT 1",
                (project_id, file_hash),
            ).fetchone()
            if previous is None:
                return None
            output_csv = Path(str(previous["output_csv"] or ""))
            output_json = Path(str(previous["output_json"] or ""))
            if not output_csv.is_file() or not output_json.is_file():
                # The snapshot can still be current while a user or cleanup tool
                # has removed its exports. Re-run the full import so the returned
                # success row never points at a missing result pair.
                return None
            total_count = int(
                connection.execute(
                    "SELECT COUNT(*) FROM players WHERE project_id = ?",
                    (project_id,),
                ).fetchone()[0]
            )
            import_id = self._record_import_on_connection(
                connection,
                {
                    "project_id": project_id,
                    "file_path": file_path,
                    "file_name": file_name,
                    "file_hash": file_hash,
                    "file_size": file_size,
                    "file_format": "fm26-save",
                    "encoding": str(previous["encoding"]),
                    "status": "success",
                    "total_count": total_count,
                    "unchanged_count": total_count,
                    "output_csv": str(output_csv),
                    "output_json": str(output_json),
                    "imported_at": imported_at,
                },
            )
        return FMImportSkipResult(
            import_id=import_id,
            total_count=total_count,
            output_csv=str(output_csv),
            output_json=str(output_json),
            encoding=str(previous["encoding"]),
        )

    def latest_import(self, project_id: int) -> Optional[Dict[str, Any]]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM imports WHERE project_id = ? AND file_format = 'fm26-save' "
                "ORDER BY imported_at DESC, id DESC LIMIT 1",
                (project_id,),
            ).fetchone()
        return dict(row) if row else None

    def latest_successful_fm_import(self, project_id: int) -> Optional[Dict[str, Any]]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM imports WHERE project_id = ? AND status = 'success' "
                "AND file_format = 'fm26-save' "
                "ORDER BY imported_at DESC, id DESC LIMIT 1",
                (project_id,),
            ).fetchone()
        return dict(row) if row else None

    def stats(self, project_id: int) -> ProjectStats:
        with self._connect() as connection:
            counts = connection.execute(
                "SELECT COUNT(*) AS total, "
                "SUM(CASE WHEN is_generated = 1 THEN 1 ELSE 0 END) AS generated, "
                "SUM(CASE WHEN is_generated = 1 AND "
                "(gender_code IS NULL OR gender_code NOT IN (0, 1)) "
                "THEN 1 ELSE 0 END) AS generated_missing_gender "
                "FROM players WHERE project_id = ?",
                (project_id,),
            ).fetchone()
            latest = connection.execute(
                "SELECT new_count, changed_count FROM imports "
                "WHERE project_id = ? AND status = 'success' "
                "AND file_format = 'fm26-save' "
                "ORDER BY imported_at DESC, id DESC LIMIT 1",
                (project_id,),
            ).fetchone()
        return ProjectStats(
            total=int(counts["total"] or 0),
            generated=int(counts["generated"] or 0),
            generated_missing_gender=int(counts["generated_missing_gender"] or 0),
            new=int(latest["new_count"] if latest else 0),
            changed=int(latest["changed_count"] if latest else 0),
        )

    def commit_fm_snapshot_import(
        self,
        *,
        project_id: int,
        players: Sequence[StandardPlayer],
        import_hash: str,
        parser_version: int,
        compatible_previous_versions: Optional[Set[int]],
        expected_snapshot: FMSnapshotIdentity,
        file_path: str,
        file_name: str,
        file_size: int,
        encoding: str,
        imported_at: str,
        export_callback: Callable[
            [List[Dict[str, Any]], ApplyResult], Tuple[Path, Path]
        ],
    ) -> FMImportCommitResult:
        """Commit one parsed snapshot, version exports and success row as one unit.

        The callback must create a new, uniquely named CSV/JSON pair and clean any
        partial output if it raises.  If a later SQL statement or commit fails,
        this method removes the returned pair while SQLite rolls back.
        """
        created_paths: Optional[Tuple[Path, Path]] = None
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._require_fm_snapshot_identity(
                connection, project_id, expected_snapshot
            )
            applied = self.replace_fm_snapshot(
                project_id,
                players,
                import_hash,
                parser_version,
                compatible_previous_versions,
                _connection=connection,
                _timestamp=imported_at,
            )
            rows = connection.execute(
                "SELECT project_id, unique_id, original_name, korean_name, "
                "nationality, gender_code, ethnicity_code, is_generated, face_image, "
                "first_seen_at, last_seen_at, updated_at "
                "FROM players WHERE project_id = ? "
                "ORDER BY original_name COLLATE NOCASE, unique_id",
                (project_id,),
            ).fetchall()
            exported_players = [dict(row) for row in rows]
            csv_path, json_path = export_callback(exported_players, applied)
            created_paths = (Path(csv_path), Path(json_path))
            if not all(path.is_file() for path in created_paths):
                raise RuntimeError("버전 CSV/JSON 파일이 완전하게 생성되지 않았습니다.")
            import_id = self._record_import_on_connection(
                connection,
                {
                    "project_id": project_id,
                    "file_path": file_path,
                    "file_name": file_name,
                    "file_hash": import_hash,
                    "file_size": file_size,
                    "file_format": "fm26-save",
                    "encoding": encoding,
                    "status": "success",
                    "total_count": len(exported_players),
                    "new_count": applied.new_count,
                    "changed_count": applied.changed_count,
                    "unchanged_count": applied.unchanged_count,
                    "output_csv": str(created_paths[0]),
                    "output_json": str(created_paths[1]),
                    "imported_at": imported_at,
                },
            )
            connection.commit()
        except Exception:
            try:
                connection.rollback()
            except sqlite3.Error:
                pass
            if created_paths is not None:
                for path in created_paths:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
            raise
        finally:
            connection.close()

        assert created_paths is not None
        return FMImportCommitResult(
            applied=applied,
            players=exported_players,
            import_id=import_id,
            output_csv=created_paths[0],
            output_json=created_paths[1],
        )

    def replace_fm_snapshot(
        self,
        project_id: int,
        players: Sequence[StandardPlayer],
        import_hash: str,
        parser_version: int,
        compatible_previous_versions: Optional[Set[int]] = None,
        *,
        _connection: Optional[sqlite3.Connection] = None,
        _timestamp: Optional[str] = None,
    ) -> ApplyResult:
        """Atomically replace one project's complete direct-save player snapshot.

        A parser version is part of the identity of an FM snapshot because a parser
        correction can change which player a UID belongs to. Korean names, face
        assignments and first-seen bookkeeping are retained for the same parser
        version or an explicitly supplied, audited compatible predecessor. A legacy
        direct-save import without a state row is treated as unsafe; this prevents
        Korean names and face assignments from following a formerly misaligned UID.

        Rows absent from ``players`` are removed.  The name dictionary is deliberately
        independent of a project snapshot and is never changed here.
        """
        if parser_version <= 0:
            raise ValueError("FM parser_version must be a positive integer.")
        compatible_previous_versions = set(compatible_previous_versions or ())
        if any(
            version <= 0 or version >= parser_version
            for version in compatible_previous_versions
        ):
            raise ValueError("Compatible parser versions must be positive predecessors.")
        if not players:
            raise ValueError("An FM player snapshot cannot be empty.")

        incoming_ids: Set[str] = set()
        for player in players:
            if not player.unique_id:
                raise ValueError("Every FM snapshot player must have a unique ID.")
            if player.unique_id in incoming_ids:
                raise ValueError(
                    "Duplicate player UID in FM snapshot: {}".format(player.unique_id)
                )
            incoming_ids.add(player.unique_id)

        timestamp = _timestamp or now_iso()
        new_count = 0
        changed_count = 0
        unchanged_count = 0

        connection_context = (
            self._connect() if _connection is None else nullcontext(_connection)
        )
        with connection_context as connection:
            if _connection is None:
                connection.execute("BEGIN IMMEDIATE")
            state = connection.execute(
                "SELECT parser_version FROM fm_snapshot_state WHERE project_id = ?",
                (project_id,),
            ).fetchone()
            if state is not None:
                previous_version = int(state["parser_version"])
                preserve_existing = (
                    previous_version == parser_version
                    or previous_version in compatible_previous_versions
                )
            else:
                legacy_fm_import = connection.execute(
                    "SELECT 1 FROM imports WHERE project_id = ? AND status = 'success' "
                    "AND file_format = 'fm26-save' LIMIT 1",
                    (project_id,),
                ).fetchone()
                preserve_existing = legacy_fm_import is None

            existing_rows = {
                row["unique_id"]: dict(row)
                for row in connection.execute(
                    "SELECT * FROM players WHERE project_id = ?", (project_id,)
                )
            }

            if preserve_existing:
                # Capture local fields before replacing the materialized player
                # snapshot. Korean names belong to every player; face assignments
                # remain generated-player-only.
                for existing in existing_rows.values():
                    self._upsert_player_local_state(
                        connection,
                        project_id,
                        str(existing["unique_id"]),
                        str(existing.get("korean_name") or ""),
                        str(existing.get("face_image") or "")
                        if existing.get("is_generated") == 1
                        else "",
                        timestamp,
                    )
            else:
                # A parser-incompatible or unsafe legacy snapshot cannot prove
                # that an old UID still belongs to the same generated player.
                connection.execute(
                    "DELETE FROM player_local_state WHERE project_id = ?",
                    (project_id,),
                )

            local_states = {
                row["unique_id"]: dict(row)
                for row in connection.execute(
                    "SELECT unique_id, korean_name, face_image "
                    "FROM player_local_state WHERE project_id = ?",
                    (project_id,),
                )
            }

            # Delete and reinsert inside the same write transaction.  This both
            # removes stale v6 rows and makes any insertion failure roll back the
            # entire replacement rather than leaving a partial snapshot.
            connection.execute("DELETE FROM players WHERE project_id = ?", (project_id,))

            for player in players:
                existing = existing_rows.get(player.unique_id)
                incoming = {
                    field: getattr(player, field)
                    for field in FM_SNAPSHOT_FIELDS
                }
                final_values: Dict[str, Any] = dict(incoming)
                final_values["unique_id"] = player.unique_id
                final_values["is_generated"] = self._db_bool(
                    final_values["is_generated"]
                )
                korean_name = ""
                face_image = ""
                first_seen_at = timestamp

                if existing is not None and preserve_existing:
                    first_seen_at = str(existing.get("first_seen_at") or timestamp)

                if preserve_existing:
                    local_state = local_states.get(player.unique_id, {})
                    korean_name = str(local_state.get("korean_name") or "")
                    if final_values["is_generated"] == 1:
                        face_image = str(local_state.get("face_image") or "")
                if final_values["is_generated"] == 0:
                    # Real players may keep a Korean name but never a generated
                    # face assignment, including after a generated→official UID
                    # classification transition.
                    connection.execute(
                        "UPDATE player_local_state SET face_image = '' "
                        "WHERE project_id = ? AND unique_id = ?",
                        (project_id, player.unique_id),
                    )

                if existing is None:
                    new_count += 1
                else:
                    changed = any(
                        existing.get(field_name) != final_values.get(field_name)
                        for field_name in FM_SNAPSHOT_FIELDS
                    )
                    changed = (
                        changed
                        or existing.get("korean_name", "") != korean_name
                        or existing.get("face_image", "") != face_image
                    )
                    if changed:
                        changed_count += 1
                    else:
                        unchanged_count += 1

                connection.execute(
                    """
                    INSERT INTO players (
                        project_id, unique_id, original_name, korean_name,
                        nationality, gender_code, ethnicity_code,
                        is_generated, face_image, first_seen_at, last_seen_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        project_id,
                        final_values["unique_id"],
                        final_values["original_name"],
                        korean_name,
                        final_values["nationality"],
                        final_values["gender_code"],
                        final_values["ethnicity_code"],
                        final_values["is_generated"],
                        face_image,
                        first_seen_at,
                        timestamp,
                        timestamp,
                    ),
                )

            connection.execute(
                "INSERT INTO fm_snapshot_state(project_id, parser_version, import_hash, updated_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(project_id) DO UPDATE SET "
                "parser_version = excluded.parser_version, "
                "import_hash = excluded.import_hash, updated_at = excluded.updated_at",
                (project_id, parser_version, import_hash, timestamp),
            )
            connection.execute(
                "UPDATE projects SET updated_at = ? WHERE id = ?", (timestamp, project_id)
            )

        return ApplyResult(
            new_count=new_count,
            changed_count=changed_count,
            unchanged_count=unchanged_count,
        )

    def is_current_fm_snapshot(
        self, project_id: int, parser_version: int, import_hash: str
    ) -> bool:
        """Return whether SQLite currently represents this exact parsed save."""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM fm_snapshot_state WHERE project_id = ? "
                "AND parser_version = ? AND import_hash = ?",
                (project_id, parser_version, import_hash),
            ).fetchone()
        return row is not None

    @staticmethod
    def _db_bool(value: Any) -> Optional[int]:
        if value is None:
            return None
        return 1 if bool(value) else 0

    @staticmethod
    def _upsert_player_local_state(
        connection: sqlite3.Connection,
        project_id: int,
        unique_id: str,
        korean_name: str,
        face_image: str,
        timestamp: str,
    ) -> None:
        if not korean_name and not face_image:
            return
        connection.execute(
            "INSERT INTO player_local_state("
            "project_id, unique_id, korean_name, face_image, updated_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(project_id, unique_id) DO UPDATE SET "
            "korean_name = CASE WHEN excluded.korean_name <> '' "
            "THEN excluded.korean_name ELSE player_local_state.korean_name END, "
            "face_image = CASE WHEN excluded.face_image <> '' "
            "THEN excluded.face_image ELSE player_local_state.face_image END, "
            "updated_at = excluded.updated_at",
            (project_id, unique_id, korean_name, face_image, timestamp),
        )

    @staticmethod
    def _require_expected_fm_snapshot(
        connection: sqlite3.Connection,
        project_id: int,
        expected_parser_version: Optional[int],
        expected_import_hash: Optional[str],
    ) -> None:
        if expected_parser_version is None and expected_import_hash is None:
            return
        row = connection.execute(
            "SELECT parser_version, import_hash FROM fm_snapshot_state "
            "WHERE project_id = ?",
            (project_id,),
        ).fetchone()
        if row is None or (
            expected_parser_version is not None
            and int(row["parser_version"]) != expected_parser_version
        ) or (
            expected_import_hash is not None
            and str(row["import_hash"]) != expected_import_hash
        ):
            raise RuntimeError("FM 스냅샷이 변경되어 로컬 데이터를 저장하지 않았습니다.")

    def list_players(self, project_id: int) -> List[Dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT project_id, unique_id, original_name, korean_name, "
                "nationality, gender_code, ethnicity_code, is_generated, face_image, "
                "first_seen_at, last_seen_at, updated_at "
                "FROM players WHERE project_id = ? "
                "ORDER BY original_name COLLATE NOCASE, unique_id",
                (project_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def update_face_images(
        self,
        project_id: int,
        face_images: Mapping[str, str],
        *,
        expected_parser_version: Optional[int] = None,
        expected_import_hash: Optional[str] = None,
    ) -> int:
        """Atomically store a face assignment plan for generated players only.

        Existing values are deliberately replaced: the face-assignment planner may
        repair a missing source image or an old duplicate while preserving every
        still-valid assignment.  The ``is_generated`` predicate is kept in SQL as
        a final safety boundary so a malformed plan cannot assign a generated face
        to a real player.
        """
        normalized_by_unique_id: Dict[str, str] = {}
        for unique_id, face_image in face_images.items():
            normalized_unique_id = str(unique_id or "").strip()
            normalized_face_image = str(face_image or "").strip()
            if not normalized_unique_id:
                raise ValueError("얼굴 배정에 고유번호가 없는 선수가 포함되어 있습니다.")
            if not normalized_face_image:
                raise ValueError("얼굴 이미지 경로는 비워 둘 수 없습니다.")
            if normalized_unique_id in normalized_by_unique_id:
                raise ValueError(
                    "얼굴 배정에 중복 고유번호가 포함되어 있습니다: {}".format(
                        normalized_unique_id
                    )
                )
            normalized_by_unique_id[normalized_unique_id] = normalized_face_image

        normalized = sorted(normalized_by_unique_id.items())

        timestamp = now_iso()
        updated_count = 0
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_expected_fm_snapshot(
                connection,
                project_id,
                expected_parser_version,
                expected_import_hash,
            )
            for unique_id, face_image in normalized:
                cursor = connection.execute(
                    "UPDATE players SET face_image = ?, updated_at = ? "
                    "WHERE project_id = ? AND unique_id = ? AND is_generated = 1",
                    (face_image, timestamp, project_id, unique_id),
                )
                if cursor.rowcount != 1:
                    raise ValueError(
                        "생성선수 얼굴 배정 대상을 찾을 수 없습니다: {}".format(
                            unique_id
                        )
                    )
                self._upsert_player_local_state(
                    connection,
                    project_id,
                    unique_id,
                    "",
                    face_image,
                    timestamp,
                )
                updated_count += 1
        return updated_count

    def update_korean_names(
        self,
        project_id: int,
        korean_names: Mapping[str, str],
        *,
        expected_parser_version: Optional[int] = None,
        expected_import_hash: Optional[str] = None,
    ) -> int:
        """Atomically store non-empty names for players in this project."""
        normalized: List[tuple[str, str]] = []
        for unique_id, korean_name in korean_names.items():
            normalized_unique_id = str(unique_id or "").strip()
            if not normalized_unique_id:
                raise ValueError("한글 이름 저장 대상의 고유번호가 비어 있습니다.")
            if not isinstance(korean_name, str) or not korean_name.strip():
                raise ValueError("저장할 한글 이름은 비워 둘 수 없습니다.")
            normalized.append((normalized_unique_id, korean_name.strip()))

        timestamp = now_iso()
        updated_count = 0
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_expected_fm_snapshot(
                connection,
                project_id,
                expected_parser_version,
                expected_import_hash,
            )
            for unique_id, korean_name in normalized:
                cursor = connection.execute(
                    "UPDATE players SET korean_name = ?, updated_at = ? "
                    "WHERE project_id = ? AND unique_id = ?",
                    (korean_name, timestamp, project_id, unique_id),
                )
                if cursor.rowcount != 1:
                    raise ValueError(
                        "한글 이름을 저장할 선수를 찾을 수 없습니다: {}".format(
                            unique_id
                        )
                    )
                self._upsert_player_local_state(
                    connection,
                    project_id,
                    unique_id,
                    korean_name,
                    "",
                    timestamp,
                )
                updated_count += 1
        return updated_count

    def list_name_dictionary(self) -> Dict[tuple[str, str], Dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT original_name, nationality, korean_name, source, confidence, "
                "use_count, updated_at FROM name_dictionary"
            ).fetchall()
        return {
            (row["original_name"], row["nationality"]): dict(row) for row in rows
        }

    def upsert_name_dictionary(
        self, entries: Iterable[tuple[str, str, str, str, float]]
    ) -> None:
        values = list(entries)
        if not values:
            return
        timestamp = now_iso()
        with self._connect() as connection:
            connection.executemany(
                "INSERT INTO name_dictionary(original_name, nationality, korean_name, "
                "source, confidence, use_count, updated_at) VALUES (?, ?, ?, ?, ?, 1, ?) "
                "ON CONFLICT(original_name, nationality) DO UPDATE SET "
                "korean_name = excluded.korean_name, source = excluded.source, "
                "confidence = excluded.confidence, "
                "use_count = name_dictionary.use_count + 1, "
                "updated_at = excluded.updated_at",
                (
                    (original, nationality, korean, source, confidence, timestamp)
                    for original, nationality, korean, source, confidence in values
                ),
            )

    @staticmethod
    def _record_import_on_connection(
        connection: sqlite3.Connection, values: Mapping[str, Any]
    ) -> int:
        columns = [
            "project_id", "file_path", "file_name", "file_hash", "file_size", "file_format",
            "encoding", "status", "total_count", "new_count", "changed_count",
            "unchanged_count", "output_csv", "output_json",
            "error_message", "imported_at",
        ]
        defaults: Dict[str, Any] = {
            "file_path": "", "file_name": "", "file_hash": "", "file_size": 0,
            "file_format": "", "encoding": "", "status": "failed", "total_count": 0,
            "new_count": 0, "changed_count": 0, "unchanged_count": 0,
            "output_csv": "", "output_json": "", "error_message": "",
            "imported_at": now_iso(),
        }
        defaults.update(values)
        placeholders = ", ".join("?" for _ in columns)
        cursor = connection.execute(
            "INSERT INTO imports ({}) VALUES ({})".format(", ".join(columns), placeholders),
            [defaults[column] for column in columns],
        )
        return int(cursor.lastrowid)

    def record_import(self, **values: Any) -> int:
        with self._connect() as connection:
            return self._record_import_on_connection(connection, values)
