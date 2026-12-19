# Third-Party Notices

PrismDesk is licensed under the MIT License (see `LICENSE`). It uses or integrates with the following notable third-party open-source components:

## PySide6-Essentials (Qt for Python)
- **License:** LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only
- **Project:** https://www.qt.io/qt-for-python
- **Usage:** Dynamically imported at runtime from PyPI to render the optional Liquid Frosted Glass Floating Command Bar, Live PiP Viewport, and Confirmation Dialog (`src/prismdesk/glass_ui.py`). PrismDesk also includes a built-in standard-library Tkinter fallback (`PRISMDESK_UI_BACKEND=tk`) and headless mode (`--no-bar`).
- **Distribution Note:** If you freeze or bundle PrismDesk together with PySide6 into a standalone binary distribution, ensure you comply with LGPL-3.0 terms (e.g., dynamic linking / relinking notices).

## Devolutions MsRdpEx (Optional, Downloaded On Demand)
- **License:** MIT License — Copyright (c) 2021-2026 Devolutions Inc.
- **Project:** https://github.com/Devolutions/MsRdpEx
- **Usage:** Not bundled in this repository. Optionally downloaded and SHA-256 verified by the user via `prismdesk setup-msrdpex` (or `remote_target(action="setup_msrdpex")`) into `%LOCALAPPDATA%\PrismDesk\msrdpex\` to enable native Windows Child Sessions.

## Other Python Dependencies
All other runtime dependencies (`mcp`, `pillow`, `pydantic`, `anyio`, `numpy`, `httpx`, `uvicorn`, `starlette`, `mss`, `websockets`, `dxcam`, `comtypes`, `pywin32`) are installed from PyPI under their respective permissive open-source licenses (MIT, BSD, Apache-2.0, PSF).
