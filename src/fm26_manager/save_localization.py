from __future__ import annotations

import struct
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from typing import Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple

from .fm_save import (
    InvalidFMSaveError,
    MAX_PERSON_NAME_SIZE,
    SAVED_PERSON_IDENTITY_MINIMUM_OFFSET,
    _is_active_saved_person_kind,
    _saved_person_player_kind,
    decode_saved_person_identity,
    index_game_database,
    read_person_name_tables,
)
from .uint32_scanner import UInt32IndexScanner, bitmap_contains


@dataclass(frozen=True)
class GeneratedNameCandidate:
    unique_id: int
    original_name: str
    first_name: str
    surname: str
    full_or_common_name: str
    nationality: str
    is_generated: bool = True


@dataclass(frozen=True)
class GeneratedNameAnalysis:
    total_active_generated_count: int
    candidates: Tuple[GeneratedNameCandidate, ...]


@dataclass(frozen=True)
class ActiveNameAnalysis:
    total_active_count: int
    total_active_generated_count: int
    candidates: Tuple[GeneratedNameCandidate, ...]


@dataclass(frozen=True)
class PersonNameTranslation:
    """One player's replacement strings for the three saved PERSON_NAME pools.

    ``full_or_common_name`` must be empty when the person has no third-pool
    reference.  When the reference exists it must contain its translated value;
    silently retaining an English common name would make the rewrite incomplete.
    """

    first_name: str
    surname: str
    full_or_common_name: str = ""


@dataclass(frozen=True)
class PersonNameRewriteOutcome:
    unique_id: int
    status: str
    reason_codes: Tuple[str, ...]


@dataclass(frozen=True)
class ExistingPersonNameLocalizationResult:
    """Result of a same-count PERSON_NAME rewrite.

    Every requested UID receives exactly one outcome. ``rewritten`` is
    successful; ``unsupported`` is a conservative safety rejection.
    """

    data: bytes
    rewritten_name_object_count: int
    outcomes: Tuple[PersonNameRewriteOutcome, ...]
    redirected_reference_count: int = 0
    cleared_full_name_count: int = 0
    cleared_full_name_unique_ids: Tuple[int, ...] = ()

    @property
    def rewritten_unique_ids(self) -> Tuple[int, ...]:
        return tuple(
            outcome.unique_id
            for outcome in self.outcomes
            if outcome.status == "rewritten"
        )

    @property
    def unsupported_unique_ids(self) -> Tuple[int, ...]:
        return tuple(
            outcome.unique_id
            for outcome in self.outcomes
            if outcome.status == "unsupported"
        )


@dataclass(frozen=True)
class _UnusedSlotPlan:
    original: PersonNameTranslation
    requested: PersonNameTranslation


def contains_hangul(value: str) -> bool:
    return any("가" <= character <= "힣" for character in value)


def _normalize_name_translation(
    translation: PersonNameTranslation,
) -> PersonNameTranslation:
    if not isinstance(translation, PersonNameTranslation):
        raise ValueError("invalid_translation_type")

    normalized: List[str] = []
    for component_index, value in enumerate(
        (
            translation.first_name,
            translation.surname,
            translation.full_or_common_name,
        )
    ):
        if not isinstance(value, str):
            raise ValueError("invalid_translation_type")
        try:
            clean = unicodedata.normalize("NFC", " ".join(value.split()))
            encoded = clean.encode("utf-8")
        except UnicodeError as exc:
            raise ValueError("invalid_translation_value") from exc
        if (
            (component_index < 2 and not clean)
            or len(encoded) > MAX_PERSON_NAME_SIZE
            or any(ord(character) < 0x20 for character in clean)
            or (clean and not contains_hangul(clean))
            or any(
                character.isascii() and character.isalpha()
                for character in clean
            )
        ):
            raise ValueError("invalid_translation_value")
        normalized.append(clean)
    return PersonNameTranslation(*normalized)


def _encode_person_name_table(values: Sequence[str]) -> bytes:
    if len(values) > 0xFFFFFFFF:
        raise InvalidFMSaveError("PERSON_NAME 테이블 개수가 형식 한도를 넘습니다.")
    encoded_table = bytearray(struct.pack("<I", len(values)))
    for name_index, value in enumerate(values):
        encoded = value.encode("utf-8")
        if len(encoded) > MAX_PERSON_NAME_SIZE:
            raise InvalidFMSaveError("PERSON_NAME 문자열이 형식 한도를 넘습니다.")
        encoded_table.extend(struct.pack("<II", name_index, len(encoded)))
        encoded_table.extend(encoded)
    return bytes(encoded_table)


def _potential_full_name_indices(
    raw_record: bytes,
    first_name_count: int,
    surname_count: int,
    full_name_count: int,
) -> Set[int]:
    """Conservatively find third-pool pointers in any bounded database record.

    Full identity decoding deliberately rejects partial or non-player records.
    Slot ownership needs the opposite bias: protect every index appearing in the
    verified three-index/separator layout even when the surrounding date or enum
    fields are not decodable as an active player.
    """
    found: Set[int] = set()
    zero_block = b"\x00\x00\x00\x00"
    search_position = SAVED_PERSON_IDENTITY_MINIMUM_OFFSET + 15
    while True:
        zero_position = raw_record.find(zero_block, search_position)
        if zero_position < 0:
            break
        search_position = zero_position + 1
        block = zero_position - 15
        if (
            block < SAVED_PERSON_IDENTITY_MINIMUM_OFFSET
            or block + 15 > len(raw_record)
            or raw_record[block + 4]
            or raw_record[block + 9]
            or raw_record[block + 14]
        ):
            continue
        first_index = struct.unpack_from("<I", raw_record, block)[0]
        surname_index = struct.unpack_from("<I", raw_record, block + 5)[0]
        full_index = struct.unpack_from("<I", raw_record, block + 10)[0]
        if not (0 < first_index < first_name_count):
            continue
        if not (0 < surname_index < surname_count):
            continue
        if full_index != 0xFFFFFFFF and 0 <= full_index < full_name_count:
            found.add(full_index)
    return found


def _read_selected_person_name_values(
    data: bytes,
    database_index: object,
    selected_keys: Set[Tuple[int, int]],
) -> Dict[Tuple[int, int], str]:
    """Read only selected strings while still checking their record headers."""
    selected: Dict[Tuple[int, int], str] = {}
    wanted_by_table: Dict[int, Set[int]] = defaultdict(set)
    for table_index, name_index in selected_keys:
        wanted_by_table[table_index].add(name_index)

    for table_index, table in enumerate(database_index.person_name_tables):
        wanted = wanted_by_table.get(table_index)
        if not wanted:
            continue
        position = table.start_offset + 4
        for expected_index in range(table.count):
            record_index, size = struct.unpack_from("<II", data, position)
            position += 8
            if record_index != expected_index or position + size > table.end_offset:
                raise InvalidFMSaveError("PERSON_NAME 선택 문자열 색인이 올바르지 않습니다.")
            if expected_index in wanted:
                try:
                    selected[(table_index, expected_index)] = data[
                        position : position + size
                    ].decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise InvalidFMSaveError(
                        "PERSON_NAME 선택 문자열 인코딩이 잘못되었습니다."
                    ) from exc
            position += size
    if set(selected) != selected_keys:
        raise InvalidFMSaveError("수정한 PERSON_NAME 선택 문자열을 찾지 못했습니다.")
    return selected


def rewrite_person_names_with_unused_slots(
    game_data: bytes,
    expected_person_names: int,
    translations: Mapping[int, PersonNameTranslation],
    *,
    external_reserved_bitmap: Optional[bytes] = None,
) -> ExistingPersonNameLocalizationResult:
    """Localize players through conservatively unreferenced name-table slots.

    First-name and surname pointers use indices whose packed integer was absent
    from the entire region after the original PERSON_NAME chain and, when
    supplied, every other FMF entry. The third pool needs a different rule:
    numeric occurrences exhaust that pool on real saves, so common names use
    indices absent from every bounded record matching the three-name-pointer
    layout, including records rejected by full identity decoding. Every decoded
    non-target identity pointer is verified unchanged after rewriting. Players
    requesting an identical component share one allocated slot. Existing
    full/common-name objects are never overwritten for another owner; a changed
    or previously blank common name receives an unowned third-pool slot. Pool
    counts and unrelated referenced objects stay put.
    """
    database_index = index_game_database(game_data, expected_person_names)
    name_tables = read_person_name_tables(game_data, database_index)
    if len(name_tables) < 3:
        raise InvalidFMSaveError("이름을 수정할 PERSON_NAME 테이블 세 개가 없습니다.")
    if not translations:
        return ExistingPersonNameLocalizationResult(
            data=game_data,
            rewritten_name_object_count=0,
            outcomes=(),
        )
    if any(
        not isinstance(unique_id, int) or isinstance(unique_id, bool)
        for unique_id in translations
    ):
        raise InvalidFMSaveError("한글화 대상 고유번호는 정수여야 합니다.")

    records_by_uid: Dict[int, List[object]] = defaultdict(list)
    decoded_by_uid: Dict[int, List[Tuple[object, object]]] = defaultdict(list)
    original_indices_by_record: Dict[
        Tuple[int, int], Tuple[int, Tuple[int, int, int]]
    ] = {}
    referenced_full_name_indices: Set[int] = set()

    for record in database_index.person_records:
        records_by_uid[record.unique_id].append(record)
        raw_record = game_data[record.start_offset : record.end_offset]
        referenced_full_name_indices.update(
            _potential_full_name_indices(
                raw_record,
                len(name_tables[0]),
                len(name_tables[1]),
                len(name_tables[2]),
            )
        )
        identity = decode_saved_person_identity(raw_record, name_tables)
        if identity is None:
            continue
        decoded_by_uid[record.unique_id].append((record, identity))
        indices = (
            struct.unpack_from("<I", raw_record, identity.block_offset)[0],
            struct.unpack_from("<I", raw_record, identity.block_offset + 5)[0],
            struct.unpack_from("<I", raw_record, identity.block_offset + 10)[0],
        )
        original_indices_by_record[(record.index, record.unique_id)] = (
            identity.block_offset,
            indices,
        )
        if indices[2] != 0xFFFFFFFF:
            referenced_full_name_indices.add(indices[2])

    reasons: Dict[int, Set[str]] = defaultdict(set)
    plans: Dict[int, _UnusedSlotPlan] = {}
    target_offsets: Dict[int, Tuple[int, int, int]] = {}
    target_indices: Dict[int, Tuple[int, int, int]] = {}
    for unique_id, raw_translation in sorted(translations.items()):
        if not 0 < unique_id < 0xFFF00000:
            reasons[unique_id].add("invalid_unique_id")
            continue
        records = records_by_uid.get(unique_id, [])
        decoded = decoded_by_uid.get(unique_id, [])
        if not records:
            reasons[unique_id].add("target_not_bounded")
            continue
        if len(records) != 1 or len(decoded) != 1:
            reasons[unique_id].add("ambiguous_target_record")
            continue
        record, identity = decoded[0]
        raw_record = game_data[record.start_offset : record.end_offset]
        if not _is_active_saved_person_kind(_saved_person_player_kind(raw_record)):
            reasons[unique_id].add("target_is_not_active_player")
            continue
        try:
            requested = _normalize_name_translation(raw_translation)
        except (TypeError, UnicodeError, ValueError) as exc:
            reasons[unique_id].add(str(exc) or "invalid_translation_value")
            continue

        indices = (
            struct.unpack_from("<I", raw_record, identity.block_offset)[0],
            struct.unpack_from("<I", raw_record, identity.block_offset + 5)[0],
            struct.unpack_from("<I", raw_record, identity.block_offset + 10)[0],
        )
        plans[unique_id] = _UnusedSlotPlan(
            original=PersonNameTranslation(
                identity.first_name,
                identity.surname,
                identity.full_or_common_name,
            ),
            requested=requested,
        )
        target_offsets[unique_id] = (
            record.start_offset + identity.block_offset,
            record.start_offset + identity.block_offset + 5,
            record.start_offset + identity.block_offset + 10,
        )
        target_indices[unique_id] = indices

    table_end = database_index.person_name_tables[-1].end_offset
    name_index_upper_bound = max(len(table) for table in name_tables[:3])
    if external_reserved_bitmap is not None and len(external_reserved_bitmap) < (
        name_index_upper_bound + 7
    ) // 8:
        raise InvalidFMSaveError("외부 이름 참조 예약 비트맵의 길이가 부족합니다.")
    raw_index_scanner = UInt32IndexScanner(name_index_upper_bound)
    tail_view = memoryview(game_data)[table_end:]
    for offset in range(0, len(tail_view), 1024 * 1024):
        raw_index_scanner.feed(tail_view[offset : offset + 1024 * 1024])
    raw_index_scanner.end_entry()
    tail_view.release()
    wanted_original_values = [
        {plan.original.first_name for plan in plans.values()},
        {plan.original.surname for plan in plans.values()},
        {plan.original.full_or_common_name for plan in plans.values()},
    ]
    available: List[List[int]] = []
    available_by_value: List[Dict[str, List[int]]] = []
    for table_index in range(3):
        if table_index == 2:
            free = [
                name_index
                for name_index in range(len(name_tables[table_index]))
                if name_index not in referenced_full_name_indices
            ]
        else:
            free = [
                name_index
                for name_index in range(len(name_tables[table_index]))
                if not raw_index_scanner.is_reserved(name_index)
                and not (
                    external_reserved_bitmap is not None
                    and bitmap_contains(
                        external_reserved_bitmap,
                        name_index,
                        name_index_upper_bound,
                    )
                )
            ]
        available.append(free)
        by_value: Dict[str, List[int]] = defaultdict(list)
        for name_index in free:
            current_value = name_tables[table_index][name_index]
            if current_value in wanted_original_values[table_index]:
                by_value[current_value].append(name_index)
        available_by_value.append(by_value)

    def needs_common_name_slot(unique_id: int) -> bool:
        plan = plans[unique_id]
        requested_common_name = plan.requested.full_or_common_name
        return bool(requested_common_name) and (
            target_indices[unique_id][2] == 0xFFFFFFFF
            or plan.original.full_or_common_name != requested_common_name
        )

    component_groups: List[Dict[str, List[int]]] = [
        defaultdict(list),
        defaultdict(list),
        defaultdict(list),
    ]
    player_groups: Dict[Tuple[str, str, str], List[int]] = defaultdict(list)
    for unique_id, plan in plans.items():
        component_groups[0][plan.requested.first_name].append(unique_id)
        component_groups[1][plan.requested.surname].append(unique_id)
        if needs_common_name_slot(unique_id):
            component_groups[2][plan.requested.full_or_common_name].append(unique_id)
        player_groups[
            (
                plan.requested.first_name,
                plan.requested.surname,
                plan.requested.full_or_common_name,
            )
        ].append(unique_id)

    allocated_by_component: Dict[Tuple[int, str], int] = {}
    reserved_by_table: List[Set[int]] = [set(), set(), set()]
    fallback_cursor = [0, 0, 0]

    def reserve_component_slot(table_index: int, requested_value: str) -> int:
        group_uids = sorted(component_groups[table_index][requested_value])
        original_values: List[str] = []
        for unique_id in group_uids:
            original = plans[unique_id].original
            original_value = (
                original.first_name,
                original.surname,
                original.full_or_common_name,
            )[table_index]
            if original_value not in original_values:
                original_values.append(original_value)

        selected: Optional[int] = None
        for original_value in original_values:
            preferred = available_by_value[table_index].get(original_value, [])
            while preferred and preferred[-1] in reserved_by_table[table_index]:
                preferred.pop()
            if preferred:
                selected = preferred.pop()
                break
        while selected is None and fallback_cursor[table_index] < len(
            available[table_index]
        ):
            candidate = available[table_index][fallback_cursor[table_index]]
            fallback_cursor[table_index] += 1
            if candidate not in reserved_by_table[table_index]:
                selected = candidate
        if selected is None:
            raise InvalidFMSaveError("사용 가능한 이름 슬롯 배정 상태가 일치하지 않습니다.")
        reserved_by_table[table_index].add(selected)
        allocated_by_component[(table_index, requested_value)] = selected
        return selected

    # Allocate every required component as one player-level unit. A rejected
    # group therefore cannot receive only first/surname while losing its explicit
    # common name. Larger identical-name groups and shared components go first so
    # scarce safe slots serve as many complete rewrites as possible.
    ordered_player_groups = sorted(
        player_groups,
        key=lambda requested: (
            -len(player_groups[requested]),
            -(
                len(component_groups[0][requested[0]])
                + len(component_groups[1][requested[1]])
                + len(component_groups[2].get(requested[2], ()))
            ),
            requested,
        ),
    )
    eligible: Set[int] = set()
    for first_name, surname, common_name in ordered_player_groups:
        group_key = (first_name, surname, common_name)
        required_components = [(0, first_name), (1, surname)]
        if any(needs_common_name_slot(uid) for uid in player_groups[group_key]):
            required_components.append((2, common_name))
        required = tuple(
            (table_index, requested_value)
            for table_index, requested_value in required_components
            if (table_index, requested_value) not in allocated_by_component
        )
        if any(
            len(reserved_by_table[table_index]) >= len(available[table_index])
            for table_index, _ in required
        ):
            for unique_id in player_groups[group_key]:
                reasons[unique_id].add("insufficient_unused_name_slots")
            continue
        for table_index, requested_value in required:
            reserve_component_slot(table_index, requested_value)
        eligible.update(player_groups[group_key])

    replacements: Dict[Tuple[int, int], str] = {}
    for unique_id in eligible:
        plan = plans[unique_id]
        replacements[
            (0, allocated_by_component[(0, plan.requested.first_name)])
        ] = plan.requested.first_name
        replacements[
            (1, allocated_by_component[(1, plan.requested.surname)])
        ] = plan.requested.surname
        if needs_common_name_slot(unique_id):
            replacements[
                (
                    2,
                    allocated_by_component[
                        (2, plan.requested.full_or_common_name)
                    ],
                )
            ] = plan.requested.full_or_common_name

    clear_full_uids: Set[int] = set()
    expected_full_names: Dict[int, str] = {}
    expected_full_indices: Dict[int, int] = {}
    for unique_id in eligible:
        requested_common_name = plans[unique_id].requested.full_or_common_name
        original_full_index = target_indices[unique_id][2]
        if needs_common_name_slot(unique_id):
            expected_full_indices[unique_id] = allocated_by_component[
                (2, requested_common_name)
            ]
        elif requested_common_name:
            expected_full_indices[unique_id] = original_full_index
        else:
            expected_full_indices[unique_id] = 0xFFFFFFFF
            if original_full_index != 0xFFFFFFFF:
                clear_full_uids.add(unique_id)
        expected_full_names[unique_id] = requested_common_name

    localized_tables = [list(values) for values in name_tables]
    for (table_index, name_index), value in replacements.items():
        localized_tables[table_index][name_index] = value

    pointer_patches: Dict[int, int] = {}
    common_pointer_patch_count = 0
    for unique_id in eligible:
        plan = plans[unique_id]
        first_index = allocated_by_component[(0, plan.requested.first_name)]
        surname_index = allocated_by_component[(1, plan.requested.surname)]
        offsets = target_offsets[unique_id]
        for component_index, name_index in ((0, first_index), (1, surname_index)):
            pointer_patches[offsets[component_index]] = name_index
        expected_full_index = expected_full_indices[unique_id]
        if expected_full_index != target_indices[unique_id][2]:
            pointer_patches[offsets[2]] = expected_full_index
            common_pointer_patch_count += 1

    first_table_start = database_index.person_name_tables[0].start_offset
    localized_chain = bytearray()
    for values in localized_tables:
        localized_chain.extend(_encode_person_name_table(values))
    rewritten_name_object_count = sum(
        name_tables[table_index][name_index] != value
        for (table_index, name_index), value in replacements.items()
    )

    # Assemble directly from memoryview segments.  Keeping a second 100+ MB
    # mutable suffix beside both the input and output can exceed the packaged
    # macOS app's memory budget on a full 24k-player rewrite.
    source_view = memoryview(game_data)
    output_parts: List[object] = [source_view[:first_table_start], localized_chain]
    source_position = table_end
    for absolute_offset, value in sorted(pointer_patches.items()):
        if absolute_offset < source_position or absolute_offset + 4 > len(game_data):
            raise InvalidFMSaveError("수정할 이름 참조 위치가 범위를 벗어났습니다.")
        output_parts.append(source_view[source_position:absolute_offset])
        output_parts.append(struct.pack("<I", value))
        source_position = absolute_offset + 4
    output_parts.append(source_view[source_position:])
    localized_data = b"".join(output_parts)
    del output_parts, source_view, localized_chain, localized_tables, name_tables
    del available, available_by_value, raw_index_scanner
    del records_by_uid, decoded_by_uid, component_groups
    del player_groups, ordered_player_groups
    del wanted_original_values, reserved_by_table, referenced_full_name_indices

    localized_index = index_game_database(localized_data, expected_person_names)
    if (
        tuple(table.count for table in localized_index.person_name_tables)
        != tuple(table.count for table in database_index.person_name_tables)
        or localized_index.indexed_person_name_count
        != database_index.indexed_person_name_count
        or localized_index.person_slot_capacity != database_index.person_slot_capacity
        or tuple(
            (record.index, record.unique_id, record.uid_repeated)
            for record in localized_index.person_records
        )
        != tuple(
            (record.index, record.unique_id, record.uid_repeated)
            for record in database_index.person_records
        )
    ):
        raise InvalidFMSaveError("슬롯 한글화 후 이름 또는 인물 색인이 달라졌습니다.")
    if localized_data[:first_table_start] != game_data[:first_table_start]:
        raise InvalidFMSaveError("슬롯 한글화 중 이름 테이블 앞 데이터가 바뀌었습니다.")

    selected_keys = set(replacements)
    selected_keys.update(
        (2, expected_full_indices[unique_id])
        for unique_id in eligible
        if expected_full_indices[unique_id] != 0xFFFFFFFF
    )
    selected_values = _read_selected_person_name_values(
        localized_data,
        localized_index,
        selected_keys,
    )
    for key, expected_value in replacements.items():
        if selected_values.get(key) != expected_value:
            raise InvalidFMSaveError("슬롯 한글화 문자열을 다시 읽지 못했습니다.")

    class _SparseNameTable:
        def __init__(self, table_index: int, count: int) -> None:
            self.table_index = table_index
            self.count = count

        def __len__(self) -> int:
            return self.count

        def __getitem__(self, name_index: int) -> str:
            return selected_values.get((self.table_index, name_index), "")

    sparse_name_tables = tuple(
        _SparseNameTable(table_index, table.count)
        for table_index, table in enumerate(localized_index.person_name_tables[:3])
    )

    for record in localized_index.person_records:
        record_key = (record.index, record.unique_id)
        original_entry = original_indices_by_record.get(record_key)
        if original_entry is None:
            continue
        block_offset, original_indices = original_entry
        raw_record = localized_data[record.start_offset : record.end_offset]
        actual_indices = (
            struct.unpack_from("<I", raw_record, block_offset)[0],
            struct.unpack_from("<I", raw_record, block_offset + 5)[0],
            struct.unpack_from("<I", raw_record, block_offset + 10)[0],
        )
        if record.unique_id in eligible:
            plan = plans[record.unique_id]
            expected_indices = (
                allocated_by_component[(0, plan.requested.first_name)],
                allocated_by_component[(1, plan.requested.surname)],
                expected_full_indices[record.unique_id],
            )
            expected_names = (
                plan.requested.first_name,
                plan.requested.surname,
                expected_full_names[record.unique_id],
            )
            identity = decode_saved_person_identity(raw_record, sparse_name_tables)
            if identity is None or actual_indices != expected_indices or (
                identity.first_name,
                identity.surname,
                identity.full_or_common_name,
            ) != expected_names:
                raise InvalidFMSaveError("선수 이름 슬롯이 일부만 변경되었습니다.")
        else:
            if actual_indices != original_indices:
                raise InvalidFMSaveError("대상이 아닌 인물의 이름 참조가 바뀌었습니다.")

    outcomes = tuple(
        PersonNameRewriteOutcome(
            unique_id=unique_id,
            status="rewritten" if unique_id in eligible else "unsupported",
            reason_codes=()
            if unique_id in eligible
            else tuple(sorted(reasons.get(unique_id, {"unsafe_reference"}))),
        )
        for unique_id in sorted(translations)
    )
    return ExistingPersonNameLocalizationResult(
        data=localized_data,
        rewritten_name_object_count=rewritten_name_object_count,
        outcomes=outcomes,
        redirected_reference_count=len(eligible) * 2 + common_pointer_patch_count,
        cleared_full_name_count=len(clear_full_uids),
        cleared_full_name_unique_ids=tuple(sorted(clear_full_uids)),
    )


def analyze_generated_name_candidates(
    game_data: bytes,
    expected_person_names: int,
    official_unique_ids: FrozenSet[int],
    nation_names: Sequence[str] = (),
) -> GeneratedNameAnalysis:
    """활성 생성선수 전체 수와 안전한 이름 참조 후보를 함께 반환한다."""
    analysis = analyze_active_name_candidates(
        game_data,
        expected_person_names,
        official_unique_ids,
        nation_names,
    )
    return GeneratedNameAnalysis(
        total_active_generated_count=analysis.total_active_generated_count,
        candidates=tuple(
            candidate for candidate in analysis.candidates if candidate.is_generated
        ),
    )


def analyze_active_name_candidates(
    game_data: bytes,
    expected_person_names: int,
    official_unique_ids: FrozenSet[int],
    nation_names: Sequence[str] = (),
) -> ActiveNameAnalysis:
    """Return every active player whose saved first/surname refs are writable."""
    database_index = index_game_database(game_data, expected_person_names)
    name_tables = read_person_name_tables(game_data, database_index)
    active_records_by_uid: Dict[int, List[object]] = defaultdict(list)
    for record in database_index.person_records:
        raw_record = game_data[record.start_offset : record.end_offset]
        if _is_active_saved_person_kind(_saved_person_player_kind(raw_record)):
            active_records_by_uid[record.unique_id].append(record)

    candidates: List[GeneratedNameCandidate] = []
    for unique_id, records in sorted(active_records_by_uid.items()):
        # The writer rejects duplicate bounded records for the same UID. Keep the
        # analyzer's candidate contract identical instead of collapsing them into
        # one translation that can never be applied safely.
        if len(records) != 1:
            continue
        record = records[0]
        raw_record = game_data[record.start_offset : record.end_offset]
        identity = decode_saved_person_identity(raw_record, name_tables)
        if identity is None:
            continue
        nationality = ""
        if (
            identity.nationality_code is not None
            and 0 <= identity.nationality_code < len(nation_names)
        ):
            nationality = nation_names[identity.nationality_code]
        candidates.append(
            GeneratedNameCandidate(
                unique_id=record.unique_id,
                # Common/display names can be nicknames or abbreviated labels.
                # Koreanization uses the same explicit first-name + surname
                # fields that FM Editor exposes separately.
                original_name=identity.component_name,
                first_name=identity.first_name,
                surname=identity.surname,
                full_or_common_name=identity.full_or_common_name,
                nationality=nationality,
                is_generated=record.unique_id not in official_unique_ids,
            )
        )
    return ActiveNameAnalysis(
        total_active_count=sum(len(records) for records in active_records_by_uid.values()),
        total_active_generated_count=sum(
            len(records)
            for unique_id, records in active_records_by_uid.items()
            if unique_id not in official_unique_ids
        ),
        candidates=tuple(candidates),
    )
