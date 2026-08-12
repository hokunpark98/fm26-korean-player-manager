# Third-party notices

The application depends on third-party packages distributed under their
respective licenses:

- PySide6 Essentials, Qt and shiboken6 — LGPL-3.0-only, GPL-2.0-only, GPL-3.0-only, or a
  commercial Qt license, as described by the package metadata and Qt licensing
  terms.
- zstandard — BSD-3-Clause.
- PyInstaller — GPL-2.0-or-later with the PyInstaller bootloader exception.
- PyInstaller Community Hooks — licenses stated in its bundled LICENSE file.

Packaged distributions include this notice, PySide6 Essentials package metadata, the full
GNU GPL version 3 and LGPL version 3 license texts used for the open-source Qt
distribution option, and the license files supplied by zstandard and the
PyInstaller projects under `Contents/Resources/licenses`.

The build recipe is intended for local builds. Redistributors must audit the
license and notice requirements of the complete bundle, including the exact
Python runtime used for the build, Qt's relinking and corresponding-source
requirements, and third-party components included by Qt. A locally generated
`dist/` application is not represented as redistribution-ready.

The following projects were used as research references. Their source code is
not copied into this repository:

- [FMScoutFramework](https://github.com/ThanosSiopoudis/FMScoutFramework) — GPL-2.0
- [fm26-player-export-macos](https://github.com/DadMych/fm26-player-export-macos) — MIT
- [web-global-metadata-parser](https://github.com/t-wy/web-global-metadata-parser) — MIT

Football Manager is a trademark of Sports Interactive Limited. This project is
an independent tool and is not affiliated with or endorsed by Sports
Interactive or SEGA.
