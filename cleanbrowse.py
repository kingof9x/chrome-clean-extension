#!/usr/bin/env python3
"""
cleanbrowse -- ephemeral, hardened Chromium sessions that keep your trusted extensions.

Model
-----
A "template" profile holds your trusted extensions and your hardened settings.
Each `run`:
  1. copies that template into a throwaway profile directory,
  2. scrubs any website/user data (cookies, history, logins, site storage) from
     the copy so the session starts clean,
  3. launches the browser against the throwaway profile,
  4. destroys the throwaway profile when the browser closes.

Extensions and their settings survive between sessions; browsing data never does.
This is the "wipe everything but the extensions" behaviour, done at the right layer.

Set the template up once with `setup`, then use `run` for daily browsing.

Supports Google Chrome and ungoogled-chromium on Windows, macOS and Linux.
Requires Python 3.8+. No third-party packages.

Usage
-----
  python cleanbrowse.py setup [--variant chrome]      # configure the golden template
  python cleanbrowse.py run   [--variant chrome] [--] [extra browser args/URLs]
  python cleanbrowse.py list                          # show configured variants
  python cleanbrowse.py run --variant chrome --keep   # don't delete the temp profile (debug)
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

APP_NAME = "cleanbrowse"


def _app_dir() -> Path:
    """Folder that holds config.json and templates/.

    From source this is the script's folder. A PyInstaller --onefile binary runs
    from a throwaway extraction folder that is deleted on exit, so using
    __file__ there would lose every template. Frozen builds instead use the
    folder next to the binary if config.json or templates/ is already there
    (portable use), otherwise a per-user data folder.
    """
    if not getattr(sys, "frozen", False):
        return Path(__file__).resolve().parent
    exe_dir = Path(sys.executable).resolve().parent
    if (exe_dir / "config.json").exists() or (exe_dir / "templates").is_dir():
        return exe_dir
    if sys.platform.startswith("win"):
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "cleanbrowse"


def _self_cmd() -> str:
    """How the user invokes this program, for hints printed to the terminal."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).name
    return f"python {Path(__file__).name}"


SCRIPT_DIR = _app_dir()
CONFIG_PATH = SCRIPT_DIR / "config.json"
DEFAULT_TEMPLATES_DIR = SCRIPT_DIR / "templates"

# Subdirectories/files the browser regenerates on its own -- never worth copying.
# Matched by basename anywhere in the profile tree.
COPY_IGNORE = {
    "Cache", "Code Cache", "GPUCache", "ShaderCache", "GrShaderCache",
    "DawnCache", "DawnGraphiteCache", "DawnWebGPUCache", "GraphiteDawnCache",
    "Crashpad", "Crash Reports", "component_crx_cache", "extensions_crx_cache",
    "Safe Browsing", "optimization_guide_model_store", "Service Worker",
    "SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile",
}

# Website/user data scrubbed from the WORKING COPY after copying, so a session
# starts clean even if the template picked something up. Paths are relative to
# the profile root; "Default" is the standard profile directory. Extension data
# lives in Default/Local Extension Settings, Sync Extension Settings, Extension
# State/Rules, etc. -- none of which appear here, so extensions are preserved.
SCRUB_PATHS = [
    "Default/Cookies", "Default/Cookies-journal",
    "Default/History", "Default/History-journal", "Default/History Provider Cache",
    "Default/Visited Links",
    "Default/Top Sites", "Default/Top Sites-journal",
    "Default/Login Data", "Default/Login Data-journal",
    "Default/Login Data For Account", "Default/Login Data For Account-journal",
    "Default/Web Data", "Default/Web Data-journal",
    "Default/Shortcuts", "Default/Shortcuts-journal",
    "Default/Favicons", "Default/Favicons-journal",
    "Default/Network",
    "Default/Sessions", "Default/Session Storage",
    "Default/Local Storage", "Default/IndexedDB", "Default/File System",
    "Default/blob_storage", "Default/WebStorage",
    "Default/AutofillStrikeDatabase",
    "Default/Download Service",
    "Default/data_reduction_proxy_leveldb",
    # Newer Chrome layouts and other per-site stores found by testing a real
    # profile (Chrome 159): without these, localStorage, open tabs and visited
    # sites from the template leaked into every session.
    "Default/LocalStorage", "Default/SessionStorage", "Default/Sessions_Encrypted",
    "Default/annotated_page_contents_db",
    "Default/Account Web Data", "Default/DIPS", "Default/Media History",
    "Default/MediaDeviceSalts", "Default/Network Action Predictor",
    "Default/Network Persistent State", "Default/Reporting and NEL",
    "Default/Trust Tokens", "Default/Shared Dictionary", "Default/SharedStorage",
    "Default/Site Characteristics Database", "Default/Platform Notifications",
    "Default/BudgetDatabase", "Default/Conversions", "Default/PrivateAggregation",
    "Default/heavy_ad_intervention_opt_out.db",
    "segmentation_platform",  # profile-root UKM store with visited URLs
]

# SQLite side files removed together with each SCRUB_PATHS entry.
SCRUB_SUFFIXES = ("", "-journal", "-wal", "-shm")

# Per-site *usage history* kept in Default/Preferences (which is copied so the
# template's settings survive). Site permissions you chose on purpose (e.g.
# "block notifications for X") are left alone; these only record which sites
# were visited or engaged with.
PREF_HISTORY_SETTINGS = [
    "site_engagement", "media_engagement", "app_banner", "client_hints",
    "formfill_metadata", "important_site_info", "cookie_controls_metadata",
    "ssl_cert_decisions", "storage_access", "top_level_storage_access",
    "notification_interactions", "permission_autoblocking_data",
    "permission_autorevocation_data", "safe_browsing_url_check_data",
    "password_protection", "intent_picker_auto_display",
]

# Marker files inside a working directory (outside the browser profile).
PID_FILE = "cleanbrowse.pid"
KEEP_FILE = "cleanbrowse.keep"

# Compatibility-safe flags applied every run. Deliberately minimal: nothing here
# breaks streaming DRM, bank fraud checks, or federated (Google) sign-in. Heavier
# hardening lives in the template's own settings (set during `setup`) or in an
# optional managed policy -- see policies/ and the README.
BASE_FLAGS = [
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-sync",
]

DEFAULT_CONFIG = {
    "default_variant": "chrome",
    "variants": {
        "chrome": {"browser": "chrome", "executable": None, "template": None, "flags": []},
        "ungoogled": {"browser": "ungoogled", "executable": None, "template": None, "flags": []},
    },
}


# --------------------------------------------------------------------------- #
# Browser executable auto-detection
# --------------------------------------------------------------------------- #

def _candidates(browser: str):
    """Return likely executable paths for (browser, current OS), best first."""
    plat = sys.platform
    env = os.environ
    if browser == "chrome":
        if plat.startswith("win"):
            roots = [env.get("ProgramFiles", r"C:\Program Files"),
                     env.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                     env.get("LocalAppData", "")]
            return [str(Path(r) / "Google" / "Chrome" / "Application" / "chrome.exe")
                    for r in roots if r]
        if plat == "darwin":
            return ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                    str(Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome")]
        return [shutil.which("google-chrome-stable"), shutil.which("google-chrome"),
                "/opt/google/chrome/chrome"]
    # ungoogled-chromium -- paths vary a lot by packager; auto-detect is best-effort.
    if plat.startswith("win"):
        roots = [env.get("ProgramFiles", r"C:\Program Files"),
                 env.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                 env.get("LocalAppData", "")]
        out = []
        for r in roots:
            if not r:
                continue
            out.append(str(Path(r) / "Chromium" / "Application" / "chrome.exe"))
            out.append(str(Path(r) / "ungoogled-chromium" / "chrome.exe"))
        return out
    if plat == "darwin":
        return ["/Applications/Chromium.app/Contents/MacOS/Chromium",
                "/Applications/Ungoogled Chromium.app/Contents/MacOS/Chromium"]
    return [shutil.which("ungoogled-chromium"), shutil.which("chromium"),
            shutil.which("chromium-browser"), "/usr/lib/chromium/chromium"]


def resolve_executable(variant_cfg: dict, name: str) -> str:
    explicit = variant_cfg.get("executable")
    if explicit:
        if not Path(explicit).exists():
            die(f"Configured executable for '{name}' does not exist:\n  {explicit}")
        return explicit
    for cand in _candidates(variant_cfg["browser"]):
        if cand and Path(cand).exists():
            return cand
    die(f"Could not auto-detect the browser for variant '{name}'.\n"
        f"Set its \"executable\" path in {CONFIG_PATH.name} "
        f"(copy config.example.json to config.json).")


# --------------------------------------------------------------------------- #
# Config / templates
# --------------------------------------------------------------------------- #

def load_config() -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))  # deep copy
    if CONFIG_PATH.exists():
        try:
            user = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            die(f"{CONFIG_PATH.name} is not valid JSON: {e}")
        cfg["default_variant"] = user.get("default_variant", cfg["default_variant"])
        for vname, vcfg in user.get("variants", {}).items():
            base = cfg["variants"].get(vname, {"browser": vcfg.get("browser", "chrome"),
                                               "executable": None, "template": None, "flags": []})
            base.update({k: v for k, v in vcfg.items() if v is not None or k == "executable"})
            cfg["variants"][vname] = base
    return cfg


def template_dir(variant_cfg: dict, name: str) -> Path:
    t = variant_cfg.get("template")
    return Path(t).expanduser() if t else (DEFAULT_TEMPLATES_DIR / name)


def pick_variant(cfg: dict, requested):
    name = requested or cfg["default_variant"]
    if name not in cfg["variants"]:
        die(f"Unknown variant '{name}'. Known: {', '.join(cfg['variants'])}")
    return name, cfg["variants"][name]


# --------------------------------------------------------------------------- #
# Profile copy + scrub
# --------------------------------------------------------------------------- #

def _ignore(_dir, names):
    return [n for n in names if n in COPY_IGNORE]


def _scrub_preferences(prefs: Path) -> None:
    try:
        data = json.loads(prefs.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    exc = data.get("profile", {}).get("content_settings", {}).get("exceptions")
    if not isinstance(exc, dict):
        return
    changed = False
    for key in PREF_HISTORY_SETTINGS:
        if exc.get(key):
            exc[key] = {}
            changed = True
    if changed:
        prefs.write_text(json.dumps(data), encoding="utf-8")


def build_working_profile(template: Path) -> Path:
    work = Path(tempfile.mkdtemp(prefix=f"{APP_NAME}-"))
    _write_pids(work, os.getpid())
    profile = work / "profile"
    shutil.copytree(template, profile, ignore=_ignore, symlinks=True)
    for rel in SCRUB_PATHS:
        for suffix in SCRUB_SUFFIXES:
            p = profile / (rel + suffix)
            if p.is_dir() and not p.is_symlink():
                shutil.rmtree(p, ignore_errors=True)
            elif p.exists() or p.is_symlink():
                try:
                    p.unlink()
                except OSError:
                    pass
    _scrub_preferences(profile / "Default" / "Preferences")
    return work  # caller launches against work/"profile", deletes work on exit


# --------------------------------------------------------------------------- #
# Leftover sessions (crash / force-quit / closed terminal)
# --------------------------------------------------------------------------- #

def _write_pids(work: Path, *pids) -> None:
    try:
        (work / PID_FILE).write_text(" ".join(str(p) for p in pids if p), encoding="utf-8")
    except OSError:
        pass


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform.startswith("win"):
        import ctypes
        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return k32.GetLastError() == 5  # access denied => it exists
        try:
            code = ctypes.c_ulong()
            k32.GetExitCodeProcess(handle, ctypes.byref(code))
            return code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _in_use(work: Path) -> bool:
    """True if a launcher or browser may still be using this working directory."""
    try:
        pids = [int(x) for x in (work / PID_FILE).read_text(encoding="utf-8").split()]
    except (OSError, ValueError):
        pids = None
    if pids is None:
        # No pid file: made by an older version. Only treat it as abandoned once
        # it is clearly old.
        try:
            return time.time() - work.stat().st_mtime < 12 * 3600
        except OSError:
            return True
    if any(_pid_alive(p) for p in pids):
        return True
    # Browser still running on its own (launcher was killed)? Chrome's lock says.
    lock = work / "profile" / "SingletonLock"
    if lock.is_symlink():  # macOS/Linux: points at "<hostname>-<pid>"
        try:
            if _pid_alive(int(os.readlink(lock).rsplit("-", 1)[1])):
                return True
        except (OSError, ValueError, IndexError):
            return True
    win_lock = work / "profile" / "lockfile"
    if win_lock.exists():  # Windows: held open while the browser runs
        try:
            win_lock.unlink()
        except OSError:
            return True
    return False


def _remove(work: Path, tries: int = 5) -> bool:
    """Delete a working directory, retrying while browser helpers exit."""
    for i in range(tries):
        shutil.rmtree(work, ignore_errors=True)
        if not work.exists():
            return True
        time.sleep(1)
    return False


def sweep_leftovers() -> None:
    """Delete working profiles left behind by sessions that never cleaned up."""
    for work in Path(tempfile.gettempdir()).glob(f"{APP_NAME}-*"):
        if not work.is_dir() or (work / KEEP_FILE).exists() or _in_use(work):
            continue
        if _remove(work, tries=1):
            print(f"[{APP_NAME}] removed a leftover session from an earlier crash: {work}")


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #

class _Stop(Exception):
    """Raised by the SIGTERM/SIGHUP handler so the session is still cleaned up."""


def _raise_stop(_signum, _frame):
    raise _Stop()


def cmd_run(cfg, args):
    name, vcfg = pick_variant(cfg, args.variant)
    exe = resolve_executable(vcfg, name)
    template = template_dir(vcfg, name)
    if not (template / "Default").exists() and not any(template.glob("*")):
        die(f"No template for '{name}' yet at:\n  {template}\n"
            f"Run:  {_self_cmd()} setup --variant {name}")

    sweep_leftovers()
    work = build_working_profile(template)
    profile = work / "profile"
    # argparse keeps the "--" separator; passed on, Chrome would treat every
    # flag after it as a URL to open.
    extra = args.extra[1:] if args.extra[:1] == ["--"] else args.extra
    cmd = [exe, f"--user-data-dir={profile}", *BASE_FLAGS, *vcfg.get("flags", []), *extra]
    print(f"[{APP_NAME}] {name}: launching clean session (extensions kept, browsing data wiped on exit)")

    import signal
    for sig in ("SIGTERM", "SIGHUP"):  # killed, or terminal window closed
        if hasattr(signal, sig):
            signal.signal(getattr(signal, sig), _raise_stop)

    proc = None
    try:
        proc = subprocess.Popen(cmd)
        _write_pids(work, os.getpid(), proc.pid)
        proc.wait()
    except (KeyboardInterrupt, _Stop):
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=10)
            except Exception:
                proc.kill()
    except OSError as e:
        print(f"[{APP_NAME}] error: could not start the browser: {e}", file=sys.stderr)
    finally:
        if args.keep:
            (work / KEEP_FILE).touch()
            print(f"[{APP_NAME}] --keep set; working profile left at: {work}")
        elif _remove(work):
            print(f"[{APP_NAME}] session destroyed.")
        else:
            print(f"[{APP_NAME}] warning: could not fully delete {work}; "
                  f"it will be removed on the next run.", file=sys.stderr)


def cmd_setup(cfg, args):
    name, vcfg = pick_variant(cfg, args.variant)
    exe = resolve_executable(vcfg, name)
    template = template_dir(vcfg, name)
    template.mkdir(parents=True, exist_ok=True)
    print(f"[{APP_NAME}] SETUP MODE for '{name}'. This window edits your PERSISTENT template:")
    print(f"    {template}")
    print("    - Install only the extensions you trust.")
    print("    - Set your hardened preferences (Settings > Privacy: DNS-over-HTTPS on,")
    print("      metrics/telemetry off, browser sign-in/sync off, Safe Browsing = Standard).")
    print("    - Do NOT sign into personal accounts here; that belongs in `run` sessions.")
    print("    Close the browser when done to freeze the template.\n")
    cmd = [exe, f"--user-data-dir={template}", "--no-first-run", "--no-default-browser-check",
           *vcfg.get("flags", [])]
    subprocess.Popen(cmd).wait()
    print(f"[{APP_NAME}] template frozen. Use:  {_self_cmd()} run --variant {name}")


def cmd_list(cfg, _args):
    print(f"config folder: {SCRIPT_DIR}")
    print(f"default variant: {cfg['default_variant']}\n")
    for name, vcfg in cfg["variants"].items():
        exe = vcfg.get("executable") or "(auto-detect)"
        tmpl = template_dir(vcfg, name)
        ready = "ready" if tmpl.exists() and any(tmpl.glob("*")) else "no template yet"
        print(f"  {name}: browser={vcfg['browser']}  template={tmpl} [{ready}]")
        print(f"         executable={exe}")


# --------------------------------------------------------------------------- #

def die(msg: str):
    print(f"[{APP_NAME}] error: {msg}", file=sys.stderr)
    sys.exit(1)


def main():
    p = argparse.ArgumentParser(prog=APP_NAME, description="Ephemeral hardened Chromium with persistent trusted extensions.")
    sub = p.add_subparsers(dest="command", required=True)

    pr = sub.add_parser("run", help="launch a clean ephemeral session")
    pr.add_argument("--variant", help="which configured variant to run")
    pr.add_argument("--keep", action="store_true", help="keep the temp profile after exit (debug)")
    pr.add_argument("extra", nargs=argparse.REMAINDER, help="extra args/URLs passed to the browser")

    ps = sub.add_parser("setup", help="edit the persistent template (install extensions, set prefs)")
    ps.add_argument("--variant", help="which configured variant to set up")

    sub.add_parser("list", help="show configured variants and template status")

    args = p.parse_args()
    cfg = load_config()
    {"run": cmd_run, "setup": cmd_setup, "list": cmd_list}[args.command](cfg, args)


if __name__ == "__main__":
    main()
