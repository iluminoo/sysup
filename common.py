"""Núcleo comum do sysup: caminhos, configuração, estado e parsing de progresso."""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

STAGES = ("pacman", "flatpak", "yay")
LABELS = {"pacman": "Pacman", "flatpak": "Flatpak", "yay": "yay (AUR)"}
ICONS = {
    "pacman": "package-x-generic-symbolic",
    "flatpak": "system-software-update-symbolic",
    "yay": "applications-utilities-symbolic",
}

_home = Path.home()
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", _home / ".config")) / "sysup"
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", _home / ".local" / "state")) / "sysup"
DATA_DIR = Path(os.environ.get("XDG_DATA_HOME", _home / ".local" / "share")) / "sysup"
LIB_DIR = Path(__file__).resolve().parent

CONFIG_FILE = CONFIG_DIR / "config.json"
STATE_FILE = STATE_DIR / "state.json"
HISTORY_FILE = STATE_DIR / "history.json"
SOCKET_FILE = STATE_DIR / "control.sock"
LOG_DIR = STATE_DIR / "logs"

DEFAULT_CONFIG: dict[str, Any] = {
    "auto_run": True,
    "start_delay": 45,
    "enabled": {name: True for name in STAGES},
    "noconfirm": True,
    "yay_devel": False,
    "notify": True,
    "keep_history": 50,
}

STATUS_LABELS = {
    "pending": "Aguardando",
    "running": "Atualizando",
    "paused": "Pausado",
    "success": "Concluído",
    "failed": "Falhou",
    "skipped": "Pulado",
    "cancelled": "Cancelado",
    "interrupted": "Interrompido",
}


def ensure_dirs() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        STATE_DIR.chmod(0o700)
    except OSError:
        pass


def atomic_json(path: Path, data: Any) -> None:
    """Escrita atômica: o leitor (GUI) nunca vê JSON pela metade."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def load_json(path: Path, fallback: Any) -> Any:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return fallback


def load_config() -> dict[str, Any]:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))  # cópia profunda
    saved = load_json(CONFIG_FILE, {})
    if isinstance(saved, dict):
        for key, value in saved.items():
            if key == "enabled" and isinstance(value, dict):
                cfg["enabled"].update({k: bool(v) for k, v in value.items() if k in STAGES})
            elif key in cfg:
                cfg[key] = value
    return cfg


def save_config(cfg: dict[str, Any]) -> None:
    ensure_dirs()
    atomic_json(CONFIG_FILE, cfg)


def new_stage() -> dict[str, Any]:
    return {
        "status": "pending",
        "started_at": None,
        "finished_at": None,
        "paused_total": 0.0,
        "paused_at": None,
        "elapsed": 0.0,
        "exit_code": None,
        "lines": 0,
        "items": 0,
        "total": 0,
        "bytes": 0,
        "expected_bytes": 0,
        "detail": "Aguardando a vez...",
        "error": None,
        "pid": None,
    }


def new_state() -> dict[str, Any]:
    return {
        "version": 1,
        "run_id": None,
        "phase": "idle",
        "trigger": None,
        "message": "Nenhuma atualização em andamento.",
        "started_at": None,
        "finished_at": None,
        "paused_total": 0.0,
        "paused_at": None,
        "current_stage": None,
        "stages": {name: new_stage() for name in STAGES},
    }


def load_state() -> dict[str, Any]:
    state = load_json(STATE_FILE, None)
    if not isinstance(state, dict) or "stages" not in state:
        return new_state()
    for name in STAGES:
        if name not in state["stages"]:
            state["stages"][name] = new_stage()
    return state


def elapsed(stage_or_state: dict[str, Any], now: float | None = None) -> float:
    now = now or time.time()
    start = stage_or_state.get("started_at")
    if not start:
        return 0.0
    end = stage_or_state.get("finished_at") or now
    paused = float(stage_or_state.get("paused_total") or 0.0)
    if stage_or_state.get("paused_at"):
        paused += now - float(stage_or_state["paused_at"])
    return max(0.0, float(end) - float(start) - paused)


def fmt_duration(seconds: float | None) -> str:
    if not seconds or seconds < 0:
        return "—"
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60:02d}s"
    return f"{seconds // 3600}h {(seconds % 3600) // 60:02d}m"


def fmt_when(ts: float | None) -> str:
    if not ts:
        return "—"
    return time.strftime("%d/%m %H:%M", time.localtime(ts))


def fmt_bytes(value: float | int | None) -> str:
    if not value:
        return "—"
    value = float(value)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}".replace(".", ",")
        value /= 1024
    return "—"


# --- parsing da saída dos gerenciadores -------------------------------------

_RE_COUNT = re.compile(r"\((\d+)\s*/\s*(\d+)\)")
_RE_PACKAGES = re.compile(r"\bPackages\s+\((\d+)\)", re.I)
_RE_DOWNLOAD = re.compile(r"Total Download Size:\s*([\d.,]+)\s*(B|KiB|MiB|GiB)\b", re.I)
_RE_SIZE = re.compile(r"\b(\d[\d.,]*)\s*(KiB|MiB|GiB|B)\b", re.I)
_RE_FLATPAK_ITEM = re.compile(r"^\s*(\d+)\.\s+\S")
_RE_ERROR = re.compile(r"\b(error|failed|fatal|critical)\b", re.I)
_UNITS = {"B": 1, "KIB": 1024, "MIB": 1024**2, "GIB": 1024**3}


def _to_float(text: str) -> float:
    text = text.strip()
    if "," in text and "." in text:
        text = text.replace(".", "").replace(",", ".")
    elif "," in text:
        text = text.replace(",", ".")
    try:
        return float(text)
    except ValueError:
        return 0.0


def size_to_bytes(value: str, unit: str) -> int:
    return int(_to_float(value) * _UNITS.get(unit.upper(), 1))


def new_stats() -> dict[str, Any]:
    return {
        "lines": 0,
        "items": 0,
        "total": 0,
        "bytes": 0,
        "expected_bytes": 0,
        "detail": "Preparando...",
        "error": None,
    }


def analyze_line(stage: str, line: str, stats: dict[str, Any]) -> None:
    """Extrai progresso/erros de uma linha de saída e atualiza `stats`."""
    stats["lines"] += 1
    stripped = line.strip()

    match = _RE_COUNT.search(stripped)
    if match:
        done, total = int(match.group(1)), int(match.group(2))
        stats["items"] = max(stats["items"], done)
        stats["total"] = max(stats["total"], total)

    match = _RE_PACKAGES.search(stripped)
    if match:
        stats["total"] = max(stats["total"], int(match.group(1)))

    match = _RE_DOWNLOAD.search(stripped)
    if match:
        stats["expected_bytes"] = size_to_bytes(match.group(1), match.group(2))

    if stage != "flatpak" and "%" in stripped and ".pkg.tar" in stripped:
        match = _RE_SIZE.search(stripped)
        if match:
            stats["bytes"] += size_to_bytes(match.group(1), match.group(2))

    if stage == "flatpak":
        match = _RE_FLATPAK_ITEM.match(stripped)
        if match:
            stats["items"] = max(stats["items"], int(match.group(1)))

    if stripped.startswith(":: "):
        stats["detail"] = stripped[3:].strip()[:120]
    elif stripped.startswith("-> "):
        stats["detail"] = stripped[3:].strip()[:120]
    elif re.match(r"^(Looking for updates|Installing updates|Fetches|Downloading|Done)", stripped, re.I):
        stats["detail"] = stripped[:120]

    if (
        _RE_ERROR.search(stripped)
        or re.search(r"password is required|not in the sudoers|not allowed to execute", stripped, re.I)
    ) and not re.search(r"0\s+(errors|warnings)", stripped, re.I):
        stats["error"] = stripped[:200]


def summary_counts(state: dict[str, Any]) -> tuple[int, int]:
    """Retorna (concluídos, total) considerando só estágios executados."""
    done = sum(1 for s in STAGES if state["stages"][s]["status"] in ("success", "skipped", "cancelled"))
    return done, len(STAGES)
