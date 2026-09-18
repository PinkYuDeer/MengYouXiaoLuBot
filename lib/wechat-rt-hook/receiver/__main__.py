"""Command line entry point: ``python3 -m receiver [options]``.

Two input modes:

* Frida mode (default) -- attach to WeChat and load the agent script;
* stdin mode (``--no-frida`` / ``--stdin``) -- read newline-delimited JSON
  events from stdin, used by tests and CI.
"""

from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import threading
import time
from typing import Any, List, Optional, Sequence

from . import __version__
from .pipeline import Pipeline
from .sinks import all_sinks, close_all

_LOG = logging.getLogger("receiver")

#: Exit code used when the Frida path cannot be started at all.
EXIT_FRIDA_UNAVAILABLE = 2


def build_parser() -> argparse.ArgumentParser:
    """Build the receiver argument parser."""
    parser = argparse.ArgumentParser(
        prog="python3 -m receiver",
        description="WeChat realtime message hook receiver (stdlib only).",
    )
    target = parser.add_argument_group("frida target")
    target.add_argument("--process", default="wechat", help="process name to attach to")
    target.add_argument("--pid", type=int, default=None, help="process id to attach to")
    target.add_argument("--agent", default=None, help="path to agent.js")
    target.add_argument("--config", default=None, help="path to config/versions.json")
    target.add_argument(
        "--no-frida",
        action="store_true",
        help="read newline-delimited JSON events from stdin instead of Frida",
    )
    parser.add_argument(
        "--stdin",
        action="store_true",
        help="alias for --no-frida (read events from stdin)",
    )

    sinks = parser.add_argument_group("sinks")
    sinks.add_argument("--socket", default=None, help="Unix domain socket path to serve")
    sinks.add_argument("--ws-port", type=int, default=None, help="WebSocket port to serve")
    sinks.add_argument(
        "--ws-host", default="127.0.0.1", help="WebSocket bind address (default 127.0.0.1)"
    )
    sinks.add_argument("--jsonl", default=None, help="append normalized events to this file")

    parser.add_argument(
        "--stats-every",
        type=int,
        default=0,
        metavar="N",
        help="log pipeline stats every N input events (0 disables)",
    )
    parser.add_argument("--version", action="version", version="receiver " + __version__)
    return parser


def _configure_logging(verbose: bool = False) -> None:
    """Log to stderr so stdout stays free for data."""
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )


def _summary_line(pipeline: Pipeline, bad_input: int, elapsed: float) -> str:
    """Format the one-line shutdown summary."""
    stats = pipeline.stats()
    return (
        "receiver summary: received={0} published={1} duplicates={2} errors={3} "
        "bad_input={4} elapsed={5:.3f}s".format(
            pipeline.received,
            stats["published"],
            stats["duplicates"],
            stats["errors"],
            bad_input,
            elapsed,
        )
    )


def _log_stats(pipeline: Pipeline) -> None:
    stats = pipeline.stats()
    _LOG.info(
        "stats: received=%d published=%d duplicates=%d errors=%d",
        pipeline.received,
        stats["published"],
        stats["duplicates"],
        stats["errors"],
    )


def run_stdin(pipeline: Pipeline, stats_every: int = 0) -> int:
    """Feed newline-delimited JSON events from stdin into ``pipeline``.

    Malformed lines are counted and logged; they never abort the run.

    :returns: the number of unparseable input lines.
    """
    bad_input = 0
    for line in sys.stdin:
        text = line.strip()
        if not text:
            continue
        try:
            raw = json.loads(text)
        except ValueError:
            bad_input += 1
            _LOG.warning("skipping non-JSON input line (%d bytes)", len(text))
            continue
        if not isinstance(raw, dict):
            bad_input += 1
            _LOG.warning("skipping non-object JSON input")
            continue
        pipeline.submit(raw)
        if stats_every and pipeline.received % stats_every == 0:
            _log_stats(pipeline)
    return bad_input


def run_frida(pipeline: Pipeline, args: argparse.Namespace) -> int:
    """Attach to WeChat through Frida and pump events until interrupted."""
    from .frida_source import FridaSource

    try:
        source = FridaSource(
            pipeline,
            process=args.process,
            pid=args.pid,
            agent_path=args.agent,
            config_path=args.config,
        )
    except RuntimeError as exc:
        _LOG.error("%s", exc)
        return EXIT_FRIDA_UNAVAILABLE
    try:
        source.start()
    except (RuntimeError, FileNotFoundError) as exc:
        _LOG.error("%s", exc)
        return EXIT_FRIDA_UNAVAILABLE

    stop_event = threading.Event()

    def _handler(signum: int, frame: Any) -> None:  # pragma: no cover - signal path
        _LOG.info("signal %s received, shutting down", signum)
        stop_event.set()

    for name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handler)
            except (ValueError, OSError):  # pragma: no cover - non-main thread
                pass

    _LOG.info("receiver running; press Ctrl+C to stop")
    try:
        while not stop_event.is_set():
            stop_event.wait(0.5)
    except KeyboardInterrupt:  # pragma: no cover - interactive path
        pass
    finally:
        source.stop()
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Program entry point; always returns an exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    _configure_logging()

    started = time.time()
    sinks: List[Any] = []
    bad_input = 0
    exit_code = 0
    try:
        sinks = all_sinks(
            jsonl_path=args.jsonl,
            socket_path=args.socket,
            ws_port=args.ws_port,
            ws_host=args.ws_host,
        )
        if not sinks:
            _LOG.warning("no sinks configured; events are counted but not published")
        for sink in sinks:
            _LOG.info("sink ready: %s", sink.__class__.__name__)

        pipeline = Pipeline(sinks)
        use_stdin = bool(args.no_frida or args.stdin)
        if use_stdin and (args.pid is not None or args.process != "wechat"):
            _LOG.warning("--process/--pid ignored in stdin mode")
        if use_stdin:
            _LOG.info("reading newline-delimited JSON events from stdin")
            bad_input = run_stdin(pipeline, args.stats_every)
        else:
            exit_code = run_frida(pipeline, args)
        _LOG.info("%s", _summary_line(pipeline, bad_input, time.time() - started))
    except KeyboardInterrupt:  # pragma: no cover - interactive path
        _LOG.info("interrupted")
    except Exception as exc:  # never traceback-crash on bad input
        _LOG.error("receiver failed: %s", exc)
        exit_code = 1
    finally:
        close_all(sinks)
    return exit_code


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
