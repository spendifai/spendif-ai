from __future__ import annotations
import atexit
import gc
import json
import os
import threading
import time
from abc import ABC, abstractmethod
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from support.logging import setup_logging

logger = setup_logging()


class LLMValidationError(Exception):
    pass


class SanitizationRequiredError(Exception):
    pass


class LLMBackend(ABC):

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)

    @abstractmethod
    def complete_structured(
        self,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any],
        temperature: float = 0.0,
    ) -> dict[str, Any]:
        """Return a dict validated against json_schema.
        Raises LLMValidationError if the output is not conformant."""
        ...

    @property
    @abstractmethod
    def is_remote(self) -> bool:
        """True if the backend transmits data externally."""
        ...

    @property
    @abstractmethod
    def name(self) -> str:
        ...

    @property
    def model_id(self) -> str:
        """Specific model identifier (e.g. 'gemma-2-2b-it-Q4_K_M')."""
        return getattr(self, "model", "")

    # ── Token usage tracking ──────────────────────────────────────────────
    # last_usage: populated after each complete_structured() call.
    # cumulative_usage: accumulated across multiple calls (reset with reset_cumulative_usage).
    last_usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    cumulative_usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    def _reset_usage(self) -> None:
        self.last_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    def _set_usage(self, prompt: int, completion: int) -> None:
        self.last_usage = {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
        }
        self.cumulative_usage = {
            "prompt_tokens": self.cumulative_usage.get("prompt_tokens", 0) + prompt,
            "completion_tokens": self.cumulative_usage.get("completion_tokens", 0) + completion,
            "total_tokens": self.cumulative_usage.get("total_tokens", 0) + prompt + completion,
        }

    def reset_cumulative_usage(self) -> None:
        """Reset cumulative counters (call before each benchmark file)."""
        self.cumulative_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    def get_context_info(self) -> dict | None:
        """Return context window info for this backend/model, or None if unavailable.

        Returns a dict with any subset of:
          n_ctx        – currently configured context window (tokens)
          n_ctx_train  – model's native maximum context (tokens)
        """
        return None

    def is_busy(self) -> bool:
        """True when another caller is using this backend's model right now.

        Only an in-process model can be busy: a server answers concurrent
        requests on its own. Callers that must not wait (the chat) check this
        and fall back instead of queueing behind an import.
        """
        return False


# ── Shared in-process models ─────────────────────────────────────────────────

class _SharedModelPool:
    """One loaded llama.cpp model per (path, n_ctx, n_gpu_layers), process-wide.

    Without it every file of an import loaded the model again, and a second
    caller (the chat) would have held a second copy of the same weights.
    A model is loaded on first use, served to every backend that asks for the
    same key, used by one caller at a time, and released after
    ``idle_release_s`` seconds without use. A backend whose model was released
    reloads it on its next call.
    """

    def __init__(self, idle_release_s: float = 900.0):
        self.idle_release_s = idle_release_s
        self._guard = threading.Lock()
        self._models: dict[tuple, dict[str, Any]] = {}
        self._timer: threading.Timer | None = None

    def get(self, key: tuple, loader) -> dict[str, Any]:
        """Return the slot for ``key``, loading the model with ``loader`` if needed."""
        with self._guard:
            slot = self._models.get(key)
            if slot is None:
                slot = {"llm": self._load_freeing_idle(loader), "lock": threading.Lock(), "last_used": time.monotonic()}
                self._models[key] = slot
            slot["last_used"] = time.monotonic()
            self._arm_timer()
            return slot

    def _load_freeing_idle(self, loader) -> Any:
        """Load a model; if that fails, free the models not in use and try once more.

        A model stays loaded for ``idle_release_s`` after its last use, so
        switching model (or pressing Test on another one) asked for room still
        held by the previous one, and on a 16 GB machine the load failed
        (spec 37, section 3). Models are not freed on every load: an import
        that uses two models for different phases would reload them per file.
        Called with the guard held.
        """
        try:
            return loader()
        except Exception:
            idle = [k for k, s in self._models.items() if not s["lock"].locked()]
            if not idle:
                raise
            for k in idle:
                del self._models[k]
            gc.collect()
            logger.info("SharedModelPool: load failed, released %d idle model(s) and retrying", len(idle))
            return loader()

    def busy(self, key: tuple) -> bool:
        with self._guard:
            slot = self._models.get(key)
        return slot is not None and slot["lock"].locked()

    def loaded_keys(self) -> list[tuple]:
        with self._guard:
            return list(self._models)

    def release_idle(self, now: float | None = None) -> int:
        """Drop the models unused for ``idle_release_s`` and not in use. Returns how many."""
        now = time.monotonic() if now is None else now
        with self._guard:
            idle = [k for k, s in self._models.items()
                    if not s["lock"].locked() and now - s["last_used"] >= self.idle_release_s]
            for k in idle:
                del self._models[k]
            if self._models:
                self._arm_timer()
        if idle:
            gc.collect()
            logger.info("SharedModelPool: released %d idle model(s)", len(idle))
        return len(idle)

    def clear(self) -> None:
        with self._guard:
            self._models.clear()
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
        gc.collect()

    def _arm_timer(self) -> None:
        # Called with the guard held.
        if self._timer is not None:
            self._timer.cancel()
        self._timer = threading.Timer(self.idle_release_s, self.release_idle)
        self._timer.daemon = True
        self._timer.start()


SHARED_MODELS = _SharedModelPool()
# Free the models while Python is still up: a model alive at interpreter exit
# is torn down by the C++ static destructors after the Metal device is gone,
# and the process aborts on the way out.
atexit.register(SHARED_MODELS.clear)


# ── Ollama ────────────────────────────────────────────────────────────────────

class OllamaBackend(LLMBackend):
    """Local Ollama backend using the native /api/generate endpoint."""

    def __init__(
        self,
        base_url: str | None = None,
        model: str | None = None,
        timeout: int = 60,
    ):
        import requests as _requests
        self._requests = _requests
        self.base_url = (base_url or os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")).rstrip("/")
        self.model = model or os.getenv("OLLAMA_MODEL", "gemma3:12b")
        self.timeout = timeout
        # Fetch model size from Ollama /api/show for classifier mode auto-detection
        self.model_size_bytes = self._fetch_model_size()

    def _fetch_model_size(self) -> int:
        """Query /api/show for model size (bytes). Returns 0 on failure.

        Uses details.parameter_size ('4.7B') to estimate GGUF file size,
        since Ollama doesn't expose the raw file size directly.
        """
        try:
            resp = self._requests.post(
                f"{self.base_url}/api/show",
                json={"model": self.model},
                timeout=5,
            )
            resp.raise_for_status()
            data = resp.json()
            # details.parameter_size → "4.7B", "9.7B", etc.
            details = data.get("details", {})
            param_str = details.get("parameter_size", "")
            if param_str:
                # Parse "4.7B" → 4.7, multiply by ~0.5 bytes/param for Q4
                num = float(param_str.replace("B", "").replace("b", "").strip())
                quant = details.get("quantization_level", "Q4_K_M")
                # Rough estimate: Q3 ≈ 0.44 bytes/param, Q4 ≈ 0.56, Q8 ≈ 1.0
                bpp = 0.44 if "Q3" in quant else 0.56 if "Q4" in quant else 1.0
                return int(num * 1e9 * bpp)
            return 0
        except Exception:
            return 0

    @property
    def is_remote(self) -> bool:
        return False

    @property
    def name(self) -> str:
        return "local_ollama"

    def complete_structured(
        self,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any],
        temperature: float = 0.0,
    ) -> dict[str, Any]:
        payload = {
            "model": self.model,
            "system": system_prompt,
            "prompt": user_prompt,
            "stream": False,
            "format": json_schema,
            "options": {"temperature": temperature},
        }
        self._reset_usage()
        try:
            resp = self._requests.post(
                f"{self.base_url}/api/generate",
                json=payload,
                timeout=self.timeout,
            )
            resp.raise_for_status()
            data = resp.json()
            content = data.get("response", "")
            self._set_usage(
                data.get("prompt_eval_count", 0),
                data.get("eval_count", 0),
            )
            if not content or not content.strip():
                raise LLMValidationError(
                    "OllamaBackend: empty response from model "
                    f"(done_reason={data.get('done_reason', '?')})"
                )
            result = json.loads(content)
            _validate_required(result, json_schema)
            return result
        except (self._requests.RequestException, KeyError, json.JSONDecodeError) as exc:
            raise LLMValidationError(f"OllamaBackend error: {exc}") from exc

    @staticmethod
    def fetch_context_length(model: str, base_url: str = "http://localhost:11434") -> int | None:
        """Query /api/show and return the model's native context length (no instance needed)."""
        try:
            import requests as _req
            resp = _req.post(
                f"{base_url.rstrip('/')}/api/show",
                json={"model": model},
                timeout=5,
            )
            resp.raise_for_status()
            info = resp.json().get("model_info", {})
            ctx = info.get("llama.context_length") or info.get("context_length")
            return int(ctx) if ctx else None
        except Exception:
            return None

    def get_context_info(self) -> dict | None:
        ctx = OllamaBackend.fetch_context_length(self.model, self.base_url)
        return {"n_ctx_train": ctx} if ctx else None

    def is_available(self) -> bool:
        try:
            resp = self._requests.get(f"{self.base_url}/api/tags", timeout=3)
            return resp.status_code == 200
        except Exception:
            return False


# ── Known context windows for remote models ───────────────────────────────────
_KNOWN_CONTEXT: dict[str, int] = {
    # OpenAI
    "gpt-4o": 128_000,
    "gpt-4o-mini": 128_000,
    "gpt-4-turbo": 128_000,
    "gpt-4": 8_192,
    "gpt-3.5-turbo": 16_385,
    # Claude
    "claude-opus-4-6": 200_000,
    "claude-sonnet-4-6": 200_000,
    "claude-haiku-4-5-20251001": 200_000,
    "claude-3-5-sonnet-20241022": 200_000,
    "claude-3-5-haiku-20241022": 200_000,
    "claude-3-opus-20240229": 200_000,
}


# ── OpenAI ────────────────────────────────────────────────────────────────────

class OpenAIBackend(LLMBackend):

    def __init__(self, api_key: str | None = None, model: str | None = None, timeout: int = 30):
        import openai as _openai
        self._openai = _openai
        self.api_key = api_key or os.getenv("OPENAI_API_KEY", "")
        self.model = model or os.getenv("OPENAI_MODEL", "gpt-4o-mini")
        self.timeout = timeout

    @property
    def is_remote(self) -> bool:
        return True

    def get_context_info(self) -> dict | None:
        ctx = _KNOWN_CONTEXT.get(self.model)
        return {"n_ctx_train": ctx} if ctx else None

    @property
    def name(self) -> str:
        return "openai"

    def complete_structured(
        self,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any],
        temperature: float = 0.0,
    ) -> dict[str, Any]:
        self._reset_usage()
        client = self._openai.OpenAI(api_key=self.api_key, timeout=self.timeout)
        # OpenAI strict mode requires: all properties in required + additionalProperties=false
        _schema = json.loads(json.dumps(json_schema))  # deep copy
        def _fix_strict(obj):
            if isinstance(obj, dict):
                if "properties" in obj:
                    obj["required"] = list(obj["properties"].keys())
                    obj["additionalProperties"] = False
                for v in obj.values():
                    _fix_strict(v)
            elif isinstance(obj, list):
                for item in obj:
                    _fix_strict(item)
        _fix_strict(_schema)
        try:
            response = client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                response_format={
                    "type": "json_schema",
                    "json_schema": {"name": "response", "schema": _schema, "strict": True},
                },
                temperature=temperature,
            )
            if response.usage:
                self._set_usage(response.usage.prompt_tokens, response.usage.completion_tokens)
            content = response.choices[0].message.content
            result = json.loads(content)
            _validate_required(result, json_schema)
            return result
        except (self._openai.OpenAIError, json.JSONDecodeError, KeyError) as exc:
            raise LLMValidationError(f"OpenAIBackend error: {exc}") from exc


# ── Claude ────────────────────────────────────────────────────────────────────

class ClaudeBackend(LLMBackend):

    def __init__(self, api_key: str | None = None, model: str | None = None, timeout: int = 30):
        import anthropic as _anthropic
        self._anthropic = _anthropic
        self.api_key = api_key or os.getenv("ANTHROPIC_API_KEY", "")
        self.model = model or os.getenv("CLAUDE_MODEL", "claude-haiku-4-5-20251001")
        self.timeout = timeout

    @property
    def is_remote(self) -> bool:
        return True

    def get_context_info(self) -> dict | None:
        ctx = _KNOWN_CONTEXT.get(self.model)
        return {"n_ctx_train": ctx} if ctx else None

    @property
    def name(self) -> str:
        return "claude"

    def complete_structured(
        self,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any],
        temperature: float = 0.0,
    ) -> dict[str, Any]:
        self._reset_usage()
        client = self._anthropic.Anthropic(api_key=self.api_key, timeout=self.timeout)
        tool_def = {
            "name": "submit_result",
            "description": "Submit the structured result.",
            "input_schema": json_schema,
        }
        try:
            response = client.messages.create(
                model=self.model,
                max_tokens=1024,
                system=system_prompt,
                messages=[{"role": "user", "content": user_prompt}],
                tools=[tool_def],
                tool_choice={"type": "tool", "name": "submit_result"},
                temperature=temperature,
            )
            if response.usage:
                self._set_usage(response.usage.input_tokens, response.usage.output_tokens)
            tool_use = next(
                (b for b in response.content if b.type == "tool_use"),
                None,
            )
            if tool_use is None:
                raise LLMValidationError("Claude did not return a tool_use block")
            result = tool_use.input
            _validate_required(result, json_schema)
            return result
        except self._anthropic.APIError as exc:
            raise LLMValidationError(f"ClaudeBackend error: {exc}") from exc


# ── OpenAI-compatible (Groq, Together AI, Google AI Studio, …) ───────────────

class OpenAICompatibleBackend(LLMBackend):
    """Generic OpenAI-compatible backend for any provider that exposes /v1/chat/completions.

    Uses json_object response format (broadly supported) instead of strict json_schema,
    then validates required fields manually.  Works with Groq, Together AI,
    Google AI Studio (Gemma), and any other OpenAI-compatible API.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        timeout: int = 60,
    ):
        import openai as _openai
        self._openai = _openai
        self.base_url = base_url.rstrip("/")
        self.api_key  = api_key
        self.model    = model
        self.timeout  = timeout

    @property
    def is_remote(self) -> bool:
        return True

    @property
    def name(self) -> str:
        return "openai_compatible"

    def complete_structured(
        self,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any],
        temperature: float = 0.0,
    ) -> dict[str, Any]:
        client = self._openai.OpenAI(
            api_key=self.api_key,
            base_url=self.base_url,
            timeout=self.timeout,
        )
        # Append JSON instruction to system prompt for providers that don't support
        # response_format=json_schema
        self._reset_usage()
        system_with_json = system_prompt + "\n\nRespond ONLY with valid JSON."
        try:
            response = client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": system_with_json},
                    {"role": "user",   "content": user_prompt},
                ],
                response_format={"type": "json_object"},
                temperature=temperature,
            )
            if response.usage:
                self._set_usage(response.usage.prompt_tokens, response.usage.completion_tokens)
            content = response.choices[0].message.content
            result = json.loads(content)
            _validate_required(result, json_schema)
            return result
        except (self._openai.OpenAIError, json.JSONDecodeError, KeyError) as exc:
            raise LLMValidationError(f"OpenAICompatibleBackend error: {exc}") from exc


# ── vLLM (local or remote, OpenAI-compatible with guided decoding) ─────────────

class VllmBackend(LLMBackend):
    """vLLM backend — uses the OpenAI-compatible /v1/chat/completions endpoint
    with guided JSON decoding (extra_body.guided_json) for structured output.

    Works with both local `vllm serve` and remote vLLM instances.
    """

    def __init__(
        self,
        base_url: str | None = None,
        model: str | None = None,
        api_key: str = "EMPTY",
        timeout: int = 120,
    ):
        import openai as _openai
        self._openai = _openai
        self.base_url = (base_url or os.getenv("VLLM_BASE_URL", "http://localhost:8000/v1")).rstrip("/")
        self.model = model or os.getenv("VLLM_MODEL", "")
        self.api_key = api_key
        self.timeout = timeout

    @property
    def is_remote(self) -> bool:
        # Treat as local by default — user can override via subclassing if needed
        return "localhost" not in self.base_url and "127.0.0.1" not in self.base_url

    @property
    def name(self) -> str:
        return "vllm"

    @staticmethod
    def fetch_context_length(base_url: str, model: str = "", api_key: str = "EMPTY") -> int | None:
        """Query the vLLM /v1/models endpoint and return context_length if exposed."""
        try:
            import openai as _openai
            client = _openai.OpenAI(
                api_key=api_key,
                base_url=base_url.rstrip("/"),
                timeout=5,
            )
            models = client.models.list()
            target = model or (models.data[0].id if models.data else None)
            if not target:
                return None
            # vLLM exposes context_length on the model object when available
            for m in models.data:
                if m.id == target:
                    ctx = getattr(m, "context_length", None) or getattr(m, "max_context_length", None)
                    return int(ctx) if ctx else None
        except Exception:
            pass
        return None

    def get_context_info(self) -> dict | None:
        ctx = VllmBackend.fetch_context_length(self.base_url, self.model, self.api_key)
        return {"n_ctx_train": ctx} if ctx else None

    def _auto_detect_model(self) -> str:
        """Query /v1/models and pick the first (and usually only) served model."""
        client = self._openai.OpenAI(
            api_key=self.api_key, base_url=self.base_url, timeout=10,
        )
        models = client.models.list()
        if models.data:
            return models.data[0].id
        raise LLMValidationError("vLLM: nessun modello servito. Lancia vllm serve prima.")

    def complete_structured(
        self,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any],
        temperature: float = 0.0,
    ) -> dict[str, Any]:
        self._reset_usage()
        if not self.model:
            self.model = self._auto_detect_model()

        client = self._openai.OpenAI(
            api_key=self.api_key,
            base_url=self.base_url,
            timeout=self.timeout,
        )
        try:
            response = client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=temperature,
                extra_body={"guided_json": json_schema},
            )
            if response.usage:
                self._set_usage(response.usage.prompt_tokens, response.usage.completion_tokens)
            content = response.choices[0].message.content
            result = json.loads(content)
            _validate_required(result, json_schema)
            return result
        except (self._openai.OpenAIError, json.JSONDecodeError, KeyError) as exc:
            raise LLMValidationError(f"VllmBackend error: {exc}") from exc

    def is_available(self) -> bool:
        try:
            client = self._openai.OpenAI(
                api_key=self.api_key, base_url=self.base_url, timeout=5,
            )
            client.models.list()
            return True
        except Exception:
            return False


# ── vLLM offline (local, no server required) ─────────────────────────────────

class VllmOfflineBackend(LLMBackend):
    """vLLM offline backend — uses the vLLM ``LLM`` class directly (no HTTP server).

    Loads the model in-process on first call (lazy).  Supports guided JSON
    decoding via ``GuidedDecodingParams`` and native request batching:
    call ``complete_structured_batch()`` to submit N prompts in one shot.

    Requirements:
        pip install vllm          # CUDA Linux only
    """

    def __init__(
        self,
        model: str,
        tensor_parallel_size: int = 1,
        gpu_memory_utilization: float = 0.90,
        max_model_len: int | None = None,
        dtype: str = "auto",
    ):
        self.model = model
        self._tensor_parallel_size = tensor_parallel_size
        self._gpu_memory_utilization = gpu_memory_utilization
        self._max_model_len = max_model_len
        self._dtype = dtype
        self._llm = None  # lazy init

    def _ensure_loaded(self):
        if self._llm is not None:
            return
        try:
            from vllm import LLM
        except ImportError as exc:
            raise LLMValidationError(
                "vllm non installato. Esegui: pip install vllm"
            ) from exc
        kwargs: dict[str, Any] = dict(
            model=self.model,
            tensor_parallel_size=self._tensor_parallel_size,
            gpu_memory_utilization=self._gpu_memory_utilization,
            dtype=self._dtype,
        )
        if self._max_model_len:
            kwargs["max_model_len"] = self._max_model_len
        self._llm = LLM(**kwargs)
        logger.info(f"VllmOfflineBackend: modello '{self.model}' caricato.")

    @property
    def is_remote(self) -> bool:
        return False

    @property
    def name(self) -> str:
        return "vllm_offline"

    def _make_sampling_params(self, json_schema: dict[str, Any], temperature: float):
        from vllm import SamplingParams
        from vllm.sampling_params import GuidedDecodingParams
        return SamplingParams(
            temperature=temperature,
            max_tokens=4096,
            guided_decoding=GuidedDecodingParams(json=json_schema),
        )

    def complete_structured(
        self,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any],
        temperature: float = 0.0,
    ) -> dict[str, Any]:
        results = self.complete_structured_batch(
            [(system_prompt, user_prompt)], json_schema, temperature
        )
        return results[0]

    def complete_structured_batch(
        self,
        prompts: list[tuple[str, str]],
        json_schema: dict[str, Any],
        temperature: float = 0.0,
    ) -> list[dict[str, Any]]:
        """Submit N (system, user) prompt pairs in one batched generate() call.

        Returns a list of dicts in the same order as ``prompts``.
        Raises LLMValidationError if any output cannot be parsed.
        """
        self._reset_usage()
        self._ensure_loaded()

        sampling_params = self._make_sampling_params(json_schema, temperature)

        # Build chat-formatted prompts using the model's tokenizer template
        tokenizer = self._llm.get_tokenizer()
        formatted: list[str] = []
        for sys_p, usr_p in prompts:
            messages = [
                {"role": "system", "content": sys_p},
                {"role": "user",   "content": usr_p},
            ]
            formatted.append(
                tokenizer.apply_chat_template(
                    messages, tokenize=False, add_generation_prompt=True
                )
            )

        try:
            outputs = self._llm.generate(formatted, sampling_params)
        except Exception as exc:
            raise LLMValidationError(f"VllmOfflineBackend.generate error: {exc}") from exc

        results = []
        total_prompt = total_completion = 0
        for out in outputs:
            text = out.outputs[0].text
            total_prompt     += len(out.prompt_token_ids or [])
            total_completion += len(out.outputs[0].token_ids or [])
            try:
                results.append(json.loads(text))
            except json.JSONDecodeError as exc:
                raise LLMValidationError(
                    f"VllmOfflineBackend: JSON non valido: {text[:200]!r}"
                ) from exc

        self._set_usage(total_prompt, total_completion)
        return results

    def is_available(self) -> bool:
        try:
            import vllm  # noqa: F401
            return True
        except ImportError:
            return False


# ── llama.cpp (local, no external service) ────────────────────────────────────

# Suggested GGUF models for the download UI
DEFAULT_GGUF_MODELS = {
    "gemma-2-2b-it-Q4_K_M": {
        "url": "https://huggingface.co/bartowski/gemma-2-2b-it-GGUF/resolve/main/gemma-2-2b-it-Q4_K_M.gguf",
        "size_gb": 1.6,
        "description": "Google Gemma 2B — leggero, buono per categorizzazione",
    },
    "phi-3-mini-4k-instruct-Q4_K_M": {
        "url": "https://huggingface.co/bartowski/Phi-3-mini-4k-instruct-GGUF/resolve/main/Phi-3-mini-4k-instruct-Q4_K_M.gguf",
        "size_gb": 2.3,
        "description": "Microsoft Phi-3 Mini — bilanciato qualità/velocità",
    },
    "gemma-4-E2B-it-Q4_K_M": {
        "url": "https://huggingface.co/unsloth/gemma-4-E2B-it-GGUF/resolve/main/gemma-4-E2B-it-Q4_K_M.gguf",
        "size_gb": 3.1,
        "description": "Google Gemma 4 E2B: qualità/velocità bilanciati",
    },
    "gemma-4-E2B-it-Q3_K_M": {
        "url": "https://huggingface.co/unsloth/gemma-4-E2B-it-GGUF/resolve/main/gemma-4-E2B-it-Q3_K_M.gguf",
        "size_gb": 2.5,
        "description": "Google Gemma 4 E2B — versione compressa, per Mac con RAM limitata",
    },
    "Qwen2.5-1.5B-Instruct-Q4_K_M": {
        "url": "https://huggingface.co/bartowski/Qwen2.5-1.5B-Instruct-GGUF/resolve/main/Qwen2.5-1.5B-Instruct-Q4_K_M.gguf",
        "size_gb": 1.0,
        "description": "Qwen 2.5 1.5B — classifier leader nei benchmark (100% AM, n=150)",
    },
    "Qwen2.5-3B-Instruct-Q4_K_M": {
        "url": "https://huggingface.co/bartowski/Qwen2.5-3B-Instruct-GGUF/resolve/main/Qwen2.5-3B-Instruct-Q4_K_M.gguf",
        "size_gb": 1.9,
        "description": "Qwen 2.5 3B — ottimo per cleaner (NER batched, veloce, ~50 tok/s su Apple Silicon)",
    },
    "Qwen2.5-7B-Instruct-Q4_K_M": {
        "url": "https://huggingface.co/bartowski/Qwen2.5-7B-Instruct-GGUF/resolve/main/Qwen2.5-7B-Instruct-Q4_K_M.gguf",
        "size_gb": 4.7,
        "description": "Qwen 2.5 7B — Transformer puro, carica senza SSM build. Miglior alternativa affidabile al 9B (benchmark categorizer n=9).",
    },
    "Qwen3.5-2B-Q4_K_M": {
        "url": "https://huggingface.co/bartowski/Qwen_Qwen3.5-2B-GGUF/resolve/main/Qwen3.5-2B-Q4_K_M.gguf",
        "size_gb": 1.7,
        "description": "Qwen 3.5 2B — leggero, ottimo rapporto qualità/dimensione",
    },
    "Qwen3.5-4B-Q4_K_M": {
        "url": "https://huggingface.co/bartowski/Qwen_Qwen3.5-4B-GGUF/resolve/main/Qwen3.5-4B-Q4_K_M.gguf",
        "size_gb": 2.5,
        "description": "Qwen 3.5 4B — bilanciato qualità/velocità",
    },
    "Qwen_Qwen3.5-9B-Q3_K_M": {
        "url": "https://huggingface.co/bartowski/Qwen_Qwen3.5-9B-GGUF/resolve/main/Qwen_Qwen3.5-9B-Q3_K_M.gguf",
        "size_gb": 5.0,
        "description": "⚠ Quant difettosa (bartowski): metadata qwen35/SSM presenti ma pesi mancanti — non carica. Attendere re-quant. Categorizer leader (42.3% exact, n=125) quando funzionante.",
    },
    "Qwen_Qwen3.5-9B-Q4_K_M": {
        "url": "https://huggingface.co/bartowski/Qwen_Qwen3.5-9B-GGUF/resolve/main/Qwen_Qwen3.5-9B-Q4_K_M.gguf",
        "size_gb": 5.6,
        "description": "⚠ Quant difettosa (bartowski): metadata qwen35/SSM presenti ma pesi mancanti — non carica. Attendere re-quant. Variante Q4 (36.8% exact, 56.6% fuzzy, n=108).",
    },
}


_BACKENDS_LOADED = False


def load_ggml_backend_plugins() -> list[str]:
    """Register the accelerator plugins that sit next to the inference library.

    Returns the devices registered afterwards, e.g. ["Vulkan0", "CPU"].

    WHY THIS EXISTS AT ALL
        Our own wheels are built with GGML_BACKEND_DL=ON, which turns each
        accelerator into a plugin loaded at runtime instead of a library linked
        at build time. That is what lets one package carry CPU and Vulkan side
        by side: with link-time backends, adding an accelerator means shipping
        a second wheel, and the Vulkan one alone would be 460 MB the way the
        CUDA one is.

        The catch is where ggml looks for those plugins: next to the
        EXECUTABLE. For us the executable is python, so it finds none, and a
        model that should run on the graphics card does not start at all.
        Pointing it at the library's own lib directory is the whole fix, and
        it has to happen before the first model is built.

    On wheels whose backends are linked at build time, which is what we ship
    today, there is nothing to load and this does nothing. It is here first so
    that the wheels can change under it without a second change in the product.
    """
    global _BACKENDS_LOADED
    if _BACKENDS_LOADED:
        return _registered_devices()

    try:
        import ctypes
        from pathlib import Path as _Path

        import llama_cpp

        from core import runtime_info

        lib_dir = _Path(llama_cpp.__file__).parent / "lib"
        # Not C._lib: on Windows llama.dll does not export the ggml loader,
        # which lives in ggml.dll. See runtime_info._ggml_libraries.
        loader = runtime_info.ggml_function("ggml_backend_load_all_from_path")
        if loader is None or not lib_dir.is_dir():
            # An older library, or a layout without a lib directory. Both mean
            # link-time backends, which are already registered.
            _BACKENDS_LOADED = True
            return _registered_devices()

        loader.argtypes = [ctypes.c_char_p]
        loader.restype = None
        loader(str(lib_dir).encode())
        _BACKENDS_LOADED = True

        devices = _registered_devices()
        logger.info(
            "ggml: plugins loaded from %s, devices registered: %s",
            lib_dir.name, ", ".join(devices) or "none",
        )
        return devices
    except Exception as exc:  # noqa: BLE001 - never stop a model from loading
        logger.warning("ggml: could not load backend plugins (%s)", exc)
        _BACKENDS_LOADED = True
        return _registered_devices()


def _registered_devices() -> list[str]:
    """What ggml has registered right now. Empty when it cannot be asked."""
    try:
        from core import runtime_info

        return runtime_info._ggml_devices()
    except Exception:  # noqa: BLE001
        return []


class LlamaCppBackend(LLMBackend):
    """Local LLM backend using llama-cpp-python. No external service needed."""

    DEFAULT_N_CTX_CAP = 16384  # 16K — 2.3× observed p100 (7K) from benchmark data

    def __init__(
        self,
        model_path: str | None = None,
        n_ctx: int = 0,
        n_gpu_layers: int = -1,
        timeout: int = 120,
    ):
        """
        Args:
            model_path: Path to a .gguf file. None = auto-detect from ~/.spendifai/models/.
            n_ctx: Context window size in tokens.
                   0 (default) = auto-detect from GGUF metadata, capped at an
                   adaptive value derived from historical token usage (CI-95%
                   upper-bound, requires ≥1000 observations per caller/step),
                   falling back to DEFAULT_N_CTX_CAP when insufficient data.
                   Explicit positive values are used as-is (no cap).
            n_gpu_layers: GPU layers to offload (-1 = all).
        """
        try:
            from llama_cpp import Llama
        except ImportError:
            raise ImportError(
                "llama-cpp-python non è installato. "
                "Installa con: pip install llama-cpp-python"
            )
        if model_path is None:
            model_path = self._default_model_path()
        if not Path(model_path).exists():
            raise FileNotFoundError(
                f"Modello non trovato in {model_path}. "
                f"Scarica un modello GGUF dalla pagina Impostazioni (Scarica modello)."
            )
        # Before the first model is built, not after: a backend registered
        # later is a backend the model was not offered.
        load_ggml_backend_plugins()

        cache_type = "f16"
        if n_ctx == 0:
            detected = LlamaCppBackend.read_gguf_context_length(model_path) or 4096
            adaptive = self._adaptive_cap_from_db(model_path)
            cap = adaptive if adaptive else self.DEFAULT_N_CTX_CAP
            # The context that fits the accelerator's memory, not a fixed one
            # (spec 37): on a 16 GB Mac the recommended model with 16384 tokens
            # in f16 does not fit, and every call failed.
            from core.model_memory import plan_for_model

            plan = plan_for_model(model_path, ceiling=min(detected, cap), on_accelerator=n_gpu_layers != 0)
            n_ctx, cache_type = plan.n_ctx, plan.cache_type
            logger.info("LlamaCppBackend: context for %s: %s", Path(model_path).name, plan.reason)
        self._model_path = model_path
        self._pool_key = (str(Path(model_path).resolve()), n_ctx, n_gpu_layers, cache_type)

        def _load():
            from core.model_memory import GGML_TYPE_IDS

            options: dict[str, Any] = {}
            if cache_type != "f16":
                options["type_k"] = GGML_TYPE_IDS[cache_type]
                options["type_v"] = GGML_TYPE_IDS[cache_type]
            return Llama(
                model_path=model_path,
                n_ctx=n_ctx,
                n_gpu_layers=n_gpu_layers,
                n_batch=1024,       # larger batch → better GPU utilization on Metal
                n_threads=1,        # with full GPU offload, CPU threads not needed for inference
                flash_attn=True,    # faster attention on Metal (Apple Silicon); also required for a compressed V cache
                verbose=False,
                **options,
            )

        self._loader = _load
        # Load now, as before: a missing or broken model fails at construction.
        SHARED_MODELS.get(self._pool_key, self._loader)

    # The model lives in SHARED_MODELS, not on the instance, so that releasing
    # it frees the memory even while backends that used it are still alive.
    # A directly assigned model (test stubs) takes precedence.
    @property
    def _llm(self):
        own = self.__dict__.get("_own_llm")
        if own is not None:
            return own
        return SHARED_MODELS.get(self._pool_key, self._loader)["llm"]

    @_llm.setter
    def _llm(self, value) -> None:
        self.__dict__["_own_llm"] = value

    @contextmanager
    def _lease(self):
        """Hold the shared model for one call: one caller at a time."""
        if self.__dict__.get("_own_llm") is not None or not hasattr(self, "_pool_key"):
            yield
            return
        slot = SHARED_MODELS.get(self._pool_key, self._loader)
        with slot["lock"]:
            yield
            slot["last_used"] = time.monotonic()

    def is_busy(self) -> bool:
        if self.__dict__.get("_own_llm") is not None or not hasattr(self, "_pool_key"):
            return False
        return SHARED_MODELS.busy(self._pool_key)

    @staticmethod
    def _adaptive_cap_from_db(model_path: str) -> int | None:
        """Best-effort adaptive n_ctx cap from historical token usage.

        Queries LlmUsageLog for the given model and returns the max CI-95%
        upper-bound of total_tokens across all caller/step combinations
        that have ≥1000 observations.  Returns None when the DB is not
        available or there are not enough observations yet.
        """
        try:
            from db.models import get_engine
            from db.repository import get_adaptive_n_ctx_cap
            from sqlalchemy.orm import Session as _Session

            model_id = Path(model_path).stem
            engine = get_engine()
            with _Session(engine) as session:
                return get_adaptive_n_ctx_cap(session, model_id=model_id)
        except Exception:
            return None

    @staticmethod
    def _default_model_path() -> str:
        """Default model storage location (~/.spendifai/models/)."""
        models_dir = Path.home() / ".spendifai" / "models"
        models_dir.mkdir(parents=True, exist_ok=True)
        # The recommended model for this machine, never the first file in
        # alphabetical order (spec 36, 3).
        from core.model_manager import resolve_local_model
        chosen = resolve_local_model()
        if chosen is not None:
            return str(chosen)
        return str(models_dir / "model.gguf")

    @staticmethod
    def download_model(url: str, dest: str | None = None, progress_callback=None) -> str:
        """Download a GGUF model from a URL atomically.

        Streamlit's caller renders synchronously, and any rerun during the
        transfer would otherwise leave a half-written file at ``dest``
        which llama.cpp later refuses to load. To stay safe:

        1. Write to ``<dest>.partial`` instead of ``dest``.
        2. After the transfer, verify the file size against the server's
           Content-Length header (when the server advertises one).
        3. Atomically ``rename`` to ``dest`` only if size matches.
        4. On any failure, remove the partial file before propagating.

        Args:
            url: Direct download URL for the .gguf file.
            dest: Destination path. Defaults to ~/.spendifai/models/<filename>.
            progress_callback: Optional callable(bytes_downloaded, total_bytes).

        Returns:
            The path where the model was saved (== ``dest``).

        Raises:
            IOError: when the downloaded size doesn't match Content-Length.
            Whatever urllib raises on network errors — partial file is
            cleaned up first so retrying is safe.
        """
        import os
        import urllib.request

        if dest is None:
            filename = url.rsplit("/", 1)[-1]
            dest = str(Path.home() / ".spendifai" / "models" / filename)
        dest_path = Path(dest)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        partial = dest_path.with_suffix(dest_path.suffix + ".partial")

        # Best-effort cleanup of any stale partial from a previous attempt.
        if partial.exists():
            try:
                partial.unlink()
            except OSError:
                pass

        expected_size: int | None = None
        try:
            if progress_callback is not None:
                def _reporthook(block_num, block_size, total_size):
                    nonlocal expected_size
                    if total_size and total_size > 0:
                        expected_size = total_size
                    progress_callback(block_num * block_size, total_size)
                urllib.request.urlretrieve(url, str(partial), reporthook=_reporthook)
            else:
                urllib.request.urlretrieve(url, str(partial))

            actual_size = partial.stat().st_size
            if expected_size and actual_size != expected_size:
                # Truncated transfer — refuse to surface a broken file.
                try:
                    partial.unlink()
                except OSError:
                    pass
                raise IOError(
                    f"Download incomplete: got {actual_size} bytes, expected "
                    f"{expected_size}. The partial file has been removed; "
                    "please retry."
                )

            # Atomic rename → either the new file is fully there or it isn't.
            os.replace(str(partial), str(dest_path))
            return str(dest_path)
        except Exception:
            # Any failure — make sure we don't leave a misleading partial.
            try:
                if partial.exists():
                    partial.unlink()
            except OSError:
                pass
            raise

    @staticmethod
    def list_local_models() -> list[dict]:
        """Return metadata for all .gguf files in the default models directory."""
        models_dir = Path.home() / ".spendifai" / "models"
        if not models_dir.exists():
            return []
        results = []
        for p in sorted(models_dir.glob("*.gguf")):
            results.append({
                "name": p.stem,
                "path": str(p),
                "size_gb": round(p.stat().st_size / (1024**3), 2),
            })
        return results

    @property
    def model(self) -> str:
        """Return the GGUF filename (without extension) as model identifier."""
        return Path(self._model_path).stem

    @property
    def model_size_bytes(self) -> int:
        """Return the GGUF file size in bytes."""
        return Path(self._model_path).stat().st_size

    @staticmethod
    def read_gguf_context_length(model_path: str) -> int | None:
        """Read context_length from a GGUF file header without loading model weights.

        Searches for any key ending in '.context_length' — covers all known architectures:
        llama.context_length, qwen2.context_length, gemma4.context_length,
        phi3.context_length, mistral.context_length, …

        Parses the binary GGUF metadata section using struct — fast (reads only the header,
        no GPU allocation, no tokenizer loading).  Returns None if the file is not a valid
        GGUF or the key is absent.
        """
        import struct

        _FIXED = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}

        def _skip(f, vtype: int) -> None:
            if vtype in _FIXED:
                f.read(_FIXED[vtype])
            elif vtype == 8:                          # string
                f.read(struct.unpack("<Q", f.read(8))[0])
            elif vtype == 9:                          # array
                atype = struct.unpack("<I", f.read(4))[0]
                n    = struct.unpack("<Q", f.read(8))[0]
                for _ in range(n):
                    _skip(f, atype)
            # unknown types: silently stop — caller catches Exception

        try:
            with open(model_path, "rb") as f:
                if f.read(4) != b"GGUF":
                    return None
                f.read(4 + 8)                         # version + n_tensors
                n_kv = struct.unpack("<Q", f.read(8))[0]
                for _ in range(n_kv):
                    klen = struct.unpack("<Q", f.read(8))[0]
                    key  = f.read(klen).decode("utf-8", errors="replace")
                    vtype = struct.unpack("<I", f.read(4))[0]
                    if key.endswith(".context_length"):  # works for any architecture prefix
                        return struct.unpack("<I", f.read(4))[0]  # uint32
                    _skip(f, vtype)
        except Exception:
            pass
        return None

    def get_context_info(self) -> dict | None:
        n_ctx_train = None
        try:
            n_ctx_train = self._llm.n_ctx_train()
        except AttributeError:
            # llama-cpp-python >= 0.3.x removed n_ctx_train(); fall back to
            # the value parsed from GGUF metadata or the active context size.
            n_ctx_train = LlamaCppBackend.read_gguf_context_length(self._model_path) or self._llm.n_ctx()
        return {
            "n_ctx": self._llm.n_ctx(),
            "n_ctx_train": n_ctx_train,
        }

    @property
    def is_remote(self) -> bool:
        return False

    @property
    def name(self) -> str:
        return "local_llama_cpp"

    def _render_prompt(self, system_prompt: str, user_prompt: str) -> str:
        """Render system+user messages using the model's Jinja2 chat template.

        Reads the template from GGUF metadata and applies it, exactly like
        Ollama does internally.  If the template rejects the system role
        (e.g. Gemma), the system content is prepended to the user message.
        Falls back to a simple concatenation if no template is available.
        """
        from jinja2 import Template, TemplateSyntaxError, UndefinedError

        raw_template = self._llm.metadata.get("tokenizer.chat_template", "")
        if not raw_template:
            # No template — simple format
            return f"{system_prompt}\n\n{user_prompt}"

        # Check if template supports system role by looking for raise_exception
        _supports_system = "raise_exception" not in raw_template or "system" not in raw_template

        if _supports_system:
            messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ]
        else:
            # Model rejects system role (e.g. Gemma) — prepend to user
            messages = [
                {"role": "user", "content": f"{system_prompt}\n\n{user_prompt}"},
            ]

        try:
            t = Template(raw_template)
            return t.render(
                messages=messages,
                bos_token=self._llm.metadata.get("tokenizer.ggml.bos_token_id", ""),
                eos_token=self._llm.metadata.get("tokenizer.ggml.eos_token_id", ""),
                add_generation_prompt=True,
            )
        except (TemplateSyntaxError, UndefinedError, TypeError):
            # Template rendering failed — try without system role
            messages = [
                {"role": "user", "content": f"{system_prompt}\n\n{user_prompt}"},
            ]
            try:
                t = Template(raw_template)
                return t.render(
                    messages=messages,
                    bos_token="",
                    eos_token="",
                    add_generation_prompt=True,
                )
            except Exception:
                return f"{system_prompt}\n\n{user_prompt}"

    def complete_structured(
        self,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any],
        temperature: float = 0.0,
    ) -> dict[str, Any]:
        self._reset_usage()
        from llama_cpp import LlamaGrammar

        # Build a GBNF grammar from the JSON schema — forces the model to produce
        # output conforming to the schema structure (same approach as Ollama).
        try:
            grammar = LlamaGrammar.from_json_schema(
                json.dumps(json_schema), verbose=False
            )
        except Exception:
            grammar = None  # fallback: no grammar constraint

        with self._lease():
            return self._complete_locked(system_prompt, user_prompt, json_schema, temperature, grammar)

    def _complete_locked(self, system_prompt, user_prompt, json_schema, temperature, grammar):
        try:
            # Render the prompt using the model's native Jinja2 chat template.
            # This mirrors Ollama's approach: apply the exact template the model
            # was trained with, then run raw completion with grammar enforcement.
            prompt = self._render_prompt(system_prompt, user_prompt)

            # ── Pre-call token check ──────────────────────────────────────
            _MIN_OUTPUT_TOKENS = 256
            _MAX_TOKENS_DEFAULT = 2048
            input_tokens = self._llm.tokenize(prompt.encode("utf-8"))
            n_input = len(input_tokens)
            n_ctx = self._llm.n_ctx()
            n_available = n_ctx - n_input
            if n_available < _MIN_OUTPUT_TOKENS:
                raise LLMValidationError(
                    f"LlamaCppBackend: prompt too long ({n_input} tokens) for "
                    f"the current context window ({n_ctx}). Only {n_available} tokens "
                    f"left for the output (minimum {_MIN_OUTPUT_TOKENS}). "
                    f"Reduce batch_size or increase n_ctx in LLM Settings."
                )
            effective_max_tokens = min(_MAX_TOKENS_DEFAULT, n_available)

            # Sampling params aligned with Ollama defaults for deterministic output
            response = self._llm.create_completion(
                prompt=prompt,
                grammar=grammar,
                temperature=temperature,
                top_p=0.9,
                top_k=40,
                repeat_penalty=1.1,
                max_tokens=effective_max_tokens,
                stop=["<|im_end|>", "<end_of_turn>", "</s>", "<|eot_id|>"],
            )
            usage = response.get("usage", {})
            self._set_usage(
                usage.get("prompt_tokens", 0),
                usage.get("completion_tokens", 0),
            )
            raw = response["choices"][0]["text"]
            result = json.loads(raw)
            _validate_required(result, json_schema)
            return result
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            raise LLMValidationError(f"LlamaCppBackend error: {exc}") from exc
        except Exception as exc:
            # Catch llama_cpp runtime errors (OOM, decode errors, ...) and
            # surface an actionable message — the bare repr leaks
            # implementation details ("llama_decode returned -3") that mean
            # nothing to the user.
            error_msg = str(exc)
            lower = error_msg.lower()
            if "out of memory" in lower or "oom" in lower:
                raise LLMValidationError(
                    f"LlamaCppBackend: not enough memory. Try a smaller model or "
                    f"lower n_ctx in LLM Settings. Detail: {exc}"
                ) from exc
            # llama.cpp returns the integer status from llama_decode().
            # `-3` is a failed computation, in practice the accelerator ran out
            # of memory for the model plus its cache. It used to be reported
            # as a prompt longer than the context, which sent users to raise
            # the context: the opposite of the cure (spec 37, section 3).
            if "llama_decode" in lower and "-3" in error_msg:
                raise LLMValidationError(
                    f"LlamaCppBackend: the model did not find enough memory on this "
                    f"computer (context {self._llm.n_ctx()} tokens). Quit and reopen "
                    f"the app, or choose a smaller model. Detail: {exc}"
                ) from exc
            # `-2` is the generic decode failure (often follow-up to OOM or
            # malformed grammar). Surface it with a hint so the user knows
            # it's recoverable by retrying / reducing input.
            if "llama_decode" in lower and "-2" in error_msg:
                raise LLMValidationError(
                    f"LlamaCppBackend: decode failed (input/grammar issue). "
                    f"Try a shorter prompt or a different model. Detail: {exc}"
                ) from exc
            raise LLMValidationError(f"LlamaCppBackend error: {exc}") from exc


# ── Factory ───────────────────────────────────────────────────────────────────

class BackendFactory:

    @staticmethod
    def create(backend_name: str, **kwargs) -> LLMBackend:
        if backend_name == "local_ollama":
            return OllamaBackend(**kwargs)
        elif backend_name == "openai":
            return OpenAIBackend(**kwargs)
        elif backend_name == "claude":
            return ClaudeBackend(**kwargs)
        elif backend_name == "openai_compatible":
            return OpenAICompatibleBackend(**kwargs)
        elif backend_name == "local_llama_cpp":
            return LlamaCppBackend(**kwargs)
        elif backend_name == "vllm":
            return VllmBackend(**kwargs)
        elif backend_name == "vllm_offline":
            return VllmOfflineBackend(**kwargs)
        else:
            raise ValueError(f"Unknown backend: {backend_name}")

    @staticmethod
    def from_env() -> LLMBackend:
        name = os.getenv("LLM_BACKEND", "local_llama_cpp")
        return BackendFactory.create(name)


# ── Circuit breaker ───────────────────────────────────────────────────────────

def call_with_fallback(
    primary: LLMBackend,
    system_prompt: str,
    user_prompt: str,
    json_schema: dict[str, Any],
    temperature: float = 0.0,
    fallback: LLMBackend | None = None,
    caller: str = "",
    step: str | None = None,
    source_name: str | None = None,
    batch_size: int | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """
    Try primary backend; on failure try fallback (OllamaBackend).
    Returns (result_dict, backend_name_used) or (None, 'quarantine').
    Logs token usage to DB when caller is provided.
    """
    import time

    for backend in filter(None, [primary, fallback]):
        try:
            logger.debug(f"Attempting LLM completion with backend: {backend.name}")
            t0 = time.monotonic()
            result = backend.complete_structured(
                system_prompt, user_prompt, json_schema, temperature
            )
            duration_ms = int((time.monotonic() - t0) * 1000)

            # Persist token usage
            if caller:
                _log_usage_to_db(
                    backend=backend,
                    caller=caller,
                    step=step,
                    source_name=source_name,
                    batch_size=batch_size,
                    duration_ms=duration_ms,
                )

            return result, backend.model_id
        except LLMValidationError as exc:
            logger.warning(f"Backend {backend.name} failed: {exc}")
    return None, "quarantine"


def _log_usage_to_db(
    *,
    backend: LLMBackend,
    caller: str,
    step: str | None,
    source_name: str | None,
    batch_size: int | None,
    duration_ms: int | None,
) -> None:
    """Best-effort persistence of token usage — never raises."""
    try:
        from db.models import get_engine, LlmUsageLog
        from sqlalchemy.orm import Session as _Session

        ctx_info = backend.get_context_info() or {}
        n_ctx = ctx_info.get("n_ctx")

        engine = get_engine()
        with _Session(engine) as session:
            session.add(LlmUsageLog(
                backend=backend.name,
                model_id=backend.model_id,
                caller=caller,
                step=step,
                source_name=source_name,
                batch_size=batch_size,
                prompt_tokens=backend.last_usage.get("prompt_tokens", 0),
                completion_tokens=backend.last_usage.get("completion_tokens", 0),
                total_tokens=backend.last_usage.get("total_tokens", 0),
                n_ctx=n_ctx,
                duration_ms=duration_ms,
            ))
            session.commit()
    except Exception as exc:
        logger.debug(f"Failed to log LLM usage: {exc}")


# ── Helpers ───────────────────────────────────────────────────────────────────

def _validate_required(data: dict, schema: dict) -> None:
    required = schema.get("required", [])
    for field in required:
        if field not in data:
            raise LLMValidationError(f"Missing required field: {field}")
