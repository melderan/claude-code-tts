#!/usr/bin/env python3
"""
install.py - Install/Uninstall Claude Code TTS

Supports:
    - macOS (via Homebrew)
    - Linux (via apt/dnf)
    - WSL 2 on Windows (via apt, audio through WSLg)

Usage:
    claude-tts-install             Install TTS
    claude-tts-install --dry-run   Show what would be done
    claude-tts-install --uninstall Remove TTS
    claude-tts-install --help      Show help
"""

import argparse
import hashlib
import json
import os
import platform
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

# Version of this installer/package
from claude_code_tts import __version__
from claude_code_tts.daemon_service import is_packaged, service_template
from claude_code_tts.piper_pins import PIPER_BASE, PIPER_SHA256
from claude_code_tts.trust import file_sha256

# --- Platform Detection ---

def detect_platform() -> str:
    """Detect the current platform: macos, linux, or wsl."""
    system = platform.system()
    if system == "Darwin":
        return "macos"
    elif system == "Linux":
        # Check for WSL
        try:
            with open("/proc/version") as f:
                if "microsoft" in f.read().lower():
                    return "wsl"
        except (FileNotFoundError, PermissionError):
            pass
        return "linux"
    else:
        return "unsupported"


def detect_package_manager() -> str | None:
    """Detect available package manager."""
    if shutil.which("brew"):
        return "brew"
    elif shutil.which("apt"):
        return "apt"
    elif shutil.which("dnf"):
        return "dnf"
    elif shutil.which("pacman"):
        return "pacman"
    return None


PLATFORM = detect_platform()
PKG_MANAGER = detect_package_manager()

# --- Configuration ---

HOME = Path.home()
CLAUDE_DIR = HOME / ".claude"
HOOKS_DIR = CLAUDE_DIR / "hooks"
COMMANDS_DIR = CLAUDE_DIR / "commands"
VOICES_DIR = HOME / ".local" / "share" / "piper-voices"
SETTINGS_FILE = CLAUDE_DIR / "settings.json"

VOICE_MODEL = "en_US-hfc_male-medium"
VOICE_URL = f"{PIPER_BASE}/en/en_US/hfc_male/medium/{VOICE_MODEL}.onnx"
VOICE_JSON_URL = f"{PIPER_BASE}/en/en_US/hfc_male/medium/{VOICE_MODEL}.onnx.json"
VOICE_FILE = VOICES_DIR / f"{VOICE_MODEL}.onnx"
VOICE_JSON = VOICES_DIR / f"{VOICE_MODEL}.onnx.json"

# Backup directory
BACKUP_DIR = HOME / ".claude-tts-backups"

# Get repo directory - handles both package install and direct script execution
SCRIPT_DIR = Path(__file__).parent.resolve()

def _find_repo_dir() -> Path:
    """Find the repository root directory containing hooks/ and commands/."""
    # Check common locations
    candidates = [
        SCRIPT_DIR,                 # installed wheel ships hooks/ and commands/ in the package
        SCRIPT_DIR.parent,          # scripts/install.py -> repo
        SCRIPT_DIR.parent.parent,   # src/claude_code_tts/install.py -> repo
        SCRIPT_DIR.parent.parent.parent,  # deeper package structures
        Path.cwd(),                  # Current working directory
    ]

    for candidate in candidates:
        if (candidate / "hooks").is_dir() and (candidate / "commands").is_dir():
            return candidate

    # Fallback: assume parent of script dir
    return SCRIPT_DIR.parent

REPO_DIR = _find_repo_dir()

TTS_CONFIG_DIR = HOME / ".claude-tts"
TTS_CONFIG_FILE = TTS_CONFIG_DIR / "config.json"
TTS_SESSIONS_DIR = TTS_CONFIG_DIR / "sessions.d"

# Single source of truth for all installable files.
# Adding a new file = one edit to this dict.
# NOTE: As of v7.0.0, scripts are no longer deployed to ~/.claude-tts/.
# All functionality is in the `claude-tts` CLI binary (via uv tool install).
MANIFEST: dict[str, list[str]] = {
    "hooks": ["speak-response.sh", "speak-intermediate.sh", "play-sound.sh", "voice-context.sh", "prompt-submitted.sh"],
    "commands": ["tts-mute.md", "tts-unmute.md", "tts-speed.md", "tts-sounds.md", "tts-mode.md", "tts-persona.md", "tts-personas.md", "tts-voices.md", "tts-status.md", "tts-config.md", "tts-cleanup.md", "tts-random.md", "tts-test.md", "tts-discover.md", "tts-intermediate.md", "tts-release.md", "tts-focus.md", "tts-kraken.md", "tts-name.md", "tts-verify.md"],
}

# Legacy bash scripts that were replaced by the Python CLI in v7.0.0.
# Cleaned up from ~/.claude-tts/ during --upgrade.
LEGACY_SCRIPTS = [
    "tts-daemon.py", "tts-mode.sh", "tts-mute.sh", "tts-unmute.sh",
    "tts-status.sh", "tts-speed.sh", "tts-persona.sh", "tts-cleanup.sh",
    "tts-random.sh", "tts-test.sh", "tts-speak.sh", "tts-audition.sh",
    "tts-discover.sh", "tts-lib.sh", "tts-filter.py",
    "tts-sounds.sh", "tts-intermediate.sh",
]

# Compatibility shims: legacy script names that external tools (hotkeys,
# Shortcuts.app, Alfred, etc.) may still reference. Instead of deleting
# these, we deploy a forwarding shim that calls the new CLI and logs a
# deprecation notice to stderr. Shims stay until the next major version.
# Format: {"old_script_name": "claude-tts subcommand"}
COMPAT_SHIMS: dict[str, str] = {
    "tts-pause.sh": "pause",
}

def _make_compat_shim(cli_subcommand: str) -> str:
    """Generate a bash shim that forwards to claude-tts with a deprecation notice."""
    return (
        '#!/bin/bash\n'
        'echo "[claude-tts] DEPRECATED: This script is a compatibility shim.'
        ' Update your shortcut to: claude-tts ' + cli_subcommand + '" >&2\n'
        'exec claude-tts ' + cli_subcommand + ' "$@"\n'
    )


def _manifest_dirs(category: str) -> tuple[str, Path]:
    """Return (repo_subdir, install_dir) for a manifest category."""
    return {
        "hooks": ("hooks", HOOKS_DIR),
        "commands": ("commands", COMMANDS_DIR),
    }[category]


def _manifest_entries():
    """Yield (name, src_path, dst_path) for all manifest files."""
    for category, files in MANIFEST.items():
        repo_subdir, install_dir = _manifest_dirs(category)
        for name in files:
            yield name, REPO_DIR / repo_subdir / name, install_dir / name


# --- Claude Code settings.json hook registry ---
#
# Everything that touches a user's settings.json goes through these helpers.
# They recognise our hooks by command, look at every hook in every entry, only
# ever add or remove entries that are ours, and write the file atomically with
# the user's non-ASCII intact.

TTS_HOOK_EVENTS: dict[str, tuple[tuple[str, int], ...]] = {
    # event: ((script, timeout seconds), ...), each script its own entry
    "Stop": (("speak-response.sh", 180),),
    "PostToolUse": (("speak-intermediate.sh", 30),),
    # voice-context.sh runs in step with the prompt: its stdout is the tone line Claude reads.
    "UserPromptSubmit": (("voice-context.sh", 5), ("prompt-submitted.sh", 5)),
}
# The speech hooks run async so Claude Code never waits on synthesis or playback.
# prompt-submitted.sh too (9.91.1): since 9.87.2 it never decides in step anyway; it defers
# to a detached run whose cutoff is the time the hook began (cli._supersede_from_hook), so an
# async start keeps the same cutoff and the prompt stops waiting on a Python start (~0.3-0.5 s).
TTS_ASYNC_SCRIPTS = ("speak-response.sh", "speak-intermediate.sh", "prompt-submitted.sh")
TTS_HOOK_MARKERS = tuple(script for pairs in TTS_HOOK_EVENTS.values() for script, _ in pairs) + (
    "claude-tts speak --from-hook",
    "claude-tts supersede --from-hook",
)


def _is_tts_hook(hook: dict) -> bool:
    """True if a single hook dict is one of ours, by its command."""
    command = hook.get("command", "") if isinstance(hook, dict) else ""
    return any(marker in command for marker in TTS_HOOK_MARKERS)


def _entry_hooks(entry: dict) -> list[dict]:
    hooks = entry.get("hooks", []) if isinstance(entry, dict) else []
    return [h for h in hooks if isinstance(h, dict)]


def _tts_hook_entry(script: str, timeout: int, hooks_dir: Path) -> dict:
    hook: dict = {"type": "command", "command": str(hooks_dir / script), "timeout": timeout}
    if script in TTS_ASYNC_SCRIPTS:
        hook["async"] = True
    return {"matcher": "*", "hooks": [hook]}


# Where else Claude Code can take hook registrations from. A room built by a kit
# starts `claude --settings <file>`; the installer could not see that file and
# added a second registration on 2026-10-01, and every hook fired twice.
HOOKS_MANAGED_ENV = "CLAUDE_TTS_HOOKS_MANAGED"


def other_settings_sources(cwd: Path | None = None) -> list[Path]:
    """Settings files besides ~/.claude/settings.json that may register hooks.

    The user and project local files, ~/.config/claude/*.json, and any file a
    running `claude --settings <file>` names (read from the process list).
    """
    cwd = cwd or Path.cwd()
    found: list[Path] = [
        CLAUDE_DIR / "settings.local.json",
        cwd / ".claude" / "settings.json",
        cwd / ".claude" / "settings.local.json",
    ]
    found += sorted((Path.home() / ".config" / "claude").glob("*.json"))
    try:
        out = subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        out = ""
    for line in out.splitlines():
        parts = line.split()
        for i, part in enumerate(parts):
            if part == "--settings" and i + 1 < len(parts):
                found.append(Path(parts[i + 1]).expanduser())
            elif part.startswith("--settings="):
                found.append(Path(part.split("=", 1)[1]).expanduser())
    seen: set[Path] = set()
    unique: list[Path] = []
    for path in found:
        if path != SETTINGS_FILE and path not in seen:
            seen.add(path)
            unique.append(path)
    return unique


def tts_hooks_registered_elsewhere(cwd: Path | None = None) -> Path | None:
    """The first other settings source that already registers one of our hooks, or None.

    The environment wins: CLAUDE_TTS_HOOKS_MANAGED=<file> says a kit owns the
    registration, whether or not the file is readable from here.
    """
    managed = os.environ.get(HOOKS_MANAGED_ENV, "").strip()
    if managed:
        return Path(managed).expanduser()
    for path in other_settings_sources(cwd):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        hooks = data.get("hooks", {}) if isinstance(data, dict) else {}
        for entries in hooks.values():
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if any(_is_tts_hook(h) for h in _entry_hooks(entry)):
                    return path
    return None


def missing_tts_hooks(path: Path) -> list[tuple[str, str]] | None:
    """(event, script) for each of our hooks the settings file at path does not register.

    None when the file cannot be read as JSON: a kit's file may live where this process
    cannot see it. Used when another file owns the registration, so a room hears which of
    our hooks its kit has not adopted yet instead of nothing.
    """
    try:
        data = json.loads(Path(path).expanduser().read_text())
    except (OSError, ValueError):
        return None
    hooks = data.get("hooks", {}) if isinstance(data, dict) else {}
    hooks = hooks if isinstance(hooks, dict) else {}
    missing: list[tuple[str, str]] = []
    for event, scripts in TTS_HOOK_EVENTS.items():
        entries = hooks.get(event, [])
        commands = [
            h.get("command", "")
            for entry in (entries if isinstance(entries, list) else [])
            for h in _entry_hooks(entry)
        ]
        missing += [(event, script) for script, _ in scripts if not any(script in c for c in commands)]
    return missing


def report_missing_tts_hooks(path: Path) -> int:
    """Name, one line each, our hooks the managed file at path lacks; the count named."""
    missing = missing_tts_hooks(path)
    if missing is None:
        warn(f"Cannot read {path} to check which of our hooks it registers")
        return 0
    for event, script in missing:
        warn(f"{event}: {script} not registered in {path}")
    return len(missing)


def ensure_tts_hooks(settings: dict, hooks_dir: Path | None = None) -> bool:
    """Register our Stop, PostToolUse and UserPromptSubmit hooks in a settings dict.

    Looks at every hook in every entry, so a TTS hook the user grouped with
    their own is found and not duplicated. Existing hooks named in
    TTS_ASYNC_SCRIPTS are marked async in place. Returns True if the dict changed.
    """
    hooks_dir = hooks_dir or HOOKS_DIR
    changed = False
    hooks = settings.setdefault("hooks", {})
    for event, scripts in TTS_HOOK_EVENTS.items():
        entries = hooks.setdefault(event, [])
        for script, timeout in scripts:
            present = any(
                script in hook.get("command", "")
                for entry in entries
                for hook in _entry_hooks(entry)
            )
            if not present:
                entries.append(_tts_hook_entry(script, timeout, hooks_dir))
                changed = True
            if script in TTS_ASYNC_SCRIPTS:
                for entry in entries:
                    for hook in _entry_hooks(entry):
                        if script in hook.get("command", "") and hook.get("async") is not True:
                            hook["async"] = True
                            changed = True
    return changed


def remove_tts_hooks(settings: dict) -> int:
    """Remove our hooks from every event, leaving the user's hooks untouched.

    A hook is removed from its group; a group left empty is removed; an event
    left empty is removed; an empty "hooks" object is removed. Returns the
    number of hooks removed.
    """
    removed = 0
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return 0
    for event in list(hooks):
        entries = hooks.get(event)
        if not isinstance(entries, list):
            continue
        kept_entries = []
        for entry in entries:
            if not isinstance(entry, dict):
                kept_entries.append(entry)
                continue
            kept_hooks = [h for h in entry.get("hooks", []) if not _is_tts_hook(h)]
            removed += len(entry.get("hooks", [])) - len(kept_hooks)
            if kept_hooks or "hooks" not in entry:
                if kept_hooks != entry.get("hooks", []):
                    entry = {**entry, "hooks": kept_hooks}
                kept_entries.append(entry)
        if kept_entries:
            hooks[event] = kept_entries
        else:
            del hooks[event]
    if not hooks:
        del settings["hooks"]
    return removed


SETTINGS_REWRITE_NOTICE = (
    "settings.json changed under running Claude Code sessions: a session re-reads it and may "
    "register these hooks a second time, so every reply is spoken twice until that session is "
    "restarted (seen 2026-10-01). Start a fresh session in each project that is open."
)


def write_settings(settings: dict, path: Path | None = None) -> None:
    """Write settings.json atomically, keeping non-ASCII and the file mode."""
    path = path or SETTINGS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".claude-tts.tmp")
    tmp.write_text(json.dumps(settings, indent=2, ensure_ascii=False) + "\n")
    if path.exists():
        tmp.chmod(path.stat().st_mode & 0o777)
    os.replace(tmp, path)


# Hugging Face Piper voices, at the commit piper_pins.py was generated from (v1.0.0)
HF_VOICES_BASE = PIPER_BASE

# Available voice models (curated list of quality English voices)
# Format: (name, gender, quality, description, path_segment)
AVAILABLE_VOICES = [
    # Female voices
    ("en_US-amy-medium", "female", "medium", "Amy - Clear American female", "en/en_US/amy/medium"),
    ("en_US-amy-low", "female", "low", "Amy - Faster, lower quality", "en/en_US/amy/low"),
    ("en_US-hfc_female-medium", "female", "medium", "HFC Female - Natural female voice", "en/en_US/hfc_female/medium"),
    ("en_US-kristin-medium", "female", "medium", "Kristin - Warm American female", "en/en_US/kristin/medium"),
    ("en_US-ljspeech-high", "female", "high", "LJSpeech - High quality female", "en/en_US/ljspeech/high"),
    ("en_US-ljspeech-medium", "female", "medium", "LJSpeech - Medium quality female", "en/en_US/ljspeech/medium"),
    # Male voices - US
    ("en_US-hfc_male-medium", "male", "medium", "HFC Male - Natural male voice (default)", "en/en_US/hfc_male/medium"),
    ("en_US-joe-medium", "male", "medium", "Joe - Deep American male", "en/en_US/joe/medium"),
    ("en_US-lessac-medium", "male", "medium", "Lessac - Professional male narrator", "en/en_US/lessac/medium"),
    ("en_US-lessac-high", "male", "high", "Lessac - High quality male narrator", "en/en_US/lessac/high"),
    ("en_US-ryan-medium", "male", "medium", "Ryan - Friendly American male", "en/en_US/ryan/medium"),
    ("en_US-ryan-high", "male", "high", "Ryan - High quality American male", "en/en_US/ryan/high"),
    # British voices
    ("en_GB-alan-medium", "male", "medium", "Alan - British male", "en/en_GB/alan/medium"),
    ("en_GB-northern_english_male-medium", "male", "medium", "Northern English Male - Yorkshire accent", "en/en_GB/northern_english_male/medium"),
    ("en_GB-alba-medium", "female", "medium", "Alba - Scottish female", "en/en_GB/alba/medium"),
    ("en_GB-jenny_dioco-medium", "female", "medium", "Jenny - British female", "en/en_GB/jenny_dioco/medium"),
    # Multi-speaker: pick one with `claude-tts audition --voice NAME --speakers N`, keep it with persona add --speaker
    ("en_GB-vctk-medium", "mixed", "medium", "VCTK - 109 British and Irish speakers (CC-BY-4.0 data)", "en/en_GB/vctk/medium"),
]


# --- Colors ---

class Colors:
    RED = "\033[0;31m"
    GREEN = "\033[0;32m"
    YELLOW = "\033[1;33m"
    BLUE = "\033[0;34m"
    CYAN = "\033[0;36m"
    MAGENTA = "\033[0;35m"
    NC = "\033[0m"


def info(msg: str) -> None:
    print(f"{Colors.BLUE}[INFO]{Colors.NC} {msg}")


def success(msg: str) -> None:
    print(f"{Colors.GREEN}[OK]{Colors.NC} {msg}")


def warn(msg: str) -> None:
    print(f"{Colors.YELLOW}[WARN]{Colors.NC} {msg}")


def error(msg: str) -> None:
    print(f"{Colors.RED}[ERROR]{Colors.NC} {msg}")


def dry(msg: str) -> None:
    print(f"{Colors.CYAN}[DRY-RUN]{Colors.NC} Would: {msg}")


def preflight(msg: str) -> None:
    print(f"{Colors.MAGENTA}[PREFLIGHT]{Colors.NC} {msg}")


def die(msg: str) -> None:
    error(msg)
    sys.exit(1)


# --- Helpers ---

def command_exists(cmd: str) -> bool:
    return shutil.which(cmd) is not None


def run_cmd(
    cmd: list[str], check: bool = True, capture: bool = False
) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=check, capture_output=capture, text=True)


def download_file(url: str, dest: Path, min_bytes: int = 0, sha256: str | None = None) -> None:
    """Download url to dest, or die saying why.

    `curl -L` without --fail used to save an HTTP error page as the file, and a 95-byte
    "forbidden" page then went on to be loaded as a 60 MB voice model. Now: fail on HTTP errors,
    require a plausible size, and reject anything that looks like text where a model belongs.
    With sha256, a file whose digest differs is deleted and refused: a valid certificate does not
    prove the bytes (the eMudhra CA keys of October 2026 could sign one for any host).
    """
    info(f"Downloading {dest.name}...")
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        run_cmd(["curl", "-fL", "--progress-bar", "-o", str(dest), url])
    except subprocess.CalledProcessError as e:
        dest.unlink(missing_ok=True)
        die(f"Failed to download {url} (curl exit {e.returncode}). "
            f"If you are behind a filtering proxy, the redirect target may need allowing too.")
    problem = _download_problem(dest, min_bytes)
    if problem:
        dest.unlink(missing_ok=True)
        die(f"Download of {dest.name} is not usable: {problem}. Source: {url}")
    if sha256:
        got = file_sha256(dest)
        if got != sha256:
            dest.unlink(missing_ok=True)
            die(f"Download of {dest.name} does not match its pinned SHA-256 and was deleted.\n"
                f"  expected {sha256}\n  got      {got}\n  source   {url}\n"
                f"Something between you and the server changed the file (a proxy, or a forged "
                f"certificate). Do not copy the file in by hand; run `claude-tts verify` and retry "
                f"on another network.")


def _download_problem(dest: Path, min_bytes: int) -> str:
    """Return why a downloaded file is not what we asked for, or '' if it looks right."""
    if not dest.exists():
        return "no file was written"
    size = dest.stat().st_size
    if size < min_bytes:
        return f"only {size} bytes (expected at least {min_bytes})"
    head = dest.read_bytes()[:64]
    if dest.suffix == ".json":
        try:
            json.loads(dest.read_text())
        except (ValueError, UnicodeDecodeError):
            return "not valid JSON"
    elif dest.suffix == ".onnx" and (head.lstrip().startswith(b"<") or head.startswith(b"Approval") or head.startswith(b"Blocked")):
        return "the server returned a text page instead of a model"
    return ""


# --- Backup Manager ---

class BackupManager:
    """Manages backups of files before modification."""

    def __init__(self, dry_run: bool = False):
        self.dry_run = dry_run
        self.timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.backup_path: Path | None = None
        self.backed_up_files: list[tuple[Path, Path]] = []

    def create_backup_dir(self) -> Path:
        """Create timestamped backup directory."""
        self.backup_path = BACKUP_DIR / f"backup_{self.timestamp}"
        if not self.dry_run:
            self.backup_path.mkdir(parents=True, exist_ok=True)
        return self.backup_path

    def backup_file(self, file_path: Path) -> Path | None:
        """Backup a single file if it exists."""
        if not file_path.exists():
            return None

        if self.backup_path is None:
            self.create_backup_dir()
        assert self.backup_path is not None

        # Preserve directory structure in backup
        relative = file_path.relative_to(HOME)
        backup_dest = self.backup_path / relative

        if self.dry_run:
            dry(f"Backup {file_path} -> {backup_dest}")
        else:
            backup_dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(file_path, backup_dest)
            self.backed_up_files.append((file_path, backup_dest))

        return backup_dest

    def print_restore_instructions(self) -> None:
        """Print instructions for restoring from backup."""
        if not self.backed_up_files and self.backup_path is None:
            return

        print()
        print(f"{Colors.YELLOW}--- BACKUP INFORMATION ---{Colors.NC}")
        if self.backup_path:
            print(f"Backup location: {self.backup_path}")
            print()
            print("To restore from backup, run:")
            for original, backup in self.backed_up_files:
                print(f"  cp {backup} {original}")
            print()
            print("Or restore everything:")
            print(f"  cp -r {self.backup_path}/.claude/* ~/.claude/")
        print(f"{Colors.YELLOW}--------------------------{Colors.NC}")


# --- Pre-flight Checks ---

def run_preflight_checks(dry_run: bool = False) -> tuple[bool, list[str]]:
    """
    Run all pre-flight checks BEFORE making any changes.
    Returns (success, list_of_issues).
    """
    issues: list[str] = []

    print()
    print(f"{Colors.MAGENTA}========================================{Colors.NC}")
    print(f"{Colors.MAGENTA}  Pre-flight Checks{Colors.NC}")
    print(f"{Colors.MAGENTA}========================================{Colors.NC}")
    print()

    # Check platform
    if PLATFORM == "unsupported":
        issues.append(f"Unsupported platform: {platform.system()}")
        preflight(f"{Colors.RED}FAIL{Colors.NC} Unsupported platform")
    elif PLATFORM == "macos":
        preflight(f"{Colors.GREEN}PASS{Colors.NC} macOS detected")
    elif PLATFORM == "wsl":
        preflight(f"{Colors.GREEN}PASS{Colors.NC} WSL 2 detected (Windows Subsystem for Linux)")
    elif PLATFORM == "linux":
        preflight(f"{Colors.GREEN}PASS{Colors.NC} Linux detected")

    # Check package manager
    if PKG_MANAGER is None:
        issues.append("No supported package manager found (need brew, apt, dnf, or pacman)")
        preflight(f"{Colors.RED}FAIL{Colors.NC} No package manager found")
    else:
        preflight(f"{Colors.GREEN}PASS{Colors.NC} Package manager: {PKG_MANAGER}")

    # Check curl (needed for downloads)
    if not command_exists("curl"):
        issues.append("curl is not installed")
        preflight(f"{Colors.RED}FAIL{Colors.NC} curl not found")
    else:
        preflight(f"{Colors.GREEN}PASS{Colors.NC} curl found")

    # Check source files exist
    for name, src_path, _dst_path in _manifest_entries():
        if not src_path.exists():
            issues.append(f"Source file not found: {src_path}")
            preflight(f"{Colors.RED}FAIL{Colors.NC} Source {name} missing")
        else:
            preflight(f"{Colors.GREEN}PASS{Colors.NC} Source {name} found")

    # Check write permissions for target directories
    test_dirs = [HOME / ".claude", HOME / ".local" / "share"]
    for test_dir in test_dirs:
        parent = test_dir
        while not parent.exists():
            parent = parent.parent
        if not os.access(parent, os.W_OK):
            issues.append(f"No write permission for {parent}")
            preflight(f"{Colors.RED}FAIL{Colors.NC} Cannot write to {parent}")
        else:
            preflight(f"{Colors.GREEN}PASS{Colors.NC} Can write to {parent}")

    # Check if settings.json is valid JSON (if it exists)
    if SETTINGS_FILE.exists():
        try:
            with open(SETTINGS_FILE) as f:
                json.load(f)
            preflight(f"{Colors.GREEN}PASS{Colors.NC} settings.json is valid JSON")
        except json.JSONDecodeError as e:
            issues.append(f"settings.json is invalid JSON: {e}")
            preflight(f"{Colors.RED}FAIL{Colors.NC} settings.json is corrupt")

    # WSL-specific checks
    if PLATFORM == "wsl":
        # Check for WSLg PulseAudio socket
        wslg_pulse = Path("/mnt/wslg/PulseServer")
        if wslg_pulse.exists():
            preflight(f"{Colors.GREEN}PASS{Colors.NC} WSLg PulseAudio socket found")
        else:
            preflight(f"{Colors.YELLOW}WARN{Colors.NC} WSLg PulseAudio not found - audio may not work")
            preflight(f"{Colors.YELLOW}     {Colors.NC} Make sure you're on Windows 11 with WSLg enabled")

    # Check required: uv (for consistent Python version management)
    if not command_exists("uv"):
        preflight(f"{Colors.RED}FAIL{Colors.NC} uv not found (required for Python version management)")
        preflight(f"{Colors.RED}     {Colors.NC} Install with: curl -LsSf https://astral.sh/uv/install.sh | sh")
        issues.append("uv not found")
    else:
        preflight(f"{Colors.GREEN}PASS{Colors.NC} uv found")

    # Check claude-tts CLI binary (required since v7.0.0)
    if command_exists("claude-tts"):
        preflight(f"{Colors.GREEN}PASS{Colors.NC} claude-tts CLI found")
    else:
        preflight(f"{Colors.YELLOW}INFO{Colors.NC} claude-tts CLI not found (will be installed via uv tool)")

    # Check optional dependencies (warnings only)
    if not command_exists("uv") and not command_exists("pipx"):
        preflight(f"{Colors.YELLOW}INFO{Colors.NC} pipx not found (will be installed; uv preferred)")
    if not command_exists("piper"):
        via = "uv" if command_exists("uv") else "pipx"
        preflight(f"{Colors.YELLOW}INFO{Colors.NC} piper not found (will be installed via {via})")

    # Check for audio player
    if PLATFORM == "macos":
        if command_exists("afplay"):
            preflight(f"{Colors.GREEN}PASS{Colors.NC} afplay found (audio player)")
    else:
        if command_exists("paplay"):
            preflight(f"{Colors.GREEN}PASS{Colors.NC} paplay found (PulseAudio player)")
        elif command_exists("aplay"):
            preflight(f"{Colors.YELLOW}INFO{Colors.NC} aplay found (ALSA player, paplay preferred)")
        else:
            preflight(f"{Colors.YELLOW}INFO{Colors.NC} No audio player found (will install pulseaudio-utils)")

    print()

    if issues:
        print(f"{Colors.RED}Pre-flight checks FAILED:{Colors.NC}")
        for issue in issues:
            print(f"  - {issue}")
        return False, issues
    else:
        print(f"{Colors.GREEN}All pre-flight checks passed!{Colors.NC}")
        return True, []


# --- Uninstall ---

def do_uninstall(dry_run: bool = False) -> None:
    print()
    print("========================================")
    print("  Claude Code TTS Uninstaller")
    print("========================================")
    print()

    if dry_run:
        info("DRY RUN MODE - No changes will be made")
        print()

    backup = BackupManager(dry_run=dry_run)

    # Backup settings.json before modifying
    if SETTINGS_FILE.exists():
        backup.backup_file(SETTINGS_FILE)

    # Remove hook scripts and slash commands
    for category in ("hooks", "commands"):
        _subdir, install_dir = _manifest_dirs(category)
        for name in MANIFEST[category]:
            f = install_dir / name
            if f.exists():
                if dry_run:
                    dry(f"rm {f}")
                else:
                    f.unlink()
                success(f"Removed {category[:-1]}: {f}")

    # Clean up old command names (v1.x -> v2.x, v3.x -> v4.x migration)
    for old_cmd in ["mute.md", "unmute.md", "speed.md", "sounds.md", "persona.md"]:
        cmd_file = COMMANDS_DIR / old_cmd
        if cmd_file.exists():
            if dry_run:
                dry(f"rm {cmd_file}")
            else:
                cmd_file.unlink()
            success(f"Removed command: /{old_cmd.replace('.md', '')}")

    # Remove mute file
    mute_file = Path("/tmp/claude_tts_muted")
    if mute_file.exists():
        if dry_run:
            dry(f"rm {mute_file}")
        else:
            mute_file.unlink()
        success("Removed mute file")

    # Remove our hooks from settings.json: all three events, only our entries
    if SETTINGS_FILE.exists():
        with open(SETTINGS_FILE) as fh:
            settings = json.load(fh)

        removed = remove_tts_hooks(settings)
        if removed:
            if dry_run:
                dry(f"Remove {removed} TTS hook(s) from settings.json")
            else:
                write_settings(settings)
            success(f"Removed {removed} TTS hook(s) from settings.json")
        else:
            info("No TTS hooks found in settings.json")

    # Clean up legacy scripts from ~/.claude-tts/
    legacy_removed = 0
    for script_name in LEGACY_SCRIPTS:
        f = TTS_CONFIG_DIR / script_name
        if f.exists():
            if dry_run:
                dry(f"rm {f}")
            else:
                f.unlink()
            legacy_removed += 1
    # Also clean up compat shims
    for shim_name in COMPAT_SHIMS:
        f = TTS_CONFIG_DIR / shim_name
        if f.exists():
            if dry_run:
                dry(f"rm {f}")
            else:
                f.unlink()
            legacy_removed += 1
    if legacy_removed > 0:
        success(f"Removed {legacy_removed} legacy bash script(s)")

    # Inform about voice model and Piper
    print()
    if VOICE_FILE.exists():
        warn(f"Voice model kept at: {VOICE_FILE}")
        warn("To remove voice model (~60MB), run:")
        print(f"  rm -rf {VOICES_DIR}")

    if command_exists("piper"):
        print()
        warn("Piper TTS is still installed.")
        warn("To remove it, run: uv tool uninstall piper-tts (or pipx uninstall piper-tts)")

    if command_exists("claude-tts"):
        print()
        warn("claude-tts CLI is still installed.")
        warn("To remove it, run: uv tool uninstall claude-code-tts")

    if not dry_run:
        backup.print_restore_instructions()

    print()
    print("========================================")
    if dry_run:
        print(f"{Colors.CYAN}  Dry Run Complete - No changes made{Colors.NC}")
    else:
        print(f"{Colors.GREEN}  Uninstall Complete{Colors.NC}")
    print("========================================")
    print()


# --- Package Installation Helpers ---

def install_package(package: str, dry_run: bool = False) -> bool:
    """Install a system package with the detected package manager. Returns True on success.

    Never fatal: a package manager that is missing, offline, or refuses is reported and the
    caller decides what the missing package means. On apt the package lists are refreshed
    first; a fresh machine has none, and `apt-get install` without them fails outright.
    """
    if dry_run:
        dry(f"{PKG_MANAGER} install {package}")
        return True

    info(f"Installing {package}...")
    sudo = [] if os.geteuid() == 0 or PKG_MANAGER == "brew" else ["sudo"]
    commands: list[list[str]]
    if PKG_MANAGER == "brew":
        commands = [["brew", "install", package]]
    elif PKG_MANAGER == "apt":
        commands = [sudo + ["apt-get", "update", "-qq"], sudo + ["apt-get", "install", "-y", "-qq", package]]
    elif PKG_MANAGER == "dnf":
        commands = [sudo + ["dnf", "install", "-y", package]]
    elif PKG_MANAGER == "pacman":
        commands = [sudo + ["pacman", "-S", "--noconfirm", package]]
    else:
        warn(f"No supported package manager found; install {package} yourself")
        return False
    try:
        for cmd in commands:
            run_cmd(cmd)
    except (subprocess.CalledProcessError, FileNotFoundError) as e:
        warn(f"Could not install {package} with {PKG_MANAGER}: {e}")
        return False
    return True


def install_pipx(dry_run: bool = False) -> None:
    """Install pipx using the appropriate method for the platform."""
    if command_exists("pipx"):
        return

    if dry_run:
        if PKG_MANAGER == "brew":
            dry("brew install pipx && pipx ensurepath")
        elif PKG_MANAGER == "apt":
            dry("apt install pipx && pipx ensurepath")
        else:
            dry(f"{PKG_MANAGER} install pipx && pipx ensurepath")
        return

    info("Installing pipx (for Piper installation)...")

    if PKG_MANAGER == "brew":
        run_cmd(["brew", "install", "pipx"])
    elif PKG_MANAGER == "apt":
        if os.geteuid() != 0:
            run_cmd(["sudo", "apt", "install", "-y", "pipx"])
        else:
            run_cmd(["apt", "install", "-y", "pipx"])
    elif PKG_MANAGER == "dnf":
        if os.geteuid() != 0:
            run_cmd(["sudo", "dnf", "install", "-y", "pipx"])
        else:
            run_cmd(["dnf", "install", "-y", "pipx"])
    elif PKG_MANAGER == "pacman":
        if os.geteuid() != 0:
            run_cmd(["sudo", "pacman", "-S", "--noconfirm", "python-pipx"])
        else:
            run_cmd(["pacman", "-S", "--noconfirm", "python-pipx"])

    # Ensure pipx is in PATH
    run_cmd(["pipx", "ensurepath"], check=False)


# --- Install ---

def restart_running_daemon(dry_run: bool = False) -> None:
    """Restart the daemon if one is running, so it picks up new code.

    Waits for the daemon to finish what it is saying; a long message makes this
    take as long as the message. Callers that manage the daemon themselves
    (scripts/up.py) pass --no-daemon-restart and do one restart of their own.
    """
    daemon_pid_file = TTS_CONFIG_DIR / "daemon.pid"
    if daemon_pid_file.exists():
        try:
            pid = int(daemon_pid_file.read_text().strip())
            os.kill(pid, 0)  # Check if running
            if dry_run:
                dry("Restart TTS daemon to pick up new code")
            else:
                if command_exists("claude-tts"):
                    # Use the Python CLI to restart
                    info("Restarting TTS daemon via claude-tts...")
                    try:
                        subprocess.run(
                            ["claude-tts", "daemon", "restart"],
                            capture_output=True, timeout=60,
                        )
                        success("Daemon restarted via claude-tts CLI")
                    except subprocess.TimeoutExpired:
                        # Restart likely succeeded — the startup announcement
                        # can take longer than the timeout.
                        success("Daemon restart initiated (still starting up)")
                else:
                    # Fallback: SIGTERM only (can't start new daemon without CLI)
                    info("Stopping old daemon (claude-tts not on PATH)...")
                    os.kill(pid, signal.SIGTERM)
                    for _ in range(100):
                        try:
                            os.kill(pid, 0)
                            time.sleep(0.1)
                        except ProcessLookupError:
                            break
                    warn("Daemon stopped. Start manually: claude-tts daemon start")
        except (ValueError, ProcessLookupError, PermissionError):
            pass  # Daemon not running, nothing to restart


def install_service_files(*, dry_run: bool, upgrade: bool) -> None:
    """Stage the service templates under ~/.claude-tts/services and, from a checkout on macOS, load the LaunchAgent.

    A wheel's template is staged only: loading it is `claude-tts daemon install-service`, never an upgrade.
    """
    services_dir = TTS_CONFIG_DIR / "services"
    if dry_run:
        dry(f"mkdir -p {services_dir}")
    else:
        services_dir.mkdir(parents=True, exist_ok=True)

    # macOS launchd plist: the checkout's services/, or the copy a wheel carries inside the package
    src_plist = service_template("com.claude-tts.daemon.plist", REPO_DIR)
    dst_plist = services_dir / "com.claude-tts.daemon.plist"
    plist_label = "com.claude-tts.daemon"
    if src_plist is not None:
        # Template the plist with real paths (launchd doesn't expand ~)
        claude_tts_bin = shutil.which("claude-tts") or str(HOME / ".local" / "bin" / "claude-tts")
        claude_tts_bin_dir = str(Path(claude_tts_bin).parent)
        plist_content = src_plist.read_text()
        plist_content = plist_content.replace("CLAUDE_TTS_BIN_DIR", claude_tts_bin_dir)
        plist_content = plist_content.replace("CLAUDE_TTS_BIN", claude_tts_bin)
        plist_content = plist_content.replace("CLAUDE_TTS_CONFIG", str(TTS_CONFIG_DIR))
        plist_content = plist_content.replace("CLAUDE_TTS_HOME", str(HOME))
        if dry_run:
            dry(f"template {src_plist} -> {dst_plist}")
        else:
            dst_plist.write_text(plist_content)

        # Deploy to ~/Library/LaunchAgents on macOS. A checkout's template is deployed here, as before.
        # A wheel's copy is only staged above: loading it is `claude-tts daemon install-service`, so an
        # upgrade from a wheel never bootstraps a LaunchAgent.
        if PLATFORM == "macos" and is_packaged(src_plist):
            if not upgrade:
                info("LaunchAgent not loaded by the installer from a wheel; run: claude-tts daemon install-service")
        elif PLATFORM == "macos":
            launch_agents_dir = HOME / "Library" / "LaunchAgents"
            deployed_plist = launch_agents_dir / "com.claude-tts.daemon.plist"
            if dry_run:
                dry(f"cp {dst_plist} -> {deployed_plist}")
                dry(f"launchctl bootout gui/$UID {plist_label}")
                dry(f"launchctl bootstrap gui/$UID {deployed_plist}")
            else:
                launch_agents_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy(dst_plist, deployed_plist)
                uid = os.getuid()
                # Unload old version — try both APIs (legacy load/unload
                # and modern bootout/bootstrap) since we don't know which
                # was used to load the previous version.
                subprocess.run(
                    ["launchctl", "bootout", f"gui/{uid}", f"gui/{uid}/{plist_label}"],
                    capture_output=True,
                )
                subprocess.run(
                    ["launchctl", "remove", plist_label],
                    capture_output=True,
                )
                # Load new version — try modern API first, fall back to legacy
                result = subprocess.run(
                    ["launchctl", "bootstrap", f"gui/{uid}", str(deployed_plist)],
                    capture_output=True, text=True,
                )
                if result.returncode != 0:
                    result = subprocess.run(
                        ["launchctl", "load", str(deployed_plist)],
                        capture_output=True, text=True,
                    )
                if result.returncode == 0:
                    success("Launchd service installed and loaded (starts on login)")
                else:
                    warn(f"Launchd load failed: {result.stderr.strip()}")
                    warn(f"Plist deployed to {deployed_plist} -- load manually with:")
                    warn(f"  launchctl load {deployed_plist}")

    # Linux systemd service
    src_systemd = service_template("claude-tts.service", REPO_DIR)
    dst_systemd = services_dir / "claude-tts.service"
    if src_systemd is not None:
        if dry_run:
            dry(f"cp {src_systemd} -> {dst_systemd}")
        else:
            shutil.copy(src_systemd, dst_systemd)

    if src_plist is not None or src_systemd is not None:
        success("Services: launchd plist, systemd unit")


def do_install(
    dry_run: bool = False,
    upgrade: bool = False,
    default_speed: float | None = None,
    restart_daemon: bool = True,
) -> None:
    platform_name = {"macos": "macOS", "linux": "Linux", "wsl": "WSL 2"}.get(PLATFORM, PLATFORM)

    print()
    print("========================================")
    if upgrade:
        print(f"  Claude Code TTS Upgrader ({platform_name})")
    else:
        print(f"  Claude Code TTS Installer ({platform_name})")
    print("========================================")
    print()

    if dry_run:
        info("DRY RUN MODE - No changes will be made")
        print()

    # --- Pre-flight checks (BEFORE touching anything) ---

    passed, issues = run_preflight_checks(dry_run=dry_run)
    if not passed:
        print()
        die("Pre-flight checks failed. Please fix the issues above and try again.")

    # --- Create backup manager ---

    backup = BackupManager(dry_run=dry_run)

    # Backup existing files BEFORE any modifications
    print()
    info("Creating backups of existing files...")

    files_to_backup = [SETTINGS_FILE]
    for _name, _src, dst_path in _manifest_entries():
        files_to_backup.append(dst_path)
    # Backup individual session files from sessions.d/
    if TTS_SESSIONS_DIR.exists():
        for sf in TTS_SESSIONS_DIR.glob("*.json"):
            files_to_backup.append(sf)

    backed_up_count = 0
    for f in files_to_backup:
        if f.exists():
            backup.backup_file(f)
            backed_up_count += 1

    if backed_up_count > 0:
        success(f"Backed up {backed_up_count} existing file(s)")
    else:
        info("No existing files to backup (fresh install)")

    # --- Install dependencies ---

    print()
    info("Checking dependencies...")


    # Install audio player on Linux/WSL
    if PLATFORM in ("linux", "wsl") and not command_exists("paplay"):
        pkg_name = "pulseaudio-utils" if PKG_MANAGER in ("apt", "dnf") else "pulseaudio"
        if not install_package(pkg_name, dry_run=dry_run):
            warn(f"No audio player installed; speech will synthesize but not play until you install {pkg_name}")
    if PLATFORM in ("linux", "wsl"):
        success(
            f"paplay {'will be installed' if dry_run and not command_exists('paplay') else 'ready'}"
        )

    # Piper is a Python tool; uv installs it without pipx. pipx stays as the fallback.
    if command_exists("uv"):
        piper_cmd = ["uv", "tool", "install", "piper-tts"]
    else:
        install_pipx(dry_run=dry_run)
        success(
            f"pipx {'will be installed' if dry_run and not command_exists('pipx') else 'ready'}"
        )
        piper_cmd = ["pipx", "install", "piper-tts"]

    # --- Install Piper TTS ---

    print()
    if not command_exists("piper"):
        if dry_run:
            dry(" ".join(piper_cmd))
        else:
            info(f"Installing Piper TTS via {piper_cmd[0]}...")
            run_cmd(piper_cmd)
            # Update PATH for this session
            local_bin = HOME / ".local" / "bin"
            os.environ["PATH"] = f"{local_bin}:{os.environ['PATH']}"
            if not command_exists("piper"):
                die(f"Piper installation failed. Try: {' '.join(piper_cmd)}")
    success(
        f"Piper TTS {'will be installed' if dry_run and not command_exists('piper') else 'ready'}"
    )

    # --- Install claude-tts CLI ---

    print()
    if not command_exists("claude-tts"):
        if dry_run:
            dry("uv tool install claude-code-tts (from repo or PyPI)")
        else:
            info("Installing claude-tts CLI...")
            # Install from local repo if available, otherwise from git
            if (REPO_DIR / "pyproject.toml").exists():
                r = subprocess.run(
                    ["uv", "tool", "install", str(REPO_DIR), "--force"],
                    capture_output=True, text=True,
                )
            else:
                r = subprocess.run(
                    ["uv", "tool", "install", "claude-code-tts", "--force"],
                    capture_output=True, text=True,
                )
            if r.returncode != 0:
                warn(f"Failed to install claude-tts CLI: {r.stderr.strip()}")
                warn("Install manually: uv tool install claude-code-tts")
            elif not command_exists("claude-tts"):
                # May need PATH update
                local_bin = HOME / ".local" / "bin"
                os.environ["PATH"] = f"{local_bin}:{os.environ['PATH']}"
    if command_exists("claude-tts"):
        success("claude-tts CLI ready")
    else:
        warn("claude-tts CLI not on PATH - hooks may not work")
        warn(f"Ensure {HOME / '.local' / 'bin'} is in your PATH")

    # --- Download voice model ---

    print()
    if not VOICE_FILE.exists():
        if dry_run:
            dry(f"Download voice model: {VOICE_MODEL} (~60MB)")
            dry(f"  -> {VOICE_FILE}")
        else:
            VOICES_DIR.mkdir(parents=True, exist_ok=True)
            download_file(VOICE_URL, VOICE_FILE, min_bytes=1_000_000, sha256=PIPER_SHA256[VOICE_FILE.name])
            download_file(VOICE_JSON_URL, VOICE_JSON, sha256=PIPER_SHA256[VOICE_JSON.name])
        success(f"Voice model {'will be downloaded' if dry_run else 'downloaded'}")
    else:
        success("Voice model already installed")

    # --- Set up directories ---

    print()
    if dry_run:
        dry(f"mkdir -p {HOOKS_DIR}")
        dry(f"mkdir -p {COMMANDS_DIR}")
    else:
        HOOKS_DIR.mkdir(parents=True, exist_ok=True)
        COMMANDS_DIR.mkdir(parents=True, exist_ok=True)
    success("Directories ready")

    # --- Install hook scripts ---

    print()
    for category, files in MANIFEST.items():
        repo_subdir, install_dir = _manifest_dirs(category)
        install_dir.mkdir(parents=True, exist_ok=True)
        for name in files:
            src = REPO_DIR / repo_subdir / name
            dst = install_dir / name
            if src.exists():
                if dry_run:
                    dry(f"cp {src} -> {dst}")
                else:
                    shutil.copy(src, dst)
                    dst.chmod(0o755)
        success(f"Installed {category}: {len(files)} files")

    # Clean up old command names (v1.x -> v2.x, v3.x -> v4.x migration)
    for old_cmd in ["mute.md", "unmute.md", "speed.md", "sounds.md", "persona.md"]:
        old_file = COMMANDS_DIR / old_cmd
        if old_file.exists():
            if not dry_run:
                old_file.unlink()
            info(f"Removed old command: /{old_cmd.replace('.md', '')}")

    # --- Clean up legacy bash scripts (v7.0.0 migration) ---

    legacy_removed = 0
    for script_name in LEGACY_SCRIPTS:
        old_script = TTS_CONFIG_DIR / script_name
        if old_script.exists():
            if dry_run:
                dry(f"rm {old_script}")
            else:
                backup.backup_file(old_script)
                old_script.unlink()
            legacy_removed += 1
    if legacy_removed > 0:
        success(f"Removed {legacy_removed} legacy bash script(s) from {TTS_CONFIG_DIR}")

    # --- Deploy compatibility shims for externally-referenced scripts ---
    # On a first install ~/.claude-tts does not exist yet; the shim write was the first thing to
    # touch it and crashed the installer after the hooks were deployed and before settings were.
    if not dry_run:
        TTS_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    shims_deployed = 0
    for shim_name, cli_cmd in COMPAT_SHIMS.items():
        shim_path = TTS_CONFIG_DIR / shim_name
        shim_content = _make_compat_shim(cli_cmd)
        needs_update = not shim_path.exists() or shim_path.read_text() != shim_content
        if needs_update:
            if dry_run:
                dry(f"Deploy compat shim: {shim_path} -> claude-tts {cli_cmd}")
            else:
                shim_path.write_text(shim_content)
                shim_path.chmod(0o755)
            shims_deployed += 1
    if shims_deployed > 0:
        success(f"Deployed {shims_deployed} compatibility shim(s) to {TTS_CONFIG_DIR}")

    if restart_daemon:
        restart_running_daemon(dry_run=dry_run)
    else:
        info("Daemon restart left to the caller (--no-daemon-restart)")

    # --- Install service files ---

    install_service_files(dry_run=dry_run, upgrade=upgrade)

    # --- Configure settings.json ---

    print()
    elsewhere = tts_hooks_registered_elsewhere()
    if elsewhere is not None:
        info(f"Hooks are registered in {elsewhere}; nothing written to settings.json")
        if HOOKS_MANAGED_ENV in os.environ:
            info(f"({HOOKS_MANAGED_ENV} names that file)")
        report_missing_tts_hooks(elsewhere)
    elif upgrade:
        # In upgrade mode, check if PostToolUse hook needs to be added
        if SETTINGS_FILE.exists():
            with open(SETTINGS_FILE) as fh:
                settings = json.load(fh)
            if ensure_tts_hooks(settings):
                write_settings(settings)
                success("Settings updated (speech and supersede hooks registered and marked async)")
                warn(SETTINGS_REWRITE_NOTICE)
            else:
                info("Upgrade mode: keeping existing settings.json configuration")
                success("Settings preserved")
        else:
            info("Upgrade mode: keeping existing settings.json configuration")
            success("Settings preserved")
    elif SETTINGS_FILE.exists():
        info("Configuring Claude Code settings...")
        if dry_run:
            dry("Add TTS hooks to settings.json (preserving existing hooks)")
        else:
            with open(SETTINGS_FILE) as fh:
                settings = json.load(fh)
            if ensure_tts_hooks(settings):
                write_settings(settings)
                success("TTS hooks added to settings.json (preserving existing hooks)")
                warn(SETTINGS_REWRITE_NOTICE)
            else:
                success("TTS hooks already configured in settings.json")
    else:
        info("Configuring Claude Code settings...")
        if dry_run:
            dry(f"Create {SETTINGS_FILE} with hook configuration")
        else:
            settings = {}
            ensure_tts_hooks(settings)
            write_settings(settings)
            success("Created settings.json with hook configuration")

    # --- Verify installation ---

    print()
    if not dry_run:
        info("Verifying installation...")

        if command_exists("piper") and VOICE_FILE.exists():
            if upgrade:
                # Skip audio playback on upgrade — piper already verified at first install,
                # and playing directly via afplay competes with a running queue daemon.
                success("Piper TTS is working (audio test skipped on upgrade)")
            else:
                test_file = Path("/tmp/claude_tts_test.wav")
                try:
                    # Generate test audio with 2x speed (length_scale=0.5)
                    subprocess.run(
                        ["piper", "--model", str(VOICE_FILE), "--length_scale", "0.5",
                         "--output_file", str(test_file)],
                        input="Hello, Claude Code TTS is now installed.",
                        text=True,
                        capture_output=True,
                    )
                    if test_file.exists():
                        success("Piper TTS is working")
                        info("Playing test audio...")

                        # Use platform-appropriate player
                        if PLATFORM == "macos" and command_exists("afplay"):
                            subprocess.run(["afplay", str(test_file)], check=False)
                        elif command_exists("paplay"):
                            subprocess.run(["paplay", str(test_file)], check=False)
                        elif command_exists("aplay"):
                            subprocess.run(["aplay", "-q", str(test_file)], check=False)
                        else:
                            warn("No audio player available for test")

                        test_file.unlink()
                    else:
                        warn("Could not generate test audio")
                except Exception as e:
                    warn(f"Could not test TTS: {e}")
    else:
        dry("Test TTS with sample audio")

    # --- Print backup info ---

    if not dry_run:
        backup.print_restore_instructions()

    # --- Done! ---

    action = "Upgrade" if upgrade else "Installation"

    print()
    print("========================================")
    if dry_run:
        print(f"{Colors.CYAN}  Dry Run Complete - No changes made{Colors.NC}")
        print("========================================")
        print()
        if upgrade:
            print("Run without --dry-run to upgrade.")
        else:
            print("Run without --dry-run to install.")
    else:
        print(f"{Colors.GREEN}  {action} Complete!{Colors.NC}")
        print("========================================")
        print()
        if upgrade:
            print("Hooks and commands have been updated to the latest version.")
            print("Your settings.json configuration was preserved.")
            if command_exists("claude-tts"):
                print()
                print("Quick check: claude-tts status")
        else:
            print("Next steps:")
            print("  1. Start a new Claude Code session")
            print("  2. Claude's responses will now be spoken aloud")
            print("  3. Use /tts-mute to temporarily silence TTS")
            print("  4. Use /tts-unmute to re-enable TTS")
        print()
        print("Configuration:")
        print("  CLI:      claude-tts (via uv tool)")
        print(f"  Hook:     {HOOKS_DIR / 'speak-response.sh'}")
        print(f"  Settings: {SETTINGS_FILE}")
        print(f"  Voice:    {VOICE_FILE}")
        print()
        print("Useful commands:")
        print("  claude-tts status           Show session status")
        print("  claude-tts daemon start     Start the TTS daemon")
        print("  claude-tts speak 'hello'    Test TTS directly")
        print()
        print(f"Debug log: {TTS_CONFIG_DIR / 'debug.log'}")
        print()

        # Migrate legacy .sessions from config.json to sessions.d/
        _migrate_sessions_to_confd()

        # Flip the pre-9.23.0 mute defaults once, so upgraded installs speak in new sessions too
        _migrate_speak_by_default()

        # Keep the room lines an announcing install heard before speaker_lines existed
        _migrate_speaker_lines()

        # Record installed version
        set_installed_version(__version__)
        info(f"Version {__version__} recorded in config")

        if default_speed is not None:
            names = apply_default_speed(default_speed)
            success(f"Default speed {default_speed}x set for: {', '.join(names)}")
    print()


# --- Config Management ---


def apply_default_speed(speed: float) -> list[str]:
    """Set every persona's speed in config.json; returns the persona names changed."""
    config = load_config()
    names = list(config.get("personas", {}))
    for name in names:
        config["personas"][name]["speed"] = speed
    save_config(config)
    return names


def _migrate_sessions_to_confd() -> None:
    """Migrate legacy .sessions from config.json to sessions.d/ files.

    Idempotent: skips sessions that already have a file in sessions.d/.
    Removes the .sessions key from config.json when done.
    """
    if not TTS_CONFIG_FILE.exists():
        return

    with open(TTS_CONFIG_FILE) as f:
        config = json.load(f)

    sessions = config.get("sessions", {})
    if not sessions:
        return

    TTS_SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    migrated = 0

    for session_id, session_data in sessions.items():
        session_file = TTS_SESSIONS_DIR / f"{session_id}.json"
        if session_file.exists():
            continue  # Already migrated
        with open(session_file, "w") as f:
            json.dump(session_data, f, indent=2)
        migrated += 1

    # Remove .sessions from config.json
    if "sessions" in config:
        del config["sessions"]
        with open(TTS_CONFIG_FILE, "w") as f:
            json.dump(config, f, indent=2)

    if migrated > 0:
        success(f"Migrated {migrated} session(s) from config.json to sessions.d/")
    else:
        info("Sessions already migrated to sessions.d/")


def _migrate_speak_by_default() -> None:
    """Flip the pre-9.23.0 mute defaults once, so new sessions speak on upgraded installs too.

    Installs before 9.23.0 shipped ``default_muted: true``, and the old install toggle could leave
    the global ``muted`` flag true. 9.23.0 changed the shipped default but never touched existing
    config files, so every room JMO rebuilt after upgrading started silent (2026-09-30). Gated by
    the config ``version`` key, 1 -> 2, so it runs once; a later ``claude-tts mute --all`` is kept
    because it writes a file that is already at version 2. Session files are not touched: a session
    muted by hand stays muted. It writes the old keys only: a config still at version 1 is from
    before mutes.d (9.100.0), and mutes.d's one-time migration reads these keys after it.
    """
    if not TTS_CONFIG_FILE.exists():
        return
    from claude_code_tts.config import voice_lock

    with voice_lock():  # it writes the global mute, a part of the bridge's let_rev
        config = load_config()
        try:
            stored_version = int(config.get("version", 1))
        except (TypeError, ValueError):
            stored_version = 1
        if stored_version >= CONFIG_VERSION:
            return

        flipped = [key for key in ("default_muted", "muted") if config.get(key)]
        for key in flipped:
            config[key] = False
        config["version"] = CONFIG_VERSION
        save_config(config)

    if flipped:
        success(f"New sessions now speak: {' and '.join(flipped)} came from before 9.23.0 and are now false")
        info("Sessions muted one by one stay muted. To start every session silent: claude-tts mute --all")
    else:
        info(f"Config version {CONFIG_VERSION}: new sessions speak")


def _migrate_speaker_lines() -> None:
    """Write `speaker_lines: ["rooms"]` once into a config that announces and has no rules.

    9.51.0 to 9.54.1 spoke "<name> of house <house> in room <room>" for owner--house--room ids
    with no setting; from 9.55.0 the line comes from `speaker_lines` and the shipped default is
    none. A config that already speaks announcements keeps what it heard. The key being present
    is what makes this run once: a later `"speaker_lines": []` is kept.
    """
    if not TTS_CONFIG_FILE.exists():
        return
    config = load_config()
    if "speaker_lines" in config:
        return
    if "announce" not in str(config.get("queue", {}).get("speaker_transition", "")):
        return
    config["speaker_lines"] = ["rooms"]
    save_config(config)
    info('speaker_lines set to ["rooms"]: announcements keep the owner--house--room lines (see claude-tts name)')


# Bumped when an upgrade must rewrite something in an existing config.json once.
# 2: new sessions speak (9.23.0 changed the shipped default; _migrate_speak_by_default flips old files)
CONFIG_VERSION = 2

DEFAULT_CONFIG = {
    "version": CONFIG_VERSION,
    "mode": "direct",  # "direct" = immediate playback, "queue" = daemon handles playback
    "active_persona": "claude-prime",
    "muted": False,
    "default_muted": False,  # New sessions speak; true (or `claude-tts mute --all`) starts them silent
    "fallback_tell": "Spare voice standing in.",  # said by the Piper spare before a reply its engine could not make; "" = silent
    "pronounce": {},  # word -> how it is said, for every voice: {"kubectl": "cube control"}; claude-tts pronounce
    "queue": {
        "max_depth": 20,
        "max_age_seconds": 300,
        "speaker_transition": "chime",  # "chime", "announce", "none"
        "coalesce_rapid_ms": 500,
        "idle_poll_ms": 100,
        "worker_idle_unload_s": 1800,  # loaded sherpa/mlx models are released after this long unused; 0 = never
        "prefetch_next": True,  # synthesize the next message while the current one plays
        "normalize_dbfs": -16,  # speech level every WAV is brought to, so engines match; null disables
    },
    # The TLDL reel (reel.py): a minute of highlights of what a person's hold kept from them.
    "reel": {
        "enabled": True,
        "every_unheard": 50,  # a reel is due at this many unheard replies ...
        "after_s": 7200,  # ... or this long into the hold, whichever comes first
        "min_gap_s": 3600,  # at most one reel this often
        "max_words": 150,  # about 60 seconds spoken
        "max_candidates": 120,  # the newest candidate plays one reel reads
        "mind_url": "",  # a local OpenAI-shaped chat endpoint that cuts the plays; "" = the rooms' own words
        "mind_model": "",
        "mind_timeout_s": 120,
        "persona": "",  # "" = active_persona
        "keep_days": 7,  # a hold file is deleted this long after its hold ends; a reel's words are kept
    },
    "sounds": {
        "enabled": False,
        "volume": 0.5,
        "events": {
            "thinking": None,
            "ready": None,
            "error": "alert",
            "muted": "beep",
            "unmuted": "beep",
        },
    },
    "personas": {
        "claude-prime": {
            "description": "The original Claude voice - fast and chipmunky",
            "voice": "en_US-hfc_male-medium",
            "speed": 2.0,
            "speed_method": "playback",
            "max_chars": 10000,
            "ai_type": "claude",
        },
        "claude-chill": {
            "description": "Relaxed Claude - natural pitch, slower pace",
            "voice": "en_US-hfc_male-medium",
            "speed": 1.5,
            "speed_method": "length_scale",
            "max_chars": 10000,
            "ai_type": "claude",
        },
        "code-reviewer": {
            "description": "For code review agents - authoritative pace",
            "voice": "en_US-hfc_male-medium",
            "speed": 1.8,
            "speed_method": "length_scale",
            "max_chars": 5000,
            "ai_type": "claude",
        },
    },
}


def load_config() -> dict:
    """Load config from file or return defaults."""
    if TTS_CONFIG_FILE.exists():
        with open(TTS_CONFIG_FILE) as f:
            return json.load(f)
    return DEFAULT_CONFIG.copy()


def save_config(config: dict) -> None:
    """Save config to file, atomically: a reader (the daemon, the bridge's let_rev) never sees half of it."""
    from claude_code_tts.config import atomic_write_json

    TTS_SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_json(TTS_CONFIG_FILE, config)


def toggle_global_mute() -> bool:
    """Flip config.json's global `muted` (the menu's mute entry) under the voice lock; returns the new state.

    The global mute is the mute of every session with no flag of its own, so it is part of the
    bridge's let_rev (config.voice_marks) and its writer takes config.voice_lock, as every other
    mute does (codex-tts, 12-05: a page's stale let list passed the compare after this toggle).
    9.100.0: the global mute lives in mutes.d, flipped by the mute authority (mutes.py);
    RuntimeError when it was not applied.
    """
    from claude_code_tts import mutes

    out = mutes.run(mutes.toggle_all_op())  # carries the state read now, so a replay never flips it back
    if not out.get("ok"):
        raise RuntimeError(f"global mute not changed: {out.get('reason')}")
    return bool(out["result"]["muted"])


def get_installed_version() -> str | None:
    """Get the currently installed version from config."""
    config = load_config()
    return config.get("installed_version")


def set_installed_version(version: str) -> None:
    """Set the installed version in config."""
    config = load_config()
    config["installed_version"] = version
    config["installed_at"] = datetime.now().isoformat()
    save_config(config)


def get_file_hash(filepath: Path) -> str:
    """Get MD5 hash of a file for change detection."""
    if not filepath.exists():
        return ""
    with open(filepath, "rb") as f:
        return hashlib.md5(f.read()).hexdigest()[:8]


def check_for_updates() -> dict:
    """Check if installed files differ from repo files."""
    results: dict[str, Any] = {
        "installed_version": get_installed_version(),
        "repo_version": __version__,
        "files": {},
    }

    # Files to check
    for name, repo, installed in _manifest_entries():
        installed_hash = get_file_hash(installed)
        repo_hash = get_file_hash(repo)

        if not installed.exists():
            status = "not_installed"
        elif installed_hash == repo_hash:
            status = "current"
        else:
            status = "outdated"

        results["files"][name] = {
            "status": status,
            "installed_hash": installed_hash,
            "repo_hash": repo_hash,
        }

    # Overall status
    statuses = [f["status"] for f in results["files"].values()]
    if "not_installed" in statuses:
        results["overall"] = "not_installed"
    elif "outdated" in statuses:
        results["overall"] = "outdated"
    else:
        results["overall"] = "current"

    return results


def do_check() -> None:
    """Check installation status and version."""
    print()
    print("========================================")
    print("  Claude Code TTS - Version Check")
    print("========================================")
    print()

    results = check_for_updates()

    print(f"Repo version:      {results['repo_version']}")
    print(f"Installed version: {results['installed_version'] or 'unknown'}")
    print()

    print("File status:")
    for name, info in results["files"].items():
        if info["status"] == "current":
            status_str = f"{Colors.GREEN}current{Colors.NC}"
        elif info["status"] == "outdated":
            status_str = f"{Colors.YELLOW}outdated{Colors.NC}"
        else:
            status_str = f"{Colors.RED}not installed{Colors.NC}"
        print(f"  {name}: {status_str}")

    print()
    if results["overall"] == "current":
        print(f"{Colors.GREEN}Everything is up to date!{Colors.NC}")
    elif results["overall"] == "outdated":
        print(f"{Colors.YELLOW}Updates available. Run: claude-tts-install --upgrade{Colors.NC}")
    else:
        print(f"{Colors.RED}TTS not installed. Run: claude-tts-install --install{Colors.NC}")
    print()


def prompt_choice(prompt: str, options: list[str], default: int = 0) -> int:
    """Prompt user to choose from options. Returns index."""
    print(f"\n{prompt}")
    for i, opt in enumerate(options):
        marker = ">" if i == default else " "
        print(f"  {marker} [{i + 1}] {opt}")
    print()

    while True:
        try:
            choice = input(f"Enter choice [1-{len(options)}] (default: {default + 1}): ").strip()
            if not choice:
                return default
            idx = int(choice) - 1
            if 0 <= idx < len(options):
                return idx
            print(f"Please enter a number between 1 and {len(options)}")
        except ValueError:
            print("Please enter a valid number")
        except KeyboardInterrupt:
            print("\nCancelled.")
            sys.exit(0)


def prompt_string(prompt: str, default: str = "") -> str:
    """Prompt user for a string value."""
    default_str = f" [{default}]" if default else ""
    try:
        value = input(f"{prompt}{default_str}: ").strip()
        return value if value else default
    except KeyboardInterrupt:
        print("\nCancelled.")
        sys.exit(0)


def prompt_float(prompt: str, default: float) -> float:
    """Prompt user for a float value."""
    while True:
        try:
            value = input(f"{prompt} [{default}]: ").strip()
            if not value:
                return default
            return float(value)
        except ValueError:
            print("Please enter a valid number")
        except KeyboardInterrupt:
            print("\nCancelled.")
            sys.exit(0)


def do_manage_personas() -> None:
    """Interactive persona management."""
    config = load_config()

    while True:
        print()
        print("========================================")
        print("  Persona Management")
        print("========================================")
        print()
        print(f"Active persona: {Colors.GREEN}{config['active_persona']}{Colors.NC}")
        print()
        print("Available personas:")
        for name, persona in config["personas"].items():
            active = " (active)" if name == config["active_persona"] else ""
            desc = persona.get("description", "No description")
            ai_type = persona.get("ai_type", "claude")
            ai_badge = f"[{ai_type}]" if ai_type else ""
            print(f"  - {name}{active} {ai_badge}: {desc}")

        choice = prompt_choice(
            "What would you like to do?",
            [
                "Switch active persona",
                "Create new persona",
                "Edit persona",
                "Delete persona",
                "Back to main menu",
            ],
            default=4,
        )

        if choice == 0:  # Switch
            personas = list(config["personas"].keys())
            idx = prompt_choice("Select persona:", personas)
            config["active_persona"] = personas[idx]
            save_config(config)
            success(f"Switched to {personas[idx]}")

        elif choice == 1:  # Create
            print()
            name = prompt_string("Persona name (e.g., 'my-voice')")
            if not name:
                warn("Name cannot be empty")
                continue
            if name in config["personas"]:
                warn(f"Persona '{name}' already exists")
                continue

            desc = prompt_string("Description", "Custom persona")
            ai_idx = prompt_choice("AI type:", ["Claude", "Gemini"], default=0)
            ai_type = "claude" if ai_idx == 0 else "gemini"
            speed = prompt_float("Speed multiplier", 2.0)
            method_idx = prompt_choice(
                "Speed method:",
                ["playback (chipmunk, macOS only)", "length_scale (natural pitch)"],
            )
            method = "playback" if method_idx == 0 else "length_scale"
            max_chars = int(prompt_float("Max characters", 10000))

            config["personas"][name] = {
                "description": desc,
                "voice": "en_US-hfc_male-medium",
                "speed": speed,
                "speed_method": method,
                "max_chars": max_chars,
                "ai_type": ai_type,
            }
            save_config(config)
            success(f"Created persona '{name}'")

        elif choice == 2:  # Edit
            personas = list(config["personas"].keys())
            idx = prompt_choice("Select persona to edit:", personas)
            name = personas[idx]
            persona = config["personas"][name]

            print(f"\nEditing '{name}' (press Enter to keep current value)")
            persona["description"] = prompt_string("Description", persona.get("description", ""))
            persona["speed"] = prompt_float("Speed", persona["speed"])
            method_idx = prompt_choice(
                "Speed method:",
                ["playback (chipmunk)", "length_scale (natural)"],
                default=0 if persona["speed_method"] == "playback" else 1,
            )
            persona["speed_method"] = "playback" if method_idx == 0 else "length_scale"
            persona["max_chars"] = int(prompt_float("Max chars", persona["max_chars"]))

            save_config(config)
            success(f"Updated persona '{name}'")

        elif choice == 3:  # Delete
            personas = list(config["personas"].keys())
            if len(personas) <= 1:
                warn("Cannot delete the last persona")
                continue
            idx = prompt_choice("Select persona to delete:", personas)
            name = personas[idx]
            if name == config["active_persona"]:
                warn("Cannot delete the active persona. Switch to another first.")
                continue

            confirm = prompt_string(f"Type '{name}' to confirm deletion")
            if confirm == name:
                del config["personas"][name]
                save_config(config)
                success(f"Deleted persona '{name}'")
            else:
                info("Deletion cancelled")

        elif choice == 4:  # Back
            break


# --- Voice Download ---

def get_installed_voices() -> set[str]:
    """Get set of already installed voice model names."""
    installed = set()
    if VOICES_DIR.exists():
        for f in VOICES_DIR.glob("*.onnx"):
            # Remove .onnx extension to get voice name
            installed.add(f.stem)
    return installed


def download_voice(voice_name: str, path_segment: str, dry_run: bool = False) -> bool:
    """Download a voice model from Hugging Face."""
    onnx_url = f"{HF_VOICES_BASE}/{path_segment}/{voice_name}.onnx"
    json_url = f"{HF_VOICES_BASE}/{path_segment}/{voice_name}.onnx.json"

    onnx_file = VOICES_DIR / f"{voice_name}.onnx"
    json_file = VOICES_DIR / f"{voice_name}.onnx.json"

    if onnx_file.name not in PIPER_SHA256 or json_file.name not in PIPER_SHA256:
        error(f"{voice_name} has no pinned SHA-256 in piper_pins.py; refusing an unverified download")
        return False

    if dry_run:
        dry(f"Download {voice_name}.onnx (~60MB)")
        dry(f"Download {voice_name}.onnx.json")
        return True

    VOICES_DIR.mkdir(parents=True, exist_ok=True)

    try:
        download_file(onnx_url, onnx_file, min_bytes=1_000_000, sha256=PIPER_SHA256[onnx_file.name])
        download_file(json_url, json_file, sha256=PIPER_SHA256[json_file.name])
        return True
    except Exception as e:
        error(f"Failed to download {voice_name}: {e}")
        # Clean up partial downloads
        if onnx_file.exists():
            onnx_file.unlink()
        if json_file.exists():
            json_file.unlink()
        return False


PREVIEW_SAMPLES = [
    "Hello! This is what I sound like. Pretty cool, right?",
    "I can read your code comments and explain what's happening.",
    "Let me help you debug that tricky issue you've been working on.",
]


def preview_voice(voice_name: str, speed: float = 1.5) -> bool:
    """Play a preview of a voice. Returns True if successful."""
    voice_file = VOICES_DIR / f"{voice_name}.onnx"

    if not voice_file.exists():
        warn(f"Voice {voice_name} is not installed")
        return False

    if not command_exists("piper"):
        warn("Piper is not installed - cannot preview")
        return False

    # Pick a random sample
    sample_text = random.choice(PREVIEW_SAMPLES)

    info(f"Previewing {voice_name}...")
    print(f"  \"{sample_text}\"")

    # Generate and play audio
    test_file = Path("/tmp/claude_tts_preview.wav")
    try:
        # Use length_scale for natural pitch preview
        length_scale = str(1.0 / speed)
        subprocess.run(
            ["piper", "--model", str(voice_file), "--length_scale", length_scale,
             "--output_file", str(test_file)],
            input=sample_text,
            text=True,
            capture_output=True,
            check=True,
        )

        if test_file.exists():
            # Play with appropriate player
            if PLATFORM == "macos" and command_exists("afplay"):
                subprocess.run(["afplay", str(test_file)], check=False)
            elif command_exists("paplay"):
                subprocess.run(["paplay", str(test_file)], check=False)
            elif command_exists("aplay"):
                subprocess.run(["aplay", "-q", str(test_file)], check=False)
            else:
                warn("No audio player available")
                return False

            test_file.unlink()
            return True
        else:
            warn("Failed to generate preview audio")
            return False
    except subprocess.CalledProcessError as e:
        warn(f"Piper failed: {e}")
        return False
    except Exception as e:
        warn(f"Preview failed: {e}")
        return False


def create_persona_from_voice(
    voice_name: str,
    gender: str,
    description: str,
    ai_type: str = "claude",
    config: dict | None = None,
) -> str:
    """Create a persona for a downloaded voice. Returns persona name."""
    if config is None:
        config = load_config()

    # Generate persona name from voice
    # e.g., "en_US-amy-medium" -> "amy" or "gemini-amy" if for gemini
    parts = voice_name.split("-")
    base_name = parts[1] if len(parts) > 1 else voice_name

    if ai_type == "gemini":
        persona_name = f"gemini-{base_name}"
    else:
        persona_name = base_name

    # Avoid duplicates
    if persona_name in config["personas"]:
        persona_name = f"{persona_name}-{parts[2]}" if len(parts) > 2 else f"{persona_name}-new"

    # Set speed based on gender preference (male faster for claude style)
    default_speed = 2.0 if gender == "male" else 1.8

    config["personas"][persona_name] = {
        "description": description,
        "voice": voice_name,
        "speed": default_speed,
        "speed_method": "playback" if PLATFORM == "macos" else "length_scale",
        "max_chars": 10000,
        "ai_type": ai_type,
    }

    save_config(config)
    return persona_name


def do_preview_voices() -> None:
    """Preview installed voices."""
    print()
    print("========================================")
    print("  Voice Preview")
    print("========================================")

    installed = get_installed_voices()

    if not installed:
        warn("No voices installed yet. Download some first!")
        return

    print(f"\nInstalled voices: {len(installed)}")
    print()

    # Build list of installed voices with info from AVAILABLE_VOICES
    voice_options = []
    for voice in AVAILABLE_VOICES:
        name, gender, quality, desc, path = voice
        if name in installed:
            gender_icon = "F" if gender == "female" else "M"
            voice_options.append((name, f"[{gender_icon}] {desc} ({quality})"))

    # Add any installed voices not in our curated list
    for name in installed:
        if not any(v[0] == name for v in AVAILABLE_VOICES):
            voice_options.append((name, f"[?] {name} (custom)"))

    display_options = [opt[1] for opt in voice_options]
    display_options.append("Back")

    choice = prompt_choice("Select voice to preview:", display_options)

    if choice == len(display_options) - 1:  # Back
        return

    voice_name = voice_options[choice][0]
    preview_voice(voice_name)

    # Offer to preview again
    again = prompt_choice("Preview another voice?", ["Yes", "No"], default=1)
    if again == 0:
        do_preview_voices()


def do_download_named_voices(names: list[str], dry_run: bool = False) -> int:
    """Download the named voices from the curated list without prompting.

    Returns the number of voices that are missing afterwards, so a scripted
    caller (or a daemon log line) can tell whether it worked.
    """
    by_name = {v[0]: v for v in AVAILABLE_VOICES}
    installed = get_installed_voices()
    missing_after = 0
    for name in names:
        if name in installed:
            success(f"{name} already installed")
            continue
        voice = by_name.get(name)
        if voice is None:
            error(f"{name} is not in the curated voice list")
            info("Known voices: " + ", ".join(sorted(by_name)))
            missing_after += 1
            continue
        info(f"Downloading {name}...")
        if download_voice(name, voice[4], dry_run=dry_run):
            success(f"{name} {'would be downloaded' if dry_run else 'downloaded'} to {VOICES_DIR}")
        else:
            missing_after += 1
    return missing_after


def do_download_voices() -> None:
    """Interactive voice download menu."""
    print()
    print("========================================")
    print("  Voice Model Downloader")
    print("========================================")

    installed = get_installed_voices()

    print(f"\nInstalled voices: {len(installed)}")
    print(f"Voice directory: {VOICES_DIR}")
    print()

    # Filter options
    filter_choice = prompt_choice(
        "Filter voices by:",
        [
            "All voices",
            "Female voices only",
            "Male voices only",
            "Not installed only",
            "Preview installed voices",
        ],
        default=3,
    )

    # Handle preview option
    if filter_choice == 4:
        do_preview_voices()
        return

    # Apply filter
    voices_to_show = []
    for voice in AVAILABLE_VOICES:
        name, gender, quality, desc, path = voice
        is_installed = name in installed

        if filter_choice == 1 and gender != "female":
            continue
        if filter_choice == 2 and gender != "male":
            continue
        if filter_choice == 3 and is_installed:
            continue

        voices_to_show.append(voice)

    if not voices_to_show:
        info("No voices match the filter (all may already be installed)")
        return

    # Build display list
    display_options = []
    for name, gender, quality, desc, _path in voices_to_show:
        is_installed = name in installed
        status = f"{Colors.GREEN}[installed]{Colors.NC}" if is_installed else ""
        gender_icon = "F" if gender == "female" else "M"
        display_options.append(f"[{gender_icon}] {desc} ({quality}) {status}")

    display_options.append("Download ALL listed voices")
    display_options.append("Back to main menu")

    choice = prompt_choice("Select voice to download:", display_options)

    if choice == len(display_options) - 1:  # Back
        return
    elif choice == len(display_options) - 2:  # Download all
        ai_type = prompt_choice(
            "What AI are these voices for?",
            ["Claude (male voices)", "Gemini (female voices)", "Both / Mixed"],
            default=2,
        )

        for voice in voices_to_show:
            name, gender, quality, desc, path = voice
            if name in installed:
                info(f"Skipping {name} (already installed)")
                continue

            info(f"Downloading {name}...")
            if download_voice(name, path):
                # Determine AI type for persona
                if ai_type == 0:
                    voice_ai = "claude"
                elif ai_type == 1:
                    voice_ai = "gemini"
                else:
                    # Auto-assign: male=claude, female=gemini
                    voice_ai = "claude" if gender == "male" else "gemini"

                persona = create_persona_from_voice(name, gender, desc, voice_ai)
                success(f"Downloaded and created persona: {persona}")

    else:  # Single voice
        voice = voices_to_show[choice]
        name, gender, quality, desc, path = voice

        if name in installed:
            info(f"{name} is already installed")
            # Offer preview or persona creation
            action = prompt_choice(
                "What would you like to do?",
                ["Preview this voice", "Create a persona", "Back"],
                default=0,
            )
            if action == 0:  # Preview
                preview_voice(name)
            elif action == 1:  # Create persona
                ai_type = prompt_choice(
                    "AI type for this persona?",
                    ["Claude", "Gemini"],
                    default=0 if gender == "male" else 1,
                )
                persona = create_persona_from_voice(
                    name, gender, desc, "claude" if ai_type == 0 else "gemini"
                )
                success(f"Created persona: {persona}")
            return

        ai_type = prompt_choice(
            "AI type for this persona?",
            ["Claude", "Gemini"],
            default=0 if gender == "male" else 1,
        )

        if download_voice(name, path):
            persona = create_persona_from_voice(
                name, gender, desc, "claude" if ai_type == 0 else "gemini"
            )
            success(f"Downloaded and created persona: {persona}")


def do_bootstrap_from_config(config_path: Path) -> None:
    """Bootstrap installation from a config file - downloads all required voices."""
    print()
    print("========================================")
    print("  Bootstrap from Config")
    print("========================================")
    print()

    if not config_path.exists():
        die(f"Config file not found: {config_path}")

    with open(config_path) as f:
        config = json.load(f)

    info(f"Loading config from {config_path}")

    # Get all unique voices from personas
    voices_needed = set()
    for _name, persona in config.get("personas", {}).items():
        voice = persona.get("voice")
        if voice:
            voices_needed.add(voice)

    info(f"Found {len(voices_needed)} unique voice(s) in config")

    # Check which need downloading
    installed = get_installed_voices()
    to_download = voices_needed - installed

    if not to_download:
        success("All required voices are already installed")
    else:
        info(f"Need to download {len(to_download)} voice(s)")
        for voice_name in to_download:
            # Find voice in available list
            voice_info = None
            for v in AVAILABLE_VOICES:
                if v[0] == voice_name:
                    voice_info = v
                    break

            if voice_info:
                name, gender, quality, desc, path = voice_info
                info(f"Downloading {name}...")
                if download_voice(name, path):
                    success(f"Downloaded {name}")
                else:
                    error(f"Failed to download {name}")
            else:
                warn(f"Voice {voice_name} not in curated list, skipping")

    # Copy config to TTS config location
    info("Installing config...")
    TTS_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    TTS_SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    shutil.copy(config_path, TTS_CONFIG_FILE)
    success(f"Config installed to {TTS_CONFIG_FILE}")

    print()
    success("Bootstrap complete!")


def do_interactive() -> None:
    """Interactive main menu."""
    print()
    print("========================================")
    print("  Claude Code TTS - Interactive Setup")
    print("========================================")

    # Check current state
    is_installed = (HOOKS_DIR / "speak-response.sh").exists()
    has_config = TTS_CONFIG_FILE.exists()

    if is_installed:
        print(f"\n{Colors.GREEN}TTS is installed{Colors.NC}")
        if has_config:
            config = load_config()
            print(f"Active persona: {config['active_persona']}")
            print(f"Muted: {config['muted']}")
    else:
        print(f"\n{Colors.YELLOW}TTS is not installed{Colors.NC}")

    options = []
    actions = []

    if not is_installed:
        options.append("Install Claude Code TTS")
        actions.append("install")
    else:
        options.append("Upgrade to latest version")
        actions.append("upgrade")

    options.append("Manage personas")
    actions.append("personas")

    options.append("Download new voices")
    actions.append("voices")

    if is_installed:
        options.append("Toggle mute/unmute")
        actions.append("mute")

    options.append("Uninstall")
    actions.append("uninstall")

    options.append("Exit")
    actions.append("exit")

    choice = prompt_choice("What would you like to do?", options)
    action = actions[choice]

    if action == "install":
        do_install(dry_run=False, upgrade=False)
    elif action == "upgrade":
        do_install(dry_run=False, upgrade=True)
    elif action == "personas":
        do_manage_personas()
        do_interactive()  # Return to main menu
    elif action == "voices":
        do_download_voices()
        do_interactive()  # Return to main menu
    elif action == "mute":
        state = "muted" if toggle_global_mute() else "unmuted"
        success(f"TTS is now {state}")
        do_interactive()  # Return to main menu
    elif action == "uninstall":
        confirm = prompt_string("Type 'uninstall' to confirm")
        if confirm == "uninstall":
            do_uninstall(dry_run=False)
        else:
            info("Uninstall cancelled")
            do_interactive()
    elif action == "exit":
        print("\nGoodbye!")
        sys.exit(0)


# --- Sherpa-onnx backend bootstrap ---

# Heuristic minimum free space for the sherpa venv (~77 MB observed on macOS)
# plus headroom for a small first model under sherpa-models/. Real models
# range from ~30 MB (kitten) to ~450 MB (libritts), so this is the floor for
# "install just sherpa", not "install sherpa + a real model."
SHERPA_VENV_MIN_FREE_MB = 200


def _sherpa_paths() -> tuple[Path, Path, Path]:
    """Return (venv_dir, venv_python, models_dir) without importing them.

    We resolve these locally rather than importing config.py because install.py
    is structured to be runnable as a standalone script (`python install.py`)
    even when the package isn't fully importable yet.
    """
    home = Path.home()
    tts_dir = home / ".claude-tts"
    venv = tts_dir / "venvs" / "sherpa"
    return venv, venv / "bin" / "python", tts_dir / "sherpa-models"


def _free_mb(path: Path) -> int:
    """Free space at `path` (or its nearest existing parent) in megabytes."""
    p = path
    while not p.exists() and p != p.parent:
        p = p.parent
    try:
        usage = shutil.disk_usage(p)
        return usage.free // (1024 * 1024)
    except OSError:
        return -1


def _ask_yes_no(prompt: str, default_yes: bool = True, assume_yes: bool = False) -> bool:
    """Tiny y/N helper. assume_yes short-circuits to True (for --yes / scripts)."""
    if assume_yes:
        return True
    suffix = "[Y/n]" if default_yes else "[y/N]"
    try:
        ans = input(f"{prompt} {suffix} ").strip().lower()
    except EOFError:
        return default_yes
    if not ans:
        return default_yes
    return ans in ("y", "yes")


def _detect_onnx_providers(venv_python: Path) -> list[str]:
    """Probe the sherpa venv's onnxruntime for available execution providers.

    Returns provider names like 'CPUExecutionProvider', 'CoreMLExecutionProvider'.
    Returns [] if the probe fails for any reason — this is informational only,
    not load-bearing.
    """
    if not venv_python.is_file():
        return []
    try:
        result = subprocess.run(
            [str(venv_python), "-c",
             "import onnxruntime; "
             "print('\\n'.join(onnxruntime.get_available_providers()))"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode == 0:
            return [line.strip() for line in result.stdout.splitlines() if line.strip()]
    except (subprocess.SubprocessError, OSError):
        pass
    return []


def _verify_sherpa_import(venv_python: Path) -> tuple[bool, str]:
    """Verify the venv's sherpa-onnx is importable. Returns (ok, version_or_error)."""
    if not venv_python.is_file():
        return False, "venv python not found"
    try:
        result = subprocess.run(
            [str(venv_python), "-c",
             "import sherpa_onnx; print(sherpa_onnx.__version__)"],
            capture_output=True, text=True, timeout=15,
        )
        if result.returncode == 0:
            return True, result.stdout.strip()
        return False, result.stderr.strip()[:200]
    except (subprocess.SubprocessError, OSError) as e:
        return False, str(e)


def do_enable_sherpa(*, assume_yes: bool = False, dry_run: bool = False) -> int:
    """Bootstrap the sherpa-onnx backend in an isolated venv.

    Returns 0 on success, non-zero on failure. Designed to be re-runnable;
    if the venv already exists with a working sherpa_onnx, it reports that
    and exits without re-downloading.
    """
    venv_dir, venv_py, models_dir = _sherpa_paths()

    print(f"\n{Colors.MAGENTA}Sherpa-onnx TTS backend{Colors.NC}")
    print("=" * 60)
    print("Apache 2.0, runs locally, additive to existing personas.")
    print("Existing personas (claude-prime, claude-connery, etc.) are NOT")
    print("changed — sherpa is opt-in via voice_sherpa on a persona.\n")

    # 1. Idempotency check: already bootstrapped?
    if venv_py.is_file():
        ok, info_msg = _verify_sherpa_import(venv_py)
        if ok:
            success(f"sherpa-onnx already installed at {venv_dir} (v{info_msg})")
            providers = _detect_onnx_providers(venv_py)
            if providers:
                info(f"ONNX Runtime providers available: {', '.join(providers)}")
            print()
            print(f"  Models directory: {models_dir}")
            print("  (drop a model.onnx + tokens.txt under <id>/ to use it)")
            print()
            return 0
        else:
            warn(f"venv exists at {venv_dir} but sherpa_onnx import failed: {info_msg}")
            if not _ask_yes_no("Reinstall?", default_yes=True, assume_yes=assume_yes):
                return 1

    # 2. Preflight: uv on PATH?
    if not shutil.which("uv"):
        error("`uv` is required to bootstrap the sherpa venv but was not found on PATH.")
        print("  Install uv: https://docs.astral.sh/uv/getting-started/installation/")
        return 2

    # 3. Preflight: free disk
    parent = venv_dir.parent
    free = _free_mb(parent)
    if free >= 0 and free < SHERPA_VENV_MIN_FREE_MB:
        error(f"Only {free} MB free under {parent}; need at least {SHERPA_VENV_MIN_FREE_MB} MB.")
        return 3

    # 4. Show plan, confirm
    plat = detect_platform()
    print("This will:")
    print(f"  • Create a Python 3.12 venv at {venv_dir}")
    print("  • Install sherpa-onnx (~77 MB) into that venv")
    print(f"  • Create models directory at {models_dir}")
    print("  • Touch nothing outside ~/.claude-tts/")
    print()
    print(f"  Platform:    {plat}")
    if free >= 0:
        print(f"  Free disk:   {free} MB available")
    print()

    if dry_run:
        dry(f"uv venv {venv_dir} --python 3.12")
        dry(f"uv pip install --python {venv_py} sherpa-onnx")
        dry(f"mkdir -p {models_dir}")
        return 0

    if not _ask_yes_no(
        "Proceed with bootstrap?", default_yes=True, assume_yes=assume_yes
    ):
        info("Aborted by user. No changes made.")
        return 0

    # 5. Run the bootstrap
    info(f"Creating venv at {venv_dir}...")
    venv_dir.parent.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(
            ["uv", "venv", str(venv_dir), "--python", "3.12"],
            check=True, capture_output=True, text=True,
        )
    except subprocess.CalledProcessError as e:
        error(f"`uv venv` failed: {e.stderr.strip()[:300]}")
        return 4

    info("Installing sherpa-onnx into the venv...")
    try:
        subprocess.run(
            ["uv", "pip", "install", "--python", str(venv_py), "sherpa-onnx"],
            check=True, capture_output=True, text=True,
        )
    except subprocess.CalledProcessError as e:
        error(f"`uv pip install sherpa-onnx` failed: {e.stderr.strip()[:300]}")
        return 5

    # 6. Verify
    ok, info_msg = _verify_sherpa_import(venv_py)
    if not ok:
        error(f"Bootstrap completed but sherpa_onnx import failed: {info_msg}")
        return 6
    success(f"sherpa-onnx {info_msg} installed and verified.")

    # 7. Detect providers — informational
    providers = _detect_onnx_providers(venv_py)
    if providers:
        info(f"ONNX Runtime providers available: {', '.join(providers)}")
        if "CoreMLExecutionProvider" in providers:
            print("  (CoreML available on this Mac — sherpa-onnx will use it where models support it.)")

    # 8. Create models dir
    models_dir.mkdir(parents=True, exist_ok=True)
    info(f"Models directory ready at {models_dir}")

    # 9. Next steps
    print()
    print(f"{Colors.GREEN}Next steps:{Colors.NC}")
    print(f"  1. Drop a sherpa-onnx model under {models_dir}/<id>/")
    print("     Minimum: model.onnx + tokens.txt")
    print("  2. Configure a persona in ~/.claude-tts/config.json with:")
    print('       "voice_sherpa": "<id>"')
    print('       "speaker_sherpa": <int>   (multi-speaker models only)')
    print("  3. /tts-persona <name> --project   (in your target repo)")
    print()
    print("Curated model picklist + auto-download is the next slice.")
    print()
    return 0


# --- mlx-audio backend (additive, opt-in, Apple silicon) ---

MLX_VENV_MIN_FREE_MB = 3000
# mlx-audio[tts] brings the text front-ends the catalog's larger models need;
# misaki[en] is Kokoro's English G2P (it depends on espeak-ng, GPLv3, which
# the operator installs from PyPI here; this project does not redistribute it).
MLX_PACKAGES = ["mlx-audio[tts]", "misaki[en]"]


def _mlx_paths() -> tuple[Path, Path]:
    """Return (venv_dir, venv_python) for the mlx backend, resolved without importing config."""
    venv = Path.home() / ".claude-tts" / "venvs" / "mlx"
    return venv, venv / "bin" / "python"


def _mlx_platform_ok() -> bool:
    """MLX runs on Apple silicon only."""
    return platform.system() == "Darwin" and platform.machine() == "arm64"


def _verify_mlx_import(venv_python: Path) -> tuple[bool, str]:
    """Verify the venv's mlx-audio is importable. Returns (ok, version_or_error)."""
    if not venv_python.is_file():
        return False, "venv python not found"
    try:
        result = subprocess.run(
            [str(venv_python), "-c",
             "import mlx_audio; from importlib.metadata import version; print(version('mlx-audio'))"],
            capture_output=True, text=True, timeout=60,
        )
        if result.returncode == 0:
            return True, result.stdout.strip()
        return False, result.stderr.strip()[:200]
    except (subprocess.SubprocessError, OSError) as e:
        return False, str(e)


SPACY_EN_MODEL = "en_core_web_sm"


def _spacy_model_present(venv_python: Path) -> bool | None:
    """Whether spaCy's English model is installed in the venv; None when the probe itself fails."""
    try:
        result = subprocess.run(
            [str(venv_python), "-c",
             f"import spacy, sys; sys.exit(0 if spacy.util.is_package({SPACY_EN_MODEL!r}) else 1)"],
            capture_output=True, text=True, timeout=120,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    return None


# Printed by the venv's own spaCy, so the model version is the one its
# compatibility table pairs with the spaCy it will load into.
_SPACY_URL_PROBE = (
    "import importlib; from spacy import about; "
    "m = importlib.import_module('spacy.cli.download'); "
    f"v = m.get_version({SPACY_EN_MODEL!r}, m.get_compatibility()); "
    f"print(about.__download_url__ + '/' + m.get_model_filename({SPACY_EN_MODEL!r}, v))"
)


def _spacy_model_url(venv_python: Path) -> str | None:
    """The wheel URL spaCy itself would download for the venv's spaCy, or None."""
    try:
        result = subprocess.run(
            [str(venv_python), "-c", _SPACY_URL_PROBE],
            capture_output=True, text=True, timeout=120,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if result.returncode != 0 or not result.stdout.strip():
        return None
    url = result.stdout.strip().splitlines()[-1].strip()
    return url if url.startswith("https://") and url.endswith(".whl") else None


# spaCy publishes each model to a Hugging Face repo too, as the latest model
# version with a versionless filename that uv rejects; meta.json there names
# the version, so the wheel is renamed before it is installed. It is the
# second source when the GitHub release asset cannot be fetched.
SPACY_HF_REPO = "https://huggingface.co/spacy/{model}/resolve/main"


def _install_failure_summary(result: "subprocess.CompletedProcess[str]") -> str:
    """Why an install failed: uv's `error:` and `cause:` lines, else the output's tail."""
    text = (result.stderr or result.stdout or "").strip()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    why = [line for line in lines if line.lower().startswith(("error", "cause", "caused by"))]
    return " | ".join(why or lines[-4:])[:600]


def _download(url: str, dest: Path) -> str | None:
    """Fetch url to dest with curl. Returns None on success, else the reason.

    curl, not uv or urllib: on macOS it trusts the system keychain, so a
    network that inspects TLS with its own CA (uv saw "invalid peer
    certificate: UnknownIssuer" on one) still works, with no flag to know.
    """
    if not shutil.which("curl"):
        return "curl is not installed"
    try:
        result = subprocess.run(
            ["curl", "-fsSL", "--retry", "2", "--max-time", "600", "-o", str(dest), url],
            capture_output=True, text=True, timeout=900,
        )
    except (subprocess.SubprocessError, OSError) as e:
        return str(e)[:300]
    if result.returncode == 0 and dest.is_file():
        return None
    return (result.stderr.strip() or f"curl exit {result.returncode}")[:300]


def _spacy_hf_wheel(model: str, workdir: Path) -> tuple[Path | None, str]:
    """Download the Hugging Face copy of a spaCy model under its proper wheel name.

    Returns (path, "") or (None, reason).
    """
    meta = workdir / "meta.json"
    reason = _download(f"{SPACY_HF_REPO.format(model=model)}/meta.json", meta)
    if reason:
        return None, f"meta.json: {reason}"
    try:
        version = str(json.loads(meta.read_text()).get("version") or "")
    except (OSError, ValueError) as e:
        return None, f"meta.json unreadable: {e}"
    if not version or not version[0].isdigit():
        return None, f"meta.json names no version ({version!r})"
    wheel = workdir / f"{model}-{version}-py3-none-any.whl"
    reason = _download(f"{SPACY_HF_REPO.format(model=model)}/{model}-any-py3-none-any.whl", wheel)
    if reason:
        return None, reason
    return wheel, ""


def _ensure_spacy_model(venv_python: Path) -> bool:
    """Fetch spaCy's English model into the venv unless it is there.

    Kokoro's English text processing (misaki) asks spaCy to download it on
    first use, and spaCy's downloader shells out to pip. pip answers to the
    machine's pip config, and one that requires hashes (a common corporate
    default) refuses the wheel, which spaCy publishes without one. So the
    wheel URL is taken from spaCy's own compatibility table, downloaded
    with curl (which trusts the keychain) and installed as a local file
    with `uv pip`, the tool that installed mlx-audio, here where a failure
    can be seen, not at the first spoken message. If GitHub will not serve
    the asset, the Hugging Face copy is tried. Without a URL at all, the
    downloader is the fallback.
    """
    if _spacy_model_present(venv_python):
        success(f"spaCy {SPACY_EN_MODEL} already present")
        return True
    info(f"Fetching spaCy {SPACY_EN_MODEL} for Kokoro's English text processing...")
    url = _spacy_model_url(venv_python)
    if not url:
        warn("spaCy could not name the model wheel; using its own downloader, which runs pip")
        cmd = [str(venv_python), "-m", "spacy", "download", SPACY_EN_MODEL]
        return _run_spacy_install(cmd, "spaCy's downloader", by_hand=[" ".join(cmd)])

    by_hand = [
        f"curl -fsSL -o /tmp/{Path(url).name} {url} && "
        f"uv pip install --python {venv_python} /tmp/{Path(url).name}",
        "claude-tts-install --enable-mlx    # retries both sources",
    ]
    with tempfile.TemporaryDirectory(prefix="claude-tts-spacy-") as td:
        workdir = Path(td)
        wheel = workdir / Path(url).name
        reason = _download(url, wheel)
        if reason is None:
            if _run_spacy_install(["uv", "pip", "install", "--python", str(venv_python), str(wheel)],
                                  "spaCy's release on GitHub", by_hand=None):
                return True
        else:
            warn(f"spaCy model download from spaCy's release on GitHub failed: {reason}")
        info("Trying the Hugging Face copy instead...")
        hf_wheel, reason = _spacy_hf_wheel(SPACY_EN_MODEL, workdir)
        if hf_wheel is None:
            warn(f"spaCy model download from the Hugging Face copy failed: {reason}")
        elif _run_spacy_install(["uv", "pip", "install", "--python", str(venv_python), str(hf_wheel)],
                                "the Hugging Face copy", by_hand=None):
            return True
    print("  Kokoro English will not work until it is there. Fetch it by hand with:")
    for line in by_hand:
        print(f"    {line}")
    return False


def _run_spacy_install(cmd: list[str], where: str, *, by_hand: list[str] | None) -> bool:
    """Run one install attempt, report it, and print by_hand when given and it failed."""
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    except (subprocess.SubprocessError, OSError) as e:
        warn(f"spaCy model install from {where} did not run: {e}")
        result = None
    if result is not None and result.returncode == 0:
        success(f"spaCy {SPACY_EN_MODEL} installed from {where}")
        return True
    if result is not None:
        warn(f"spaCy model install from {where} failed (exit {result.returncode}): {_install_failure_summary(result)}")
    if by_hand:
        print("  Kokoro English will not work until it is there. Fetch it by hand with:")
        for line in by_hand:
            print(f"    {line}")
    return False


def do_enable_mlx(*, assume_yes: bool = False, dry_run: bool = False) -> int:
    """Bootstrap the mlx-audio backend in an isolated venv.

    Returns 0 on success, non-zero on failure; re-runnable, and reports
    instead of reinstalling when the venv already imports mlx-audio.
    Models are not downloaded here: `claude-tts mlx pull <id>` does that.
    """
    venv_dir, venv_py = _mlx_paths()

    print(f"\n{Colors.MAGENTA}mlx-audio TTS backend{Colors.NC}")
    print("=" * 60)
    print("MIT, runs locally on Apple silicon through MLX, additive to existing personas.")
    print("Existing personas are NOT changed; mlx is opt-in via voice_mlx on a persona.\n")

    if not _mlx_platform_ok():
        error(f"MLX needs macOS on Apple silicon; this is {platform.system()} {platform.machine()}.")
        print("  The sherpa-onnx backend (claude-tts-install --enable-sherpa) runs everywhere.")
        return 7

    if venv_py.is_file():
        ok, info_msg = _verify_mlx_import(venv_py)
        if ok:
            success(f"mlx-audio already installed at {venv_dir} (v{info_msg})")
            if not dry_run:
                _ensure_spacy_model(venv_py)
            print()
            print("  Fetch a model:   claude-tts mlx pull kokoro")
            print("  Try a voice:     claude-tts speak --voice-mlx kokoro --speaker-mlx af_heart \"hello\"")
            print()
            return 0
        warn(f"venv exists at {venv_dir} but mlx_audio import failed: {info_msg}")
        if not _ask_yes_no("Reinstall?", default_yes=True, assume_yes=assume_yes):
            return 1

    if not shutil.which("uv"):
        error("`uv` is required to bootstrap the mlx venv but was not found on PATH.")
        print("  Install uv: https://docs.astral.sh/uv/getting-started/installation/")
        return 2

    parent = venv_dir.parent
    free = _free_mb(parent)
    if free >= 0 and free < MLX_VENV_MIN_FREE_MB:
        error(f"Only {free} MB free under {parent}; need at least {MLX_VENV_MIN_FREE_MB} MB.")
        return 3

    print("This will:")
    print(f"  • Create a Python 3.12 venv at {venv_dir} (seeded with pip, which spaCy's downloader needs)")
    print(f"  • Install {' and '.join(MLX_PACKAGES)} into it (a few hundred MB)")
    print(f"  • Fetch spaCy's {SPACY_EN_MODEL} into it, for Kokoro's English text processing")
    print("  • Touch nothing outside ~/.claude-tts/")
    print("  • Download no models; `claude-tts mlx pull <id>` does that into the Hugging Face cache")
    print()
    if free >= 0:
        print(f"  Free disk:   {free} MB available")
    print()

    if dry_run:
        dry(f"uv venv {venv_dir} --python 3.12 --seed")
        dry(f"uv pip install --python {venv_py} {' '.join(MLX_PACKAGES)}")
        dry(f"curl -fsSL -o <{SPACY_EN_MODEL} wheel named by spaCy's compatibility table>; uv pip install --python {venv_py} <it>")
        return 0

    if not _ask_yes_no("Proceed with bootstrap?", default_yes=True, assume_yes=assume_yes):
        info("Aborted by user. No changes made.")
        return 0

    info(f"Creating venv at {venv_dir}...")
    venv_dir.parent.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(
            ["uv", "venv", str(venv_dir), "--python", "3.12", "--seed"],
            check=True, capture_output=True, text=True,
        )
    except subprocess.CalledProcessError as e:
        error(f"`uv venv` failed: {e.stderr.strip()[:300]}")
        return 4

    info(f"Installing {', '.join(MLX_PACKAGES)} into the venv (this is the slow step)...")
    try:
        subprocess.run(
            ["uv", "pip", "install", "--python", str(venv_py), *MLX_PACKAGES],
            check=True, capture_output=True, text=True,
        )
    except subprocess.CalledProcessError as e:
        error(f"`uv pip install` failed: {e.stderr.strip()[:300]}")
        return 5

    ok, info_msg = _verify_mlx_import(venv_py)
    if not ok:
        error(f"Bootstrap completed but mlx_audio import failed: {info_msg}")
        return 6
    success(f"mlx-audio {info_msg} installed and verified.")
    _ensure_spacy_model(venv_py)

    print()
    print(f"{Colors.GREEN}Next steps:{Colors.NC}")
    print("  1. claude-tts mlx list-available            # curated models with licenses")
    print("  2. claude-tts mlx pull kokoro               # fetch Kokoro (389 MB) before the daemon needs it")
    print('  3. claude-tts speak --voice-mlx kokoro --speaker-mlx af_heart "hello there"')
    print("  4. claude-tts persona add <name> --mlx kokoro --mlx-voice af_heart --project")
    print("  (no daemon restart: a new persona is live at once; its first message loads the model,")
    print("   a few seconds, and a restart only moves that load to daemon start)")
    print()
    return 0


# --- Main ---

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Install or uninstall Claude Code TTS",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  claude-tts-install                     # Interactive menu
  claude-tts-install --install           # Direct install
  claude-tts-install --upgrade           # Update to latest version
  claude-tts-install --check             # Check for updates
  claude-tts-install --version           # Show version info
  claude-tts-install --personas          # Manage personas
  claude-tts-install --voices            # Download new voice models
  claude-tts-install --preview           # Preview installed voices
  claude-tts-install --bootstrap config.json # Install from config file
  claude-tts-install --uninstall         # Remove TTS
        """,
    )
    parser.add_argument(
        "--install",
        action="store_true",
        help="Install TTS (non-interactive)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be done without making changes",
    )
    parser.add_argument(
        "--upgrade",
        action="store_true",
        help="Upgrade existing installation (updates hook and commands, preserves settings)",
    )
    parser.add_argument(
        "--personas",
        action="store_true",
        help="Manage personas interactively",
    )
    parser.add_argument(
        "--voices",
        action="store_true",
        help="Download new voice models from Hugging Face",
    )
    parser.add_argument(
        "--default-speed",
        type=float,
        metavar="X",
        help="With --install or --upgrade: set every persona's speed (0.5-4.0), e.g. 1.0 for normal",
    )
    parser.add_argument(
        "--voice",
        action="append",
        metavar="NAME",
        help="Download one named voice model without prompting (repeatable)",
    )
    parser.add_argument(
        "--preview",
        action="store_true",
        help="Preview installed voice models",
    )
    parser.add_argument(
        "--bootstrap",
        type=str,
        metavar="CONFIG",
        help="Bootstrap from config file (downloads required voices and installs config)",
    )
    parser.add_argument(
        "--uninstall",
        action="store_true",
        help="Remove Claude Code TTS completely",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="Show version information",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check if updates are available",
    )
    parser.add_argument(
        "--enable-sherpa",
        action="store_true",
        help="Bootstrap the sherpa-onnx TTS backend in an isolated venv (additive, opt-in)",
    )
    parser.add_argument(
        "--enable-mlx",
        action="store_true",
        help="Bootstrap the mlx-audio TTS backend in an isolated venv (additive, opt-in, Apple silicon)",
    )
    parser.add_argument(
        "--no-daemon-restart",
        action="store_true",
        help="Leave the running daemon alone; the caller restarts it (used by `just up`)",
    )
    parser.add_argument(
        "--yes", "-y",
        action="store_true",
        help="Assume yes to interactive prompts (for scripted / non-interactive use)",
    )

    args = parser.parse_args()
    if args.default_speed is not None and not 0.5 <= args.default_speed <= 4.0:
        parser.error("--default-speed must be between 0.5 and 4.0")

    # If any specific action is requested, do it directly
    if args.version:
        print(f"claude-code-tts version {__version__}")
        installed = get_installed_version()
        if installed:
            print(f"Installed version: {installed}")
        sys.exit(0)
    elif args.check:
        do_check()
    elif args.enable_sherpa:
        sys.exit(do_enable_sherpa(assume_yes=args.yes, dry_run=args.dry_run))
    elif args.enable_mlx:
        sys.exit(do_enable_mlx(assume_yes=args.yes, dry_run=args.dry_run))
    elif args.uninstall:
        do_uninstall(dry_run=args.dry_run)
    elif args.bootstrap:
        do_bootstrap_from_config(Path(args.bootstrap))
    elif args.upgrade:
        do_install(
            dry_run=args.dry_run, upgrade=True, default_speed=args.default_speed,
            restart_daemon=not args.no_daemon_restart,
        )
    elif args.install:
        do_install(
            dry_run=args.dry_run, upgrade=False, default_speed=args.default_speed,
            restart_daemon=not args.no_daemon_restart,
        )
    elif args.personas:
        do_manage_personas()
    elif args.voice:
        sys.exit(1 if do_download_named_voices(args.voice, dry_run=args.dry_run) else 0)
    elif args.voices:
        do_download_voices()
    elif args.preview:
        do_preview_voices()
    elif args.dry_run:
        do_install(dry_run=True, upgrade=False)
    else:
        # No args = interactive mode
        do_interactive()


if __name__ == "__main__":
    main()
