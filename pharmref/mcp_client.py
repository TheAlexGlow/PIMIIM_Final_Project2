import json
from queue import Empty, Queue
import subprocess
import sys
from threading import Thread

from .mcp_server import PROTOCOL, SCHEMAS
from .rag import ROOT


def call_tool(name, arguments):
    with subprocess.Popen(
        [sys.executable, "-X", "utf8", "-m", "pharmref.mcp_server"],
        cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        encoding="utf-8", text=True, bufsize=1,
    ) as process:
        lines = Queue()
        def read_stdout():
            for line in process.stdout:
                lines.put(line)

        reader = Thread(target=read_stdout, daemon=True)
        reader.start()
        sequence = 0

        def send(method, params=None, notify=False):
            nonlocal sequence
            packet = {"jsonrpc": "2.0", "method": method}
            if params is not None:
                packet["params"] = params
            if not notify:
                sequence += 1
                packet["id"] = sequence
            process.stdin.write(json.dumps(packet, ensure_ascii=False) + "\n")
            process.stdin.flush()
            if notify:
                return None
            reply = json.loads(lines.get(timeout=8))
            if reply.get("id") != sequence or "result" not in reply:
                raise RuntimeError("mcp_protocol_error")
            return reply["result"]

        try:
            negotiation = send("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                               "clientInfo": {"name": "pharmref-harness", "version": "1.0.0"}})
            if negotiation["protocolVersion"] != PROTOCOL:
                raise RuntimeError("mcp_protocol_error")
            send("notifications/initialized", notify=True)
            registry = {tool["name"]: tool["inputSchema"] for tool in send("tools/list")["tools"]}
            if name not in registry or registry[name] != SCHEMAS[name]:
                raise RuntimeError("mcp_protocol_error")
            result = send("tools/call", {"name": name, "arguments": arguments})
            output = json.loads(result["content"][0]["text"])
            if result["isError"]:
                raise ValueError(output["error"])
            return output["data"]
        except (Empty, BrokenPipeError, KeyError) as exc:
            raise RuntimeError("mcp_protocol_error") from exc
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            reader.join(timeout=2)
