#!/usr/bin/env python3
"""Standalone agent verification harness (no receiver needed).

Attaches to a running WeChat, injects config/versions.json into the agent, and reports:
  - agent_ready / verification result (prologue check = is the RVA still correct?)
  - every emitted event (message / sync_batch / log / error)
  - rpc status snapshot

Usage:
  python3 tools/verify_agent.py --process wechat --timeout 20 [--probe] [--rpc-status]
Exit code 0 only when the agent reported `verification: prologue-ok` and did not disable itself.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--process", default="wechat", help="process name to attach to")
    ap.add_argument("--pid", type=int, default=None)
    ap.add_argument("--spawn", default=None, help="spawn this executable gated, verify, then kill it")
    ap.add_argument("--agent", default=os.path.join(ROOT, "agent", "wechat_rt_agent.js"))
    ap.add_argument("--config", default=os.path.join(ROOT, "config", "versions.json"))
    ap.add_argument("--timeout", type=float, default=20.0)
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--rpc-status", action="store_true")
    ap.add_argument("--expect-identity", action="store_true",
                    help="also verify the micromsg.AddMsg vtable identity chain at runtime")
    args = ap.parse_args()

    try:
        import frida  # noqa: F401
    except Exception as exc:  # pragma: no cover
        print(f"frida python bindings unavailable: {exc}", file=sys.stderr)
        return 2

    cfg = json.load(open(args.config, encoding="utf-8"))
    if args.probe:
        cfg.setdefault("agent", {})["probe"] = True
    src = open(args.agent, encoding="utf-8").read()
    src = "globalThis.WECHAT_RT_CONFIG = " + json.dumps(cfg) + ";\n" + src

    import frida

    device = frida.get_local_device()
    spawned_pid = None
    try:
        if args.spawn:
            spawned_pid = device.spawn([args.spawn])
            session = device.attach(spawned_pid)
            print(f"[spawn] pid={spawned_pid} (gated at entry point)")
        elif args.pid:
            session = device.attach(args.pid)
        else:
            session = device.attach(args.process)
    except Exception as exc:
        print(f"attach failed: {exc}", file=sys.stderr)
        return 3

    script = session.create_script(src, name="wechat-rt-agent")
    seen = {"ready": None, "events": 0, "messages": 0, "errors": 0, "logs": [], "identity": None}

    def on_message(message, data):
        if message.get("type") == "send":
            payload = message.get("payload") or {}
            kind = payload.get("event")
            if kind == "agent_ready":
                seen["ready"] = payload
                print("[ready] " + json.dumps(payload, ensure_ascii=False))
            elif kind == "message":
                seen["messages"] += 1
                print("[message] " + json.dumps(payload, ensure_ascii=False))
            elif kind == "sync_batch":
                print("[sync_batch] " + json.dumps({k: v for k, v in payload.items() if k != "debug"}, ensure_ascii=False))
            elif kind == "log":
                seen["logs"].append(payload)
                print(f"[{payload.get('level','info')}] {payload.get('message')}")
            else:
                seen["events"] += 1
                print("[event] " + json.dumps(payload, ensure_ascii=False)[:2000])
        elif message.get("type") == "error":
            seen["errors"] += 1
            print("[agent-error] " + str(message.get("description") or message)[:2000], file=sys.stderr)

    script.on("message", on_message)
    script.load()

    if args.expect_identity:
        # the agent performs the class-identity proof itself and reports it in agent_ready
        for _ in range(40):
            if seen["ready"] is not None:
                break
            time.sleep(0.05)
        ident = (seen["ready"] or {}).get("identity")
        seen["identity"] = ident
        print("[identity] " + json.dumps(ident, ensure_ascii=False))

    deadline = time.time() + args.timeout
    while time.time() < deadline:
        time.sleep(0.25)
        if seen["ready"] is not None and args.timeout < 2:
            break

    if args.rpc_status:
        try:
            print("[status] " + json.dumps(script.exports_sync.status(), ensure_ascii=False))
        except Exception as exc:
            print(f"[status-error] {exc}", file=sys.stderr)

    rc = 0
    ready = seen["ready"]
    accepted_verification = ("prologue-ok",)
    if ready is None:
        print("FAIL: agent never reported readiness", file=sys.stderr)
        rc = 4
    elif ready.get("verification") not in accepted_verification:
        print(f"FAIL: verification={ready.get('verification')} (RVA/prologue drifted)", file=sys.stderr)
        rc = 5
    elif not ready.get("hooked"):
        print("FAIL: hook was not installed", file=sys.stderr)
        rc = 6
    else:
        print(f"OK: hooked {ready.get('hooks')} on {ready.get('module')}@{ready.get('base')}")
        ident = ready.get("identity") or {}
        if args.expect_identity and not ident.get("ok"):
            print(f"FAIL: class identity not proven: {ident}", file=sys.stderr)
            rc = 7
        elif ident:
            print(f"OK: class identity proven (vtable {ident.get('vptr')} slot2={ident.get('slot2')} slot8={ident.get('slot8')})")
    try:
        script.unload()
        session.detach()
    except Exception:
        pass
    if spawned_pid is not None:
        try:
            device.kill(spawned_pid)
            print(f"[spawn] killed pid={spawned_pid}")
        except Exception:
            pass
    return rc


if __name__ == "__main__":
    sys.exit(main())
