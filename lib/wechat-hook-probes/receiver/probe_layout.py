"""Ground-truth-driven layout probe for the Linux WeChat message object.

probe_stash.py answers "does this hook point fire at all?".  This probe answers
"where do sender / room / content / server-id live inside the object?".

It attaches read-only to the running client for a bounded window, and for a
small number of hook hits dumps:

* the raw bytes of each candidate object (so ids can be searched afterwards),
* every std::string-shaped field found inside it (libc++ short *and* long
  layout, plus "pointer to std::string" indirections),
* every readable pointer that leads to printable UTF-8 text.

Correlating those dumps with the collector database (which knows the svrid,
room, sender and content of every message) pins the offsets recorded in the
version profile.

    PYTHONPATH=src .runtime/receiver-venv/bin/python \
        lib/wechat-hook-probes/receiver/probe_layout.py \
        --profile lib/wechat-hook-probes/receiver/profiles/wechat-4.1.13.9-x86_64.json \
        --hooks layout --seconds 420 --output .runtime/probe-layout.jsonl
"""
from __future__ import annotations

import argparse
import importlib
import json
import sys
import time
from pathlib import Path
from typing import Any, Sequence, TypedDict

from wechat_group_stats.native_receiver import (
    NativeReceiverError,
    ReceiverProfile,
    discover_main_wechat_process,
    iter_linux_processes,
    read_elf_build_id,
)


class Source(TypedDict, total=False):
    label: str
    reg: str
    stack: int
    chase: bool
    deep: bool
    stackScan: int
    ints: int
    chain: list
    dump: int


# Candidate hook points inside the 4.1.13.9 message-list loop.  Every entry
# carries an exact instruction fingerprint so a stale profile can never attach
# to the wrong instruction.
HOOK_CATALOGUE: dict[str, list[dict[str, Any]]] = {
    "layout": [
        {
            "name": "msg-type-read", "rva": "0x61c1955", "expectedBytes": "44 8b 72 14",
            "maxHits": 14,
            "sources": [
                {"label": "msg", "reg": "rdx", "chase": True},
                {"label": "ctx", "stack": 0x320, "chase": True},
                {"label": "shared", "stack": 0x330, "chase": True},
                {"label": "slot140", "stack": 0x140, "chase": True},
            ],
        },
        {
            "name": "loop-head", "rva": "0x61c0d10", "expectedBytes": "4c 8d b4 24 c0 01 00 00",
            "maxHits": 10,
            "sources": [
                {"label": "slot140", "stack": 0x140, "chase": True},
                {"label": "slot80", "stack": 0x80, "chase": True},
                {"label": "r14", "reg": "r14", "chase": True},
            ],
        },
        {
            "name": "entry", "rva": "0x61c0aa0", "expectedBytes": "55 41 57 41 56 41 55 41 54 53",
            "maxHits": 3,
            "sources": [
                {"label": "rdi", "reg": "rdi", "chase": True},
                {"label": "rsi", "reg": "rsi", "chase": True},
                {"label": "rdx", "reg": "rdx", "chase": True},
            ],
        },
    ],
    # Deep dumps: the message body is stored inline in the object next to the
    # header fields, so a large raw window plus marker/big-integer scanning
    # locates the content, sender and room offsets without guessing.
    "deep": [
        {
            "name": "msg-deep", "rva": "0x61c1955", "expectedBytes": "44 8b 72 14",
            "maxHits": 12,
            "sources": [
                {"label": "msg", "reg": "rdx", "deep": True},
            ],
        },
        {
            "name": "head-deep", "rva": "0x61c0d10", "expectedBytes": "4c 8d b4 24 c0 01 00 00",
            "maxHits": 8,
            "sources": [
                {"label": "slot140", "stack": 0x140, "deep": True},
            ],
        },
    ],
    # Stack scan: walk the whole current frame and decode every string-shaped
    # pointer found in it.  Correlating those texts with the collector database
    # reveals the exact slot -> object -> field chain the receiver must follow.
    "stack": [
        {
            "name": "msg-stack", "rva": "0x61c1955", "expectedBytes": "44 8b 72 14",
            "maxHits": 8,
            "sources": [{"label": "stack", "stackScan": 0x6000}],
        },
        {
            "name": "head-stack", "rva": "0x61c0d10", "expectedBytes": "4c 8d b4 24 c0 01 00 00",
            "maxHits": 6,
            "sources": [{"label": "stack", "stackScan": 0x6000}],
        },
    ],
    # Correlation capture: high hit caps so a long window can be matched
    # against the collector database timeline (send time vs. hook time).
    "corr": [
        {
            "name": "msg-corr", "rva": "0x61c1955", "expectedBytes": "44 8b 72 14",
            "maxHits": 600,
            "sources": [
                {"label": "msg", "reg": "rdx", "chase": True},
            ],
        },
        {
            "name": "head-corr", "rva": "0x61c0d10", "expectedBytes": "4c 8d b4 24 c0 01 00 00",
            "maxHits": 600,
            "sources": [
                {"label": "slot140", "stack": 0x140, "chase": True},
                {"label": "slot80", "stack": 0x80, "chase": True},
            ],
        },
    ],
    # Pointer-chain chase: follow the fields the dispatcher itself dereferences
    # (the 0x61c5680 string comparison walks msg+0x18 -> +0x8 -> std::string).
    "chase": [
        {
            "name": "msg-chase", "rva": "0x61c1955", "expectedBytes": "44 8b 72 14",
            "maxHits": 150,
            "sources": [
                {"label": "root", "reg": "rdx", "chase": True},
                {"label": "c08", "reg": "rdx", "chain": [0x08], "dump": 0x80},
                {"label": "c18", "reg": "rdx", "chain": [0x18], "dump": 0x80},
                {"label": "c18_8", "reg": "rdx", "chain": [0x18, 0x08], "dump": 0x80},
                {"label": "c48", "reg": "rdx", "chain": [0x48], "dump": 0x80},
            ],
        },
        {
            "name": "head-chase", "rva": "0x61c0d10", "expectedBytes": "4c 8d b4 24 c0 01 00 00",
            "maxHits": 100,
            "sources": [
                {"label": "ctx", "stack": 0x140, "chase": True},
                {"label": "ctx20", "stack": 0x140, "chain": [0x20], "dump": 0x80},
                {"label": "ctx10", "stack": 0x140, "chain": [0x10], "dump": 0x80},
                {"label": "slot80", "stack": 0x80, "chase": True},
            ],
        },
    ],
    # Receiver-shaped capture: for every 8-byte field, follow the wrapper chain
    # the dispatcher itself uses ([field] -> +8/+0x10/+0x18 -> std::string) and
    # record the text, so room / sender / content become visible in one pass.
    "chase2": [
        {
            "name": "msg-chase2", "rva": "0x61c1955", "expectedBytes": "44 8b 72 14",
            "maxHits": 80,
            "sources": [
                {"label": "msg", "reg": "rdx", "chase": True},
                {"label": "outstruct", "stack": 0x1c0, "chase": True},
            ],
        },
        {
            "name": "head-chase2", "rva": "0x61c0d10", "expectedBytes": "4c 8d b4 24 c0 01 00 00",
            "maxHits": 80,
            "sources": [
                {"label": "slot140", "stack": 0x140, "chase": True},
                {"label": "slot80", "stack": 0x80, "chase": True},
            ],
        },
    ],
    # Frame scan: content from slot140 identifies the message, while the whole
    # frame supplies the room string and any 19-digit server id, so the offsets
    # can be pinned by correlating against the collector database afterwards.
    "frame": [
        {
            "name": "head-frame", "rva": "0x61c0d10", "expectedBytes": "4c 8d b4 24 c0 01 00 00",
            "maxHits": 24,
            "sources": [
                {"label": "slot140", "stack": 0x140, "chase": True},
                {"label": "frame", "stackScan": 0x4000, "ints": 0x2000},
            ],
        },
    ],
    # Slot probes: slot 0x458 holds the serialized message (room + talker +
    # content), slot 0x80 the message object, slot140 the readable content.
    "probe2": [
        {
            "name": "head-probe2", "rva": "0x61c0d10", "expectedBytes": "4c 8d b4 24 c0 01 00 00",
            "maxHits": 40,
            "sources": [
                {"label": "slot140", "stack": 0x140, "chase": True},
                {"label": "buf458", "stack": 0x458, "chain": [], "dump": 0x120},
                {"label": "msg", "stack": 0x80, "chase": True},
                {"label": "ints", "stackScan": 0, "ints": 0x4000},
            ],
        },
    ],
    # probe3: the messageSvrId hunt.  A string mentioning "messageSvrId" was
    # seen inside the message object around +0x160 during the probe2 window, so
    # this capture widens the harvested window to 8 KiB, records raw hex beyond
    # the old 0x100 cut, and follows the two chains the dispatcher itself uses:
    #   [msg+0x18] -> +0x08 -> std::string   (the comparator key)
    #   [rsp+0x188] / [rsp+0x1c0]            (task + parsed output structures)
    # The collector-DB window taken alongside decides which of those carries the
    # current message's svrid rather than a stale value.
    "probe3": [
        {
            "name": "head3", "rva": "0x61c0d10", "expectedBytes": "4c 8d b4 24 c0 01 00 00",
            "maxHits": 60,
            "sources": [
                {"label": "slot140", "stack": 0x140, "chase": True},
                {"label": "msgbuf", "stack": 0x80, "chain": [], "dump": 0x300},
                {"label": "msgscan", "stack": 0x80, "chase": False},
                {"label": "key18", "stack": 0x80, "chain": [0x18, 0x08], "dump": 0x60},
                {"label": "task", "stack": 0x188, "chain": [], "dump": 0x200},
                {"label": "out", "stack": 0x1c0, "chain": [], "dump": 0x100},
                {"label": "ctx", "stack": 0x320, "chain": [], "dump": 0x100},
            ],
        },
        {
            "name": "type3", "rva": "0x61c1955", "expectedBytes": "44 8b 72 14",
            "maxHits": 60,
            "sources": [
                {"label": "msgbuf", "reg": "rdx", "chain": [], "dump": 0x300},
                {"label": "msgscan", "reg": "rdx", "chase": False},
                {"label": "key18", "reg": "rdx", "chain": [0x18, 0x08], "dump": 0x60},
            ],
        },
        {
            "name": "cmp3", "rva": "0x61c197e", "expectedBytes": "e8 fd 3c 00 00",
            "maxHits": 60,
            "sources": [
                {"label": "msgbuf", "reg": "rdx", "chain": [], "dump": 0x300},
                {"label": "out", "reg": "rsi", "chain": [], "dump": 0x120},
            ],
        },
    ],
    # probe5: does every incoming message carry a fresh session record with
    #   {"messageSvrId": "<id>", "MsgCreateTime": "<ts>"}?
    # Dump 2 KiB of both candidate objects plus a deep integer/marker scan so
    # the offline alignment can prove which record belongs to the current
    # message (fresh MsgCreateTime + matching collector-DB key).
    "probe5": [
        {
            "name": "head5", "rva": "0x61c0d10", "expectedBytes": "4c 8d b4 24 c0 01 00 00",
            "maxHits": 80,
            "sources": [
                {"label": "slot140", "stack": 0x140, "chase": True},
                {"label": "slotdump", "stack": 0x140, "chain": [], "dump": 0x400},
                {"label": "msgdump", "stack": 0x80, "chain": [], "dump": 0x800},
                {"label": "msgdeep", "stack": 0x80, "deep": True},
            ],
        },
        {
            "name": "type5", "rva": "0x61c1955", "expectedBytes": "44 8b 72 14",
            "maxHits": 80,
            "sources": [
                {"label": "rdxdump", "reg": "rdx", "chain": [], "dump": 0x800},
                {"label": "rdxdeep", "reg": "rdx", "deep": True},
            ],
        },
    ],
}


FRIDA_AGENT = r"""
'use strict';

// IIFE keeps helper names away from Frida's own injected globals.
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
if (moduleBase === null) throw new Error('profile module not mapped');

const POINTER = Process.pointerSize;

function readableValue(value, size) {
    if (value === null || value.isNull()) return false;
    const range = Process.findRangeByAddress(value);
    if (range === null || range.protection.indexOf('r') === -1) return false;
    if (size) {
        const end = value.add(size);
        if (end.compare(range.base.add(range.size)) > 0) return false;
    }
    return true;
}

function readU8(value) { try { return value.readU8(); } catch (error) { return null; } }
function readU32(value) { try { return value.readU32(); } catch (error) { return null; } }
function readU64(value) { try { return value.readU64().toString(); } catch (error) { return null; } }
function readPtr(value) { try { return value.readPointer(); } catch (error) { return null; } }

function hexText(value, length) {
    try {
        const bytes = new Uint8Array(value.readByteArray(length));
        let text = '';
        for (let index = 0; index < bytes.length; index++)
            text += bytes[index].toString(16).padStart(2, '0');
        return text;
    } catch (error) { return null; }
}

// libc++ std::string: byte 0 carries the "long" bit (and, when short, the
// length), long form keeps a data pointer at +0x10 and the size at +0x08.
function decodeStdString(address) {
    const tag = readU8(address);
    if (tag === null) return null;
    let length = null;
    let data = null;
    if (tag & 1) {
        const rawLength = readU64(address.add(8));
        if (rawLength === null) return null;
        length = Number(rawLength);
        data = readPtr(address.add(0x10));
        if (data === null) return null;
    } else {
        // Short form: the length lives in the first byte, data follows it.
        length = tag >>> 1;
        data = address.add(1);
        if (length > 63) return null;
    }
    if (!Number.isSafeInteger(length) || length < 0 || length > cfg.maxStringBytes) return null;
    if (!readableValue(data, Math.max(length, 1))) return null;
    try { return data.readUtf8String(length); } catch (error) { return null; }
}

function cString(address, limit) {
    if (!readableValue(address, 1)) return null;
    try { return address.readCString(limit); } catch (error) { return null; }
}

function interesting(text) {
    if (typeof text !== 'string') return false;
    if (text.length < cfg.minTextLength) return false;
    if (/[\u3000-\u9fff\uff00-\uffef]/.test(text)) return true;
    if (/wxid_|@chatroom|@openim|gh_|filehelper/.test(text)) return true;
    if (/^[\x20-\x7e]{4,}$/.test(text)) return true;
    return false;
}

function clip(text) {
    const limit = cfg.maxRecordedText;
    return text.length > limit ? text.slice(0, limit) + '...' : text;
}

function noteText(bucket, offset, kind, text) {
    if (!interesting(text)) return;
    const entry = {off: offset, kind, text: clip(text)};
    for (const existing of bucket) {
        if (existing.off === offset && existing.text === entry.text) return;
    }
    if (bucket.length < cfg.maxTextsPerObject) bucket.push(entry);
}

// Walk a region and collect every string-shaped field: an inline std::string,
// a pointer to one, a raw C string, or a pointer into printable UTF-8.
// Receiver-shaped dereference: [field] -> +0x8/+0x10/+0x18 -> std::string.
// The dispatcher itself compares this chain, so one of these fields must
// expose the session / talker string the receiver needs.
function harvestWrapped(base, size) {
    const out = [];
    for (let offset = 0; offset + POINTER <= size; offset += POINTER) {
        const wrapper = readPtr(base.add(offset));
        if (wrapper === null || !readableValue(wrapper, 0x20)) continue;
        const inline = decodeStdString(wrapper.add(0x08));
        if (inline !== null) noteText(out, offset, 'wrap+8-str', inline);
        for (const inner of [0x08, 0x10, 0x18]) {
            const object = readPtr(wrapper.add(inner));
            if (object === null || !readableValue(object, 24)) continue;
            const text = decodeStdString(object);
            if (text !== null) noteText(out, offset, 'wrap+' + inner.toString(16), text);
        }
        if (out.length >= cfg.maxTextsPerObject * 3) return out;
    }
    return out;
}

// Walk a region and collect every string-shaped field: an inline std::string,
// a pointer to one, a raw C string, or a pointer into printable UTF-8.
function harvest(base, size, chase) {
    const strings = [];
    const pointers = [];
    for (let offset = 0; offset + POINTER <= size; offset += POINTER) {
        const field = base.add(offset);
        const inline = decodeStdString(field);
        if (inline !== null) noteText(strings, offset, 'inline', inline);
        const pointed = readPtr(field);
        if (pointed === null || !readableValue(pointed, POINTER)) continue;
        pointers.push({off: offset, addr: pointed.toString()});
        const nested = decodeStdString(pointed);
        if (nested !== null) noteText(strings, offset, 'string*', nested);
        const raw = cString(pointed, 160);
        if (raw !== null) noteText(strings, offset, 'cstr*', raw);
        if (!chase) continue;
        for (let inner = 0; inner < 0x60; inner += POINTER) {
            const deeper = decodeStdString(pointed.add(inner));
            if (deeper !== null) noteText(strings, offset * 0x100 + inner, 'nested', deeper);
        }
    }
    return {strings, pointers};
}

function describe(address, label, chase) {
    const described = {label, address: address.toString(), mapped: true,
        hex: hexText(address, cfg.hexBytes), strings: [], pointers: []};
    try {
        const harvested = harvest(address, cfg.scanBytes, chase);
        described.strings = harvested.strings;
        described.pointers = harvested.pointers;
    } catch (error) {
        described.error = String(error);
    }
    if (cfg.wrapHarvest) described.wrapped = harvestWrapped(address, cfg.scanBytes);
    const scalars = {};
    for (const offset of cfg.scalarOffsets) {
        const value = readU32(address.add(offset));
        if (value !== null) scalars['0x' + offset.toString(16)] = value;
    }
    for (const offset of [0x48, 0x50]) {
        const value = readU64(address.add(offset));
        if (value !== null) scalars['0x' + offset.toString(16) + ':u64'] = value;
    }
    described.scalars = scalars;
    return described;
}

// The message body is stored inline, so a deep dump is scanned for ASCII
// markers (sender/room/xml) and for 64-bit integers that look like svrids.
function scanBuffer(address, size) {
    let buffer = null;
    try { buffer = new Uint8Array(address.readByteArray(size)); }
    catch (error) { return {markers: [], ints: []}; }
    const markers = [];
    outer:
    for (const marker of cfg.markers) {
        const needle = [];
        for (let index = 0; index < marker.length; index++) needle.push(marker.charCodeAt(index) & 0xff);
        for (let offset = 0; offset + needle.length <= buffer.length; offset++) {
            let matched = true;
            for (let index = 0; index < needle.length; index++) {
                if (buffer[offset + index] !== needle[index]) { matched = false; break; }
            }
            if (!matched) continue;
            const from = Math.max(0, offset - cfg.markerContext);
            const to = Math.min(buffer.length, offset + needle.length + cfg.markerContext);
            let hex = '';
            for (let index = from; index < to; index++) hex += buffer[index].toString(16).padStart(2, '0');
            markers.push({marker, off: offset, from, hex});
            if (markers.length >= cfg.maxMarkerHits) break outer;
        }
    }
    const limit = BigInt(cfg.bigIntMin);
    const ints = [];
    for (let offset = 0; offset + 8 <= buffer.length; offset += 8) {
        let value = 0n;
        for (let index = 7; index >= 0; index--) value = (value << 8n) | BigInt(buffer[offset + index]);
        if (value >= limit) ints.push({off: offset, value: value.toString()});
        if (ints.length > cfg.maxInts) break;
    }
    return {markers, ints};
}

function describeDeep(address, label) {
    const described = {label, address: address.toString(), mapped: true,
        hex: hexText(address, cfg.deepHexBytes), markers: [], ints: [], scalars: {}};
    const scanned = scanBuffer(address, cfg.deepHexBytes);
    described.markers = scanned.markers;
    described.ints = scanned.ints;
    for (const offset of cfg.scalarOffsets) {
        const value = readU32(address.add(offset));
        if (value !== null) described.scalars['0x' + offset.toString(16)] = value;
    }
    for (const offset of [0x14, 0x20, 0x28, 0x48, 0x50, 0x58, 0x60, 0x68]) {
        const value = readU64(address.add(offset));
        if (value !== null) described.scalars['0x' + offset.toString(16) + ':u64'] = value;
    }
    return described;
}

// Walk every pointer-sized slot of the current frame and decode the text it
// (or the object it points at) carries.  Slot offsets are recorded so the
// receiver can replay the same chain.
function harvestStack(rsp, size) {
    const strings = [];
    for (let offset = 0; offset + POINTER <= size; offset += POINTER) {
        const slot = readPtr(rsp.add(offset));
        if (slot === null || !readableValue(slot, 16)) continue;
        const direct = decodeStdString(slot);
        if (direct !== null) noteText(strings, offset, 'slot-string', direct);
        const raw = cString(slot, 160);
        if (raw !== null) noteText(strings, offset, 'slot-cstr', raw);
        const inner = readPtr(slot.add(8));
        if (inner !== null && readableValue(inner, 8)) {
            const text = decodeStdString(inner);
            if (text !== null) noteText(strings, offset + 0x10000, 'slot+8-string', text);
            const nestedRaw = cString(inner, 160);
            if (nestedRaw !== null) noteText(strings, offset + 0x20000, 'slot+8-cstr', nestedRaw);
        }
        for (let field = 0; field < 0x60; field += POINTER) {
            const pointed = readPtr(slot.add(field));
            if (pointed === null || !readableValue(pointed, 8)) continue;
            const text = decodeStdString(pointed);
            if (text !== null) noteText(strings, offset + 0x1000 + field, 'field-string', text);
            const fieldRaw = cString(pointed, 120);
            if (fieldRaw !== null) noteText(strings, offset + 0x2000 + field, 'field-cstr', fieldRaw);
        }
    }
    return strings;
}

// Walk a pointer chain ("chain": [0x18, 0x8]) from register/stack root and
// dump every node plus any strings reachable directly at that node.
// Scan raw memory for 64-bit values that look like 19-digit server ids so a
// frame can be searched for the message key of the message being processed.
function harvestInts(base, size) {
    const limit = BigInt(cfg.bigIntMin);
    const ints = [];
    for (let offset = 0; offset + 8 <= size; offset += 8) {
        const value = readU64(base.add(offset));
        if (value === null || value.length < 16) continue;
        if (BigInt(value) >= limit) {
            ints.push({off: offset, value});
            if (ints.length >= cfg.maxInts * 2) return ints;
        }
    }
    return ints;
}

function chainNodes(root, steps, dumpSize) {
    const nodes = [];
    let current = root;
    for (const step of steps) {
        if (current === null || !readableValue(current, 8)) return nodes;
        const node = {offset: step, address: current.toString(), hex: hexText(current, dumpSize)};
        const strings = [];
        noteText(strings, 0, 'node-string', decodeStdString(current));
        noteText(strings, 0, 'node-cstr', cString(current, 160));
        const linked = readPtr(current.add(8));
        if (linked !== null && readableValue(linked, 8)) {
            noteText(strings, 8, 'node+8-string', decodeStdString(linked));
            noteText(strings, 8, 'node+8-cstr', cString(linked, 160));
        }
        for (let inner = 0; inner < 0x60; inner += POINTER) {
            const deeper = readPtr(current.add(inner));
            if (deeper === null || !readableValue(deeper, 8)) continue;
            noteText(strings, inner, 'node-field-string', decodeStdString(deeper));
            noteText(strings, inner, 'node-field-cstr', cString(deeper, 120));
        }
        node.strings = strings;
        nodes.push(node);
        current = readPtr(current.add(step));
    }
    if (current !== null && readableValue(current, 8)) {
        const node = {offset: 'tail', address: current.toString(), hex: hexText(current, dumpSize)};
        const strings = [];
        noteText(strings, 0, 'tail-string', decodeStdString(current));
        noteText(strings, 0, 'tail-cstr', cString(current, 160));
        node.strings = strings;
        nodes.push(node);
    }
    return nodes;
}

const registerNames = ['rax', 'rbx', 'rcx', 'rdx', 'rsi', 'rdi', 'rbp', 'r8', 'r9',
    'r10', 'r11', 'r12', 'r13', 'r14', 'r15'];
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
    Interceptor.attach(address, function () {
        if (hits >= hookCap) return;
        hits++;
        try {
            const context = this.context;
            const snapshot = {hook: hook.name, hit: hits, observedAt: Date.now() / 1000,
                registers: {}, objects: []};
            for (const name of registerNames) snapshot.registers[name] = context[name].toString();
            for (const source of hook.sources) {
                if (source.stackScan) {
                    const harvested = harvestStack(context.rsp, source.stackScan);
                    snapshot.stackAddress = context.rsp.toString();
                    const object = {label: source.label, stackStrings: harvested};
                    if (source.ints) object.frameInts = harvestInts(context.rsp, source.ints);
                    snapshot.objects.push(object);
                    continue;
                }
                if (source.ints) {
                    snapshot.objects.push({label: source.label,
                        frameInts: harvestInts(context.rsp, source.ints)});
                    continue;
                }
                const value = source.reg ? context[source.reg] : readPtr(context.rsp.add(source.stack));
                if (value === null || !readableValue(value, POINTER)) continue;
                if (source.chain) {
                    snapshot.objects.push({label: source.label,
                        chain: chainNodes(value, source.chain, source.dump || 0x60)});
                    continue;
                }
                snapshot.objects.push(source.deep
                    ? describeDeep(value, source.label)
                    : describe(value, source.label, source.chase !== false));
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


def _agent_source(profile: ReceiverProfile, hooks: list[dict[str, Any]], max_hits: int) -> str:
    config = {
        "modulePath": str(profile.module_path),
        "maxHits": max_hits,
        "hexBytes": 0x100,
        "wrapHarvest": True,
        "deepHexBytes": 0x1000,
        "scanBytes": 0x2000,
        "maxStringBytes": 4096,
        "maxRecordedText": 600,
        "minTextLength": 2,
        "maxTextsPerObject": 80,
        "maxPointersPerObject": 64,
        "markers": ["wxid_", "@chatroom", "<msg", "fromusername", "tousername",
                    "<sysmsg", "revokemsg", "content", "Content"],
        "markerContext": 48,
        "maxMarkerHits": 24,
        "bigIntMin": "1000000000000000",
        "maxInts": 40,
        "scalarOffsets": [0x08, 0x10, 0x14, 0x18, 0x20, 0x28, 0x30, 0x38, 0x40, 0x68],
        "hooks": hooks,
    }
    return f"const CONFIG = {json.dumps(config, ensure_ascii=False)};\n" + FRIDA_AGENT


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Layout probe for the Linux WeChat message object")
    parser.add_argument("--profile", required=True, type=Path)
    parser.add_argument("--pid", type=int, help="Attach to this PID; validated against the profile")
    parser.add_argument("--seconds", type=float, default=300.0)
    parser.add_argument("--max-hits", type=int, default=0, help="Override the per-hook hit cap")
    parser.add_argument("--hooks", default="layout", help="Comma-separated catalogue entries")
    parser.add_argument("--output", type=Path, help="Write probe JSONL here as well")
    args = parser.parse_args(argv)

    hooks: list[dict[str, Any]] = []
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
        script = session.create_script(_agent_source(profile, hooks, args.max_hits or 12))

        def on_message(message: dict[str, Any], _data: Any) -> None:
            payload = message.get("payload") or {}
            kind = str(payload.get("kind"))
            counters[kind] = counters.get(kind, 0) + 1
            emit(payload)

        script.on("message", on_message)
        script.load()
        print(
            f"Layout probe attached to PID {target.pid} ({profile.identifier}) for {args.seconds:.0f}s; "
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
        "Layout probe finished: " + ", ".join(f"{name}={count}" for name, count in sorted(counters.items()))
        + ("" if finished else " (interrupted)"),
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
