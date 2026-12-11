"""Profile-local TIDAL authentication using interactive PKCE paste-back login."""
from __future__ import annotations

import os
import sys
from pathlib import Path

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


def _session_dir() -> Path:
    return Path(get_hermes_home()) / "plugin-data" / "tidal"


def _ensure_session_dir() -> Path:
    """Create the profile-scoped plugin-data dir via Hermes plugin_storage when available."""
    target = _session_dir()
    try:
        import hermes_constants as _hc
        from plugins.plugin_storage import plugin_data_dir

        if Path(_hc.get_hermes_home()) == Path(get_hermes_home()):
            return Path(plugin_data_dir("tidal"))
    except ImportError:
        pass
    target.mkdir(parents=True, exist_ok=True)
    return target


def _session_file() -> Path:
    return _session_dir() / "session.json"


def _is_unattended_environment() -> bool:
    """Return True during cron, gateway, or explicitly unattended runs (Catalog Rule 12)."""
    if os.environ.get("HERMES_CRON_JOB_ID", "").strip():
        return True
    if os.environ.get("HERMES_UNATTENDED", "").strip().lower() in ("1", "true", "yes"):
        return True
    if os.environ.get("HERMES_GATEWAY_PROCESS", "").strip().lower() in ("1", "true", "yes"):
        return True
    try:
        from cron.execution_identity import current_cron_execution

        if current_cron_execution() is not None:
            return True
    except Exception:
        pass
    try:
        from hermes_cli.plugin_session import session_source, turn_origin

        if turn_origin() is not None:
            return True
        if session_source() in ("cron", "oneshot", "background"):
            return True
    except Exception:
        pass
    return False


def _new_session():
    import tidalapi
    return tidalapi.Session()


def _save_session(session):
    _ensure_session_dir()
    # Protect the file before tidalapi writes tokens, including an existing file.
    fd = os.open(_session_file(), os.O_WRONLY | os.O_CREAT, 0o600)
    os.close(fd)
    os.chmod(_session_file(), 0o600)
    session.save_session_to_file(_session_file())
    os.chmod(_session_file(), 0o600)


def load_session():
    """Return a logged-in tidalapi.Session or None (never raises)."""
    if not _session_file().is_file():
        return None
    try:
        # login_session_file may refresh and persist tokens.
        os.chmod(_session_file(), 0o600)
        s = _new_session()
        if s.login_session_file(_session_file()):
            os.chmod(_session_file(), 0o600)
            return s
    except Exception:
        pass
    return None


def auth_status() -> dict:
    s = load_session()
    if s is None:
        return {"logged_in": False}
    try:
        user = s.user
        name = getattr(user, "first_name", None) or getattr(user, "name", None) or "?"
        return {"logged_in": True, "user": name, "session_file": str(_session_file())}
    except Exception:
        return {"logged_in": True, "user": "?", "session_file": str(_session_file())}


def device_login(printer=print) -> bool:
    """Open a PKCE URL and paste the redirect back into the interactive CLI."""
    if _is_unattended_environment() or not sys.stdin or not sys.stdin.isatty():
        printer("Run 'hermes tidal login' in an interactive terminal to paste the redirect URL.")
        return False
    s = _new_session()
    try:
        url = s.pkce_login_url()
        printer("TIDAL login - open this URL and log in with your TIDAL account:")
        printer(f"  {url}")
        printer("On the 'Oops' page, copy the URL from the address bar and paste it here.")
        redirect = input("Paste 'Oops' page URL here and press <ENTER>: ").strip()
        if not redirect:
            printer("No redirect URL provided; login aborted.")
            return False
        token = s.pkce_get_auth_token(redirect)
        s.process_auth_token(token, is_pkce_token=True)
        _save_session(s)
        printer(f"Logged in. Session saved to {_session_file()}")
        return True
    except (EOFError, KeyboardInterrupt):
        printer("Login aborted.")
        return False
    except Exception as e:
        printer(f"TIDAL login failed: {type(e).__name__}")
        return False


def logout() -> None:
    _session_file().unlink(missing_ok=True)
    # Remove any pending state left by an older version in this profile.
    (_session_dir() / "pending.json").unlink(missing_ok=True)
