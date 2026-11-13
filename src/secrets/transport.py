"""Keep SDK sessions in a child process so native calls have a hard timeout."""
from __future__ import annotations

import atexit
import json
from pathlib import Path
import queue
import subprocess
import sys
import threading

from .connection import ConnectionCheckError

REQUEST_TIMEOUT = 30


class SdkWorker:
    def __init__(self):
        self.process = None
        self.responses = None
        self.lock = threading.Lock()

    def start(self):
        self.process = subprocess.Popen(
            [sys.executable, "-m", "src.secrets.worker"],
            cwd=Path(__file__).resolve().parents[2],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.responses = queue.Queue()
        process = self.process
        responses = self.responses

        def read_responses():
            try:
                for line in process.stdout:
                    responses.put(line)
            except (OSError, ValueError):
                pass
            finally:
                responses.put(None)

        threading.Thread(target=read_responses, daemon=True).start()

    def close(self):
        process, self.process = self.process, None
        if process is None:
            return
        if process.poll() is None:
            process.kill()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        for stream in (process.stdin, process.stdout):
            if stream:
                stream.close()

    def request(self, operation, config_path, account, **payload):
        with self.lock:
            try:
                if self.process is None or self.process.poll() is not None:
                    self.close()
                    self.start()
                request = {"operation": operation, "config_path": str(Path(config_path).resolve()),
                           "account": account, **payload}
                self.process.stdin.write(json.dumps(request) + "\n")
                self.process.stdin.flush()
                line = self.responses.get(timeout=REQUEST_TIMEOUT)
                if line is None:
                    raise ValueError
                response = json.loads(line)
                if not isinstance(response, dict) or type(response.get("ok")) is not bool:
                    raise ValueError
                if not response["ok"]:
                    raise ConnectionCheckError(response["error"])
                return response["result"]
            except queue.Empty:
                self.close()
                message = "BWS request timed out after 30 seconds."
                if operation == "save-update":
                    message += " The write may have reached BWS. Verify the saved state before retrying."
                raise ConnectionCheckError(message) from None
            except ConnectionCheckError:
                raise
            except Exception:
                self.close()
                raise ConnectionCheckError("BWS worker failed. Check connectivity and installed SDK dependencies.") from None


worker = SdkWorker()
atexit.register(worker.close)
