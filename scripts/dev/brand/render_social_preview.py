"""Render docs/assets/social-preview.png, the 1280x640 GitHub share card.

The card is built here as one self-contained HTML page around the lockup in
docs/assets/unitares-lockup.svg, painted by headless Google Chrome at 2x, and
downsampled by Pillow so text edges stay crisp. It carries the site display
headline "Many agents, one record." and no counts. Maintainer tool: nothing
in the install or CI path depends on it.

Run from anywhere:  python3 scripts/dev/brand/render_social_preview.py
"""

from __future__ import annotations

import pathlib
import re
import shutil
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
ASSETS = HERE.parents[2] / "docs" / "assets"
LOCKUP = ASSETS / "unitares-lockup.svg"
OUT = ASSETS / "social-preview.png"
CHROME_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/google-chrome",
    "google-chrome",
    "chromium",
    "google-chrome-stable",
)

HEADLINE_LINE_1 = "Many agents,"
HEADLINE_LINE_2 = "one record."
EYEBROW = "SELF-HOSTED MCP SERVER · APACHE 2.0"
SUBLINE = (
    "Shared findings, linked corrections, cross-model review, and edit leases "
    "(with plugin) for Claude Code, Codex, Antigravity &amp; MCP."
)
FOOTER = "github.com/cirwel/unitares · No Docker or API keys"

LOCK_ICON = """<svg class="lock" viewBox="0 0 16 16" aria-hidden="true">
  <rect x="3.2" y="7.1" width="9.6" height="7.1" rx="1.2" fill="none" stroke="#1A1612" stroke-width="1.4"/>
  <path d="M5.2 7.1V5.2a2.8 2.8 0 0 1 5.6 0v1.9" fill="none" stroke="#1A1612" stroke-width="1.4"/>
</svg>"""

PAGE = """<!doctype html>
<html><head><meta charset="utf-8">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=EB+Garamond:wght@600;700&family=Inter:wght@400;500;600&family=JetBrains+Mono:wght@400;500;600&display=swap">
<style>
  * {{ box-sizing:border-box; }}
  html, body {{ margin:0; padding:0; width:1280px; height:640px; overflow:hidden; }}
  body {{
    background:#F5F1E8; color:#1A1612;
    font-family:Inter,"Liberation Sans",sans-serif;
    -webkit-font-smoothing:antialiased;
  }}
  .card {{
    position:relative; width:1280px; height:640px; background:#F5F1E8;
  }}
  .frame {{
    position:absolute; inset:26px; border:1px solid #D9D1C1; pointer-events:none;
  }}
  .layout {{
    position:absolute; inset:60px 60px 56px 64px;
    display:grid; grid-template-columns:600px 520px; column-gap:36px; align-items:stretch;
  }}
  .left {{
    display:flex; flex-direction:column; min-width:0; height:100%;
  }}
  .eyebrow {{
    font-family:"JetBrains Mono",ui-monospace,Menlo,monospace;
    font-size:15px; font-weight:500; letter-spacing:.18em;
    text-transform:uppercase; color:#5C544A; margin:0 0 18px;
  }}
  .lockup {{ margin:0 0 22px; }}
  .lockup svg {{ display:block; width:312px; height:auto; }}
  h1 {{
    margin:0 0 16px; font-family:"EB Garamond",Georgia,"Liberation Serif",serif;
    font-weight:700; font-size:62px; line-height:.96; letter-spacing:-.015em;
  }}
  h1 .line1 {{ display:block; color:#1A1612; }}
  h1 .line2 {{ display:block; color:#7A1F1F; }}
  .sub {{
    margin:0 0 22px; max-width:560px;
    font-family:Inter,"Liberation Sans",sans-serif;
    font-style:normal; font-weight:400; font-size:21px; line-height:1.38;
    color:#3d3831;
  }}
  .cmd {{
    display:inline-flex; align-items:center; gap:10px;
    background:#1A1612; color:#F5F1E8;
    font-family:"JetBrains Mono",ui-monospace,Menlo,monospace;
    font-size:22px; font-weight:500; letter-spacing:.01em;
    padding:12px 22px 13px; border-radius:999px; width:max-content;
  }}
  .cmd .dollar {{ color:#D98A86; }}
  .foot {{
    margin-top:auto; padding-top:18px;
    font-family:"JetBrains Mono",ui-monospace,Menlo,monospace;
    font-size:19px; font-weight:500; letter-spacing:0; color:#3d3831;
    white-space:nowrap;
  }}
  .record {{
    background:#FCFBF8; border:1px solid #D8D1C3; border-radius:18px;
    padding:18px 20px 16px; display:flex; flex-direction:column;
    height:auto; align-self:center;
  }}
  .agents {{
    display:flex; justify-content:space-between; gap:16px;
  }}
  .agent {{
    display:inline-flex; align-items:center; gap:8px;
    border:1px solid #D8D1C3; background:#F5F1E8; border-radius:999px;
    padding:8px 14px 8px 12px;
    font-family:Inter,"Liberation Sans",sans-serif;
    font-size:16px; font-weight:600; color:#1A1612;
  }}
  .dot {{ width:9px; height:9px; border-radius:50%; flex:none; }}
  .dot.crimson {{ background:#7A1F1F; }}
  .dot.charcoal {{ background:#1A1612; }}
  .wires {{ width:100%; height:42px; display:block; margin:0; }}
  .findings {{
    border:1px solid #D8D1C3; background:#FCFBF8; border-radius:12px;
    margin-top:8px; padding:12px 14px 12px;
    display:flex; flex-direction:column; gap:8px;
  }}
  .findings-kicker {{
    font-family:"JetBrains Mono",ui-monospace,Menlo,monospace;
    font-size:13px; font-weight:600; letter-spacing:.16em; color:#5C544A;
  }}
  .findings-label {{
    font-family:"JetBrains Mono",ui-monospace,Menlo,monospace;
    font-size:12px; font-weight:500; letter-spacing:.18em; color:#7A1F1F;
    margin-top:-6px;
  }}
  .row {{
    display:flex; align-items:center; justify-content:space-between; gap:10px;
    border-radius:10px; padding:10px 12px; min-height:46px;
  }}
  .row.superseded {{
    background:#F5F1E8; color:#8A8176;
  }}
  .row.superseded .text {{
    text-decoration:line-through; text-decoration-thickness:1.5px;
    font-size:17px; font-weight:500;
  }}
  .row.live {{
    border:1.5px solid #7A1F1F; background:#FCFBF8; color:#1A1612;
  }}
  .row.live .text {{ font-size:17px; font-weight:600; }}
  .badge {{
    font-family:"JetBrains Mono",ui-monospace,Menlo,monospace;
    font-size:12px; font-weight:600; letter-spacing:.12em;
    border-radius:999px; padding:5px 9px; flex:none;
  }}
  .badge.superseded {{
    color:#8A8176; border:1px solid #D8D1C3; background:#FCFBF8;
  }}
  .badge.live {{
    color:#FCFBF8; background:#7A1F1F;
  }}
  .lease {{
    margin-top:12px; display:flex; align-items:center; gap:8px;
    background:#F5F1E8; border:1px solid #D8D1C3; border-radius:10px;
    padding:10px 12px;
    font-family:"JetBrains Mono",ui-monospace,Menlo,monospace;
    font-size:15px; font-weight:500; color:#1A1612;
  }}
  .lock {{ width:16px; height:16px; flex:none; }}
</style></head>
<body><div class="card">
  <div class="frame"></div>
  <div class="layout">
    <div class="left">
      <div class="eyebrow">{eyebrow}</div>
      <div class="lockup">{lockup}</div>
      <h1><span class="line1">{headline1}</span><span class="line2">{headline2}</span></h1>
      <p class="sub">{subline}</p>
      <div class="cmd"><span class="dollar">$</span><span>uvx unitares</span></div>
      <div class="foot">{footer}</div>
    </div>
    <div class="record">
      <div class="agents">
        <div class="agent"><span class="dot crimson"></span>Claude Code</div>
        <div class="agent"><span class="dot charcoal"></span>Codex</div>
      </div>
      <svg class="wires" viewBox="0 0 476 42" preserveAspectRatio="none" aria-hidden="true">
        <path d="M78 0 V14 Q78 26 238 26" fill="none" stroke="#C9C0AE" stroke-width="1.4"/>
        <path d="M398 0 V14 Q398 26 238 26" fill="none" stroke="#C9C0AE" stroke-width="1.4"/>
        <path d="M238 26 V42" fill="none" stroke="#C9C0AE" stroke-width="1.4"/>
      </svg>
      <div class="findings">
        <div class="findings-kicker">SHARED LOCAL RECORD</div>
        <div class="findings-label">FINDINGS</div>
        <div class="row superseded">
          <span class="text">retry loop timeout</span>
          <span class="badge superseded">SUPERSEDED</span>
        </div>
        <div class="row live">
          <span class="text">pool exhaustion in client.py:142</span>
          <span class="badge live">LIVE</span>
        </div>
      </div>
      <div class="lease">{lock_icon}<span>client.py · edit lease active (plugin)</span></div>
    </div>
  </div>
</div></body></html>
"""


def chrome() -> str:
    for c in CHROME_CANDIDATES:
        if pathlib.Path(c).is_file() or shutil.which(c):
            return c
    sys.exit(
        "no Chrome/Chromium found; install one or add its path to CHROME_CANDIDATES"
    )


def build_page() -> str:
    svg = LOCKUP.read_text()
    svg = re.sub(
        r'width="\d+" height="\d+"',
        'width="312" style="height:auto;display:block"',
        svg,
        count=1,
    )
    return PAGE.format(
        lockup=svg,
        eyebrow=EYEBROW,
        headline1=HEADLINE_LINE_1,
        headline2=HEADLINE_LINE_2,
        subline=SUBLINE,
        footer=FOOTER,
        lock_icon=LOCK_ICON,
    )


def main() -> None:
    from PIL import Image  # Pillow is a dev extra, not a runtime dependency

    if not LOCKUP.is_file():
        sys.exit(f"{LOCKUP} missing; run compose.py first")
    page = HERE / "social-card.html"
    raw = HERE / "social-preview-2x.png"
    try:
        page.write_text(build_page())
        profile = HERE / ".chrome-social-preview"
        profile.mkdir(exist_ok=True)
        try:
            subprocess.run(
                [
                    chrome(),
                    "--headless=new",
                    "--disable-gpu",
                    "--hide-scrollbars",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    f"--user-data-dir={profile}",
                    "--force-device-scale-factor=2",
                    "--window-size=1280,640",
                    "--virtual-time-budget=8000",  # let the web fonts arrive before the paint
                    f"--screenshot={raw}",
                    page.as_uri(),
                ],
                check=True,
                capture_output=True,
                timeout=30,
            )
        except subprocess.TimeoutExpired:
            if not raw.is_file():
                raise
        finally:
            shutil.rmtree(profile, ignore_errors=True)
        Image.open(raw).convert("RGB").resize((1280, 640), Image.LANCZOS).save(
            OUT, optimize=True
        )
    finally:
        for tmp in (raw, page):
            tmp.unlink(missing_ok=True)
    print(f"wrote {OUT} ({OUT.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
