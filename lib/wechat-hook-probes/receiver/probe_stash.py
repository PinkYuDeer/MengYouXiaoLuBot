"""Bounded, read-only dynamic probe for Linux WeChat message layout discovery.

The production receiver (``native_receiver.py`` + ``agent.js``) needs exact
message-object offsets for the sender, room, and content fields.  This probe
attaches to the running client for a short, operator-controlled window,
fingerprints a small set of candidate addresses derived from the 4.1.13.9
message-loop analysis, and dumps register context plus candidate structures as
JSON lines.  Correlating those dumps with the collector database yields the
offsets recorded in the version profile.

The probe never becomes part of the service: it attaches, records, detaches.
Run it with the receiver's virtualenv so the Frida bindings match:

    PYTHONPATH=src .runtime/receiver-venv/bin/python \
        lib/wechat-hook-probes/receiver/probe_stash.py \
        --profile lib/wechat-hook-probes/receiver/profiles/wechat-4.1.13.9-x86_64.json \
        --seconds 300 --max-hits 6 --output .runtime/probe-stash.jsonl
"""
from __future__ import annotations

import argparse
import importlib
import json
import sys
import time
from pathlib import Path
from typing import Any, Sequence

from wechat_group_stats.native_receiver import (
    NativeReceiverError,
    ReceiverProfile,
    discover_main_wechat_process,
    iter_linux_processes,
    read_elf_build_id,
)


# Candidate hook points inside the 4.1.13.9 message-list loop.  Every entry
# carries an exact instruction fingerprint so a stale profile can never attach
# to the wrong instruction.  See README.md for how these were located.
HOOK_CATALOGUE: dict[str, list[dict[str, str]]] = {
    "stash-loop": [
        {"name": "stash-loop-type-read", "rva": "0x61c1955", "expectedBytes": "44 8b 72 14", "maxHits": 4},
        {"name": "stash-loop-head", "rva": "0x61c0d10", "expectedBytes": "4c 8d b4 24 c0 01 00 00",
         "maxHits": 40, "chase": False, "hexBytes": 0x80},
    ],
    # Wider sweep across the same message-processing function: entry point,
    # the per-message string comparison, the message-type handler, and the two
    # points that load the current item from the stack frame.
    "stash-wide": [
        {"name": "stash-entry", "rva": "0x61c0aa0", "expectedBytes": "55 41 57 41 56 41 55 41 54 53",
         "maxHits": 2, "hexBytes": 0x80},
        {"name": "stash-type-handler", "rva": "0x61c5260", "expectedBytes": "55 41 57 41 56 41 55 41 54 53",
         "maxHits": 3},
        {"name": "stash-string-compare", "rva": "0x61c5680", "expectedBytes": "f6 42 14 07 74 5f",
         "maxHits": 3},
        {"name": "stash-rdx-load", "rva": "0x61c194d", "expectedBytes": "48 8b 94 24 80 00 00 00",
         "maxHits": 3},
        {"name": "stash-key-builder", "rva": "0x61c1912", "expectedBytes": "4c 89 e7 48 8d b4 24 c0 01 00",
         "maxHits": 3},
    ],
}


FRIDA_AGENT = r"""
'use strict';

// Wrapped in an IIFE so none of these helpers collide with Frida's injected
// runtime globals (hexdump, int64, ...), which are non-redefinable bindings.
(function () {

const cfg = CONFIG;

function integer(value, field) {
    if (typeof value === 'number' && Number.isSafeInteger(value) && value >= 0) return value;
    if (typeof value === 'string' && /^(?:0x[0-9a-fA-F]+|[0-9]+)$/.test(value)) {
        const parsed = Number(BigInt(value));
        if (Number.isSafeInteger(parsed) && parsed >= 0) return parsed;
    }
    throw new Error('invalid numeric probe field: ' + field);
}

let moduleBase = null;
for (const candidate of Process.enumerateModules()) {
    if (candidate.path === cfg.modulePath) { moduleBase = candidate.base; break; }
}
if (moduleBase === null) { send({kind: 'error', description: 'profile module not mapped'}); throw new Error('module not mapped'); }

function readable(value) {
    if (value === null || value.isNull()) return false;
    const range = Process.findRangeByAddress(value);
    return range !== null && range.protection.indexOf('r') !== -1;
}

function hexText(value, length) {
    try {
        const bytes = new Uint8Array(value.readByteArray(length));
        let text = '';
        for (let index = 0; index < bytes.length; index++)
            text += (index ? ' ' : '') + bytes[index].toString(16).padStart(2, '0');
        return text;
    } catch (error) { return null; }
}

function readU32(value, offset) { try { return value.add(offset).readU32(); } catch (error) { return null; } }
function readU64(value, offset) { try { return value.add(offset).readU64().toString(); } catch (error) { return null; } }
function readPointer(value, offset) { try { return value.add(offset).readPointer(); } catch (error) { return null; } }

// Mirrors the wrapper -> object -> string layout used by agent.js so candidates
// are decoded exactly the way the production receiver would decode them.
function readString(value, offset) {
    const wrapper = readPointer(value, offset);
    if (!readable(wrapper)) return null;
    const object = readPointer(wrapper, integer(cfg.layout.wrapperInner, 'wrapperInner'));
    if (!readable(object)) return null;
    let tag = null;
    try { tag = object.readU8(); } catch (error) { return null; }
    const long = (tag & 1) !== 0;
    let length = null;
    if (long) {
        const raw = readU64(object, integer(cfg.layout.stringLength, 'stringLength'));
        if (raw === null) return null;
        length = Number(raw);
    } else {
        length = tag >>> 1;
    }
    if (!Number.isSafeInteger(length) || length < 0 || length > cfg.maxStringBytes) return null;
    let data = null;
    if (long) {
        data = readPointer(object, integer(cfg.layout.stringData, 'stringData'));
        if (!readable(data)) return null;
    } else {
        data = object.add(1);
    }
    try { return data.readUtf8String(length); } catch (error) { return null; }
}

function describe(value, label, depth) {
    if (!readable(value)) return {label, address: value === null ? null : value.toString(), mapped: false};
    const described = {label, address: value.toString(), mapped: true,
        hex: hexText(value, depth ? cfg.chaseHexBytes : (cfg.hexBytes || 0x60)), fields: {}, nested: []};
    for (const offset of cfg.fieldOffsets) {
        const entry = {};
        const text = readString(value, offset);
        if (text !== null && text.length) entry.text = text;
        const u32 = readU32(value, offset);
        if (u32 !== null) entry.u32 = u32;
        const u64 = readU64(value, offset);
        if (u64 !== null) entry.u64 = u64;
        const pointed = readPointer(value, offset);
        if (readable(pointed)) entry.pointer = pointed.toString();
        if (Object.keys(entry).length) described.fields[offset] = entry;
    }
    if (!depth && cfg.chase) {
        let chased = 0;
        for (let offset = 0; offset <= 0xf8 && chased < (cfg.maxChasePerPointer || 8); offset += 8) {
            const pointed = readPointer(value, offset);
            if (!readable(pointed)) continue;
            described.nested.push(describe(pointed, label + '+0x' + offset.toString(16), 1));
            chased++;
        }
    }
    return described;
}

const registerNames = ['rax', 'rbx', 'rcx', 'rdx', 'rsi', 'rdi', 'rbp', 'r8', 'r9', 'r10', 'r11', 'r12', 'r13', 'r14', 'r15'];
let listeners = 0;
for (const hook of cfg.hooks) {
    const address = moduleBase.add(integer(hook.rva, 'hook.rva'));
    const expected = hook.expectedBytes.split(' ').map(value => parseInt(value, 16));
    let actual = null;
    try { actual = new Uint8Array(address.readByteArray(expected.length)); }
    catch (error) { send({kind: 'error', hook: hook.name, description: 'hook address not readable'}); continue; }
    if (!expected.every((value, index) => value === actual[index])) {
        send({kind: 'error', hook: hook.name, description: 'instruction fingerprint mismatch'});
        continue;
    }
    let hits = 0;
    const hookCap = hook.maxHits || cfg.maxHits;
    const hookOptions = {chase: hook.chase !== false, hexBytes: hook.hexBytes || cfg.hexBytes};
    Interceptor.attach(address, function () {
        if (hits >= hookCap) return;
        hits++;
        cfg.chase = hookOptions.chase;
        cfg.hexBytes = hookOptions.hexBytes;
        try {
            const context = this.context;
            const snapshot = {hook: hook.name, hit: hits, tid: Process.getCurrentThreadId(),
                observedAt: Date.now() / 1000, registers: {}, pointers: [], stack: []};
            for (const name of registerNames) {
                const value = context[name];
                snapshot.registers[name] = value.toString();
                if (readable(value)) snapshot.pointers.push(describe(value, name, 0));
            }
            for (const offset of cfg.stackOffsets) {
                const value = readPointer(context.rsp, offset);
                if (!readable(value)) continue;
                snapshot.stack.push(describe(value, 'rsp+' + offset.toString(16), 0));
            }
            send({kind: 'probe', data: snapshot});
        } catch (error) {
            send({kind: 'probe-error', hook: hook.name, description: String(error)});
        }
    });
    listeners++;
    send({kind: 'ready', hook: hook.name, address: address.toString()});
}
rpc.exports = {status() { return {listeners}; }};

})();
"""


def _target_from_pid(profile: ReceiverProfile, pid: int):
    for process in iter_linux_processes():
        if process.pid != pid:
            continue
        if process.executable.resolve() != profile.module_path.resolve():
            raise NativeReceiverError(
                f"PID {pid} runs {process.executable}, expected {profile.module_path}"
            )
        if profile.process_names and process.name not in set(profile.process_names):
            raise NativeReceiverError(f"PID {pid} is named {process.name!r}, expected {profile.process_names}")
        if profile.expected_build_id:
            actual = read_elf_build_id(process.executable)
            if actual != profile.expected_build_id:
                raise NativeReceiverError(
                    f"PID {pid} build-id {actual} does not match profile {profile.expected_build_id}"
                )
        return process
    raise NativeReceiverError(f"No process with PID {pid}")


def _agent_source(profile: ReceiverProfile, hooks: list[dict[str, str]], max_hits: int) -> str:
    config = {
        "modulePath": str(profile.module_path),
        "maxHits": max_hits,
        "hexBytes": 0x60,
        "maxStringBytes": 4096,
        "chase": True,
        "maxChasePerPointer": 8,
        "chaseHexBytes": 0x40,
        "fieldOffsets": list(range(0x08, 0x69, 8)) + [0x14, 0x10, 0x18, 0x50, 0x58],
        "stackOffsets": [0x60, 0x64, 0x80, 0x88, 0x138, 0x140, 0x1C0, 0x1C8, 0x320, 0x330],
        "layout": dict(profile.layout),
        "hooks": hooks,
    }
    return f"const CONFIG = {json.dumps(config, ensure_ascii=False)};\n" + FRIDA_AGENT


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Bounded memory probe for the Linux WeChat message loop")
    parser.add_argument("--profile", required=True, type=Path)
    parser.add_argument("--pid", type=int, help="Attach to this PID; validated against the profile")
    parser.add_argument("--seconds", type=float, default=240.0)
    parser.add_argument("--max-hits", type=int, default=6, help="Maximum recorded hits per hook")
    parser.add_argument("--hooks", default="stash-loop", help="Comma-separated catalogue entries")
    parser.add_argument("--output", type=Path, help="Write probe JSONL here as well")
    args = parser.parse_args(argv)

    hooks: list[dict[str, str]] = []
    for name in str(args.hooks).split(","):
        entry = HOOK_CATALOGUE.get(name.strip())
        if entry is None:
            parser.error(f"unknown hook catalogue entry: {name!r}")
        hooks.extend(entry)

    try:
        profile = ReceiverProfile.load(args.profile)
        target = _target_from_pid(profile, args.pid) if args.pid else discover_main_wechat_process(profile)
    except NativeReceiverError as error:
        print(f"Probe target error: {error}", file=sys.stderr)
        return 2

    try:
        frida = importlib.import_module("frida")
    except ImportError:
        print("Frida is not importable in this interpreter; use the receiver venv", file=sys.stderr)
        return 2

    sink = args.output.open("w", encoding="utf-8") if args.output else None
    counters: dict[str, int] = {}
    finished = False

    def emit(payload: dict[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        print(line, flush=True)
        if sink is not None:
            sink.write(line + "\n")
            sink.flush()

    session = frida.get_local_device().attach(target.pid)
    script = None
    try:
        script = session.create_script(_agent_source(profile, hooks, args.max_hits))

        def on_message(message: dict[str, Any], _data: Any) -> None:
            if message.get("type") != "send":
                emit({"kind": "unexpected", "payload": message})
                return
            payload = message.get("payload") or {}
            kind = str(payload.get("kind"))
            counters[kind] = counters.get(kind, 0) + 1
            if kind == "ready":
                emit(payload)
            elif kind == "probe":
                emit(payload)
            else:
                emit(payload)

        script.on("message", on_message)
        script.load()
        print(
            f"Probe attached to PID {target.pid} ({profile.identifier}) for {args.seconds:.0f}s; "
            f"hooks: {', '.join(hook['name'] for hook in hooks)}",
            file=sys.stderr,
        )
        deadline = time.monotonic() + max(args.seconds, 1.0)
        while time.monotonic() < deadline:
            time.sleep(0.5)
        finished = True
    finally:
        if script is not None:
            try:
                script.unload()
            except Exception:  # noqa: BLE001 - detach must never mask the summary
                pass
        try:
            session.detach()
        except Exception:  # noqa: BLE001
            pass
        if sink is not None:
            sink.close()

    print(
        "Probe finished: " + ", ".join(f"{name}={count}" for name, count in sorted(counters.items()))
        + ("" if finished else " (interrupted)"),
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
