'use strict';

// Wrapped in an IIFE so none of these helpers collide with Frida's injected
// runtime globals (hexdump, int64, ...), which are non-redefinable bindings.
(function () {

// Only observes parsed message objects. No native function calls or field writes.
const config = globalThis.__WECHAT_RECEIVER_PROFILE__;
let listener = null;
let errors = 0;
let hits = 0;

function integer(value, field) {
    if (typeof value === 'number' && Number.isSafeInteger(value) && value >= 0) return value;
    if (typeof value === 'string' && /^(?:0x[0-9a-fA-F]+|[0-9]+)$/.test(value)) {
        const parsed = Number(BigInt(value));
        if (Number.isSafeInteger(parsed) && parsed >= 0) return parsed;
    }
    throw new Error('invalid numeric profile field: ' + field);
}

function reportWarning(description, details) {
    errors++;
    if (errors <= 3 || errors % 100 === 0)
        send(Object.assign({kind: 'warning', description: String(description), errors, hits}, details || {}));
    if (errors >= (config.hook.maxErrors || 100)) {
        send({kind: 'error', description: 'too many message-layout errors; hook detached', errors, hits});
        if (listener) listener.detach();
        listener = null;
    }
}

function readable(address, size) {
    if (address.isNull() || size < 0 || size > 262144) throw new Error('invalid read size/address');
    const range = Process.findRangeByAddress(address);
    if (!range || !range.protection.includes('r') || address.add(size).compare(range.base.add(range.size)) > 0)
        throw new Error('read outside readable mapping');
    return address;
}
function pointer(address) { return readable(address, Process.pointerSize).readPointer(); }
function u32(address) { return readable(address, 4).readU32(); }
function u64(address) { return readable(address, 8).readU64(); }
function wrappedString(message, offset) {
    if (offset === null || offset === undefined) return '';
    const wrapper = pointer(message.add(integer(offset, 'string offset')));
    if (wrapper.isNull()) return '';
    const object = pointer(wrapper.add(integer(config.layout.wrapperInner, 'layout.wrapperInner')));
    if (object.isNull()) return '';
    const tag = readable(object, 1).readU8();
    const long = (tag & 1) !== 0;
    const length = long ? Number(u64(object.add(integer(config.layout.stringLength, 'layout.stringLength'))).toString()) : tag >>> 1;
    const maximum = config.layout.maxStringBytes || 65536;
    if (!Number.isSafeInteger(length) || length < 0 || length > maximum) throw new Error('invalid string length');
    if (!length) return '';
    const data = long ? pointer(object.add(integer(config.layout.stringData, 'layout.stringData'))) : object.add(1);
    return readable(data, length).readUtf8String(length);
}
function optionalString(message, offset, field) {
    try {
        return wrappedString(message, offset);
    } catch (error) {
        reportWarning(error, {field});
        return '';
    }
}
function observe(context) {
    try {
        hits++;
        const message = context[config.hook.register];
        const layout = config.layout;
        const msgId = u64(message.add(integer(layout.msgId, 'layout.msgId'))).toString();
        const msgType = u32(message.add(integer(layout.msgType, 'layout.msgType')));
        if (msgId === '0' || msgType < 1 || msgType > 1000000000) throw new Error('invalid message header');
        const from = optionalString(message, layout.from, 'from');
        const to = optionalString(message, layout.to, 'to');
        let content = optionalString(message, layout.content, 'content');
        let roomId = from.endsWith('@chatroom') ? from : (to.endsWith('@chatroom') ? to : from);
        let senderId = from.endsWith('@chatroom') ? '' : from;
        if (roomId.endsWith('@chatroom')) {
            const match = /^([^\s:]+):\r?\n/.exec(content);
            if (match) { senderId = match[1]; content = content.slice(match[0].length); }
        }
        let timestamp = Math.floor(Date.now() / 1000);
        let timestampSource = 'observed';
        if (layout.timestamp != null) {
            try {
                timestamp = u32(message.add(integer(layout.timestamp, 'layout.timestamp')));
                timestampSource = 'message';
            } catch (error) {
                reportWarning(error, {field: 'timestamp'});
            }
        }
        send({kind: 'event', event: {msgId, msgType, roomId, senderId, content, timestamp,
            timestampSource}});
    } catch (error) {
        reportWarning(error, {field: 'message'});
    }
}

if (Process.arch !== 'x64' || Process.pointerSize !== 8) throw new Error('profile requires x86_64');
const targetModule = Process.enumerateModules().find(item => item.path === config.modulePath);
if (!targetModule) throw new Error('profile module not mapped');
const address = targetModule.base.add(integer(config.hook.rva, 'hook.rva'));
const code = Process.findRangeByAddress(address);
if (!code || !code.protection.includes('x')) throw new Error('hook address is not executable');
const expected = config.hook.expectedBytes;
if (!expected || !/^(?:[0-9a-fA-F]{2} )*[0-9a-fA-F]{2}$/.test(expected)) throw new Error('exact instruction fingerprint required');
const bytes = expected.split(' ').map(value => parseInt(value, 16));
const actual = new Uint8Array(readable(address, bytes.length).readByteArray(bytes.length));
if (!bytes.every((value, index) => value === actual[index])) throw new Error('instruction fingerprint mismatch');
// A probe inside the loop must use the raw CPU context, not inferred ABI args.
listener = Interceptor.attach(address, function () { observe(this.context); });
rpc.exports = {status() { return {ready: listener !== null, hits, errors}; }};
send({kind: 'ready', address: address.toString(), profile: config.profileId});

})();
