/*
 * wechat_rt_agent.js - minimal realtime *receive* hook for Linux WeChat 4.1.13.9
 *
 * Purpose: emit one JSON event per newly received chat message, within milliseconds of the
 * message object having been parsed by the client (no DB polling).
 *
 * Hook point (see config/versions.json + docs/locating.md):
 *   micromsg::AddMsg::MergePartialFromCodedStream  (RVA 0x7DD5440 on 4.1.13.9)
 *   - rdi = const AddMsg*  (fully parsed message object when the function returns true)
 *   - rsi = google::protobuf::io::CodedInputStream*
 * The generated-protobuf class identity is proven by its vtable (RVA 0xA9731A8), whose
 * GetTypeName() slot materialises the literal "micromsg.AddMsg".
 *
 * Design rules:
 *   - never throw out of an Interceptor callback
 *   - verify the code prologue before attaching; refuse to attach on a mismatch unless forced
 *   - every memory read goes through a guarded reader with a hard page-range check
 *   - self-disable after `errorBudget` consecutive errors
 *   - all version-specific numbers come from WECHAT_RT_CONFIG (config/versions.json)
 *
 * This file is loaded by receiver/frida_source.py, which injects
 *   globalThis.WECHAT_RT_CONFIG = <config/versions.json as JSON>;
 *
 * Standalone:  frida -n wechat -l agent/wechat_rt_agent.js
 */

'use strict';

/* ------------------------------------------------------------------ config */

var CFG = (typeof globalThis !== 'undefined' && globalThis.WECHAT_RT_CONFIG) || {};
var ACFG = CFG.agent || {};
var VERSION = CFG.defaultVersion || null;
var VCFG = (CFG.versions || {})[VERSION] || null;

var MAX_STRING = ACFG.maxStringBytes || 65536;
var ERROR_BUDGET = ACFG.errorBudget || 32;
var MAX_DEDUP = ACFG.maxDedupEntries || 20000;
var DEDUP_TTL_MS = ACFG.dedupTtlMs || 300000;
var PROBE = !!ACFG.probe || !!CFG.probe;

/* ------------------------------------------------------------------ state */

var state = {
  version: VERSION,
  module: VCFG ? VCFG.module : null,
  base: null,
  size: 0,
  verification: 'not-run',
  attached: [],
  errors: 0,
  consecutiveErrors: 0,
  emitted: 0,
  outEmitted: 0,
  duplicates: 0,
  dropped: 0,
  disabled: false,
  seq: 0,
  lastError: null,
  startedAt: Date.now(),
  // Learned at runtime from the receive path: an incoming micromsg::AddMsg always has
  // ToUserName == this account (for private chats it is the peer, for groups it is still us).
  // Used as `senderId` for outgoing messages so the agent does not need a hard-coded account id.
  ownWxid: null
};

var dedup = new Map(); // key -> ts

function log(msg) {
  try { send({ type: 'log', event: 'log', level: 'info', message: msg, ts: Date.now() }); } catch (e) {}
}

function logErr(msg) {
  try { send({ type: 'log', event: 'log', level: 'error', message: String(msg), ts: Date.now() }); } catch (e) {}
}

/* ----------------------------------------------------------- memory helpers */

function moduleByName(name) {
  try {
    return Process.getModuleByName(name);
  } catch (e) {
    try {
      var mods = Process.enumerateModules();
      for (var i = 0; i < mods.length; i++) {
        if (mods[i].name === name || mods[i].path.indexOf('/' + name) >= 0) return mods[i];
      }
    } catch (e2) {}
    return null;
  }
}

function inModule(p) {
  if (!state.base) return false;
  var a = p;
  return a.compare(state.base) >= 0 && a.compare(state.base.add(state.size)) < 0;
}

/** True when [p, p+len) is fully inside a readable range. */
function isReadable(p, len) {
  if (len < 0) return false;
  if (!p || p.isNull()) return false;
  var range = null;
  try {
    range = Process.findRangeByAddress(p);
  } catch (e) {
    range = null;
  }
  if (range === null) {
    // Frida-owned allocations (Memory.alloc) may not be reported by findRangeByAddress.
    // Frida turns a faulting read into a JS exception, so a guarded probe is safe.
    try {
      p.readByteArray(Math.min(Math.max(len, 1), 64));
      return true;
    } catch (e2) {
      return false;
    }
  }
  if (range.protection.indexOf('r') < 0) return false;
  try {
    var end = p.add(len);
    var rend = range.base.add(range.size);
    return end.compare(rend) <= 0;
  } catch (e3) {
    return false;
  }
}

function readHex(p, len) {
  try {
    // NOTE: Frida 17 removed Memory.readByteArray() from QJS - use the NativePointer method.
    var b = new Uint8Array(p.readByteArray(len));
    var out = [];
    for (var i = 0; i < b.length; i++) {
      out.push(('0' + b[i].toString(16)).slice(-2));
    }
    return out.join(' ');
  } catch (e) {
    return '<read-error:' + e + '>';
  }
}

/**
 * Runtime class-identity proof for the hook target:
 *   vptr = base + addmsg.vtableRva  (Itanium ABI: vptr points at slot[0], [vptr-8] = typeinfo)
 *   slot[2] must be GetTypeName()  (materialises the literal "micromsg.AddMsg")
 *   slot[8] must be MergePartialFromCodedStream() == the parser we hook
 * This is stronger than a byte comparison: it proves the *class*, not just the code bytes.
 */
function verifyClassIdentity() {
  var spec = VCFG.addmsg;
  var out = { ok: false };
  try {
    var vptr = state.base.add(parseInt(spec.vtableRva, 16));
    var getName = state.base.add(parseInt(spec.getTypeNameRva, 16)).toString();
    var parser = state.base.add(parseInt(spec.parserRva, 16)).toString();
    var slot2 = vptr.add(2 * 8).readPointer().toString();
    var slot8 = vptr.add(8 * 8).readPointer().toString();
    out = {
      ok: slot2 === getName && slot8 === parser,
      vptr: vptr.toString(),
      slot2: slot2,
      slot8: slot8,
      expectedGetTypeName: getName,
      expectedParser: parser,
      typeinfo: vptr.sub(8).readPointer().toString()
    };
  } catch (e) {
    out = { ok: false, error: String(e) };
  }
  return out;
}

function readI32(p, off) {
  try { return p.add(off).readS32(); } catch (e) { return null; }
}

function readU64(p, off) {
  try { return p.add(off).readU64().toString(); } catch (e) { return null; }
}

/**
 * Decode a C++ std::string.
 * The xwechat core is clang/libc++: std::string is 24 bytes (allocation size 0x18),
 * __short = {u8 __size_ (== len<<1); char __data_[23]}, __long = {size_t __cap_; size_t __size_; char* __data_}.
 * A libstdc++ (32-byte) layout is also tried as a fallback, and the caller does not need to care.
 */
function readCxxString(p) {
  if (!p || p.isNull()) return null;
  var v = readCxxStringLibcxx(p);
  if (v !== null) return v;
  return readCxxStringLibstdcpp(p);
}

function readCxxStringLibcxx(p) {
  if (!isReadable(p, 24)) return null;
  var b0 = p.readU8();
  if (b0 & 1) {
    // long form: __size_ at +8, __data_ at +16
    var len;
    try { len = p.add(8).readU64().toNumber(); } catch (e) { return null; }
    if (!(len >= 0 && len <= MAX_STRING)) return null;
    var dp = p.add(16).readPointer();
    if (!isReadable(dp, len + 1)) return null;
    try { return { value: dp.readUtf8String(len), len: len, encoding: 'libc++/long' }; } catch (e) { return null; }
  }
  // short form: __size_ == len<<1, data at +1 (max 22 chars + NUL)
  var slen = b0 >>> 1;
  if (slen > 22) return null;
  if (!isReadable(p.add(1), slen + 1)) return null;
  try {
    var s = p.add(1).readUtf8String(slen);
    if (p.add(1 + slen).readU8() !== 0) return null;
    return { value: s, len: slen, encoding: 'libc++/short' };
  } catch (e) {
    return null;
  }
}

function readCxxStringLibstdcpp(p) {
  if (!isReadable(p, 32)) return null;
  var ptrv = p.readPointer();
  var len;
  try { len = p.add(8).readU64().toNumber(); } catch (e) { return null; }
  if (!(len >= 0 && len <= MAX_STRING)) return null;
  var data = ptrv.equals(p.add(16)) ? p.add(16) : ptrv;
  if (!isReadable(data, len + 1)) return null;
  try { return { value: data.readUtf8String(len), len: len, encoding: 'libstdc++' }; } catch (e) { return null; }
}

/** Generic protobuf wire decoder (used by probe mode to surface unknown fields). */
function decodeProtoFields(p, len, maxFields) {
  var out = [];
  if (!isReadable(p, Math.min(len, 4096))) return out;
  var off = 0;
  var max = Math.min(len, MAX_STRING);
  var guard = 0;
  while (off < max && out.length < (maxFields || 64) && guard++ < 4096) {
    var key = 0, shift = 0, byte;
    do {
      if (off >= max) return out;
      byte = p.add(off).readU8(); off++;
      key |= (byte & 0x7f) << shift; shift += 7;
    } while (byte & 0x80);
    var fnum = key >>> 3, wt = key & 7;
    if (fnum === 0) return out;
    if (wt === 0) {
      var v = 0; shift = 0;
      do {
        if (off >= max) return out;
        byte = p.add(off).readU8(); off++;
        v += (byte & 0x7f) * Math.pow(2, shift); shift += 7;
      } while (byte & 0x80);
      out.push({ f: fnum, wire: 0, value: v });
    } else if (wt === 2) {
      var l = 0; shift = 0;
      do {
        if (off >= max) return out;
        byte = p.add(off).readU8(); off++;
        l |= (byte & 0x7f) << shift; shift += 7;
      } while (byte & 0x80);
      if (l < 0 || off + l > max) return out;
      var sv = null;
      try { sv = p.add(off).readUtf8String(l); } catch (e) { sv = null; }
      out.push({ f: fnum, wire: 2, len: l, text: sv, hex: sv === null ? readHex(p.add(off), Math.min(l, 64)) : null });
      off += l;
    } else if (wt === 5) {
      out.push({ f: fnum, wire: 5, value: p.add(off).readU32() }); off += 4;
    } else if (wt === 1) {
      out.push({ f: fnum, wire: 1, value: p.add(off).readU64().toString() }); off += 8;
    } else {
      return out;
    }
  }
  return out;
}

/**
 * Read a micromsg.SKBuiltinString_t field.
 * Layout (verified from the generated parser at RVA 0x7DD5440 / nested parser 0x7B87050):
 *   AddMsg + off            -> SKBuiltinString_t*   (24 bytes = vptr + has_bits + std::string*)
 *   SKBuiltinString_t + 0x08 -> std::string*
 *   std::string              -> libc++ 24-byte SSO string (see readCxxString)
 * The same helper works for any field tagged with type "skstring" in config/versions.json.
 */
function readSkString(msgPtr, off) {
  try {
    var wrapper = msgPtr.add(off).readPointer();
    if (wrapper.isNull()) return null;
    if (!isReadable(wrapper, 0x18)) return null;
    var sp = wrapper.add(8).readPointer();
    if (sp.isNull()) return null;
    if (!isReadable(sp, 24)) return null;
    return readCxxString(sp);
  } catch (e) {
    return null;
  }
}

function fieldValue(msgPtr, spec) {
  var off = parseInt(spec.offset, 16);
  if (spec.type === 'int32') return readI32(msgPtr, off);
  if (spec.type === 'uint32') {
    try { return msgPtr.add(off).readU32(); } catch (e) { return null; }
  }
  if (spec.type === 'uint64') return readU64(msgPtr, off);
  if (spec.type === 'skstring') {
    var v = readSkString(msgPtr, off);
    return v === null ? null : v.value;
  }
  if (spec.type === 'string') {
    // direct libc++ std::string* stored in the field slot
    try {
      var p = msgPtr.add(off).readPointer();
      if (p.isNull()) return null;
      var s = readCxxString(p);
      return s === null ? null : s.value;
    } catch (e) { return null; }
  }
  return null;
}

/* --------------------------------------------------------------- dedup/emit */

/**
 * Dedup key preference: the 64-bit server id (AddMsg field 12, verified live to exceed 2^32:
 * e.g. 4278736330129424033) is the globally unique message id; the 32-bit MsgId is only unique
 * within the client and wraps, so it is the second choice.
 */
function dedupKeyFor(ev) {
  // outgoing messages carry no server id - the client-side ClientMsgId plus the send second
  // identifies them; the ByteSizeLong and Serialize hooks both fire for one send, so this is
  // what collapses them into a single event.
  if (ev.direction === 'out' && ev.clientMsgId) return 'out:' + ev.timestamp + ':' + ev.clientMsgId;
  if (ev.newMsgId && ev.newMsgId !== '0') return 'nm:' + ev.newMsgId;
  if (ev.msgId && ev.msgId !== '0') return 'id:' + ev.msgId;
  return 'h:' + ev.senderId + '|' + ev.roomId + '|' + ev.msgType + '|' + ev.timestamp + '|' +
         (ev.content || '').slice(0, 32);
}

function dedupSeen(key) {
  var now = Date.now();
  var prev = dedup.get(key);
  if (prev !== undefined && now - prev < DEDUP_TTL_MS) return true;
  dedup.set(key, now);
  if (dedup.size > MAX_DEDUP) {
    var cutoff = now - DEDUP_TTL_MS;
    dedup.forEach(function (ts, k) {
      if (ts < cutoff) dedup.delete(k);
    });
    // still too big? drop oldest insertions
    var it = dedup.keys();
    while (dedup.size > MAX_DEDUP) {
      var nx = it.next();
      if (nx.done) break;
      dedup.delete(nx.value);
    }
  }
  return false;
}

function emit(ev) {
  try {
    send(ev);
  } catch (e) {
    state.dropped++;
  }
}

/* --------------------------------------------------------------- hook: AddMsg */

function buildMessageEvent(msgPtr, cisPtr) {
  var f = VCFG.addmsg.fields;
  var recvTimeMs = Date.now();

  var msgId = fieldValue(msgPtr, f.msgId);
  var msgType = fieldValue(msgPtr, f.msgType);
  var fromUser = fieldValue(msgPtr, f.fromUser) || '';
  var toUser = fieldValue(msgPtr, f.toUser) || '';
  var content = fieldValue(msgPtr, f.content);
  if (content === null) content = null;
  var newMsgId = f.newMsgId ? fieldValue(msgPtr, f.newMsgId) : null;
  var createTime = f.createTime ? fieldValue(msgPtr, f.createTime) : null;

  // Server-side CreateTime (micromsg AddMsg field 9 @ +0x48) is the authoritative timestamp; it lets
  // consumers measure true end-to-end latency as recvTimeMs/1000 - timestamp. Fall back to local
  // receive time when the field is absent or implausible.
  var timestamp = Math.floor(recvTimeMs / 1000);
  var timestampSource = 'recv_time';
  if (typeof createTime === 'number' && createTime > 1500000000 &&
      createTime <= timestamp + 60 && createTime > timestamp - 86400) {
    timestamp = createTime;
    timestampSource = 'msg_ctime';
  }

  var isGroup = fromUser.indexOf('@chatroom') >= 0 || toUser.indexOf('@chatroom') >= 0;

  // Learn our own account id from the receive path (see state.ownWxid).
  if (toUser && toUser.indexOf('@chatroom') < 0 && toUser !== fromUser) {
    if (state.ownWxid !== toUser) {
      state.ownWxid = toUser;
      log('learned own account id = ' + toUser);
    }
  }

  var roomId = null;
  var senderId = '';
  if (isGroup) {
    roomId = fromUser.indexOf('@chatroom') >= 0 ? fromUser : toUser;
    senderId = fromUser === roomId ? '' : fromUser;
    if (content) {
      var ix = content.indexOf(':\n');
      if (ix > 0 && ix <= 64) {
        senderId = content.substring(0, ix);
        content = content.substring(ix + 2);
      }
    }
    if (!senderId) senderId = fromUser;
  } else {
    senderId = fromUser;
  }

  var ev = {
    schema: 'wechat-rt.event/v1',
    event: 'message',
    msgId: msgId === null ? '' : String(msgId),
    msgType: msgType === null ? 0 : msgType,
    roomId: roomId,
    senderId: senderId,
    toUser: toUser,
    newMsgId: newMsgId === null ? null : String(newMsgId),
    content: content,
    timestamp: timestamp,
    timestampSource: timestampSource,
    isGroup: isGroup,
    recvTimeMs: recvTimeMs,
    source: 'addmsg_parse',
    version: VERSION,
    seq: ++state.seq,
    pid: Process.id,
    tid: Process.getCurrentThreadId()
  };

  if (PROBE) {
    ev.debug = {
      msgPtr: msgPtr.toString(),
      addmsgFields: {},
      cxxStringEncoding: {
        fromUser: fromUser ? 'ok' : null
      }
    };
    var keys = Object.keys(f);
    for (var i = 0; i < keys.length; i++) {
      var k = keys[i];
      ev.debug.addmsgFields[k] = fieldValue(msgPtr, f[k]);
    }
    ev.debug.rawObjectHex = readHex(msgPtr, 0x80);
    if (cisPtr && !cisPtr.isNull()) {
      try {
        var cur = cisPtr.add(8).readPointer();
        var end = cisPtr.add(0x10).readPointer();
        var avail = cur.compare(end) < 0 ? end.sub(cur).toInt32() : 0;
        if (avail > 0) {
          var n = Math.min(avail, 4096);
          ev.debug.codedInputHex = readHex(cur, n);
          ev.debug.rawFields = decodeProtoFields(cur, n, 48);
        }
      } catch (e) {}
    }
  }
  return ev;
}

/* ------------------------------------------- hook: MicroMsgRequestNew (outgoing) */

/**
 * Runtime class-identity proof for the OUTGOING message class micromsg::MicroMsgRequestNew.
 * Same ABI facts as AddMsg: [vptr-8] = typeinfo, slot[2] = GetTypeName (materialises
 * "micromsg.MicroMsgRequestNew"), slot[8] = MergePartialFromCodedStream (its generated parser).
 */
function verifyOutgoingIdentity() {
  var spec = VCFG.outgoing;
  var out = { ok: false };
  if (!spec) return out;
  try {
    var vptr = state.base.add(parseInt(spec.vtableRva, 16));
    var getName = state.base.add(parseInt(spec.getTypeNameRva, 16)).toString();
    var parser = state.base.add(parseInt(spec.parserRva, 16)).toString();
    var slot2 = vptr.add(2 * 8).readPointer().toString();
    var slot8 = vptr.add(8 * 8).readPointer().toString();
    out = {
      ok: slot2 === getName && slot8 === parser,
      vptr: vptr.toString(),
      slot2: slot2,
      slot8: slot8,
      expectedGetTypeName: getName,
      expectedParser: parser,
      typeinfo: vptr.sub(8).readPointer().toString()
    };
  } catch (e) {
    out = { ok: false, error: String(e) };
  }
  return out;
}

/**
 * Build a canonical event from a live micromsg::MicroMsgRequestNew.
 * Field offsets come from the generated serializer body (see config/versions.json outgoing.fields):
 * has_bits at +0x34 with bit 1<<(fieldNumber-1).
 */
function buildOutgoingEvent(reqPtr) {
  var spec = VCFG.outgoing;
  var f = spec.fields;
  var recvTimeMs = Date.now();

  var content = f.content ? fieldValue(reqPtr, f.content) : null;
  var toUser = f.toUser ? (fieldValue(reqPtr, f.toUser) || '') : '';
  var msgType = f.msgType ? fieldValue(reqPtr, f.msgType) : null;
  var createTime = f.createTime ? fieldValue(reqPtr, f.createTime) : null;
  var clientMsgId = f.clientMsgId ? fieldValue(reqPtr, f.clientMsgId) : null;

  // A MicroMsgRequestNew that carries neither a recipient nor content is not a chat message
  // (the class is also instantiated for internal probes); drop it instead of emitting noise.
  if (!toUser && (content === null || content === '')) return null;

  // Field 4 is the client's CreateTime for the outgoing message; the client clock is SNTP-synced
  // (measured skew +90 ms against the receiver host), so it is a usable latency reference.
  var timestamp = Math.floor(recvTimeMs / 1000);
  var timestampSource = 'recv_time';
  if (typeof createTime === 'number' && createTime > 1500000000 &&
      createTime <= timestamp + 60 && createTime > timestamp - 86400) {
    timestamp = createTime;
    timestampSource = 'out_req_ctime';
  }

  var isGroup = toUser.indexOf('@chatroom') >= 0;
  var ev = {
    schema: 'wechat-rt.event/v1',
    event: 'message',
    direction: 'out',
    msgId: '',
    msgType: msgType === null ? 0 : msgType,
    roomId: isGroup ? toUser : null,
    senderId: state.ownWxid || spec.ownWxid || '',
    toUser: toUser,
    newMsgId: null,
    clientMsgId: clientMsgId === null ? null : String(clientMsgId),
    content: content,
    timestamp: timestamp,
    timestampSource: timestampSource,
    isGroup: isGroup,
    recvTimeMs: recvTimeMs,
    source: 'out_msg_req',
    version: VERSION,
    seq: ++state.seq,
    pid: Process.id,
    tid: Process.getCurrentThreadId()
  };

  if (PROBE) {
    ev.debug = {
      reqPtr: reqPtr.toString(),
      hasBits: readHex(reqPtr.add(parseInt(spec.hasBitsOffset, 16)), 1),
      rawObjectHex: readHex(reqPtr, parseInt(spec.objectSize, 16)),
      fields: {}
    };
    var keys = Object.keys(f);
    for (var i = 0; i < keys.length; i++) {
      if (keys[i].charAt(0) === '_') continue;
      ev.debug.fields[keys[i]] = fieldValue(reqPtr, f[keys[i]]);
    }
  }
  return ev;
}

function attachOutgoingHook() {
  var spec = VCFG.outgoing;
  if (!spec || !spec.enabled) return false;

  state.outIdentity = verifyOutgoingIdentity();
  if (!state.outIdentity.ok && !CFG.force) {
    logErr('outgoing class identity check FAILED: ' + JSON.stringify(state.outIdentity));
    emit({
      schema: 'wechat-rt.event/v1',
      event: 'error',
      error: 'outgoing-identity-check-failed',
      identity: state.outIdentity
    });
    return false;
  }

  var vptrExpected = state.base.add(parseInt(spec.vtableRva, 16)).toString();
  var objSize = parseInt(spec.objectSize, 16);
  var hookSpecs = spec.hooks || [];
  var attachedAny = false;

  for (var i = 0; i < hookSpecs.length; i++) {
    var hs = hookSpecs[i];
    var target = state.base.add(parseInt(hs.rva, 16));
    if (hs.prologue) {
      var got = readHex(target, hs.prologue.split(' ').length);
      if (got !== hs.prologue) {
        if (looksIntercepted(got)) {
          state.disabled = true;
          logErr('refusing outgoing hook ' + hs.name + ': entry is already instrumented at ' + target);
          emit({ schema: 'wechat-rt.event/v1', event: 'error', error: 'hook-collision', hook: hs.name });
          return false;
        }
        logErr('outgoing hook ' + hs.name + ' prologue mismatch at ' + target +
               ': got [' + got + '] want [' + hs.prologue + ']');
        continue;
      }
    }
    /*jshint loopfunc:true */
    var listener = Interceptor.attach(target, {
      onEnter: function (args) {
        if (state.disabled) return;
        try {
          var self = args[0];
          if (!self || self.isNull()) return;
          if (!isReadable(self, objSize)) return;
          // Per-object identity: the first word of the object must be the MicroMsgRequestNew
          // vtable. This makes a wrong-address attach harmless (it would simply emit nothing).
          if (self.readPointer().toString() !== vptrExpected) return;
          var ev = buildOutgoingEvent(self);
          if (ev === null) return;
          var key = dedupKeyFor(ev);
          if (dedupSeen(key)) { state.duplicates++; return; }
          state.outEmitted++;
          state.consecutiveErrors = 0;
          emit(ev);
        } catch (e) {
          state.consecutiveErrors++;
          state.errors++;
          state.lastError = String(e);
          logErr('outgoing hook error: ' + e);
          if (state.consecutiveErrors >= ERROR_BUDGET) {
            state.disabled = true;
            logErr('disabling hooks after ' + ERROR_BUDGET + ' consecutive errors');
          }
        }
      }
    });
    state.attached.push({ name: hs.name, address: target.toString(), listener: listener });
    log('hooked ' + spec.className + ' ' + hs.name + ' (slot ' + hs.slot + ') at ' + target);
    attachedAny = true;
  }
  return attachedAny;
}

/**
 * True when the first bytes look like an *active* interceptor patch rather than drifted code.
 * A second session must never stack another hook on that entry: unloading overlapping Frida
 * sessions can crash the target even when class identity is otherwise correct.
 */
function looksIntercepted(hex) {
  if (typeof hex !== 'string') return false;
  var b = hex.split(' ');
  if (b[0] === 'e9') return true;
  if (b[0] === 'ff' && b[1] === '25') return true;
  return false;
}

function attachAddMsgHook() {
  var spec = VCFG.addmsg;
  var ptr = state.base.add(parseInt(spec.parserRva, 16));

  // identity first, bytes second - a wrong vptr must never be trusted
  state.identity = verifyClassIdentity();
  if (!state.identity.ok && !CFG.force) {
    logErr('class identity check FAILED: ' + JSON.stringify(state.identity));
    emit({ schema: 'wechat-rt.event/v1', event: 'error', error: 'identity-check-failed', identity: state.identity });
    return false;
  }

  var prologue = spec.prologue ? readHex(ptr, spec.prologue.split(' ').length) : null;
  var expected = spec.prologue || null;
  if (expected && (prologue === null || prologue.indexOf('<read-error') === 0)) {
    state.verification = 'read-error';
    logErr('could not read AddMsg parser prologue at ' + ptr + ': ' + prologue);
    if (!CFG.force) return false;
  } else if (expected && prologue !== expected) {
    if (looksIntercepted(prologue)) {
      state.verification = 'already-instrumented';
      state.disabled = true;
      logErr('refusing AddMsg hook: parser entry is already instrumented (' + prologue + ')');
      emit({ schema: 'wechat-rt.event/v1', event: 'error', error: 'hook-collision', hook: 'addmsg_parser' });
      return false;
    } else {
      state.verification = 'prologue-mismatch';
      logErr('AddMsg parser prologue mismatch at ' + ptr + ': got [' + prologue + '] want [' + expected + ']');
      if (!CFG.force) return false;
    }
  } else {
    state.verification = 'prologue-ok';
  }

  var listener = Interceptor.attach(ptr, {
    onEnter: function (args) {
      this.msgPtr = args[0];
      this.cisPtr = args[1];
      this.event = null;
    },
    onLeave: function (retval) {
      if (state.disabled) return;
      try {
        var ok = true;
        try { ok = retval.toInt32() !== 0; } catch (e) { ok = true; }
        if (!ok) return; // parse failed, object is incomplete
        var msgPtr = this.msgPtr;
        if (!msgPtr || msgPtr.isNull()) return;
        if (!isReadable(msgPtr, 0x70)) return;
        var ev = buildMessageEvent(msgPtr, this.cisPtr);
        var key = dedupKeyFor(ev);
        if (dedupSeen(key)) { state.duplicates++; return; }
        state.emitted++;
        state.consecutiveErrors = 0;
        emit(ev);
      } catch (e) {
        state.consecutiveErrors++;
        state.errors++;
        state.lastError = String(e);
        logErr('AddMsg hook error: ' + e);
        if (state.consecutiveErrors >= ERROR_BUDGET) {
          state.disabled = true;
          logErr('disabling AddMsg hook after ' + ERROR_BUDGET + ' consecutive errors');
        }
      }
    }
  });
  state.attached.push({ name: 'addmsg_parser', address: ptr.toString(), listener: listener });
  log('hooked micromsg::AddMsg::MergePartialFromCodedStream at ' + ptr + ' (' + state.verification + ')');
  return true;
}

/* ------------------------------------------- optional hook: sync DB sink */

function attachSyncSinkHook() {
  var spec = VCFG.syncSink;
  if (!spec || !spec.enabled) return false;
  var ptr = state.base.add(parseInt(spec.rva, 16));
  if (spec.prologue) {
    var got = readHex(ptr, spec.prologue.split(' ').length);
    if (got !== spec.prologue) {
      if (looksIntercepted(got)) {
        state.disabled = true;
        logErr('refusing sync sink hook: entry is already instrumented at ' + ptr);
        emit({ schema: 'wechat-rt.event/v1', event: 'error', error: 'hook-collision', hook: 'sync_db_sink' });
        return false;
      }
      logErr('sync sink prologue mismatch at ' + ptr + ': got [' + got + '] want [' + spec.prologue + ']');
      return false;
    }
  }
  var elSize = parseInt(spec.elementSize, 16);
  var listener = Interceptor.attach(ptr, {
    onEnter: function (args) {
      if (state.disabled) return;
      try {
        var vec = args[spec.vectorArgIndex];
        if (!vec || vec.isNull() || !isReadable(vec, 16)) return;
        var begin = vec.add(parseInt(spec.vectorBeginOffset, 16)).readPointer();
        var end = vec.add(parseInt(spec.vectorEndOffset, 16)).readPointer();
        if (begin.isNull() || end.isNull()) return;
        var count = end.sub(begin).toInt32() / elSize;
        if (count <= 0 || count > 4096) return;
        var ev = {
          schema: 'wechat-rt.event/v1',
          event: 'sync_batch',
          count: count,
          source: 'AddMessageListToDBForSync',
          version: VERSION,
          recvTimeMs: Date.now(),
          pid: Process.id,
          tid: Process.getCurrentThreadId()
        };
        if (PROBE) {
          var dumps = [];
          var n = Math.min(count, 4);
          for (var i = 0; i < n; i++) {
            dumps.push(readHex(begin.add(i * elSize), Math.min(elSize, 0x180)));
          }
          ev.debug = { elementSize: elSize, dumps: dumps };
        }
        emit(ev);
      } catch (e) {
        state.errors++;
        state.consecutiveErrors++;
        state.lastError = String(e);
        logErr('sync sink hook error: ' + e);
        if (state.consecutiveErrors >= ERROR_BUDGET) {
          state.disabled = true;
          logErr('disabling hooks after ' + ERROR_BUDGET + ' consecutive errors');
        }
      }
    }
  });
  state.attached.push({ name: 'sync_db_sink', address: ptr.toString(), listener: listener });
  log('hooked AddMessageListToDBForSync at ' + ptr);
  return true;
}

/* --------------------------------------------------------------- bootstrap */

function main() {
  if (!VCFG) {
    logErr('no version config for defaultVersion=' + VERSION + ' - aborting');
    emit({ schema: 'wechat-rt.event/v1', event: 'error', error: 'missing-version-config', version: VERSION });
    return;
  }
  var mod = moduleByName(VCFG.module);
  if (!mod) {
    logErr('module not found: ' + VCFG.module);
    emit({ schema: 'wechat-rt.event/v1', event: 'error', error: 'module-not-found', module: VCFG.module });
    return;
  }
  state.base = mod.base;
  state.size = mod.size;
  log('module ' + mod.name + ' base=' + mod.base + ' size=' + mod.size + ' path=' + mod.path);

  var ok = attachAddMsgHook();
  var okOut = attachOutgoingHook();
  attachSyncSinkHook();

  emit({
    schema: 'wechat-rt.event/v1',
    event: 'agent_ready',
    version: VERSION,
    buildId: VCFG.buildId || null,
    module: mod.name,
    base: mod.base.toString(),
    moduleSize: mod.size,
    verification: state.verification,
    identity: state.identity || null,
    outgoingIdentity: state.outIdentity || null,
    hooked: ok,
    hookedOutgoing: okOut,
    probe: PROBE,
    hooks: state.attached.map(function (h) { return h.name + '@' + h.address; }),
    pid: Process.id
  });
}

/**
 * Self-test hook (not part of the receive path): build a synthetic AddMsg object using exactly the
 * configured layout, then run the *real* buildMessageEvent + dedup + emit path on it.
 * Used by tools/e2e_synthetic.py to validate field offsets, libc++ string decoding, group/private
 * classification and the JSON event shape without needing a logged-in account.
 */
var SELFTEST_KEEPALIVE = [];

function buildSyntheticAddMsg(v) {
  var spec = VCFG.addmsg;
  var f = spec.fields;
  // Frida frees Memory.alloc() blocks once the NativePointer is collected, so every synthetic
  // allocation must stay referenced for as long as the object graph is in use.
  var keepAlive = [];
  var msg = Memory.alloc(0x100);
  keepAlive.push(msg);
  msg.writeByteArray(new Uint8Array(0x100));
  msg.writePointer(state.base.add(parseInt(spec.vtableRva, 16)));

  function writeInt32(name, value) {
    if (!f[name] || value === undefined || value === null) return;
    msg.add(parseInt(f[name].offset, 16)).writeS32(value);
  }
  function writeStdString(text) {
    var bytes = [];
    for (var i = 0; i < text.length; i++) {
      var c = text.charCodeAt(i);
      if (c < 0x80) bytes.push(c);
      else if (c < 0x800) { bytes.push(0xc0 | (c >> 6), 0x80 | (c & 0x3f)); }
      else { bytes.push(0xe0 | (c >> 12), 0x80 | ((c >> 6) & 0x3f), 0x80 | (c & 0x3f)); }
    }
    var sp = Memory.alloc(0x18);
    keepAlive.push(sp);
    sp.writeByteArray(new Uint8Array(0x18));
    if (bytes.length <= 22) {
      sp.writeU8(bytes.length << 1);
      if (bytes.length) sp.add(1).writeByteArray(bytes);
      sp.add(1 + bytes.length).writeU8(0);
    } else {
      var buf = Memory.alloc(bytes.length + 1);
      keepAlive.push(buf);
      buf.writeByteArray(bytes);
      buf.add(bytes.length).writeU8(0);
      sp.writeU8(1);                       // libc++ long form: LSB set
      sp.add(8).writeU64(bytes.length);
      sp.add(16).writePointer(buf);
    }
    return sp;
  }
  function writeSkString(name, text) {
    if (!f[name] || text === undefined || text === null) return;
    var wrapper = Memory.alloc(0x18);
    keepAlive.push(wrapper);
    wrapper.writeByteArray(new Uint8Array(0x18));
    wrapper.add(8).writePointer(writeStdString(text));
    msg.add(parseInt(f[name].offset, 16)).writePointer(wrapper);
  }

  writeInt32('msgId', v.msgId);
  writeInt32('msgType', v.msgType);
  writeSkString('fromUser', v.fromUser);
  writeSkString('toUser', v.toUser);
  writeSkString('content', v.content);
  SELFTEST_KEEPALIVE.push(keepAlive);
  return msg;
}

/**
 * Synthetic micromsg::MicroMsgRequestNew used by rpc.selftestOut to exercise the outgoing
 * builder, dedup and emit path without needing a live send.
 */
function buildSyntheticOutgoingReq(v) {
  var spec = VCFG.outgoing;
  var f = spec.fields;
  var objSize = parseInt(spec.objectSize, 16);
  var keepAlive = [];
  var req = Memory.alloc(objSize);
  keepAlive.push(req);
  req.writeByteArray(new Uint8Array(objSize));
  req.writePointer(state.base.add(parseInt(spec.vtableRva, 16)));

  function allocStdString(text) {
    var bytes = [];
    for (var i = 0; i < text.length; i++) {
      var c = text.charCodeAt(i);
      if (c < 0x80) bytes.push(c);
      else if (c < 0x800) { bytes.push(0xc0 | (c >> 6), 0x80 | (c & 0x3f)); }
      else { bytes.push(0xe0 | (c >> 12), 0x80 | ((c >> 6) & 0x3f), 0x80 | (c & 0x3f)); }
    }
    var sp = Memory.alloc(0x18);
    keepAlive.push(sp);
    sp.writeByteArray(new Uint8Array(0x18));
    if (bytes.length <= 22) {
      sp.writeU8(bytes.length << 1);
      if (bytes.length) sp.add(1).writeByteArray(bytes);
      sp.add(1 + bytes.length).writeU8(0);
    } else {
      var buf = Memory.alloc(bytes.length + 1);
      keepAlive.push(buf);
      buf.writeByteArray(bytes);
      buf.add(bytes.length).writeU8(0);
      sp.writeU8(1);
      sp.add(8).writeU64(bytes.length);
      sp.add(16).writePointer(buf);
    }
    return sp;
  }
  function setHasBit(num) {
    var o = parseInt(spec.hasBitsOffset, 16);
    req.add(o).writeU8(req.add(o).readU8() | (1 << (num - 1)));
  }
  function writeStringField(name, text) {
    if (!f[name] || text === undefined || text === null) return;
    if (f[name].type === 'skstring') {
      var wrapper = Memory.alloc(0x18);
      keepAlive.push(wrapper);
      wrapper.writeByteArray(new Uint8Array(0x18));
      wrapper.add(8).writePointer(allocStdString(text));
      req.add(parseInt(f[name].offset, 16)).writePointer(wrapper);
    } else {
      req.add(parseInt(f[name].offset, 16)).writePointer(allocStdString(text));
    }
    setHasBit(f[name].num);
  }
  function writeU32Field(name, value) {
    if (!f[name] || value === undefined || value === null) return;
    req.add(parseInt(f[name].offset, 16)).writeU32(value);
    setHasBit(f[name].num);
  }

  writeStringField('toUser', v.toUser);
  writeStringField('content', v.content);
  writeU32Field('msgType', v.msgType);
  writeU32Field('createTime', v.createTime);
  writeU32Field('clientMsgId', v.clientMsgId);
  SELFTEST_KEEPALIVE.push(keepAlive);
  return req;
}

rpc.exports = {
  status: function () {
    return {
      version: state.version,
      base: state.base ? state.base.toString() : null,
      verification: state.verification,
      probe: PROBE,
      attached: state.attached.map(function (h) { return h.name + '@' + h.address; }),
      emitted: state.emitted,
      outEmitted: state.outEmitted,
      ownWxid: state.ownWxid,
      outgoingIdentity: state.outIdentity || null,
      duplicates: state.duplicates,
      dropped: state.dropped,
      errors: state.errors,
      disabled: state.disabled,
      lastError: state.lastError,
      uptimeMs: Date.now() - state.startedAt
    };
  },
  probe: function (on) {
    PROBE = !!on;
    return PROBE;
  },
  selftest: function (payloads) {
    var out = [];
    if (!payloads || typeof payloads !== 'object' || !Array.isArray(payloads)) {
      return [{ built: false, error: 'selftest expects an array of {msgId,msgType,fromUser,toUser,content}' }];
    }
    for (var i = 0; i < payloads.length; i++) {
      var item = payloads[i];
      if (!item || typeof item !== 'object' || Array.isArray(item)) {
        out.push({ built: false, error: 'payload ' + i + ' is not an object' });
        continue;
      }
      // reject objects that carry no known field: building a zeroed AddMsg from them would emit a
      // bogus msgId="0" message event onto the real channel.
      if (item.msgId === undefined && item.fromUser === undefined &&
          item.toUser === undefined && item.content === undefined && item.msgType === undefined) {
        out.push({ built: false, error: 'payload ' + i + ' has no known AddMsg field' });
        continue;
      }
      try {
        var msg = buildSyntheticAddMsg(payloads[i]);
        var ev = buildMessageEvent(msg, ptr(0));
        var diag = null;
        try {
          var fo = parseInt(VCFG.addmsg.fields.fromUser.offset, 16);
          var raw = {};
          [0, 8, 0x10, 0x14, 0x18, 0x20, 0x68, 0x6c].forEach(function (o) {
            raw['0x' + o.toString(16)] = msg.add(o).readU64().toString(16);
          });
          var w = msg.add(fo).readPointer();
          var sp = null, b0 = null;
          try { sp = w.isNull() ? null : w.add(8).readPointer(); } catch (e3) { sp = '<err ' + e3 + '>'; }
          try { b0 = (sp && typeof sp !== 'string' && !sp.isNull()) ? sp.readU8() : null; } catch (e4) { b0 = '<err ' + e4 + '>'; }
          diag = {
            msgPtr: msg.toString(),
            rawQwords: raw,
            fromUserOffset: fo,
            wrapper: w.toString(),
            wrapperReadable: isReadable(w, 0x18),
            stringPtr: sp && typeof sp !== 'string' ? sp.toString() : String(sp),
            b0: b0,
            decoded: readSkString(msg, fo)
          };
        } catch (e2) { diag = { error: String(e2) }; }
        var key = dedupKeyFor(ev);
        var dup = dedupSeen(key);
        if (!dup) {
          state.emitted++;
          emit(ev);
        } else {
          state.duplicates++;
        }
        out.push({ built: true, duplicate: dup, event: ev, diag: diag });
      } catch (e) {
        out.push({ built: false, error: String(e), input: payloads[i] });
      }
    }
    return out;
  },
  selftestOut: function (payloads) {
    var out = [];
    if (!payloads || typeof payloads !== 'object' || !Array.isArray(payloads)) {
      return [{ built: false, error: 'selftestOut expects an array of {content,toUser,msgType,createTime,clientMsgId}' }];
    }
    for (var i = 0; i < payloads.length; i++) {
      var item = payloads[i];
      if (!item || typeof item !== 'object' || Array.isArray(item)) {
        out.push({ built: false, error: 'payload ' + i + ' is not an object' });
        continue;
      }
      if (item.content === undefined && item.toUser === undefined && item.msgType === undefined) {
        out.push({ built: false, error: 'payload ' + i + ' has no known outgoing field' });
        continue;
      }
      try {
        var req = buildSyntheticOutgoingReq(item);
        var ev = buildOutgoingEvent(req);
        if (ev === null) {
          out.push({ built: false, error: 'buildOutgoingEvent returned null', input: item });
          continue;
        }
        var key = dedupKeyFor(ev);
        var dup = dedupSeen(key);
        if (!dup) {
          state.outEmitted++;
          emit(ev);
        } else {
          state.duplicates++;
        }
        out.push({ built: true, duplicate: dup, event: ev });
      } catch (e) {
        out.push({ built: false, error: String(e), input: payloads[i] });
      }
    }
    return out;
  },
  detach: function () {
    for (var i = 0; i < state.attached.length; i++) {
      try { state.attached[i].listener.detach(); } catch (e) {}
    }
    state.attached = [];
    state.disabled = true;
    return true;
  }
};

try {
  main();
} catch (e) {
  logErr('agent bootstrap failed: ' + e);
  emit({ schema: 'wechat-rt.event/v1', event: 'error', error: String(e) });
}
