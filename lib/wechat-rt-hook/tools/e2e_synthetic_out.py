#!/usr/bin/env python3
"""Synthetic end-to-end test for the OUTGOING hook (micromsg::MicroMsgRequestNew).

Attaches to the *running* WeChat (no spawn, no account needed beyond the process
being alive), builds synthetic MicroMsgRequestNew objects with the configured
layout and drives the agent's real buildOutgoingEvent + dedup + emit path via
rpc.exports.selftestOut.

Validates on the real 4.1.13.9 binary:
  - outgoing vtable / field offsets (toUser @+0x08, content @+0x10, msgType @+0x18,
    createTime @+0x1c, clientMsgId @+0x28, has_bits @+0x34)
  - private vs. group classification (roomId = toUser only for @chatroom)
  - libc++ std::string decoding for both short (SSO) and long (heap) content
  - agent-side dedup on (timestamp, clientMsgId)
  - selftestOut input guard for malformed payloads

Exit code 0 only when every assertion passes.
"""
from __future__ import annotations

import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main() -> int:
    import frida

    cfg = json.load(open(os.path.join(ROOT, "config", "versions.json"), encoding="utf-8"))
    agent_src = open(os.path.join(ROOT, "agent", "wechat_rt_agent.js"), encoding="utf-8").read()
    agent_src = "globalThis.WECHAT_RT_CONFIG = " + json.dumps(cfg) + ";\n" + agent_src

    dev = frida.get_local_device()
    target = sys.argv[1] if len(sys.argv) > 1 else "wechat"
    session = dev.attach(target)

    events = []
    ready = {}
    agent = session.create_script(agent_src, name="wechat-rt-agent-outsynth")

    def on_msg(message, _data):
        if message.get("type") == "send":
            p = message.get("payload") or {}
            if p.get("event") == "message":
                events.append(p)
            elif p.get("event") == "agent_ready":
                ready.update(p)
            elif p.get("event") == "log":
                print("[agent:%s] %s" % (p.get("level"), p.get("message")))
        else:
            print("[agent-error] " + str(message)[:300], file=sys.stderr)

    agent.on("message", on_msg)
    agent.load()
    for _ in range(60):
        if ready:
            break
        time.sleep(0.05)

    print("[ready] " + json.dumps({
        "hookedOutgoing": ready.get("hookedOutgoing"),
        "outgoingIdentity": ready.get("outgoingIdentity"),
        "hooks": ready.get("hooks"),
    }, ensure_ascii=False))

    # Teach the agent our account id through the receive path (an incoming AddMsg always has
    # ToUserName == this account). Outgoing senderId must then be that value, not a config default.
    agent.exports_sync.selftest([{
        "msgId": 778899, "msgType": 1, "fromUser": "wxid_peer_0009",
        "toUser": "wxid_me_0002", "content": "learn-own-id",
    }])
    time.sleep(0.2)
    learned = (agent.exports_sync.status() or {}).get("ownWxid")
    print("[learned ownWxid] %r" % learned)

    now = int(time.time())
    payloads = [
        {"toUser": "wxid_friend_0001", "content": "selftest-out-private",
         "msgType": 1, "createTime": now, "clientMsgId": 424242},
        {"toUser": "12345@chatroom", "content": "selftest-out-group",
         "msgType": 1, "createTime": now, "clientMsgId": 424243},
        {"toUser": "wxid_friend_0001", "content": "L" * 300,
         "msgType": 1, "createTime": now, "clientMsgId": 424244},
        # exact duplicate of #1 -> must be reported as duplicate and not re-emitted
        {"toUser": "wxid_friend_0001", "content": "selftest-out-private",
         "msgType": 1, "createTime": now, "clientMsgId": 424242},
    ]
    built = agent.exports_sync.selftestOut(payloads)
    print("[selftestOut] " + json.dumps(
        [{k: b.get(k) for k in ("built", "duplicate", "error")} for b in built], ensure_ascii=False))

    bad = agent.exports_sync.selftestOut([{}, ["x"], 42, None])
    print("[guard] " + json.dumps(
        [{k: b.get(k) for k in ("built", "error")} for b in bad], ensure_ascii=False))

    # let the message channel drain
    for _ in range(40):
        if len([e for e in events if e.get("source") == "out_msg_req"]) >= 3:
            break
        time.sleep(0.05)

    failures = []
    if not ready.get("hookedOutgoing"):
        failures.append("agent did not hook the outgoing entry points")
    if not (ready.get("outgoingIdentity") or {}).get("ok"):
        failures.append("outgoing class identity not proven")
    if learned != "wxid_me_0002":
        failures.append("own account id was not learned from the receive path (got %r)" % (learned,))

    def field(ev, key):
        """Raw agent events carry these keys at top level; the receiver moves them into `extra`."""
        if key in ev:
            return ev.get(key)
        return (ev.get("extra") or {}).get(key)

    outgoing = [e for e in events if e.get("source") == "out_msg_req"]
    by_cid = {}
    for ev in outgoing:
        by_cid[str(field(ev, "clientMsgId"))] = ev

    def check(cid, label, expected):
        ev = by_cid.get(str(cid))
        if ev is None:
            failures.append("%s: no event emitted for clientMsgId %s" % (label, cid))
            return
        for k, want in expected.items():
            got = field(ev, k)
            if got != want:
                failures.append("%s: %s=%r expected %r" % (label, k, got, want))
        print("[event:%s] %s" % (label, json.dumps({k: ev.get(k) for k in
              ("msgType", "roomId", "senderId", "content", "isGroup", "source", "timestampSource")},
              ensure_ascii=False)[:200]))

    check(424242, "private", {"direction": "out", "toUser": "wxid_friend_0001",
                              "content": "selftest-out-private", "roomId": None,
                              "isGroup": False, "source": "out_msg_req",
                              "senderId": "wxid_me_0002"})
    check(424243, "group", {"direction": "out", "toUser": "12345@chatroom",
                            "content": "selftest-out-group", "roomId": "12345@chatroom",
                            "isGroup": True, "senderId": "wxid_me_0002"})
    check(424244, "long-string", {"content": "L" * 300, "roomId": None,
                                  "senderId": "wxid_me_0002"})

    if not (built and built[0].get("built")):
        failures.append("payload 0 was not built")
    if not (len(built) > 3 and built[3].get("duplicate")):
        failures.append("agent dedup did not drop the duplicate (timestamp, clientMsgId)")
    if any(b.get("built") for b in bad):
        failures.append("guard accepted a malformed payload: %r" % (bad,))
    if len(outgoing) != 3:
        failures.append("expected exactly 3 outgoing events (4 built, 1 dedup drop), got %d" % len(outgoing))

    try:
        agent.unload()
        session.detach()
    except Exception:
        pass

    if failures:
        print("\nOUTGOING SYNTHETIC E2E FAILED:")
        for f in failures:
            print("  - " + f)
        return 1
    print("\nOUTGOING SYNTHETIC E2E OK: vtable, field offsets, group split, "
          "libc++ strings, dedup and input guard all verified")
    return 0


if __name__ == "__main__":
    sys.exit(main())
