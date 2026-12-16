"""Client for a local OpenAI-compatible vision-language server.

The model (e.g. Nanonets-OCR served by llama.cpp, Ollama or vLLM) runs as a
separate local process; this module only speaks HTTP to it. It refuses
non-local endpoints, so report content never leaves the machine, and it is
independent of the runtime: swapping CPU llama.cpp for a GPU vLLM is a
settings change.
"""

from __future__ import annotations

import base64
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

from app.config import Settings, get_settings

# One in-process request at a time (Ollama has a single generation slot).
_request_lock = threading.Lock()

# Cross-process lock so two IR workers do not cancel each other's Ollama jobs.
_LOCK_PATH = Path(os.environ.get("VLM_LOCK_FILE", "/tmp/dopams_vlm.lock"))

# After this many consecutive hard failures, skip VLM for the rest of the process
# (Paddle/rules path continues). Avoids ~20–30s wasted per IR on a broken slot.
_CIRCUIT_THRESHOLD = int(os.environ.get("VLM_CIRCUIT_FAILURES", "3"))
_consecutive_failures = 0
_circuit_open = False


class VlmError(RuntimeError):
    """The VLM server is unreachable, refused the request, or returned nothing usable."""


class _FileLock:
    """Best-effort exclusive lock across worker processes (POSIX flock)."""

    def __init__(self, path: Path):
        self.path = path
        self._fh = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "a+", encoding="utf-8")
        try:
            import fcntl

            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX)
        except Exception:
            pass  # Windows / unsupported: fall back to in-process lock only
        return self

    def __exit__(self, *exc):
        if self._fh is not None:
            try:
                import fcntl

                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                self._fh.close()
            except Exception:
                pass
            self._fh = None


def _error_detail(resp: httpx.Response) -> str:
    try:
        err = resp.json().get("error")
        if isinstance(err, dict):
            return str(err.get("message") or err)[:240]
        if err:
            return str(err)[:240]
    except Exception:
        pass
    return (resp.text or "")[:240]


class VlmClient:
    def __init__(
        self,
        settings: Optional[Settings] = None,
        transport: Optional[httpx.BaseTransport] = None,
    ):
        self.settings = settings or get_settings()
        s = self.settings
        if not s.llm_enabled:
            raise VlmError("VLM disabled (set LLM_ENABLED=true and LLM_BASE_URL)")
        if not s.llm_base_url or not s.llm_model:
            raise VlmError("LLM_BASE_URL and LLM_MODEL must be set for the VLM")
        if not s.llm_is_local_only():
            raise VlmError("VLM endpoint must be local (127.0.0.1/localhost) unless LLM_ALLOW_EXTERNAL=true")
        headers = {"Authorization": f"Bearer {s.llm_api_key}"} if s.llm_api_key else {}
        self._http = httpx.Client(
            base_url=s.llm_base_url.rstrip("/"),
            timeout=httpx.Timeout(s.vlm_timeout_seconds, connect=10.0),
            headers=headers,
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def is_up(self) -> bool:
        global _circuit_open
        if _circuit_open:
            return False
        try:
            return self._http.get("/models", timeout=5.0).status_code < 500
        except httpx.HTTPError:
            return False

    def _note_success(self) -> None:
        global _consecutive_failures, _circuit_open
        _consecutive_failures = 0
        _circuit_open = False

    def _note_failure(self) -> None:
        global _consecutive_failures, _circuit_open
        _consecutive_failures += 1
        if _consecutive_failures >= max(1, _CIRCUIT_THRESHOLD):
            _circuit_open = True

    def _chat(self, messages: List[Dict[str, Any]], max_tokens: int) -> str:
        global _circuit_open
        if _circuit_open:
            raise VlmError(
                f"VLM circuit open after {_CIRCUIT_THRESHOLD} consecutive failures "
                "(Paddle/rules path will be used)"
            )
        # Cap completion length — large max_tokens + big page images trip Ollama repeat-limit 500s.
        max_tokens = max(64, min(int(max_tokens), 1536))
        body = {
            "model": self.settings.llm_model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": 0,
            # Ollama OpenAI shim
            "options": {
                "temperature": 0,
                "repeat_penalty": 1.35,
                "presence_penalty": 0.4,
                "frequency_penalty": 0.2,
                "num_predict": max_tokens,
            },
        }
        try:
            with _request_lock:
                with _FileLock(_LOCK_PATH):
                    resp = self._http.post("/chat/completions", json=body)
        except httpx.TimeoutException as exc:
            self._note_failure()
            raise VlmError(f"VLM request timed out after {self.settings.vlm_timeout_seconds}s") from exc
        except httpx.HTTPError as exc:
            self._note_failure()
            raise VlmError(f"VLM server unreachable: {type(exc).__name__}") from exc
        if resp.status_code != 200:
            self._note_failure()
            detail = _error_detail(resp)
            raise VlmError(f"VLM server returned HTTP {resp.status_code}: {detail}".rstrip(": "))
        try:
            text = resp.json()["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            self._note_failure()
            raise VlmError("VLM response had no message content") from exc
        if not isinstance(text, str) or not text.strip():
            self._note_failure()
            raise VlmError("VLM returned an empty answer")
        self._note_success()
        return text

    def transcribe_png(self, png: bytes, prompt: str, max_tokens: Optional[int] = None) -> str:
        """Send one page image with an instruction; returns the model's text."""
        data_uri = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": data_uri}},
                    {"type": "text", "text": prompt},
                ],
            }
        ]
        return self._chat(messages, max_tokens or self.settings.vlm_page_max_tokens)

    def complete(self, system: str, user: str, max_tokens: Optional[int] = None) -> str:
        """Text-only request (mapping report text onto the template)."""
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        return self._chat(messages, max_tokens or self.settings.vlm_section_max_tokens)
