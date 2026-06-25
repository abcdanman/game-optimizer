#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Run this once to create the desktop shortcut + custom icon for Game Optimizer.
"""

import sys
import os
import subprocess
from pathlib import Path

# ── Auto-install dependencies ─────────────────────────────────────────────────
def _require(pkg, import_as=None):
    try:
        __import__(import_as or pkg)
    except ImportError:
        print(f"Installing {pkg}…")
        subprocess.run([sys.executable, "-m", "pip", "install", pkg, "-q"], check=True)

_require("Pillow", "PIL")
_require("pywin32", "win32com")

from PIL import Image, ImageDraw, ImageFilter  # noqa: E402

APP_DIR  = Path(__file__).parent.resolve()
ICO_PATH = APP_DIR / "game_optimizer.ico"
SCRIPT   = APP_DIR / "game_optimizer.py"
DESKTOP  = Path.home() / "Desktop"


# ── Icon generation ───────────────────────────────────────────────────────────
def _draw_frame(size: int) -> Image.Image:
    s = size
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Dark rounded-square background
    pad = max(2, s // 14)
    draw.rounded_rectangle(
        [pad, pad, s - pad, s - pad],
        radius=s // 5,
        fill=(13, 17, 23, 255),          # #0d1117
    )

    # ── Lightning bolt polygon ────────────────────────────────────────────────
    #  Top-right → middle-left → middle-centre → bottom-left → mid-right → mid-centre
    bolt = [
        (int(s * 0.60), int(s * 0.10)),
        (int(s * 0.30), int(s * 0.54)),
        (int(s * 0.49), int(s * 0.54)),
        (int(s * 0.37), int(s * 0.91)),
        (int(s * 0.67), int(s * 0.48)),
        (int(s * 0.48), int(s * 0.48)),
    ]

    # Glow layer (blur behind the bolt)
    glow = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    ImageDraw.Draw(glow).polygon(bolt, fill=(0, 212, 255, 140))
    glow = glow.filter(ImageFilter.GaussianBlur(radius=max(3, s // 16)))
    img = Image.alpha_composite(img, glow)

    # Solid bolt on top
    ImageDraw.Draw(img).polygon(bolt, fill=(0, 212, 255, 255))

    # ── Small ring accent around bolt tip ─────────────────────────────────────
    cx, cy = int(s * 0.60), int(s * 0.10)
    r = max(3, s // 22)
    ImageDraw.Draw(img).ellipse(
        [cx - r, cy - r, cx + r, cy + r],
        fill=(255, 255, 255, 200),
    )

    # ── "GAME OPT" text label (only on larger sizes) ─────────────────────────
    if s >= 64:
        try:
            from PIL import ImageFont
            fs = max(10, s // 10)
            font = None
            for name in ("arialbd.ttf", "arial.ttf", "calibrib.ttf", "segoeui.ttf"):
                try:
                    font = ImageFont.truetype(name, fs)
                    break
                except IOError:
                    pass
            if font is None:
                font = ImageFont.load_default()
            label = "GAME OPT"
            d = ImageDraw.Draw(img)
            bb = d.textbbox((0, 0), label, font=font)
            tw = bb[2] - bb[0]
            d.text(
                ((s - tw) // 2, int(s * 0.77)),
                label,
                fill=(0, 180, 220, 210),
                font=font,
            )
        except Exception:
            pass

    return img


def build_ico():
    print("Generating icon…")
    sizes = [256, 128, 64, 48, 32, 16]
    frames = [_draw_frame(sz) for sz in sizes]
    frames[0].save(
        str(ICO_PATH),
        format="ICO",
        sizes=[(sz, sz) for sz in sizes],
        append_images=frames[1:],
    )
    print(f"  Saved -> {ICO_PATH}")


# ── Shortcut creation ─────────────────────────────────────────────────────────
def build_shortcut():
    print("Creating desktop shortcut…")

    # pythonw.exe runs Python without a console window
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.exists():
        pythonw = Path(sys.executable)

    lnk = str(DESKTOP / "Game Optimizer.lnk")

    try:
        import win32com.client
    except ImportError:
        print("  pywin32 missing — retrying install…")
        subprocess.run([sys.executable, "-m", "pip", "install", "pywin32", "-q"], check=True)
        import win32com.client

    shell = win32com.client.Dispatch("WScript.Shell")
    sc = shell.CreateShortCut(lnk)
    sc.Targetpath       = str(pythonw)
    sc.Arguments        = f'"{SCRIPT}"'
    sc.WorkingDirectory = str(APP_DIR)
    sc.IconLocation     = f"{ICO_PATH},0"
    sc.WindowStyle      = 1
    sc.Description      = "Game Optimizer - PC health monitor & app freezer"
    sc.save()

    print(f"  Saved -> {lnk}")


# ── Main ──────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    print("=" * 52)
    print("  Game Optimizer - Shortcut Setup")
    print("=" * 52)
    build_ico()
    build_shortcut()
    print()
    print("Done!  'Game Optimizer' shortcut is now on your Desktop.")
    print("Double-click it to launch the app.")
    input("\nPress Enter to close…")
