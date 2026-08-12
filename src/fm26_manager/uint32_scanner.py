"""Streaming scanner for packed little-endian uint32 table indices.

The public scanner owns a packed reservation bitmap and, when requested, a
uint32 occurrence-count array.  Chunks may split a four-byte value at any byte;
three bytes of carry make every overlapping window appear exactly once.
Call :meth:`UInt32IndexScanner.end_entry` between independent archive entries
so bytes from two files can never form a synthetic reference.
"""

from __future__ import annotations

import ctypes
import os
import struct
import sys
from array import array
from pathlib import Path
from typing import Iterable, Optional, Union


_LIBRARY_NAME = "libfm26_uint32_scanner.dylib"
_ABI_VERSION = 1
_NATIVE_ERROR = (1 << 64) - 1
_UINT32_MAX = (1 << 32) - 1
_UINT32_SPACE = 1 << 32

BytesLike = Union[bytes, bytearray, memoryview]


class NativeScannerUnavailable(RuntimeError):
    """Raised when the explicitly requested native backend cannot be loaded."""


def _library_candidates(explicit_path: Optional[Union[str, os.PathLike]]) -> Iterable[Path]:
    seen = set()
    raw_candidates = []
    if explicit_path is not None:
        raw_candidates.append(Path(explicit_path))
    configured = os.environ.get("FM26_UINT32_SCANNER_LIBRARY")
    if configured:
        raw_candidates.append(Path(configured))
    raw_candidates.append(Path(__file__).resolve().parent / "native" / _LIBRARY_NAME)
    # The deterministic developer build lives outside ``src``.  Installed and
    # frozen applications simply skip this candidate when it does not exist.
    raw_candidates.append(
        Path(__file__).resolve().parents[2] / "build" / "native" / _LIBRARY_NAME
    )
    bundle_root = getattr(sys, "_MEIPASS", None)
    if bundle_root:
        raw_candidates.extend(
            (
                Path(bundle_root) / "fm26_manager" / "native" / _LIBRARY_NAME,
                Path(bundle_root) / _LIBRARY_NAME,
            )
        )
    for candidate in raw_candidates:
        resolved = candidate.expanduser().resolve()
        if resolved not in seen:
            seen.add(resolved)
            yield resolved


def _load_native_library(
    explicit_path: Optional[Union[str, os.PathLike]] = None,
) -> ctypes.CDLL:
    failures = []
    for candidate in _library_candidates(explicit_path):
        if not candidate.is_file():
            continue
        try:
            library = ctypes.CDLL(str(candidate))
            version = library.fm26_uint32_scanner_abi_version
            version.argtypes = []
            version.restype = ctypes.c_uint32
            if version() != _ABI_VERSION:
                failures.append("{} (unsupported ABI)".format(candidate))
                continue
            scan = library.fm26_scan_le_u32_v1
            scan.argtypes = [
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_size_t,
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_void_p,
                ctypes.c_size_t,
            ]
            scan.restype = ctypes.c_uint64
            return library
        except (AttributeError, OSError) as exc:
            failures.append("{} ({})".format(candidate, exc))
    detail = "; ".join(failures) if failures else "dynamic library not found"
    raise NativeScannerUnavailable(detail)


def native_library_available(
    library_path: Optional[Union[str, os.PathLike]] = None,
) -> bool:
    """Return whether a compatible native scanner can be loaded."""
    try:
        _load_native_library(library_path)
    except NativeScannerUnavailable:
        return False
    return True


def bitmap_contains(bitmap: BytesLike, index: int, upper_bound: Optional[int] = None) -> bool:
    """Test *index* in a packed reservation bitmap."""
    if not isinstance(index, int) or isinstance(index, bool) or index < 0:
        return False
    if upper_bound is not None and index >= upper_bound:
        return False
    byte_index = index >> 3
    if byte_index >= len(bitmap):
        return False
    return bool(bitmap[byte_index] & (1 << (index & 7)))


class UInt32IndexScanner:
    """Accumulate in-range little-endian uint32 values from streamed entries.

    ``upper_bound`` defines the accepted half-open index range.  The packed
    :attr:`reservation_bitmap` is always present.  Set ``track_counts=True`` to
    additionally allocate :attr:`occurrence_counts`, an ``array('I')`` with one
    saturating uint32 counter per accepted value.

    ``backend`` may be ``"auto"`` (native when bundled, otherwise Python),
    ``"native"`` (fail if unavailable), or ``"python"``.
    """

    def __init__(
        self,
        upper_bound: int,
        *,
        track_counts: bool = False,
        backend: str = "auto",
        native_library_path: Optional[Union[str, os.PathLike]] = None,
    ) -> None:
        if (
            not isinstance(upper_bound, int)
            or isinstance(upper_bound, bool)
            or upper_bound < 0
            or upper_bound > _UINT32_SPACE
        ):
            raise ValueError("upper_bound must be between 0 and 2**32")
        if backend not in {"auto", "native", "python"}:
            raise ValueError("backend must be 'auto', 'native', or 'python'")
        if not isinstance(track_counts, bool):
            raise TypeError("track_counts must be a bool")

        self.upper_bound = upper_bound
        self.reservation_bitmap = bytearray((upper_bound + 7) // 8)
        self.occurrence_counts: Optional[array] = (
            array("I", [0]) * upper_bound if track_counts else None
        )
        if self.occurrence_counts is not None and self.occurrence_counts.itemsize != 4:
            raise RuntimeError("this Python build does not provide 32-bit unsigned arrays")
        self.total_windows_scanned = 0
        self.matched_occurrence_count = 0
        self.entry_count = 0
        self._carry = bytearray()
        self._entry_active = False
        self._native_library: Optional[ctypes.CDLL] = None

        if backend != "python":
            try:
                self._native_library = _load_native_library(native_library_path)
            except NativeScannerUnavailable:
                if backend == "native":
                    raise
        self.backend_name = "native" if self._native_library is not None else "python"

    @property
    def bitmap(self) -> bytearray:
        """Alias for direct/serial access to :attr:`reservation_bitmap`."""
        return self.reservation_bitmap

    @property
    def counts(self) -> Optional[array]:
        """Alias for :attr:`occurrence_counts`."""
        return self.occurrence_counts

    @property
    def carry_size(self) -> int:
        """Number of pending bytes in the current entry (zero through three)."""
        return len(self._carry)

    def feed(self, data: BytesLike) -> int:
        """Scan one chunk and return its number of in-range occurrences."""
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("data must be bytes-like")
        chunk = bytes(data)
        if not chunk:
            return 0
        combined = bytes(self._carry) + chunk
        window_count = max(0, len(combined) - 3)
        if self._native_library is None:
            matched = self._scan_python(combined)
        else:
            matched = self._scan_native(combined)
        self.total_windows_scanned += window_count
        self.matched_occurrence_count += matched
        self._carry[:] = combined[-3:]
        self._entry_active = True
        return matched

    def end_entry(self) -> None:
        """Close the current logical entry and discard its incomplete suffix.

        A suffix shorter than four bytes cannot contain a complete value.  It
        must not be combined with the next entry's prefix, so clearing it here
        preserves all real windows while rejecting cross-entry synthetic ones.
        """
        if self._entry_active:
            self.entry_count += 1
        self._carry.clear()
        self._entry_active = False

    def scan_entry(self, chunks: Union[BytesLike, Iterable[BytesLike]]) -> int:
        """Scan one complete entry and enforce a boundary on both sides."""
        self.end_entry()
        matched = 0
        try:
            if isinstance(chunks, (bytes, bytearray, memoryview)):
                matched += self.feed(chunks)
            else:
                for chunk in chunks:
                    matched += self.feed(chunk)
            return matched
        finally:
            self.end_entry()

    def is_reserved(self, index: int) -> bool:
        """Return whether *index* occurred at least once."""
        return bitmap_contains(self.reservation_bitmap, index, self.upper_bound)

    def occurrence_count(self, index: int) -> int:
        """Return the uint32 occurrence count for *index*.

        Raises ``RuntimeError`` when count tracking was not requested.
        """
        if self.occurrence_counts is None:
            raise RuntimeError("occurrence counts were not enabled")
        if (
            not isinstance(index, int)
            or isinstance(index, bool)
            or index < 0
            or index >= self.upper_bound
        ):
            raise IndexError("index is outside the scanner range")
        return int(self.occurrence_counts[index])

    def reset(self) -> None:
        """Clear all reservations, counts, statistics, and stream state."""
        self.reservation_bitmap[:] = b"\x00" * len(self.reservation_bitmap)
        if self.occurrence_counts is not None:
            zeroes = array("I", [0]) * self.upper_bound
            self.occurrence_counts[:] = zeroes
        self.total_windows_scanned = 0
        self.matched_occurrence_count = 0
        self.entry_count = 0
        self._carry.clear()
        self._entry_active = False

    def _scan_python(self, data: bytes) -> int:
        bitmap = self.reservation_bitmap
        counts = self.occurrence_counts
        upper_bound = self.upper_bound
        matched = 0
        for offset in range(max(0, len(data) - 3)):
            value = struct.unpack_from("<I", data, offset)[0]
            if value >= upper_bound:
                continue
            bitmap[value >> 3] |= 1 << (value & 7)
            if counts is not None and counts[value] != _UINT32_MAX:
                counts[value] += 1
            matched += 1
        return matched

    def _scan_native(self, data: bytes) -> int:
        if self._native_library is None:
            raise RuntimeError("native scanner is not loaded")
        data_pointer = ctypes.c_char_p(data)
        if self.reservation_bitmap:
            bitmap_buffer = (ctypes.c_uint8 * len(self.reservation_bitmap)).from_buffer(
                self.reservation_bitmap
            )
            bitmap_pointer = ctypes.cast(bitmap_buffer, ctypes.c_void_p)
        else:
            # The C ABI requires a non-null bitmap even for a zero-sized range.
            empty_bitmap = ctypes.c_uint8(0)
            bitmap_pointer = ctypes.cast(ctypes.pointer(empty_bitmap), ctypes.c_void_p)
        if self.occurrence_counts is None or not self.occurrence_counts:
            counts_buffer = None
            counts_pointer = None
            counts_size = 0
        else:
            counts_buffer = (
                ctypes.c_uint32 * len(self.occurrence_counts)
            ).from_buffer(self.occurrence_counts)
            counts_pointer = ctypes.cast(counts_buffer, ctypes.c_void_p)
            counts_size = len(self.occurrence_counts)
        matched = self._native_library.fm26_scan_le_u32_v1(
            ctypes.cast(data_pointer, ctypes.c_void_p),
            len(data),
            self.upper_bound,
            bitmap_pointer,
            len(self.reservation_bitmap),
            counts_pointer,
            counts_size,
        )
        if matched == _NATIVE_ERROR:
            raise RuntimeError("native uint32 scanner rejected its buffers")
        return int(matched)


__all__ = [
    "NativeScannerUnavailable",
    "UInt32IndexScanner",
    "bitmap_contains",
    "native_library_available",
]
