"""Local playback of TIDAL streams through mpv, with a tiny JSON state file.

TIDAL has no remote-device API (unlike Spotify Connect), so the plugin plays
through this machine: mpv is spawned detached with a --input-ipc-server socket;
transport commands go over that socket as JSON lines.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

try:
    from hermes_constants import get_hermes_home as _default_get_hermes_home
except ImportError:  # pragma: no cover - standalone test fallback
    def _default_get_hermes_home() -> Path:
        raw = os.environ.get("HERMES_HOME", "").strip()
        if raw:
            return Path(os.path.expanduser(os.path.expandvars(raw)))
        if sys.platform == "win32":
            local_app = os.environ.get("LOCALAPPDATA", "").strip()
            base = Path(local_app) if local_app else Path.home() / "AppData" / "Local"
            return base / "hermes"
        return Path.home() / ".hermes"


get_hermes_home = _default_get_hermes_home

_DEFAULT_SETTINGS = {
    "quality": "high",
    "mpv_path": "",
    "default_volume": 70,
}

_POSIX_MPV_CANDIDATES = (
    "/opt/homebrew/bin/mpv",
    "/usr/local/bin/mpv",
    "/opt/local/bin/mpv",
    "/Applications/mpv.app/Contents/MacOS/mpv",
    "/usr/bin/mpv",
    "/bin/mpv",
    "/snap/bin/mpv",
)


def plugin_settings() -> dict[str, Any]:
    """Read plugins.entries.tidal.settings via Hermes's public config API."""
    cfg = dict(_DEFAULT_SETTINGS)
    try:
        from hermes_cli.config import load_config_readonly

        raw = load_config_readonly() or {}
        entries = ((raw.get("plugins") or {}).get("entries") or {})
        entry = entries.get("tidal") or {}
        section = entry.get("settings")
        if not isinstance(section, dict):
            section = entry.get("config")
        if isinstance(section, dict):
            for key in cfg:
                if key in section and section[key] is not None:
                    cfg[key] = section[key]
    except Exception:
        pass
    quality = str(cfg.get("quality") or "high").strip().lower()
    if quality not in ("low", "high", "lossless", "hi_res"):
        quality = "high"
    cfg["quality"] = quality
    cfg["mpv_path"] = str(cfg.get("mpv_path") or "").strip()
    try:
        vol = int(cfg["default_volume"])
    except (TypeError, ValueError):
        vol = 70
    cfg["default_volume"] = max(0, min(130, vol))
    return cfg


def _state_dir() -> Path:
    return Path(get_hermes_home()) / "plugin-data" / "tidal"


def _ensure_state_dir() -> Path:
    """Create the profile-scoped plugin-data dir via Hermes plugin_storage when available."""
    target = _state_dir()
    try:
        import hermes_constants as _hc
        from plugins.plugin_storage import plugin_data_dir

        if Path(_hc.get_hermes_home()) == Path(get_hermes_home()):
            return Path(plugin_data_dir("tidal"))
    except ImportError:
        pass
    target.mkdir(parents=True, exist_ok=True)
    return target


def _state_file() -> Path:
    return _state_dir() / "player.json"


def _sock_path() -> Path:
    return _state_dir() / "mpv.sock"


class PlayerError(Exception):
    pass


def _is_runnable_binary(path: Path) -> bool:
    if not path.is_file():
        return False
    if sys.platform == "win32":
        return True
    return os.access(path, os.X_OK)


def _mpv_bin() -> str:
    configured = plugin_settings().get("mpv_path") or os.environ.get("TIDAL_MPV_PATH", "").strip()
    if configured:
        expanded = Path(os.path.expanduser(os.path.expandvars(configured)))
        if _is_runnable_binary(expanded):
            return str(expanded)
        raise PlayerError(
            f"Configured mpv_path is not an executable file: {expanded}. "
            "Update it with 'hermes plugins config tidal'."
        )
    for name in ("mpv", "mpv.exe") if sys.platform == "win32" else ("mpv",):
        found = shutil.which(name)
        if found:
            return found
    if sys.platform == "win32":
        win_candidates = []
        for env_key, sub in (
            ("ProgramFiles", ("mpv", "mpv.exe")),
            ("LOCALAPPDATA", ("Programs", "mpv", "mpv.exe")),
            ("USERPROFILE", ("scoop", "shims", "mpv.exe")),
        ):
            root = os.environ.get(env_key, "").strip()
            if root:
                win_candidates.append(Path(root, *sub))
        for candidate in win_candidates:
            if _is_runnable_binary(candidate):
                return str(candidate)
    else:
        candidates = [Path.home() / ".local" / "bin" / "mpv", *(Path(p) for p in _POSIX_MPV_CANDIDATES)]
        for candidate in candidates:
            if _is_runnable_binary(candidate):
                return str(candidate)
    raise PlayerError(
        "mpv is not installed or not on PATH. Install mpv (e.g. 'brew install mpv' "
        "or 'sudo apt install mpv') or set mpv_path via 'hermes plugins config tidal'."
    )


def _read_state() -> dict:
    try:
        return json.loads(_state_file().read_text())
    except Exception:
        return {}


def _write_state(state: dict) -> None:
    _ensure_state_dir()
    tmp = _state_file().with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(_state_file())


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return pid != 0 and os.path.exists(f"/proc/{pid}")
    except Exception:
        return False


def _mpv_socket(command: str | dict, timeout: float = 2.0):
    """Send one mpv IPC command and return the reply's 'data' (or None)."""
    af_unix = getattr(socket, "AF_UNIX", None)
    if af_unix is None:
        raise PlayerError(
            "Local TIDAL playback via mpv requires Unix domain sockets (Linux or macOS). "
            "Search, library, playlists, and mixes still work on this platform."
        )
    state = _read_state()
    sock_path = state.get("socket") or str(_sock_path())
    payload = command if isinstance(command, str) else json.dumps(command)
    try:
        with socket.socket(af_unix, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(sock_path)
            s.sendall((payload.rstrip("\n") + "\n").encode())
            # mpv may send async replies first; read until we get an error field or EOF-ish
            buf = b""
            deadline = time.time() + timeout
            while time.time() < deadline:
                try:
                    chunk = s.recv(65536)
                except socket.timeout:
                    break
                if not chunk:
                    break
                buf += chunk
                for line in buf.split(b"\n"):
                    if not line.strip():
                        continue
                    try:
                        reply = json.loads(line)
                    except Exception:
                        continue
                    if "error" in reply:
                        return reply.get("data")
                if b'"error"' in buf:
                    break
    except (FileNotFoundError, ConnectionRefusedError, OSError):
        raise PlayerError("player is not running")
    # parse last JSON line with an error field
    for line in reversed(buf.split(b"\n")):
        try:
            reply = json.loads(line)
        except Exception:
            continue
        if "error" in reply:
            return reply.get("data")
    return None


def play_url(url: str, title: str = "", quality: str = "") -> dict:
    """Start (or replace) playback of a direct stream URL in mpv."""
    stop()
    _ensure_state_dir()
    try:
        _sock_path().unlink(missing_ok=True)
    except Exception:
        pass
    cfg = plugin_settings()
    effective_quality = quality or cfg["quality"]
    volume = cfg["default_volume"]
    args = [
        _mpv_bin(),
        "--input-ipc-server=" + str(_sock_path()),
        "--no-video",
        "--really-quiet",
        f"--volume={volume}",
    ]
    if effective_quality == "hi_res":
        args += ["--audio-display=no"]
    args.extend(["--", url])
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "start_new_session": True,
    }
    if sys.platform == "win32" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    proc = subprocess.Popen(args, **popen_kwargs)
    # wait for the socket to appear (mpv creates it on startup)
    for _ in range(30):
        if _sock_path().exists():
            break
        time.sleep(0.1)
    state = {"pid": proc.pid, "socket": str(_sock_path()), "title": title, "url": url, "started": time.time()}
    _write_state(state)
    return state


def pause() -> None:
    _mpv_socket({"command": ["set_property", "pause", True]})


def resume() -> None:
    _mpv_socket({"command": ["set_property", "pause", False]})


def stop() -> None:
    state = _read_state()
    pid = state.get("pid")
    if pid:
        try:
            _mpv_socket({"command": ["quit"]})
        except Exception:
            pass
        time.sleep(0.2)
        if _pid_alive(int(pid)):
            try:
                os.killpg(os.getpgid(int(pid)), signal.SIGTERM)
            except Exception:
                try:
                    os.kill(int(pid), signal.SIGTERM)
                except Exception:
                    pass
    _write_state({})


def get_state() -> dict:
    state = _read_state()
    if not state.get("pid"):
        return {"playing": False}
    if not _pid_alive(int(state["pid"])):
        _write_state({})
        return {"playing": False}
    try:
        paused = _mpv_socket({"command": ["get_property", "pause"]})
        pos = _mpv_socket({"command": ["get_property", "time-pos"]})
        dur = _mpv_socket({"command": ["get_property", "duration"]})
        vol = _mpv_socket({"command": ["get_property", "volume"]})
    except PlayerError:
        return {"playing": False}
    return {
        "playing": paused is not True,
        "paused": bool(paused),
        "position_s": pos,
        "duration_s": dur,
        "volume": vol,
        "title": state.get("title", ""),
    }


def set_volume(percent: int) -> None:
    _mpv_socket({"command": ["set_property", "volume", max(0, min(130, int(percent)))]})


def seek(seconds: float) -> None:
    _mpv_socket({"command": ["set_property", "time", float(seconds)]})
