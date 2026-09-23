"""Bounded Frida attachment smoke check; does not install any interceptor."""
import argparse
import json
import threading

import frida

parser = argparse.ArgumentParser()
parser.add_argument("--pid", required=True, type=int)
args = parser.parse_args()
done = threading.Event()
errors = []


def receive(message, _data):
    if message["type"] == "send":
        print(json.dumps(message["payload"], ensure_ascii=False), flush=True)
    else:
        errors.append(message)
        print(json.dumps(message), flush=True)
    done.set()


session = frida.get_local_device().attach(args.pid)
try:
    script = session.create_script("""
        send({pid: Process.id, arch: Process.arch, modules:
            Process.enumerateModules().filter(m => /wechat|WeChatAppEx/.test(m.path))
                .map(m => ({name:m.name,path:m.path,base:m.base.toString(),size:m.size}))});
    """)
    try:
        script.on("message", receive)
        script.load()
        if not done.wait(5):
            raise RuntimeError("module probe timed out")
        if errors:
            raise RuntimeError("module probe failed")
    finally:
        script.unload()
finally:
    session.detach()
