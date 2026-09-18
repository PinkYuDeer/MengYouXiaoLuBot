"""Frida bridge: attach to WeChat, load ``agent.js``, feed the pipeline.

``frida`` is imported lazily inside :class:`FridaSource` so that the rest of
the receiver package stays importable (and testable) on machines without the
Frida Python bindings.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, Optional

__all__ = ["FridaSource", "load_agent_script", "load_config", "default_agent_path", "PROJECT_ROOT"]

_LOG = logging.getLogger("receiver.frida_source")

#: Repository root (``receiver/`` lives directly under it).
PROJECT_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_AGENT_PATH = PROJECT_ROOT / "agent" / "wechat_rt_agent.js"
LEGACY_AGENT_PATH = PROJECT_ROOT / "agent" / "agent.js"
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "versions.json"


def default_agent_path() -> Path:
    """Return the shipped agent path (falls back to the legacy ``agent.js`` name)."""
    if DEFAULT_AGENT_PATH.is_file():
        return DEFAULT_AGENT_PATH
    return LEGACY_AGENT_PATH


def load_agent_script(path: str = None) -> str:
    """Read the agent JavaScript source from ``path``.

    :param path: agent file (defaults to ``<root>/agent/agent.js``).
    :returns: the file contents as ``str``.
    :raises FileNotFoundError: when no agent script exists at ``path``.
    """
    target = Path(path) if path else default_agent_path()
    if not target.is_file():
        raise FileNotFoundError("agent script not found: %s" % target)
    return target.read_text(encoding="utf-8")


def load_config(path: str = None) -> Dict[str, Any]:
    """Read the version/config JSON injected into the agent.

    A missing or malformed file yields ``{}`` rather than an exception so the
    bridge can still be started while the config is being authored.
    """
    target = Path(path) if path else DEFAULT_CONFIG_PATH
    if not target.is_file():
        _LOG.warning("config not found: %s (continuing with empty config)", target)
        return {}
    try:
        parsed = json.loads(target.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        _LOG.warning("could not parse config %s: %s", target, exc)
        return {}
    if not isinstance(parsed, dict):
        _LOG.warning("config %s is not a JSON object; ignoring", target)
        return {}
    return parsed


class FridaSource:
    """Attach to a running WeChat process and stream agent messages.

    The agent script is loaded with the project's ``config/versions.json``
    prepended as ``globalThis.WECHAT_RT_CONFIG`` so offsets stay data-driven.
    Every ``send()`` payload with ``event == "message"`` is forwarded to the
    :class:`~receiver.pipeline.Pipeline`; agent errors are logged, never raised.
    """

    def __init__(
        self,
        pipeline: Any,
        process: str = "wechat",
        pid: Optional[int] = None,
        agent_path: Optional[str] = None,
        config_path: Optional[str] = None,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        """Prepare a bridge (does not attach yet).

        :raises RuntimeError: when the ``frida`` module is not installed.
        """
        try:
            import frida  # type: ignore
        except ImportError as exc:  # pragma: no cover - depends on environment
            raise RuntimeError(
                "frida is required for FridaSource but is not installed; "
                "install it with 'pip install frida' or run with --no-frida"
            ) from exc
        self._frida = frida
        self.pipeline = pipeline
        self.process = process
        self.pid = pid
        self.agent_path = str(agent_path) if agent_path else str(default_agent_path())
        self.config_path = str(config_path) if config_path else str(DEFAULT_CONFIG_PATH)
        self.log = logger or _LOG
        self._session: Any = None
        self._script: Any = None

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> "FridaSource":
        """Attach to the target process and load the instrumented agent."""
        source = self.build_script_source()
        target = self.pid if self.pid is not None else self.process
        self.log.info("attaching to %s", target)
        try:
            self._session = self._frida.attach(target)
        except Exception as exc:
            raise RuntimeError("could not attach to %s: %s" % (target, exc)) from exc
        try:
            self._script = self._session.create_script(source, name="wechat-rt-agent")
            self._script.on("message", self._on_message)
            self._script.load()
        except Exception as exc:
            self.stop()
            raise RuntimeError("could not load agent script: %s" % exc) from exc
        self._call_export("init")
        return self

    def build_script_source(self) -> str:
        """Return the agent source with the config bootstrap prepended."""
        js = load_agent_script(self.agent_path)
        config = load_config(self.config_path)
        bootstrap = "globalThis.WECHAT_RT_CONFIG = {0};\n".format(
            json.dumps(config, ensure_ascii=False)
        )
        return bootstrap + js

    def stop(self) -> None:
        """Unload the script and detach (idempotent, never raises)."""
        script, self._script = self._script, None
        if script is not None:
            try:
                script.unload()
            except Exception as exc:  # pragma: no cover - best effort
                self.log.debug("script unload failed: %s", exc)
        session, self._session = self._session, None
        if session is not None:
            try:
                session.detach()
            except Exception as exc:  # pragma: no cover - best effort
                self.log.debug("session detach failed: %s", exc)

    @property
    def running(self) -> bool:
        """``True`` while an attached script is loaded."""
        return self._script is not None

    # -- message handling --------------------------------------------------
    def _on_message(self, message: Any, data: Any = None) -> None:
        """Frida message callback: forward events, log errors."""
        if not isinstance(message, dict):
            return
        kind = message.get("type")
        if kind == "send":
            self._handle_payload(message.get("payload"))
        elif kind == "error":
            self.log.error(
                "agent error: %s",
                message.get("stack") or message.get("description") or message,
            )

    def _handle_payload(self, payload: Any) -> None:
        """Decode and forward one ``send()`` payload."""
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                self.log.warning("ignoring non-JSON agent payload")
                return
        if not isinstance(payload, dict):
            return
        event = payload.get("event")
        if event != "message":
            # Surface the agent's own state so an operator can tell which hooks were
            # actually installed (this is how `PROFILE=receive` is verified).
            if event == "agent_ready":
                hooks = payload.get("hooks") or []
                self.log.info(
                    "agent ready: %d hook(s) %s | receive-identity=%s | send-identity=%s | probe=%s",
                    len(hooks),
                    hooks,
                    (payload.get("identity") or {}).get("ok"),
                    (payload.get("outgoingIdentity") or {}).get("ok"),
                    payload.get("probe"),
                )
            elif event in ("error",):
                self.log.error("agent reported %s: %s", payload.get("error"), payload)
            elif event == "log" and payload.get("level") == "error":
                self.log.error("agent: %s", payload.get("message"))
            return
        try:
            self.pipeline.submit(payload)
        except Exception as exc:  # pragma: no cover - pipeline is defensive
            self.log.error("pipeline submit failed: %s", exc)

    def _call_export(self, name: str) -> None:
        """Call an optional ``rpc.exports`` entry point if the agent has one."""
        script = self._script
        if script is None:
            return
        exports = None
        for attr in ("exports_sync", "exports"):
            candidate = getattr(script, attr, None)
            if candidate is not None:
                exports = candidate
                break
        if exports is None:
            return
        function = getattr(exports, name, None)
        if not callable(function):
            return
        try:
            function()
            self.log.info("agent rpc export %s() called", name)
        except Exception as exc:
            self.log.debug("agent rpc export %s() failed: %s", name, exc)
