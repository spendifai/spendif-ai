"""How large a context the local model can have on this machine.

The context of a llama.cpp model is not free: every token of it keeps a key
and a value per layer in the KV cache, and that cache lives next to the
weights in the memory the accelerator is allowed to use. With the context on
"automatic" the backend used min(declared context, 16384) on every machine.
On a 16 GB Mac the recommended Gemma 3 12B (6.8 GB) plus a 16384-token cache
in f16 (about 6 GiB) does not fit what Metal grants the GPU, and every call
failed with llama_decode returning -3 (spec 37, giro M4 2026-12-12).

This module answers one question, once, from facts the machine and the model
file state: which context and which cache type fit. Nothing here loads the
model.
"""

from __future__ import annotations

import logging
import os
import struct
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

GIB = 1024 ** 3

# Room left for llama.cpp's compute buffers (n_batch 1024) and the rest of the
# process on the accelerator. Measured nowhere precisely; generous on purpose.
COMPUTE_MARGIN_BYTES = 1 * GIB

# Above the longest prompt observed in the benchmark (about 7000 tokens) plus
# the minimum output the backend reserves (256): below this a cache in f16 is
# traded for a compressed one rather than for a shorter context.
MIN_USEFUL_CONTEXT = 8192

# Never configure less than this, even when the model is too big for the
# machine: the error then comes from the model, not from a context of zero.
FLOOR_CONTEXT = 4096

CONTEXT_STEP = 1024

# Bytes per cache element: f16 is 2; q8_0 stores 32 values in 34 bytes.
KV_BYTES_PER_ELEMENT = {"f16": 2.0, "q8_0": 34.0 / 32.0}

# ggml_type values llama.cpp expects for type_k / type_v.
GGML_TYPE_IDS = {"f16": 1, "q8_0": 8}

# Devices that are not an accelerator holding the model.
_NOT_ACCELERATORS = ("CPU", "BLAS")


@dataclass(frozen=True)
class AttentionShape:
    """What one token of context costs in the KV cache, as the GGUF header says.

    Attributes:
        layers: number of transformer blocks (``<arch>.block_count``).
        kv_heads: key/value heads per layer (``<arch>.attention.head_count_kv``);
            the largest value when the file lists one per layer.
        key_length: size of one key head (``<arch>.attention.key_length``, or
            embedding length / heads when absent).
        value_length: size of one value head, same rule as ``key_length``.
    """

    layers: int
    kv_heads: int
    key_length: int
    value_length: int

    def kv_bytes_per_token(self, cache_type: str) -> float:
        """Bytes of KV cache per token of context.

        Args:
            cache_type: "f16" or "q8_0", the element type of keys and values.
        """
        elements = self.layers * self.kv_heads * (self.key_length + self.value_length)
        return elements * KV_BYTES_PER_ELEMENT[cache_type]


@dataclass(frozen=True)
class ContextPlan:
    """The context and cache type chosen for a model on this machine.

    Attributes:
        n_ctx: context window in tokens to pass to llama.cpp.
        cache_type: "f16" (llama.cpp's default) or "q8_0" (compressed cache).
        reason: one line for the log, stating the numbers behind the choice.
    """

    n_ctx: int
    cache_type: str
    reason: str


def _read_value(handle, value_type: int) -> Any:
    """Read one GGUF metadata value of ``value_type`` from ``handle``.

    Returns integers and arrays of integers; strings and other arrays are
    read past and returned as None, since no key read here needs them.
    """
    scalar_formats = {0: "<B", 1: "<b", 2: "<H", 3: "<h", 4: "<I", 5: "<i", 6: "<f", 7: "<?", 10: "<Q", 11: "<q", 12: "<d"}
    if value_type in scalar_formats:
        fmt = scalar_formats[value_type]
        return struct.unpack(fmt, handle.read(struct.calcsize(fmt)))[0]
    if value_type == 8:  # string
        length = struct.unpack("<Q", handle.read(8))[0]
        handle.read(length)
        return None
    if value_type == 9:  # array
        item_type = struct.unpack("<I", handle.read(4))[0]
        count = struct.unpack("<Q", handle.read(8))[0]
        items = [_read_value(handle, item_type) for _ in range(count)]
        return items if item_type in scalar_formats else None
    raise ValueError(f"unknown GGUF value type {value_type}")


def read_attention_shape(model_path: str) -> AttentionShape | None:
    """Read the attention shape from the GGUF header, without loading weights.

    Args:
        model_path: path to a .gguf file.

    Returns:
        The shape, or None when the file is not a GGUF or a key is missing.
    """
    wanted = {"block_count", "attention.head_count_kv", "attention.head_count", "attention.key_length", "attention.value_length", "embedding_length"}
    found: dict[str, Any] = {}
    try:
        with open(model_path, "rb") as handle:
            if handle.read(4) != b"GGUF":
                return None
            handle.read(4 + 8)  # version, tensor count
            key_count = struct.unpack("<Q", handle.read(8))[0]
            for _ in range(key_count):
                key_length = struct.unpack("<Q", handle.read(8))[0]
                key = handle.read(key_length).decode("utf-8", errors="replace")
                value_type = struct.unpack("<I", handle.read(4))[0]
                value = _read_value(handle, value_type)
                suffix = key.split(".", 1)[1] if "." in key else key
                if suffix in wanted:
                    found[suffix] = value
    except Exception as exc:  # noqa: BLE001
        logger.debug("model_memory: cannot read %s (%s)", model_path, exc)
        return None

    def _largest(value: Any) -> int | None:
        if isinstance(value, list):
            numbers = [v for v in value if isinstance(v, (int, float))]
            return int(max(numbers)) if numbers else None
        return int(value) if isinstance(value, (int, float)) else None

    layers = _largest(found.get("block_count"))
    heads = _largest(found.get("attention.head_count"))
    kv_heads = _largest(found.get("attention.head_count_kv")) or heads
    embedding = _largest(found.get("embedding_length"))
    default_head = embedding // heads if embedding and heads else None
    key_length = _largest(found.get("attention.key_length")) or default_head
    value_length = _largest(found.get("attention.value_length")) or key_length
    if not (layers and kv_heads and key_length and value_length):
        return None
    return AttentionShape(layers=layers, kv_heads=kv_heads, key_length=key_length, value_length=value_length)


def accelerator_memory_bytes() -> int | None:
    """Total memory the first accelerator grants, as the inference library reports it.

    On Apple Silicon this is Metal's working-set limit, below the RAM; with
    Vulkan or CUDA it is the card's memory. None when the library cannot say
    or no accelerator is registered.
    """
    try:
        import ctypes

        from core import runtime_info

        count = runtime_info.ggml_function("ggml_backend_dev_count")
        get = runtime_info.ggml_function("ggml_backend_dev_get")
        name = runtime_info.ggml_function("ggml_backend_dev_name")
        memory = runtime_info.ggml_function("ggml_backend_dev_memory")
        if None in (count, get, name, memory):
            return None
        count.restype = ctypes.c_size_t
        get.argtypes = [ctypes.c_size_t]
        get.restype = ctypes.c_void_p
        name.argtypes = [ctypes.c_void_p]
        name.restype = ctypes.c_char_p
        memory.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t), ctypes.POINTER(ctypes.c_size_t)]
        for index in range(count()):
            device = get(index)
            device_name = name(device).decode(errors="replace")
            if device_name.upper().startswith(_NOT_ACCELERATORS):
                continue
            free_bytes, total_bytes = ctypes.c_size_t(), ctypes.c_size_t()
            memory(device, ctypes.byref(free_bytes), ctypes.byref(total_bytes))
            if total_bytes.value > 0:
                return int(total_bytes.value)
    except Exception as exc:  # noqa: BLE001
        logger.debug("model_memory: cannot read accelerator memory (%s)", exc)
    return None


def _round_down(tokens: float) -> int:
    """Round a token count down to a multiple of CONTEXT_STEP."""
    return int(tokens // CONTEXT_STEP) * CONTEXT_STEP


def plan_context(model_bytes: int, shape: AttentionShape | None, accelerator_bytes: int | None, ceiling: int) -> ContextPlan:
    """Choose the context and cache type that fit (spec 37, section 2).

    Args:
        model_bytes: size of the .gguf file, standing for the weights.
        shape: attention shape from the header; None keeps the old rule.
        accelerator_bytes: memory the accelerator grants; None keeps the old
            rule (model on the processor, or a library that cannot say).
        ceiling: the context the old rule would use, min(declared, cap). The
            plan never goes above it.
    """
    if shape is None or accelerator_bytes is None:
        return ContextPlan(ceiling, "f16", f"n_ctx={ceiling} f16: memory not known, old rule")

    room = accelerator_bytes - model_bytes - COMPUTE_MARGIN_BYTES
    numbers = f"accelerator {accelerator_bytes / GIB:.1f} GiB, model {model_bytes / GIB:.1f} GiB, room for cache {room / GIB:.1f} GiB"
    for cache_type in ("f16", "q8_0"):
        fits = _round_down(max(room, 0) / shape.kv_bytes_per_token(cache_type))
        if fits >= min(MIN_USEFUL_CONTEXT, ceiling):
            n_ctx = min(fits, ceiling)
            return ContextPlan(n_ctx, cache_type, f"n_ctx={n_ctx} {cache_type}: {numbers}")
    fits = _round_down(max(room, 0) / shape.kv_bytes_per_token("q8_0"))
    n_ctx = max(FLOOR_CONTEXT, min(fits, ceiling))
    return ContextPlan(n_ctx, "q8_0", f"n_ctx={n_ctx} q8_0: model too big for this machine ({numbers})")


def plan_for_model(model_path: str, ceiling: int, on_accelerator: bool) -> ContextPlan:
    """The plan for a model file on this machine, reading what the plan needs.

    Args:
        model_path: path to the .gguf file.
        ceiling: the context the old rule would use.
        on_accelerator: False when the model runs on the processor
            (n_gpu_layers 0); the old rule then applies unchanged.
    """
    accelerator_bytes = accelerator_memory_bytes() if on_accelerator else None
    try:
        model_bytes = os.path.getsize(model_path)
    except OSError:
        return ContextPlan(ceiling, "f16", f"n_ctx={ceiling} f16: model size not known, old rule")
    return plan_context(model_bytes, read_attention_shape(model_path), accelerator_bytes, ceiling)
