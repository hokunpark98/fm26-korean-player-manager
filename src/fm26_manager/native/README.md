# Native uint32 scanner

`uint32_index_scanner.c` is the optional macOS acceleration backend for
`fm26_manager.uint32_scanner`. It is original MIT-licensed source code and has
no third-party runtime dependency.

Build an arm64 dynamic library from the repository root with:

```sh
python3 tools/build_uint32_scanner.py
```

The PyInstaller spec runs the same deterministic builder and bundles the
result under `fm26_manager/native/`. Source installs remain portable because
the Python wrapper falls back to an equivalent pure-Python implementation when
the dynamic library is unavailable.
