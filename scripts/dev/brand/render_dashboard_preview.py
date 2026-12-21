"""Render docs/assets/dashboard-preview-{light,dark}.png for the root README.

Captures the Discoveries screen of the operator dashboard
(dashboard/redesign/app.html), which shows what agents found and shared, from its
deterministic, fleet-neutral offline fixture (dashboard/redesign/snapshot.js) in
both `paper` (light) and `ink` (dark) themes using headless Google Chrome at 2x
scale, then downsamples with Pillow so text edges stay crisp. The window is about
as wide as a README column, so the text stays readable at the size GitHub shows it.

Maintainer tool: nothing in the install or CI path depends on it.

Run from anywhere:  python3 scripts/dev/brand/render_dashboard_preview.py
"""

from __future__ import annotations

import pathlib
import shutil
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parents[2]
APP = REPO / "dashboard" / "redesign" / "app.html"
ASSETS = REPO / "docs" / "assets"
PANE = "discoveries"
WIDTH = 960
# The window is tall enough to load the list; the picture keeps the slice below
# the page header and the link chart, where the findings themselves are.
WINDOW_HEIGHT = 1300
TOP, BOTTOM = 452, 1008
CHROME_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "google-chrome",
    "chromium",
)
THEMES = (
    ("paper", ASSETS / "dashboard-preview-light.png"),
    ("ink", ASSETS / "dashboard-preview-dark.png"),
)


def chrome() -> str:
    for candidate in CHROME_CANDIDATES:
        if pathlib.Path(candidate).is_file() or shutil.which(candidate):
            return candidate
    sys.exit(
        "no Chrome/Chromium found; install one or add its path to CHROME_CANDIDATES"
    )


def render_theme(browser: str, theme: str, out_path: pathlib.Path) -> None:
    from PIL import Image  # Pillow is a maintainer-only tool dependency, not a runtime dependency

    raw = HERE / f"dashboard-preview-{theme}-2x.png"
    url = f"{APP.as_uri()}?theme={theme}#{PANE}"
    try:
        subprocess.run(
            [
                browser,
                "--headless=new",
                "--disable-gpu",
                "--hide-scrollbars",
                "--force-device-scale-factor=2",
                f"--window-size={WIDTH},{WINDOW_HEIGHT}",
                "--virtual-time-budget=8000",
                f"--screenshot={raw}",
                url,
            ],
            check=True,
            capture_output=True,
        )
        page = Image.open(raw).convert("RGB").resize((WIDTH, WINDOW_HEIGHT), Image.LANCZOS)
        page.crop((0, TOP, WIDTH, BOTTOM)).save(out_path, optimize=True)
    finally:
        raw.unlink(missing_ok=True)
    print(f"wrote {out_path} ({out_path.stat().st_size} bytes)")


def main() -> None:
    if not APP.is_file():
        sys.exit(f"{APP} missing")
    browser = chrome()
    for theme, out_path in THEMES:
        render_theme(browser, theme, out_path)


if __name__ == "__main__":
    main()
