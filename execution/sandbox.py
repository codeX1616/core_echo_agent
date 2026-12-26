import asyncio
import json
import os
import subprocess
import sys
import time


class SandboxRunner:
    def __init__(self, default_timeout=30.0):
        self.default_timeout = default_timeout

    @staticmethod
    def _build_env():
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        if "PYTHONPATH" in os.environ:
            env["PYTHONPATH"] = os.environ["PYTHONPATH"]
        env["PYTHONUNBUFFERED"] = "1"
        return env

    @staticmethod
    def _parse_output(stdout_text):
        stripped = (stdout_text or "").strip()
        if not stripped:
            return None
        try:
            return json.loads(stripped)
        except json.JSONDecodeError:
            return None

    def execute_plugin(self, plugin_path, parameters, timeout=None):
        """Runs the plugin in a synchronous subprocess with timeout."""
        effective_timeout = self.default_timeout if timeout is None else timeout
        start = time.monotonic()
        try:
            result = subprocess.run(
                [sys.executable, plugin_path, json.dumps(parameters)],
                capture_output=True,
                text=True,
                timeout=effective_timeout,
                env=self._build_env(),
                check=True,
            )
            duration_ms = int((time.monotonic() - start) * 1000)
            return {
                "status": "success",
                "output": result.stdout,
                "parsed": self._parse_output(result.stdout),
                "duration_ms": duration_ms,
                "returncode": result.returncode,
            }
        except subprocess.TimeoutExpired:
            duration_ms = int((time.monotonic() - start) * 1000)
            return {
                "status": "error",
                "error": f"Plugin timed out after {effective_timeout}s",
                "duration_ms": duration_ms,
            }
        except subprocess.CalledProcessError as e:
            duration_ms = int((time.monotonic() - start) * 1000)
            return {
                "status": "error",
                "error": e.stderr or e.stdout or f"Exited with code {e.returncode}",
                "duration_ms": duration_ms,
                "returncode": e.returncode,
            }

    async def execute_plugin_async(self, plugin_path, parameters, timeout=None):
        """Runs the plugin asynchronously so multiple sub-agents execute in parallel."""
        effective_timeout = self.default_timeout if timeout is None else timeout
        start = time.monotonic()
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                plugin_path,
                json.dumps(parameters),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self._build_env(),
            )
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                proc.communicate(),
                timeout=effective_timeout,
            )
            duration_ms = int((time.monotonic() - start) * 1000)
            stdout_text = stdout_bytes.decode("utf-8", errors="replace")
            stderr_text = stderr_bytes.decode("utf-8", errors="replace")

            if proc.returncode != 0:
                return {
                    "status": "error",
                    "error": stderr_text.strip() or stdout_text.strip() or f"Exited with code {proc.returncode}",
                    "duration_ms": duration_ms,
                    "returncode": proc.returncode,
                }

            return {
                "status": "success",
                "output": stdout_text,
                "parsed": self._parse_output(stdout_text),
                "duration_ms": duration_ms,
                "returncode": proc.returncode,
            }
        except asyncio.TimeoutError:
            if proc is not None and proc.returncode is None:
                proc.kill()
                await proc.wait()
            duration_ms = int((time.monotonic() - start) * 1000)
            return {
                "status": "error",
                "error": f"Plugin timed out after {effective_timeout}s",
                "duration_ms": duration_ms,
            }
        except asyncio.CancelledError:
            if proc is not None and proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise
