"""Transparent streaming capture; no prompt/tool/schema transformations."""

import gzip
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from harbor_protocol import read_protocol, request_matches_protocol

BASE = Path(os.environ["SWEREBENCH_ROOT"])
if (BASE / "protocol.frozen.json").is_file():
    PROTOCOL = read_protocol(BASE)
elif os.environ.get("SWEREBENCH_LEGACY_PROTOCOL") == "sol-high-v1":
    # Only the old custom runner opts in; new Harbor runs must have a freeze.
    PROTOCOL = {"model": "gpt-6.1-sol", "reasoning_effort": "high", "retry_delay_seconds": 60}
else:
    raise ValueError("missing frozen experiment protocol; refusing implicit model defaults")
SECRET = json.loads((BASE / "secrets/provider.json").read_text())
NETWORK = json.loads((BASE / "network.json").read_text())
ALLOWED = {
    c["instance_id"] + "--" + agent
    for c in json.loads((BASE / "suite.frozen.json").read_text())["instances"]
    for agent in ("patchloop", "codex")
}
CLIENT = json.loads((BASE / "secrets/client.json").read_text())
LOCK = threading.Lock()
FAILED = {}


class Broker(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.forward()

    def do_POST(self):
        self.forward()

    def forward(self):
        parsed = urlsplit(self.path)
        parts = parsed.path.split("/", 2)
        if len(parts) != 3 or parts[1] not in ALLOWED:
            self.send_error(404)
            return
        case, route = parts[1:]
        if self.headers.get("Authorization") != "Bearer " + CLIENT["token"]:
            self.send_error(403)
            return
        if route not in {
            "v1/responses",
            "v1/responses/compact",
            "v1/models",
            "v1/chat/completions",
        }:
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", "0"))
        if length > 32 * 1024 * 1024:
            self.send_error(413)
            return
        body = self.rfile.read(length)
        if (
            route in {"v1/responses", "v1/responses/compact", "v1/chat/completions"}
            and self.command == "POST"
        ):
            try:
                request = json.loads(body)
            except ValueError:
                self.send_error(400, "invalid request JSON")
                return
            if not isinstance(request, dict) or not request_matches_protocol(
                request, PROTOCOL, compact=route == "v1/responses/compact"
            ):
                self.send_error(400, "model or reasoning effort differs from experiment protocol")
                return
        req_id = f"{time.time_ns()}-{uuid4().hex[:8]}"
        folder = BASE / "wire" / case / req_id
        folder.mkdir(parents=True)
        (folder / "request.json").write_bytes(body or b"{}")
        record = {
            "case": case,
            "route": route,
            "method": self.command,
            "received_at": time.time(),
            "bytes": 0,
            "completed": False,
        }
        with LOCK:
            failed_at = FAILED.pop(case, None)
        if failed_at is not None:
            delay = max(0, failed_at + PROTOCOL["retry_delay_seconds"] - time.monotonic())
            record["retry_wait_seconds"] = delay
            time.sleep(delay)
        record["forwarded_at"] = time.time()
        headers = {
            k: v
            for k, v in self.headers.items()
            if k.lower()
            not in {
                "authorization",
                "host",
                "connection",
                "content-length",
                "accept-encoding",
                "cookie",
            }
        }
        headers["Authorization"] = "Bearer " + SECRET["OPENAI_API_KEY"]
        headers["Accept-Encoding"] = "identity"
        response_started = False
        tail = b""
        try:
            with httpx.Client(timeout=httpx.Timeout(900, connect=30), trust_env=False) as client:
                target = SECRET["OPENAI_BASE_URL"].rstrip("/") + "/" + route.removeprefix("v1/")
                if parsed.query:
                    target += "?" + parsed.query
                with client.stream(
                    self.command, target, content=body or None, headers=headers
                ) as upstream:
                    record["http_status"] = upstream.status_code
                    self.send_response(upstream.status_code)
                    self.send_header(
                        "Content-Type", upstream.headers.get("content-type", "application/json")
                    )
                    self.send_header("Connection", "close")
                    if upstream.status_code in {408, 429, 500, 502, 503, 504}:
                        self.send_header("Retry-After", str(PROTOCOL["retry_delay_seconds"]))
                    self.end_headers()
                    response_started = True
                    self.close_connection = True
                    with gzip.open(folder / "response.bin.gz", "wb") as capture:
                        for chunk in upstream.iter_bytes():
                            capture.write(chunk)
                            record["bytes"] += len(chunk)
                            combined = tail + chunk
                            if b'"response.completed"' in combined:
                                record["completed"] = True
                            tail = combined[-1024:]
                            self.wfile.write(chunk)
                            self.wfile.flush()
                    if not upstream.headers.get("content-type", "").startswith("text/event-stream"):
                        record["completed"] = upstream.is_success
                    if self.command == "POST" and (
                        upstream.status_code >= 400 or not record["completed"]
                    ):
                        with LOCK:
                            FAILED[case] = time.monotonic()
        except Exception as error:
            record["error_type"] = type(error).__name__
            record["error"] = str(error).replace(SECRET["OPENAI_API_KEY"], "[REDACTED]")[:1000]
            with LOCK:
                FAILED[case] = time.monotonic()
            self.close_connection = True
            if not response_started:
                self.send_response(502)
                self.send_header("Retry-After", str(PROTOCOL["retry_delay_seconds"]))
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
        finally:
            record["finished_at"] = time.time()
            (folder / "record.json").write_text(json.dumps(record, indent=2) + "\n")


if __name__ == "__main__":
    # Host Runtime and isolated Codex containers use separate explicit interfaces.
    # Never expose the credential-bearing relay on all host interfaces.
    with (
        ThreadingHTTPServer(("127.0.0.1", 16443), Broker) as host_server,
        ThreadingHTTPServer((NETWORK["gateway"], 16443), Broker) as container_server,
    ):
        host_thread = threading.Thread(target=host_server.serve_forever, daemon=True)
        host_thread.start()
        try:
            container_server.serve_forever()
        finally:
            host_server.shutdown()
            host_thread.join()
