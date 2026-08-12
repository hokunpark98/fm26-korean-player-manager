#!/usr/bin/env python3
"""Build the optional macOS uint32 scanner dynamic library."""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional, Sequence


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE = (
    PROJECT_ROOT / "src" / "fm26_manager" / "native" / "uint32_index_scanner.c"
)
DEFAULT_OUTPUT = (
    PROJECT_ROOT / "build" / "native" / "libfm26_uint32_scanner.dylib"
)


def build(
    output: Path = DEFAULT_OUTPUT,
    *,
    source: Path = DEFAULT_SOURCE,
    arch: str = platform.machine(),
    minimum_macos: str = "13.0",
    compiler: Optional[str] = None,
) -> Path:
    """Compile *source* as a deterministic macOS dynamic library."""
    if sys.platform != "darwin":
        raise RuntimeError("the native scanner can only be built on macOS")
    if arch not in {"arm64", "x86_64"}:
        raise ValueError("arch must be arm64 or x86_64")
    resolved_compiler = compiler or os.environ.get("CC") or shutil.which("clang")
    if not resolved_compiler:
        raise RuntimeError("Apple clang was not found")
    source = source.resolve()
    output = output.resolve()
    if not source.is_file():
        raise FileNotFoundError(str(source))
    output.parent.mkdir(parents=True, exist_ok=True)
    command = [
        resolved_compiler,
        "-std=c99",
        "-O3",
        "-fvisibility=hidden",
        "-dynamiclib",
        "-arch",
        arch,
        "-mmacosx-version-min={}".format(minimum_macos),
        "-Wl,-install_name,@rpath/{}".format(output.name),
        str(source),
        "-o",
        str(output),
    ]
    subprocess.run(command, check=True)
    return output


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build the optional FM26 uint32 scanner for macOS."
    )
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument(
        "--arch",
        choices=("arm64", "x86_64"),
        default=platform.machine(),
    )
    parser.add_argument("--minimum-macos", default="13.0")
    args = parser.parse_args(argv)
    built = build(
        args.output,
        source=args.source,
        arch=args.arch,
        minimum_macos=args.minimum_macos,
    )
    print(built)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
