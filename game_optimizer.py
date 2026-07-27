#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Game Optimizer v1.0
Monitor PC health, freeze background apps, and activate Game Mode for peak performance.
"""

import customtkinter as ctk
import psutil
import ctypes
import threading
import time
import os
import sys
import json
import winreg
import subprocess
from tkinter import messagebox
from pathlib import Path
from datetime import datetime

# ─── Windows API: Process Suspension ──────────────────────────────────────────
kernel32 = ctypes.windll.kernel32
ntdll    = ctypes.windll.ntdll
PROCESS_ALL_ACCESS = 0x1F0FFF


def _open_proc(pid):
    return kernel32.OpenProcess(PROCESS_ALL_ACCESS, False, pid)


def suspend_process(pid: int) -> bool:
    handle = _open_proc(pid)
    if not handle:
        return False
    try:
        return ntdll.NtSuspendProcess(handle) == 0
    finally:
        kernel32.CloseHandle(handle)


def resume_process(pid: int) -> bool:
    handle = _open_proc(pid)
    if not handle:
        return False
    try:
        return ntdll.NtResumeProcess(handle) == 0
    finally:
        kernel32.CloseHandle(handle)


# ─── Temperature Reading (4-method cascade) ───────────────────────────────────
def get_temperatures() -> dict:
    temps = {}

    # ── Method 1: psutil (works on Linux; rarely on Windows) ─────────────────
    try:
        raw = psutil.sensors_temperatures()
        if raw:
            for name, entries in raw.items():
                for e in entries:
                    temps[e.label or name] = e.current
    except AttributeError:
        pass
    if temps:
        return temps

    # ── Method 2: WMI ACPI thermal zones ─────────────────────────────────────
    # Standard Windows ACPI interface — works on most laptops, some desktops.
    try:
        import wmi as _wmi
        w = _wmi.WMI(namespace="root/wmi")
        for i, z in enumerate(w.MSAcpi_ThermalZoneTemperature()):
            t = (z.CurrentTemperature / 10.0) - 273.15
            if 0 < t < 150:
                temps[f"Thermal Zone {i + 1}"] = t
    except Exception:
        pass
    if temps:
        return temps

    # ── Method 3: WMI performance counters ────────────────────────────────────
    # Available on Windows 8+ without admin rights on many systems.
    try:
        import wmi as _wmi
        w = _wmi.WMI()
        for tz in w.Win32_PerfFormattedData_Counters_ThermalZoneInformation():
            raw_t = getattr(tz, "Temperature", 0) or 0
            # Value is in deci-kelvin on most Windows builds (e.g. 2981 = 298.1 K)
            t = (raw_t / 10.0) - 273.15 if raw_t > 1000 else raw_t - 273.15
            if 0 < t < 150:
                label = (tz.Name or "Zone").split("\\")[-1]
                temps[label] = t
    except Exception:
        pass
    if temps:
        return temps

    # ── Method 4: LibreHardwareMonitor / OpenHardwareMonitor WMI provider ─────
    # Works when LHM or OHM is running (even without admin).
    # Download LHM from: https://github.com/LibreHardwareMonitor/LibreHardwareMonitor
    for ns in ("root/LibreHardwareMonitor", "root/OpenHardwareMonitor"):
        try:
            import wmi as _wmi
            w = _wmi.WMI(namespace=ns)
            for sensor in w.Sensor():
                if getattr(sensor, "SensorType", "") == "Temperature":
                    val = sensor.Value
                    if val is not None and 0 < float(val) < 150:
                        temps[sensor.Name] = float(val)
        except Exception:
            continue
        if temps:
            return temps

    return temps


# ─── Config Persistence ────────────────────────────────────────────────────────
CONFIG_PATH = Path.home() / ".game_optimizer.json"

DEFAULT_AUTO_FREEZE = ["chrome.exe", "msedge.exe", "firefox.exe"]

def load_config() -> dict:
    if CONFIG_PATH.exists():
        try:
            return json.loads(CONFIG_PATH.read_text())
        except Exception:
            pass
    return {"auto_freeze": list(DEFAULT_AUTO_FREEZE)}


def save_config(cfg: dict):
    try:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2))
    except Exception:
        pass


# ─── Colour helpers ────────────────────────────────────────────────────────────
def usage_color(pct: float) -> str:
    if pct < 60:
        return "#00d4ff"
    if pct < 80:
        return "#ffaa00"
    return "#ff4444"


def temp_color(c: float) -> str:
    if c < 65:
        return "#00d4ff"
    if c < 85:
        return "#ffaa00"
    return "#ff4444"


# ─── System processes to hide from the freezer list ───────────────────────────
_SYSTEM_EXE = {
    "system", "registry", "smss.exe", "csrss.exe", "wininit.exe",
    "winlogon.exe", "services.exe", "lsass.exe", "svchost.exe",
    "dwm.exe", "taskhost.exe", "taskhostw.exe", "explorer.exe",
    "conhost.exe", "dllhost.exe", "sihost.exe", "fontdrvhost.exe",
    "spoolsv.exe", "searchindexer.exe", "audiodg.exe", "runtimebroker.exe",
    "securityhealthsystray.exe", "startmenuexperiencehost.exe",
    "shellexperiencehost.exe", "ctfmon.exe", "game_optimizer.py",
    "python.exe", "pythonw.exe",
}


# ─── Admin check ──────────────────────────────────────────────────────────────
def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


# ─── Registry helpers ─────────────────────────────────────────────────────────
HKCU = winreg.HKEY_CURRENT_USER
HKLM = winreg.HKEY_LOCAL_MACHINE


def reg_get(hive, path: str, name: str):
    try:
        with winreg.OpenKey(hive, path, 0,
                            winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
            val, _ = winreg.QueryValueEx(k, name)
            return val
    except Exception:
        return None


def reg_set(hive, path: str, name: str, value,
            vtype: int = winreg.REG_DWORD) -> bool:
    try:
        with winreg.CreateKeyEx(hive, path, 0,
                                winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY) as k:
            winreg.SetValueEx(k, name, 0, vtype, value)
        return True
    except Exception:
        return False


# ─── GPU detection ────────────────────────────────────────────────────────────
def get_gpu_info() -> list:
    gpus = []
    try:
        import wmi as _wmi
        w = _wmi.WMI()
        for g in w.Win32_VideoController():
            if not g.Name or "Basic" in (g.Name or "") or "Microsoft" in (g.Name or ""):
                continue
            vram = (g.AdapterRAM or 0) // (1024 * 1024)
            name = g.Name or "Unknown GPU"
            vendor = ("NVIDIA" if "NVIDIA" in name
                      else "AMD" if ("AMD" in name or "Radeon" in name)
                      else "Intel")
            gpus.append({
                "name":    name,
                "vram_mb": vram,
                "driver":  g.DriverVersion or "Unknown",
                "vendor":  vendor,
            })
    except Exception:
        pass
    return gpus


def get_nvidia_live() -> dict:
    try:
        r = subprocess.run(
            ["nvidia-smi",
             "--query-gpu=temperature.gpu,utilization.gpu,"
             "memory.used,memory.total,power.draw",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=3,
        )
        if r.returncode == 0:
            parts = [p.strip() for p in r.stdout.strip().split(",")]
            return {
                "temp":      float(parts[0]),
                "gpu_util":  float(parts[1]),
                "mem_used":  float(parts[2]),
                "mem_total": float(parts[3]),
                "power":     float(parts[4]) if len(parts) > 4 else None,
            }
    except Exception:
        pass
    return {}


# ─── Boost state readers / writers ───────────────────────────────────────────
_GAMESTORE = r"System\GameConfigStore"
_GAMEDVR   = r"SOFTWARE\Microsoft\Windows\CurrentVersion\GameDVR"
_GRAPHICS  = r"SYSTEM\CurrentControlSet\Control\GraphicsDrivers"
_PRIORITY  = r"SYSTEM\CurrentControlSet\Control\PriorityControl"


def boost_read(key: str) -> bool:
    if key == "power_plan":
        r = subprocess.run(["powercfg", "/getactivescheme"],
                           capture_output=True, text=True)
        return "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c" in r.stdout.lower()
    if key == "game_bar":
        v = reg_get(HKCU, _GAMEDVR, "AppCaptureEnabled")
        return v == 0  # "active" = disabled
    if key == "game_dvr":
        v = reg_get(HKCU, _GAMESTORE, "GameDVR_Enabled")
        return v == 0
    if key == "fg_priority":
        v = reg_get(HKLM, _PRIORITY, "Win32PrioritySeparation")
        return v == 0x26  # 38 decimal = max foreground boost
    if key == "hags":
        v = reg_get(HKLM, _GRAPHICS, "HwSchMode")
        return v == 2
    if key == "fso":
        v = reg_get(HKCU, _GAMESTORE, "GameDVR_FSEBehaviorMode")
        return v == 2
    return False


def boost_apply(key: str, activate: bool) -> bool:
    if key == "power_plan":
        guid = ("8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c" if activate
                else "381b4222-f694-41f0-9685-ff5bb260df2e")
        r = subprocess.run(["powercfg", "/setactive", guid], capture_output=True)
        return r.returncode == 0
    if key == "game_bar":
        ok  = reg_set(HKCU, _GAMEDVR,   "AppCaptureEnabled", 0 if activate else 1)
        ok &= reg_set(HKCU, _GAMESTORE,  "GameDVR_Enabled",  0 if activate else 1)
        return ok
    if key == "game_dvr":
        ok  = reg_set(HKCU, _GAMESTORE,  "GameDVR_Enabled",  0 if activate else 1)
        ok &= reg_set(HKCU, _GAMESTORE,  "GameDVR_FSEBehaviorMode", 2 if activate else 0)
        return ok
    if key == "fg_priority":
        return reg_set(HKLM, _PRIORITY, "Win32PrioritySeparation",
                       0x26 if activate else 0x02)
    if key == "hags":
        return reg_set(HKLM, _GRAPHICS, "HwSchMode", 2 if activate else 1)
    if key == "fso":
        ok  = reg_set(HKCU, _GAMESTORE, "GameDVR_FSEBehaviorMode",
                      2 if activate else 0)
        ok &= reg_set(HKCU, _GAMESTORE, "GameDVR_HonorUserFSEBehaviorMode",
                      int(activate))
        return ok
    return False


# ─── Known background bloat ───────────────────────────────────────────────────
# (exe_name_lower) -> (display_name, description)
KNOWN_BLOAT: dict = {
    "onedrive.exe":              ("OneDrive",            "Microsoft cloud sync"),
    "dropbox.exe":               ("Dropbox",             "Dropbox cloud sync"),
    "googledrivefs.exe":         ("Google Drive",        "Google Drive sync"),
    "teams.exe":                 ("Microsoft Teams",     "Background calls & notifications"),
    "teamsmachineinstaller.exe": ("Teams Installer",     "Teams auto-updater"),
    "slack.exe":                 ("Slack",               "Messaging app background"),
    "discord.exe":               ("Discord",             "Messaging & overlay recorder"),
    "spotify.exe":               ("Spotify",             "Music streaming app"),
    "zoom.exe":                  ("Zoom",                "Video conferencing app"),
    "chrome.exe":                ("Chrome",              "Web browser"),
    "msedge.exe":                ("Edge",                "Web browser"),
    "firefox.exe":               ("Firefox",             "Web browser"),
    "epicgameslauncher.exe":     ("Epic Games",          "Game store launcher"),
    "galaxyclient.exe":          ("GOG Galaxy",          "Game store launcher"),
    "battlenet.exe":             ("Battle.net",          "Blizzard launcher"),
    "adobearm.exe":              ("Adobe Updater",       "Adobe auto-update service"),
    "adobeipcbroker.exe":        ("Adobe IPC",           "Adobe background broker"),
    "ccxprocess.exe":            ("Adobe CCX",           "Adobe Creative Cloud process"),
    "googleupdate.exe":          ("Google Updater",      "Google apps auto-updater"),
    "googlecrashhandler.exe":    ("Google Crash",        "Google crash reporter"),
    "searchindexer.exe":         ("Search Indexer",      "Windows search (high disk I/O)"),
    "officeclicktorun.exe":      ("Office Updater",      "MS Office update service"),
    "yourphone.exe":             ("Phone Link",          "Windows Phone Link app"),
    "phoneexperiencehost.exe":   ("Phone Experience",    "Phone Link background"),
    "widgets.exe":               ("Widgets",             "Windows Widgets sidebar"),
    "nvidia share.exe":          ("NVIDIA Share",        "ShadowPlay overlay recorder"),
    "nvcontainer.exe":           ("NVIDIA Container",    "NVIDIA background container"),
    "agsservice.exe":            ("Adobe Genuine",       "Adobe license checker"),
    "outlook.exe":               ("Outlook",             "Email client"),
    "skype.exe":                 ("Skype",               "Video calling app"),
    "webexmta.exe":              ("Webex",               "Cisco Webex meetings"),
    "msedgewebview2.exe":        ("Edge WebView",        "Edge background renderer"),
}


# ─── Design tokens ────────────────────────────────────────────────────────────
BG      = "#f4f7fb"
SIDEBAR = "#ffffff"
CARD    = "#ffffff"
CARD2   = "#eef4ff"
BORDER  = "#dbe4f0"
ACCENT  = "#0ea5e9"
PURPLE  = "#8b5cf6"
SUCCESS = "#22c55e"
WARNING = "#f59e0b"
DANGER  = "#ef4444"
TEXT    = "#172033"
MUTED   = "#64748b"


def usage_color(pct: float) -> str:
    if pct < 60: return ACCENT
    if pct < 80: return WARNING
    return DANGER


def temp_color(c: float) -> str:
    if c < 65: return ACCENT
    if c < 85: return WARNING
    return DANGER


# ─── Main Application ──────────────────────────────────────────────────────────
class GameOptimizer(ctk.CTk):
    def __init__(self):
        super().__init__()

        self.cfg = load_config()
        self.suspended: dict[str, int] = {}
        self.gamemode_on = False
        self._monitoring = True
        self._quick_btns: dict[str, ctk.CTkButton] = {}
        self._nav_indicators: dict[str, ctk.CTkFrame] = {}
        self._boost_switches: dict[str, ctk.CTkSwitch] = {}

        ctk.set_appearance_mode("light")
        ctk.set_default_color_theme("blue")

        self.title("Game Optimizer")
        self.geometry("1060x720")
        self.minsize(880, 600)
        self.configure(fg_color=BG)

        self._build_layout()
        self._start_monitor()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ── Layout ────────────────────────────────────────────────────────────────
    def _build_layout(self):
        # Sidebar
        self.sidebar = ctk.CTkFrame(self, width=215, corner_radius=0,
                                    fg_color=SIDEBAR)
        self.sidebar.pack(side="left", fill="y")
        self.sidebar.pack_propagate(False)

        # Logo block
        logo = ctk.CTkFrame(self.sidebar, fg_color="transparent")
        logo.pack(fill="x", padx=18, pady=(26, 0))
        ctk.CTkLabel(logo, text="Game Optimizer",
                     font=ctk.CTkFont(size=17, weight="bold"),
                     text_color=ACCENT).pack(anchor="w")
        ctk.CTkLabel(logo, text="Performance Suite  v2",
                     font=ctk.CTkFont(size=10),
                     text_color=MUTED).pack(anchor="w")

        ctk.CTkFrame(self.sidebar, height=1,
                     fg_color=BORDER).pack(fill="x", padx=18, pady=18)

        ctk.CTkLabel(self.sidebar, text="MENU",
                     font=ctk.CTkFont(size=9, weight="bold"),
                     text_color=MUTED).pack(anchor="w", padx=22, pady=(0, 6))

        # Nav items with left indicator
        self._nav_btns: dict[str, ctk.CTkButton] = {}
        for icon, label, key in [
            ("📊", "Dashboard",    "dashboard"),
            ("❄️", "App Freezer",  "freezer"),
            ("⚡", "Game Mode",    "gamemode"),
            ("🧹", "Task Cleanup", "cleanup"),
            ("🚀", "GPU Boost",    "gpuboost"),
        ]:
            wrap = ctk.CTkFrame(self.sidebar, fg_color="transparent", height=42)
            wrap.pack(fill="x", padx=10, pady=2)
            wrap.pack_propagate(False)

            ind = ctk.CTkFrame(wrap, width=3, corner_radius=2,
                               fg_color="transparent")
            ind.pack(side="left", fill="y")

            btn = ctk.CTkButton(
                wrap, text=f"  {icon}   {label}",
                anchor="w", height=38,
                font=ctk.CTkFont(size=13),
                fg_color="transparent",
                hover_color="#dbeafe",
                text_color=TEXT,
                corner_radius=8,
                command=lambda k=key: self._go(k),
            )
            btn.pack(side="left", fill="both", expand=True, padx=(2, 4))
            self._nav_btns[key] = btn
            self._nav_indicators[key] = ind

        # Bottom strip
        ctk.CTkFrame(self.sidebar, height=1,
                     fg_color=BORDER).pack(fill="x", padx=18,
                                           side="bottom", pady=(0, 10))
        ctk.CTkLabel(self.sidebar, text="Game Optimizer  2026",
                     font=ctk.CTkFont(size=9), text_color=MUTED).pack(
            side="bottom", pady=(0, 2))

        # Content area
        self.content = ctk.CTkFrame(self, corner_radius=0, fg_color=BG)
        self.content.pack(side="right", fill="both", expand=True)

        self._pages: dict[str, ctk.CTkFrame] = {}
        self._build_dashboard()
        self._build_freezer()
        self._build_gamemode()
        self._build_cleanup()
        self._build_gpuboost()
        self._go("dashboard")

    def _go(self, key: str):
        for p in self._pages.values():
            p.pack_forget()
        for k, btn in self._nav_btns.items():
            ind = self._nav_indicators[k]
            if k == key:
                btn.configure(fg_color="#dbeafe", text_color="#0369a1")
                ind.configure(fg_color=ACCENT)
            else:
                btn.configure(fg_color="transparent", text_color=TEXT)
                ind.configure(fg_color="transparent")
        self._pages[key].pack(fill="both", expand=True, padx=22, pady=22)

    # ── Shared UI helpers ─────────────────────────────────────────────────────
    def _page_title(self, parent, title: str, subtitle: str = ""):
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x", pady=(0, 18))
        ctk.CTkLabel(row, text=title,
                     font=ctk.CTkFont(size=22, weight="bold"),
                     text_color=TEXT).pack(side="left")
        if subtitle:
            ctk.CTkLabel(row, text=subtitle,
                         font=ctk.CTkFont(size=11),
                         text_color=MUTED).pack(side="right", anchor="s", pady=4)
        return row

    def _section_block(self, parent, icon: str, heading: str, mt: int = 12):
        card = ctk.CTkFrame(parent, fg_color=CARD, corner_radius=14,
                            border_width=1, border_color=BORDER)
        card.pack(fill="x", pady=(mt, 0))
        hdr = ctk.CTkFrame(card, fg_color="transparent")
        hdr.pack(fill="x", padx=16, pady=(14, 10))
        ctk.CTkLabel(hdr, text=f"{icon}  {heading}",
                     font=ctk.CTkFont(size=13, weight="bold"),
                     text_color=TEXT).pack(side="left")
        ctk.CTkFrame(card, height=1, fg_color=BORDER).pack(fill="x",
                                                            padx=16, pady=(0, 12))
        return card

    def _stat_card(self, parent, title: str, val: str,
                   icon: str, color: str) -> dict:
        # Colored-top-strip card: outer frame is the accent colour,
        # inner is the card, offset so only the top 4 px show through.
        outer = ctk.CTkFrame(parent, corner_radius=14, fg_color=color)
        inner = ctk.CTkFrame(outer, corner_radius=12, fg_color=CARD)
        inner.pack(fill="both", expand=True, padx=1, pady=(4, 1))

        hdr = ctk.CTkFrame(inner, fg_color="transparent")
        hdr.pack(fill="x", padx=14, pady=(12, 2))
        icon_box = ctk.CTkFrame(hdr, width=30, height=30, corner_radius=8,
                                fg_color=CARD2)
        icon_box.pack(side="left")
        icon_box.pack_propagate(False)
        ctk.CTkLabel(icon_box, text=icon,
                     font=ctk.CTkFont(size=15)).pack(expand=True)
        ctk.CTkLabel(hdr, text=title,
                     font=ctk.CTkFont(size=12), text_color=MUTED).pack(
            side="left", padx=(10, 0))

        vl = ctk.CTkLabel(inner, text=val,
                          font=ctk.CTkFont(size=24, weight="bold"),
                          text_color=TEXT)
        vl.pack(anchor="w", padx=14, pady=(4, 4))

        pb = ctk.CTkProgressBar(inner, height=4, corner_radius=2,
                                progress_color=color, fg_color=CARD2)
        pb.set(0)
        pb.pack(fill="x", padx=14, pady=(0, 14))
        return {"frame": outer, "value": vl, "bar": pb}

    def _pill(self, parent, text: str, fg: str, bg: str):
        f = ctk.CTkFrame(parent, corner_radius=10, fg_color=bg)
        ctk.CTkLabel(f, text=text, text_color=fg,
                     font=ctk.CTkFont(size=11, weight="bold")).pack(
            padx=9, pady=3)
        return f

    # ── Dashboard ─────────────────────────────────────────────────────────────
    def _build_dashboard(self):
        page = ctk.CTkScrollableFrame(self.content, corner_radius=0,
                                      fg_color=BG,
                                      scrollbar_button_color=BORDER,
                                      scrollbar_button_hover_color=ACCENT)
        self._pages["dashboard"] = page

        hdr = self._page_title(page, "System Health")
        self._ts = ctk.CTkLabel(hdr, text="", font=ctk.CTkFont(size=11),
                                text_color=MUTED)
        self._ts.pack(side="right", anchor="s", pady=5)

        # 2×2 stat grid with individual accent colours
        grid = ctk.CTkFrame(page, fg_color="transparent")
        grid.pack(fill="x")
        grid.columnconfigure(0, weight=1)
        grid.columnconfigure(1, weight=1)

        self._cpu  = self._stat_card(grid, "CPU Usage",  "—", "⚙️", ACCENT)
        self._ram  = self._stat_card(grid, "RAM Usage",  "—", "💾", PURPLE)
        self._proc = self._stat_card(grid, "Processes",  "—", "🔲", SUCCESS)
        self._net  = self._stat_card(grid, "Network",    "—", "🌐", WARNING)
        self._cpu ["frame"].grid(row=0, column=0, padx=(0, 6), pady=(0, 6), sticky="ew")
        self._ram ["frame"].grid(row=0, column=1, padx=(6, 0), pady=(0, 6), sticky="ew")
        self._proc["frame"].grid(row=1, column=0, padx=(0, 6), pady=(6, 0), sticky="ew")
        self._net ["frame"].grid(row=1, column=1, padx=(6, 0), pady=(6, 0), sticky="ew")

        # Temperatures
        tb = self._section_block(page, "🌡️", "Temperatures", mt=16)
        self._temp_rows = ctk.CTkFrame(tb, fg_color="transparent")
        self._temp_rows.pack(fill="x", padx=16, pady=(0, 14))

        # Disks
        db = self._section_block(page, "💿", "Disk Usage", mt=10)
        self._disk_rows = ctk.CTkFrame(db, fg_color="transparent")
        self._disk_rows.pack(fill="x", padx=16, pady=(0, 14))

    # ── App Freezer ───────────────────────────────────────────────────────────
    def _build_freezer(self):
        page = ctk.CTkFrame(self.content, corner_radius=0, fg_color=BG)
        self._pages["freezer"] = page

        hdr = self._page_title(page, "App Freezer")
        ctk.CTkButton(hdr, text="🔄  Refresh", width=110, height=32,
                      fg_color=CARD, hover_color=BORDER, text_color=TEXT,
                      border_width=1, border_color=BORDER,
                      command=self._refresh_list).pack(side="right")

        ctk.CTkLabel(
            page,
            text="Suspend apps so they use zero CPU/RAM. They resume exactly where they left off.",
            text_color=MUTED, font=ctk.CTkFont(size=12), wraplength=680,
        ).pack(anchor="w", pady=(0, 12))

        self._search = ctk.StringVar()
        self._search.trace("w", lambda *_: self._filter())
        ctk.CTkEntry(page, placeholder_text="🔍  Search processes…",
                     textvariable=self._search, height=36,
                     fg_color=CARD, border_color=BORDER,
                     text_color=TEXT).pack(fill="x", pady=(0, 10))

        th = ctk.CTkFrame(page, fg_color=CARD2, corner_radius=8,
                          border_width=1, border_color=BORDER)
        th.pack(fill="x", pady=(0, 4))
        for col, w in [("Application", 220), ("RAM", 90), ("CPU %", 70),
                        ("Status", 110), ("", 110)]:
            ctk.CTkLabel(th, text=col, font=ctk.CTkFont(size=11, weight="bold"),
                         text_color=MUTED, width=w, anchor="w").pack(
                side="left",
                padx=(14 if col == "Application" else 4, 4),
                pady=8)

        self._list_frame = ctk.CTkScrollableFrame(page, fg_color="transparent",
                                                  scrollbar_button_color=BORDER,
                                                  scrollbar_button_hover_color=ACCENT)
        self._list_frame.pack(fill="both", expand=True)
        self._row_widgets: dict[int, ctk.CTkFrame] = {}
        self._refresh_list()

    def _get_procs(self) -> list[dict]:
        my_pid = os.getpid()
        rows = []
        for p in psutil.process_iter(["pid", "name", "cpu_percent",
                                       "memory_info", "status"]):
            try:
                info = p.info
                if info["pid"] == my_pid:
                    continue
                if info["name"].lower() in _SYSTEM_EXE:
                    continue
                if info["status"] == "zombie":
                    continue
                mem = (info["memory_info"].rss / 1024 / 1024
                       if info["memory_info"] else 0)
                rows.append({
                    "pid":  info["pid"],
                    "name": info["name"],
                    "disp": info["name"].replace(".exe", "").replace(".EXE", "")[:28],
                    "cpu":  info["cpu_percent"],
                    "mem":  mem,
                })
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        rows.sort(key=lambda x: x["mem"], reverse=True)
        return rows[:60]

    def _refresh_list(self):
        for w in self._list_frame.winfo_children():
            w.destroy()
        self._row_widgets = {}
        for proc in self._get_procs():
            self._add_row(proc)
        self._filter()

    def _add_row(self, proc: dict):
        frozen = proc["name"] in self.suspended
        row = ctk.CTkFrame(self._list_frame,
                           fg_color=CARD if not frozen else "#ecfdf5",
                           corner_radius=8,
                           border_width=1,
                           border_color="#86efac" if frozen else BORDER)
        row.pack(fill="x", pady=2)

        ctk.CTkLabel(row, text=proc["disp"], width=220, anchor="w",
                     font=ctk.CTkFont(size=13),
                     text_color=TEXT).pack(side="left", padx=(14, 4), pady=9)
        ctk.CTkLabel(row, text=f"{proc['mem']:.0f} MB", width=90,
                     text_color=MUTED, font=ctk.CTkFont(size=12)).pack(side="left", padx=4)
        ctk.CTkLabel(row, text=f"{proc['cpu']:.1f}%", width=70,
                     text_color=MUTED, font=ctk.CTkFont(size=12)).pack(side="left", padx=4)

        if frozen:
            pill = self._pill(row, "❄  Frozen", "#0369a1", "#e0f2fe")
            pill.pack(side="left", padx=6)
            ctk.CTkButton(row, text="▶  Resume", width=110, height=28,
                          fg_color=SUCCESS, hover_color="#16a34a",
                          text_color="#000", font=ctk.CTkFont(size=12, weight="bold"),
                          corner_radius=8,
                          command=lambda n=proc["name"]: self._unfreeze(n)
                          ).pack(side="right", padx=10, pady=7)
        else:
            pill = self._pill(row, "● Running", "#15803d", "#dcfce7")
            pill.pack(side="left", padx=6)
            ctk.CTkButton(row, text="❄  Freeze", width=110, height=28,
                          fg_color=ACCENT, hover_color="#00a8cc",
                          text_color="#000", font=ctk.CTkFont(size=12, weight="bold"),
                          corner_radius=8,
                          command=lambda p=proc: self._freeze(p)
                          ).pack(side="right", padx=10, pady=7)

        self._row_widgets[proc["pid"]] = row

    def _filter(self):
        q = self._search.get().lower()
        for w in self._list_frame.winfo_children():
            # grab first label text as app name
            labels = [c for c in w.winfo_children()
                      if isinstance(c, ctk.CTkLabel)]
            name = labels[0].cget("text").lower() if labels else ""
            if q in name:
                w.pack(fill="x", pady=2)
            else:
                w.pack_forget()

    def _freeze(self, proc: dict):
        if suspend_process(proc["pid"]):
            self.suspended[proc["name"]] = proc["pid"]
        self._refresh_list()

    def _unfreeze(self, name: str):
        pid = self.suspended.pop(name, None)
        if pid:
            resume_process(pid)
        self._refresh_list()

    # ── Game Mode ─────────────────────────────────────────────────────────────
    def _build_gamemode(self):
        page = ctk.CTkScrollableFrame(self.content, corner_radius=0,
                                      fg_color=BG,
                                      scrollbar_button_color=BORDER,
                                      scrollbar_button_hover_color=ACCENT)
        self._pages["gamemode"] = page

        self._page_title(page, "Game Mode")
        ctk.CTkLabel(
            page,
            text="One click freezes all selected background apps and frees up CPU + RAM for your game.",
            text_color=MUTED, font=ctk.CTkFont(size=12), wraplength=680,
        ).pack(anchor="w", pady=(0, 16))

        # Status + big toggle card
        toggle_card = ctk.CTkFrame(page, fg_color=CARD, corner_radius=14,
                                   border_width=1, border_color=BORDER)
        toggle_card.pack(fill="x", pady=(0, 14))

        status_row = ctk.CTkFrame(toggle_card, fg_color="transparent")
        status_row.pack(fill="x", padx=18, pady=(16, 8))
        ctk.CTkLabel(status_row, text="Status",
                     font=ctk.CTkFont(size=12), text_color=MUTED).pack(side="left")
        self._gm_status = ctk.CTkLabel(
            status_row, text="● OFF",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=DANGER,
        )
        self._gm_status.pack(side="left", padx=(10, 0))

        self._gm_btn = ctk.CTkButton(
            toggle_card,
            text="🎮   Activate Game Mode",
            font=ctk.CTkFont(size=17, weight="bold"),
            height=58, corner_radius=10,
            fg_color=ACCENT, hover_color="#00a8cc",
            text_color="#000",
            command=self._toggle_gamemode,
        )
        self._gm_btn.pack(fill="x", padx=18, pady=(0, 18))

        # ── Auto-freeze app selector ──
        sel_card = self._section_block(page, "❄️", "Apps to Freeze", mt=0)

        ctk.CTkLabel(sel_card, text="Click to toggle — highlighted = will be frozen",
                     text_color=MUTED, font=ctk.CTkFont(size=12)).pack(
            anchor="w", padx=16, pady=(0, 8))

        quick_frame = ctk.CTkFrame(sel_card, fg_color="transparent")
        quick_frame.pack(fill="x", padx=16, pady=(0, 4))

        common = ["chrome.exe", "msedge.exe", "firefox.exe", "Discord.exe",
                  "Spotify.exe", "OneDrive.exe", "Teams.exe", "slack.exe",
                  "steam.exe", "EpicGamesLauncher.exe"]

        self._quick_btns.clear()
        for app in common:
            active = app in self.cfg.get("auto_freeze", [])
            b = ctk.CTkButton(
                quick_frame,
                text=app.replace(".exe", ""),
                width=120, height=30,
                corner_radius=8,
                fg_color=ACCENT if active else CARD2,
                hover_color="#00a8cc" if active else BORDER,
                text_color="#000" if active else TEXT,
                font=ctk.CTkFont(size=12),
                command=lambda a=app: self._toggle_auto(a),
            )
            b.pack(side="left", padx=4, pady=4)
            self._quick_btns[app] = b

        custom_row = ctk.CTkFrame(sel_card, fg_color="transparent")
        custom_row.pack(fill="x", padx=16, pady=(8, 4))
        self._custom_entry = ctk.CTkEntry(
            custom_row, placeholder_text="Add custom app (e.g. obs64.exe)…",
            height=34, width=300,
            fg_color=CARD2, border_color=BORDER, text_color=TEXT)
        self._custom_entry.pack(side="left", padx=(0, 8))
        ctk.CTkButton(custom_row, text="+ Add", width=80, height=34,
                      fg_color=ACCENT, hover_color="#00a8cc", text_color="#000",
                      corner_radius=8,
                      command=self._add_custom).pack(side="left")

        ctk.CTkLabel(sel_card, text="Will be frozen:",
                     font=ctk.CTkFont(size=12, weight="bold"),
                     text_color=MUTED).pack(anchor="w", padx=16, pady=(12, 4))
        self._active_list = ctk.CTkScrollableFrame(sel_card, height=120,
                                                   fg_color=CARD2,
                                                   corner_radius=8)
        self._active_list.pack(fill="x", padx=16, pady=(0, 14))
        self._refresh_active_list()

        # Info card
        info = self._section_block(page, "ℹ️", "What Game Mode Does", mt=10)
        for line in [
            "• Suspends selected apps — they use zero CPU and RAM",
            "• Apps are NOT closed; they resume instantly when you deactivate",
            "• Your game gets full access to your system resources",
        ]:
            ctk.CTkLabel(info, text=line, text_color=MUTED,
                         font=ctk.CTkFont(size=12)).pack(anchor="w", padx=16, pady=2)
        ctk.CTkFrame(info, height=10, fg_color="transparent").pack()

    def _toggle_auto(self, app: str):
        lst: list = self.cfg.setdefault("auto_freeze", [])
        if app in lst:
            lst.remove(app)
            active = False
        else:
            lst.append(app)
            active = True
        save_config(self.cfg)

        btn = self._quick_btns.get(app)
        if btn:
            btn.configure(
                fg_color=ACCENT if active else CARD2,
                hover_color="#00a8cc" if active else BORDER,
                text_color="#000" if active else TEXT,
            )
        self._refresh_active_list()

    def _add_custom(self):
        name = self._custom_entry.get().strip()
        if not name:
            return
        if not name.endswith(".exe"):
            name += ".exe"
        lst: list = self.cfg.setdefault("auto_freeze", [])
        if name not in lst:
            lst.append(name)
            save_config(self.cfg)
        self._custom_entry.delete(0, "end")
        self._refresh_active_list()

    def _refresh_active_list(self):
        for w in self._active_list.winfo_children():
            w.destroy()
        lst = self.cfg.get("auto_freeze", [])
        if not lst:
            ctk.CTkLabel(self._active_list, text="None selected.",
                         text_color=MUTED).pack(pady=8)
            return
        for app in lst:
            row = ctk.CTkFrame(self._active_list, fg_color=CARD,
                               corner_radius=6, border_width=1, border_color=BORDER)
            row.pack(fill="x", pady=2)
            ctk.CTkLabel(row, text=f"❄  {app}", text_color=ACCENT,
                         font=ctk.CTkFont(size=12)).pack(side="left", padx=12, pady=6)
            ctk.CTkButton(row, text="✕", width=28, height=24,
                          fg_color=DANGER, hover_color="#b91c1c",
                          text_color="#fff", corner_radius=6,
                          command=lambda a=app: self._remove_auto(a)
                          ).pack(side="right", padx=8)

    def _remove_auto(self, app: str):
        lst: list = self.cfg.setdefault("auto_freeze", [])
        if app in lst:
            lst.remove(app)
        save_config(self.cfg)
        if app in self._quick_btns:
            self._quick_btns[app].configure(fg_color=CARD2,
                                            hover_color=BORDER,
                                            text_color=TEXT)
        self._refresh_active_list()

    def _toggle_gamemode(self):
        if not self.gamemode_on:
            # ── Activate ──
            self.gamemode_on = True
            self._gm_status.configure(text="● ON", text_color=SUCCESS)
            self._gm_btn.configure(
                text="🛑   Deactivate Game Mode",
                fg_color=DANGER, hover_color="#b91c1c",
                text_color="#fff",
            )
            targets = set(self.cfg.get("auto_freeze", []))
            count = 0
            for p in psutil.process_iter(["pid", "name"]):
                try:
                    if p.info["name"] in targets:
                        if suspend_process(p.info["pid"]):
                            self.suspended[p.info["name"]] = p.info["pid"]
                            count += 1
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
            msg = (f"❄️  {count} app(s) frozen — good luck!" if count
                   else "⚡  Game Mode ON (no matching apps found)")
            self._toast(msg)
        else:
            # ── Deactivate ──
            self.gamemode_on = False
            self._gm_status.configure(text="● OFF", text_color=DANGER)
            self._gm_btn.configure(
                text="🎮   Activate Game Mode",
                fg_color=ACCENT, hover_color="#00a8cc",
                text_color="#000",
            )
            for name, pid in list(self.suspended.items()):
                resume_process(pid)
            self.suspended.clear()
            self._toast("▶  Game Mode OFF — all apps resumed")

    # ── Task Cleanup ──────────────────────────────────────────────────────────
    def _build_cleanup(self):
        page = ctk.CTkFrame(self.content, corner_radius=0, fg_color=BG)
        self._pages["cleanup"] = page

        hdr = self._page_title(page, "Task Cleanup")
        ctk.CTkButton(hdr, text="🗑  Stop All", width=110, height=32,
                      fg_color=DANGER, hover_color="#b91c1c",
                      text_color="#fff", corner_radius=8,
                      command=self._stop_all_bloat).pack(side="right", padx=(8, 0))
        ctk.CTkButton(hdr, text="🔄  Refresh", width=100, height=32,
                      fg_color=CARD, hover_color=BORDER, text_color=TEXT,
                      border_width=1, border_color=BORDER,
                      command=self._refresh_cleanup).pack(side="right")

        ctk.CTkLabel(
            page,
            text="Kill non-essential background processes to free CPU and RAM before gaming.",
            text_color=MUTED, font=ctk.CTkFont(size=12), wraplength=680,
        ).pack(anchor="w", pady=(0, 12))

        th = ctk.CTkFrame(page, fg_color=CARD2, corner_radius=8,
                          border_width=1, border_color=BORDER)
        th.pack(fill="x", pady=(0, 4))
        for col, w in [("Application", 170), ("What it does", 270),
                        ("RAM", 80), ("CPU%", 60), ("", 100)]:
            ctk.CTkLabel(th, text=col, font=ctk.CTkFont(size=11, weight="bold"),
                         text_color=MUTED, width=w, anchor="w").pack(
                side="left",
                padx=(14 if col == "Application" else 4, 4),
                pady=8)

        self._cleanup_frame = ctk.CTkScrollableFrame(page, fg_color="transparent",
                                                     scrollbar_button_color=BORDER,
                                                     scrollbar_button_hover_color=ACCENT)
        self._cleanup_frame.pack(fill="both", expand=True)
        self._refresh_cleanup()

    def _refresh_cleanup(self):
        for w in self._cleanup_frame.winfo_children():
            w.destroy()

        running: dict[str, psutil.Process] = {}
        for p in psutil.process_iter(["pid", "name", "cpu_percent", "memory_info"]):
            try:
                running[p.info["name"].lower()] = p
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        found = 0
        for exe, (disp, desc) in KNOWN_BLOAT.items():
            proc = running.get(exe)
            if not proc:
                continue
            try:
                info = proc.info
                mem  = (info["memory_info"].rss / 1024 / 1024
                        if info["memory_info"] else 0)
                cpu  = info["cpu_percent"]
                self._add_cleanup_row(info["pid"], disp, desc, mem, cpu)
                found += 1
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        if found == 0:
            ctk.CTkLabel(
                self._cleanup_frame,
                text="No background bloat detected — already clean!",
                text_color=SUCCESS,
                font=ctk.CTkFont(size=14),
            ).pack(pady=30)

    def _add_cleanup_row(self, pid, disp, desc, mem_mb, cpu):
        row = ctk.CTkFrame(self._cleanup_frame, fg_color=CARD, corner_radius=8,
                           border_width=1, border_color=BORDER)
        row.pack(fill="x", pady=2)

        ctk.CTkLabel(row, text=disp[:22], width=170, anchor="w",
                     font=ctk.CTkFont(size=13),
                     text_color=TEXT).pack(side="left", padx=(14, 4), pady=9)
        ctk.CTkLabel(row, text=desc[:38], width=270, anchor="w",
                     text_color=MUTED,
                     font=ctk.CTkFont(size=12)).pack(side="left", padx=4)
        ctk.CTkLabel(row, text=f"{mem_mb:.0f} MB", width=80,
                     text_color=MUTED, font=ctk.CTkFont(size=12)).pack(side="left", padx=4)
        ctk.CTkLabel(row, text=f"{cpu:.1f}%", width=60,
                     text_color=MUTED, font=ctk.CTkFont(size=12)).pack(side="left", padx=4)
        ctk.CTkButton(
            row, text="Stop", width=90, height=28,
            fg_color=DANGER, hover_color="#b91c1c",
            text_color="#fff", corner_radius=8,
            font=ctk.CTkFont(size=12),
            command=lambda p=pid, r=row: self._kill_proc(p, r),
        ).pack(side="right", padx=10, pady=7)

    def _kill_proc(self, pid: int, row=None):
        try:
            proc = psutil.Process(pid)
            label = proc.name()
        except Exception:
            label = f"PID {pid}"
        if not messagebox.askyesno(
            "Stop background app",
            f"Stop {label}?\n\nUnsaved work in this application could be lost.",
        ):
            return
        try:
            psutil.Process(pid).terminate()
        except Exception:
            pass
        if row and row.winfo_exists():
            row.destroy()

    def _stop_all_bloat(self):
        candidates = []
        for p in psutil.process_iter(["pid", "name"]):
            try:
                if p.info["name"].lower() in KNOWN_BLOAT:
                    candidates.append(p)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        if not candidates:
            self._toast("No optional background apps are running")
            return
        if not messagebox.askyesno(
            "Stop optional background apps",
            f"Stop {len(candidates)} detected background process(es)?\n\n"
            "Browsers, chat apps, launchers, and cloud sync may contain unsaved work.",
        ):
            return
        killed = 0
        for p in candidates:
            try:
                p.terminate()
                killed += 1
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        self._toast(f"Stopped {killed} background process(es)")
        self.after(900, self._refresh_cleanup)

    # ── GPU Boost ─────────────────────────────────────────────────────────────
    def _build_gpuboost(self):
        page = ctk.CTkScrollableFrame(self.content, corner_radius=0,
                                      fg_color=BG,
                                      scrollbar_button_color=BORDER,
                                      scrollbar_button_hover_color=ACCENT)
        self._pages["gpuboost"] = page

        self._page_title(page, "GPU Boost")
        ctk.CTkLabel(
            page,
            text="Apply Windows optimizations to maximize GPU and CPU performance for gaming.",
            text_color=MUTED, font=ctk.CTkFont(size=12), wraplength=680,
        ).pack(anchor="w", pady=(0, 14))

        # GPU info card
        self._gpu_info_frame = self._section_block(page, "🖥️", "Detected GPU", mt=0)
        self._refresh_gpu_card()

        # Admin notice
        if not is_admin():
            warn = ctk.CTkFrame(page, fg_color="#fffbeb", corner_radius=10,
                                border_width=1, border_color="#fcd34d")
            warn.pack(fill="x", pady=(10, 0))
            ctk.CTkLabel(
                warn,
                text="⚠️  Settings marked (*) need Administrator rights. "
                     "Right-click the Desktop shortcut → 'Run as administrator'.",
                text_color=WARNING, font=ctk.CTkFont(size=12),
                wraplength=640, justify="left",
            ).pack(padx=14, pady=10, anchor="w")

        # Boost toggles
        boosts_card = self._section_block(page, "⚡", "Optimizations", mt=10)

        boosts = [
            ("power_plan",
             "High Performance Power Plan",
             "Prevents CPU/GPU from downclocking — most important setting",
             False),
            ("game_bar",
             "Disable Xbox Game Bar",
             "Removes overlay overhead (~50 MB RAM freed)",
             False),
            ("game_dvr",
             "Disable Background Game Recording",
             "Stops DVR eating GPU encode cycles in the background",
             False),
            ("fso",
             "Disable Fullscreen Optimizations",
             "Fixes stutters / FPS drops in many DX9 and DX11 titles",
             False),
            ("fg_priority",
             "Foreground App CPU Priority Boost  *",
             "Gives your active game maximum CPU scheduling share",
             True),
            ("hags",
             "Hardware Accelerated GPU Scheduling (HAGS)  *",
             "Reduces GPU latency by bypassing CPU scheduler — restart required",
             True),
        ]

        for key, title, desc, needs_admin in boosts:
            active = boost_read(key)
            self._add_boost_row(boosts_card, key, title, desc, needs_admin, active)

        ctk.CTkFrame(boosts_card, height=8, fg_color="transparent").pack()

        # NVIDIA live stats
        nv = get_nvidia_live()
        if nv:
            nv_card = self._section_block(page, "🟢", "NVIDIA Live", mt=10)
            self._nv_frame = ctk.CTkFrame(nv_card, fg_color="transparent")
            self._nv_frame.pack(fill="x", padx=16, pady=(0, 14))
            self._update_nv_stats(nv)

        # Apply All button
        ctk.CTkButton(
            page,
            text="⚡  Apply All Optimizations",
            font=ctk.CTkFont(size=15, weight="bold"),
            height=54, corner_radius=12,
            fg_color=SUCCESS, hover_color="#16a34a",
            text_color="#000",
            command=self._apply_all_boosts,
        ).pack(fill="x", pady=(14, 4))
        ctk.CTkButton(
            page,
            text="↶  Restore Windows Defaults",
            font=ctk.CTkFont(size=14, weight="bold"),
            height=46, corner_radius=12,
            fg_color=CARD, hover_color=CARD2,
            text_color=TEXT, border_width=1, border_color=BORDER,
            command=self._restore_all_boosts,
        ).pack(fill="x", pady=(4, 4))
        ctk.CTkLabel(page, text="Settings that require a restart take effect on next boot.",
                     text_color=MUTED,
                     font=ctk.CTkFont(size=11)).pack(anchor="w")

    def _refresh_gpu_card(self):
        # Remove any previously added dynamic children (after the header divider)
        children = self._gpu_info_frame.winfo_children()
        # _section_block creates: hdr frame + divider frame — keep those, clear rest
        for w in children[2:]:
            w.destroy()

        gpus = get_gpu_info()
        if gpus:
            for g in gpus:
                row = ctk.CTkFrame(self._gpu_info_frame, fg_color="transparent")
                row.pack(fill="x", padx=16, pady=(0, 4))
                ctk.CTkLabel(row, text=g["name"],
                             font=ctk.CTkFont(size=16, weight="bold"),
                             text_color=TEXT).pack(side="left")
                vram_text = (f"  {g['vram_mb']} MB VRAM" if g["vram_mb"] > 0 else "")
                ctk.CTkLabel(row, text=vram_text,
                             text_color=MUTED,
                             font=ctk.CTkFont(size=13)).pack(side="left")
            ctk.CTkLabel(
                self._gpu_info_frame,
                text=f"Driver: {gpus[0]['driver']}",
                text_color=MUTED, font=ctk.CTkFont(size=11),
            ).pack(anchor="w", padx=16, pady=(0, 14))
        else:
            ctk.CTkLabel(self._gpu_info_frame,
                         text="No discrete GPU detected.",
                         text_color=MUTED,
                         font=ctk.CTkFont(size=13)).pack(padx=16, pady=(0, 14))

    def _add_boost_row(self, parent, key, title, desc, needs_admin, active):
        row = ctk.CTkFrame(parent, fg_color=CARD2, corner_radius=10,
                           border_width=1, border_color=BORDER)
        row.pack(fill="x", padx=16, pady=3)

        info = ctk.CTkFrame(row, fg_color="transparent")
        info.pack(side="left", fill="both", expand=True, padx=16, pady=12)
        ctk.CTkLabel(info, text=title,
                     font=ctk.CTkFont(size=13, weight="bold"),
                     text_color=TEXT, anchor="w").pack(anchor="w")
        ctk.CTkLabel(info, text=desc,
                     font=ctk.CTkFont(size=12),
                     text_color=MUTED, anchor="w").pack(anchor="w")

        blocked = needs_admin and not is_admin()
        sw = ctk.CTkSwitch(
            row,
            text="",
            width=52, height=26,
            progress_color=ACCENT,
            button_color=TEXT,
            button_hover_color=ACCENT,
            fg_color=BORDER,
            state="disabled" if blocked else "normal",
            command=lambda k=key: self._toggle_boost(k),
        )
        if active:
            sw.select()
        else:
            sw.deselect()
        sw.pack(side="right", padx=16, pady=14)
        self._boost_switches[key] = sw

    def _toggle_boost(self, key: str):
        sw = self._boost_switches.get(key)
        new_state = bool(sw.get()) if sw else (not boost_read(key))
        ok = boost_apply(key, new_state)
        if ok:
            suffix = "  (restart to take effect)" if key == "hags" else ""
            self._toast(f"{'Enabled' if new_state else 'Disabled'}: "
                        f"{key.replace('_', ' ').title()}{suffix}")
        else:
            if sw:
                sw.deselect() if new_state else sw.select()
            self._toast("Failed — try running as Administrator")

    def _apply_all_boosts(self):
        applied = 0
        for key in ("power_plan", "game_bar", "game_dvr", "fso"):
            if boost_apply(key, True):
                applied += 1
                sw = self._boost_switches.get(key)
                if sw:
                    sw.select()
        if is_admin():
            for key in ("fg_priority", "hags"):
                if boost_apply(key, True):
                    applied += 1
                    sw = self._boost_switches.get(key)
                    if sw:
                        sw.select()
        self._toast(f"Applied {applied} optimizations — ready to game!")

    def _restore_all_boosts(self):
        if not messagebox.askyesno(
            "Restore defaults",
            "Restore the Windows settings managed by Game Optimizer?\n\n"
            "This does not change unrelated Windows or driver settings.",
        ):
            return
        restored = 0
        for key in ("power_plan", "game_bar", "game_dvr", "fso"):
            if boost_apply(key, False):
                restored += 1
                sw = self._boost_switches.get(key)
                if sw:
                    sw.deselect()
        if is_admin():
            for key in ("fg_priority", "hags"):
                if boost_apply(key, False):
                    restored += 1
                    sw = self._boost_switches.get(key)
                    if sw:
                        sw.deselect()
        self._toast(f"Restored {restored} managed setting(s)")

    def _update_nv_stats(self, nv: dict):
        for w in self._nv_frame.winfo_children():
            w.destroy()
        stats = [
            ("GPU Temp",    f"{nv['temp']:.0f} °C",    nv["temp"] / 100),
            ("GPU Usage",   f"{nv['gpu_util']:.0f}%",  nv["gpu_util"] / 100),
            ("VRAM Used",
             f"{nv['mem_used']:.0f} / {nv['mem_total']:.0f} MB",
             nv["mem_used"] / max(nv["mem_total"], 1)),
        ]
        if nv.get("power"):
            stats.append(("Power Draw", f"{nv['power']:.0f} W", 0))

        grid = ctk.CTkFrame(self._nv_frame, fg_color="transparent")
        grid.pack(fill="x", pady=4)
        for i, (label, val, frac) in enumerate(stats):
            col = ctk.CTkFrame(grid, fg_color=CARD2, corner_radius=10)
            col.grid(row=0, column=i, padx=4, pady=4, sticky="ew")
            grid.columnconfigure(i, weight=1)
            ctk.CTkLabel(col, text=label, text_color=MUTED,
                         font=ctk.CTkFont(size=11)).pack(anchor="w", padx=12, pady=(10, 0))
            ctk.CTkLabel(col, text=val, text_color=TEXT,
                         font=ctk.CTkFont(size=18, weight="bold")).pack(
                anchor="w", padx=12, pady=(2, 0))
            if 0 < frac <= 1:
                pb = ctk.CTkProgressBar(col, height=4, corner_radius=2,
                                        fg_color=BORDER)
                pb.set(frac)
                pb.configure(progress_color=usage_color(frac * 100))
                pb.pack(fill="x", padx=12, pady=(4, 10))

    def _toast(self, msg: str):
        t = ctk.CTkToplevel(self)
        t.overrideredirect(True)
        t.attributes("-topmost", True)
        self.update_idletasks()
        x = self.winfo_x() + self.winfo_width() - 340
        y = self.winfo_y() + self.winfo_height() - 90
        t.geometry(f"320x60+{x}+{y}")
        f = ctk.CTkFrame(t, fg_color=CARD, corner_radius=12,
                         border_width=1, border_color=ACCENT)
        f.pack(fill="both", expand=True, padx=2, pady=2)
        ctk.CTkLabel(f, text=msg, font=ctk.CTkFont(size=13),
                     text_color=TEXT, wraplength=300).pack(expand=True, padx=12)
        self.after(3200, t.destroy)

    # ── Background monitor thread ──────────────────────────────────────────────
    def _start_monitor(self):
        self._prev_net = psutil.net_io_counters()
        t = threading.Thread(target=self._monitor_loop, daemon=True)
        t.start()

    def _monitor_loop(self):
        while self._monitoring:
            try:
                cpu   = psutil.cpu_percent(interval=1)
                ram   = psutil.virtual_memory()
                net   = psutil.net_io_counters()
                up_kb = (net.bytes_sent  - self._prev_net.bytes_sent)  / 1024
                dn_kb = (net.bytes_recv  - self._prev_net.bytes_recv) / 1024
                self._prev_net = net
                procs = len(psutil.pids())
                temps = get_temperatures()

                disks = []
                for part in psutil.disk_partitions(all=False):
                    try:
                        u = psutil.disk_usage(part.mountpoint)
                        disks.append({
                            "label":   part.mountpoint or part.device,
                            "pct":     u.percent,
                            "used_gb": u.used  / 1024 ** 3,
                            "tot_gb":  u.total / 1024 ** 3,
                        })
                    except Exception:
                        continue

                self.after(0, self._push_dashboard,
                           cpu, ram, up_kb, dn_kb, procs, temps, disks)
            except Exception:
                pass
            time.sleep(2)

    def _push_dashboard(self, cpu, ram, up_kb, dn_kb, procs, temps, disks):
        try:
            # CPU
            self._cpu["value"].configure(text=f"{cpu:.1f}%")
            self._cpu["bar"].set(cpu / 100)
            self._cpu["bar"].configure(progress_color=usage_color(cpu))

            # RAM
            rp = ram.percent
            ru = ram.used  / 1024 ** 3
            rt = ram.total / 1024 ** 3
            self._ram["value"].configure(text=f"{rp:.1f}%  ({ru:.1f}/{rt:.1f} GB)")
            self._ram["bar"].set(rp / 100)
            self._ram["bar"].configure(progress_color=usage_color(rp))

            # Processes
            self._proc["value"].configure(text=str(procs))
            self._proc["bar"].set(min(procs / 400, 1.0))

            # Network
            self._net["value"].configure(
                text=f"↑ {up_kb:.0f}  ↓ {dn_kb:.0f} KB/s")
            self._net["bar"].set(0)

            # Temperatures
            for w in self._temp_rows.winfo_children():
                w.destroy()
            if temps:
                for sensor, t in list(temps.items())[:8]:
                    row = ctk.CTkFrame(self._temp_rows, fg_color="transparent")
                    row.pack(fill="x", pady=3)
                    ctk.CTkLabel(row, text=sensor[:30], width=190,
                                 anchor="w").pack(side="left")
                    pb = ctk.CTkProgressBar(row, width=160, height=5)
                    pb.set(min(t / 110, 1.0))
                    pb.configure(progress_color=temp_color(t))
                    pb.pack(side="left", padx=10)
                    ctk.CTkLabel(row, text=f"{t:.1f} °C",
                                 text_color=temp_color(t),
                                 font=ctk.CTkFont(size=12)).pack(side="left")
            else:
                ctk.CTkLabel(
                    self._temp_rows,
                    text=(
                        "No temperature sensors detected.\n"
                        "Fix: download LibreHardwareMonitor, run it once,\n"
                        "then restart Game Optimizer (no admin needed)."
                    ),
                    text_color=MUTED, font=ctk.CTkFont(size=12),
                    justify="left",
                ).pack(pady=10, anchor="w")

            # Disks
            for w in self._disk_rows.winfo_children():
                w.destroy()
            for d in disks[:5]:
                row = ctk.CTkFrame(self._disk_rows, fg_color="transparent")
                row.pack(fill="x", pady=3)
                ctk.CTkLabel(row, text=d["label"][:14], width=60,
                             anchor="w").pack(side="left")
                pb = ctk.CTkProgressBar(row, width=200, height=5)
                pb.set(d["pct"] / 100)
                pb.configure(progress_color=usage_color(d["pct"]))
                pb.pack(side="left", padx=10)
                ctk.CTkLabel(
                    row,
                    text=f"{d['used_gb']:.1f} / {d['tot_gb']:.1f} GB  ({d['pct']:.0f}%)",
                    text_color=MUTED, font=ctk.CTkFont(size=12),
                ).pack(side="left")

            self._ts.configure(
                text=f"Updated  {datetime.now().strftime('%H:%M:%S')}")
        except Exception:
            pass

    # ── Cleanup ───────────────────────────────────────────────────────────────
    def _on_close(self):
        for pid in self.suspended.values():
            resume_process(pid)
        self._monitoring = False
        self.destroy()


# ── Entry point ───────────────────────────────────────────────────────────────
if __name__ == "__main__":
    app = GameOptimizer()
    app.mainloop()
