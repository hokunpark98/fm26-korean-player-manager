#!/usr/bin/env python3
"""Create a one-player FM26 localization canary without touching the source."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fm26_manager.fm_save import FMSaveArchive, InvalidFMSaveError  # noqa: E402
from fm26_manager.fmf_writer import repack_fmf_archive  # noqa: E402
from fm26_manager.save_localization import (  # noqa: E402
    PersonNameTranslation,
    rewrite_person_names_with_unused_slots,
)
from fm26_manager.uint32_scanner import UInt32IndexScanner  # noqa: E402


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("unique_id", type=int)
    parser.add_argument("first_name")
    parser.add_argument("surname")
    parser.add_argument("--full-name", default="")
    return parser.parse_args()


def main() -> int:
    args = _arguments()
    source = args.source.expanduser().resolve(strict=True)
    output = Path(os.path.abspath(os.fspath(args.output.expanduser())))
    if source.suffix.lower() != ".fm" or output.suffix.lower() != ".fm":
        raise ValueError("source and output must both use the .fm extension")
    if output.exists() or output.is_symlink():
        raise FileExistsError("refusing to replace existing output: {}".format(output))
    try:
        if os.path.samefile(source, output):
            raise ValueError("the source cannot be used as output")
    except FileNotFoundError:
        pass

    source_hash = _sha256(source)
    archive = FMSaveArchive(source)
    entry_paths = tuple(entry.path for entry in archive.entries)
    counts = {pool.type_name: pool.object_count for pool in archive.memory_pools()}
    expected_person_names = counts.get("PERSON_NAME", 0)
    if expected_person_names <= 0:
        raise InvalidFMSaveError("PERSON_NAME pool was not found")

    game_entry_path = archive.get_entry("game_db.dat").path
    scanner = UInt32IndexScanner(expected_person_names)
    external_entries = [
        entry for entry in archive.entries if entry.path != game_entry_path
    ]
    for number, entry in enumerate(external_entries, start=1):
        scanner.scan_entry(archive.iter_entry(entry.path))
        if number % 250 == 0 or number == len(external_entries):
            print(
                "external safety scan: {}/{}".format(number, len(external_entries)),
                flush=True,
            )

    game_data = archive.read_entry("game_db.dat", max_output_size=512 * 1024 * 1024)
    person_changes = archive.read_entry(
        "person_db_changes.cmt", max_output_size=512 * 1024 * 1024
    )
    result = rewrite_person_names_with_unused_slots(
        game_data,
        expected_person_names,
        {
            args.unique_id: PersonNameTranslation(
                first_name=args.first_name,
                surname=args.surname,
                full_or_common_name=args.full_name,
            )
        },
        external_reserved_bitmap=bytes(scanner.bitmap),
    )
    if result.rewritten_unique_ids != (args.unique_id,):
        reasons = {
            outcome.unique_id: outcome.reason_codes for outcome in result.outcomes
        }
        raise InvalidFMSaveError(
            "target was not rewritten: {}".format(reasons.get(args.unique_id))
        )

    output.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=".{}-".format(output.stem),
        suffix=".fm",
        dir=str(output.parent),
    )
    os.close(descriptor)
    temporary = Path(temporary_name)
    temporary.unlink()
    published = False
    try:
        repacked = repack_fmf_archive(
            source,
            temporary,
            {"game_db.dat": result.data},
        )
        if repacked.replaced_entries != ("game_db.dat",):
            raise InvalidFMSaveError("unexpected replacement set")
        rebuilt = FMSaveArchive(temporary)
        if tuple(entry.path for entry in rebuilt.entries) != entry_paths:
            raise InvalidFMSaveError("archive entries changed")
        if rebuilt.read_entry(
            "game_db.dat", max_output_size=512 * 1024 * 1024
        ) != result.data:
            raise InvalidFMSaveError("rebuilt game_db.dat differs from writer output")
        if rebuilt.read_entry(
            "person_db_changes.cmt", max_output_size=512 * 1024 * 1024
        ) != person_changes:
            raise InvalidFMSaveError("person_db_changes.cmt changed unexpectedly")
        if _sha256(source) != source_hash:
            raise InvalidFMSaveError("source changed while creating the canary")
        os.link(temporary, output)
        temporary.unlink()
        published = True
    finally:
        if not published:
            temporary.unlink(missing_ok=True)

    print(
        json.dumps(
            {
                "source": str(source),
                "output": str(output),
                "unique_id": args.unique_id,
                "first_name": args.first_name,
                "surname": args.surname,
                "full_name": args.full_name,
                "rewritten_name_object_count": result.rewritten_name_object_count,
                "redirected_reference_count": result.redirected_reference_count,
                "cleared_full_name_unique_ids": result.cleared_full_name_unique_ids,
                "output_size": output.stat().st_size,
                "source_sha256": source_hash,
                "output_sha256": _sha256(output),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
