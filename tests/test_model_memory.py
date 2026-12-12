"""The context of the local model is sized on the accelerator's memory (spec 37).

Exists because with the context on "automatic" a 16 GB Mac got 16384 tokens
in f16 with the recommended Gemma 3 12B, which does not fit what Metal grants
the GPU: every call failed and no statement was read.
"""

import struct

import pytest

from core import model_memory as mm
from core.model_memory import AttentionShape, plan_context

# Gemma 3 12B Q4_K_M as its GGUF header and file size state.
GEMMA3_12B_SHAPE = AttentionShape(layers=48, kv_heads=8, key_length=256, value_length=256)
GEMMA3_12B_BYTES = 7_300_575_264


def test_gemma3_12b_costs_384_kib_per_token_in_f16():
    """The number the whole diagnosis rests on: 48 x 8 x 512 x 2 bytes."""
    assert GEMMA3_12B_SHAPE.kv_bytes_per_token("f16") == 384 * 1024


def test_large_machine_keeps_today_behaviour():
    """64 GB: 16384 in f16, exactly as before, so benchmarks stay comparable."""
    plan = plan_context(GEMMA3_12B_BYTES, GEMMA3_12B_SHAPE, int(51.8 * mm.GIB), ceiling=16384)
    assert (plan.n_ctx, plan.cache_type) == (16384, "f16")


def test_16_gb_mac_compresses_the_cache_and_stays_above_useful_context():
    """About 10.7 GiB granted: f16 would give less than 8192, q8_0 keeps it above."""
    plan = plan_context(GEMMA3_12B_BYTES, GEMMA3_12B_SHAPE, int(10.67 * mm.GIB), ceiling=16384)
    assert plan.cache_type == "q8_0"
    assert mm.MIN_USEFUL_CONTEXT <= plan.n_ctx < 16384
    assert plan.n_ctx % mm.CONTEXT_STEP == 0


def test_plan_never_exceeds_the_ceiling():
    """The plan only lowers the old rule, never raises it."""
    plan = plan_context(GEMMA3_12B_BYTES, GEMMA3_12B_SHAPE, 200 * mm.GIB, ceiling=8192)
    assert plan.n_ctx == 8192


def test_model_too_big_gets_the_floor_and_says_so():
    """Even when nothing fits, a usable context and a log line, not zero."""
    plan = plan_context(GEMMA3_12B_BYTES, GEMMA3_12B_SHAPE, 8 * mm.GIB, ceiling=16384)
    assert plan.n_ctx == mm.FLOOR_CONTEXT
    assert "too big" in plan.reason


@pytest.mark.parametrize("shape, accelerator", [(None, 16 * mm.GIB), (GEMMA3_12B_SHAPE, None)])
def test_unknown_memory_or_shape_keeps_the_old_rule(shape, accelerator):
    """No reading, no guess: min(declared, cap) as before."""
    plan = plan_context(GEMMA3_12B_BYTES, shape, accelerator, ceiling=16384)
    assert (plan.n_ctx, plan.cache_type) == (16384, "f16")


def _write_gguf(path, metadata):
    """Write a minimal GGUF header with uint32 and uint32-array values.

    Args:
        path: file to write.
        metadata: key -> int or list of int.
    """
    with open(path, "wb") as handle:
        handle.write(b"GGUF")
        handle.write(struct.pack("<I", 3))
        handle.write(struct.pack("<Q", 0))
        handle.write(struct.pack("<Q", len(metadata)))
        for key, value in metadata.items():
            encoded = key.encode()
            handle.write(struct.pack("<Q", len(encoded)) + encoded)
            if isinstance(value, list):
                handle.write(struct.pack("<I", 9) + struct.pack("<I", 4) + struct.pack("<Q", len(value)))
                handle.writelines(struct.pack("<I", item) for item in value)
            else:
                handle.write(struct.pack("<I", 4) + struct.pack("<I", value))


def test_reads_the_shape_from_the_header(tmp_path):
    """Keys are matched whatever the architecture prefix is."""
    path = tmp_path / "model.gguf"
    _write_gguf(path, {"gemma3.block_count": 48, "gemma3.attention.head_count": 16, "gemma3.attention.head_count_kv": 8,
                       "gemma3.attention.key_length": 256, "gemma3.attention.value_length": 256, "gemma3.embedding_length": 3840})
    assert mm.read_attention_shape(str(path)) == GEMMA3_12B_SHAPE


def test_per_layer_kv_heads_take_the_largest(tmp_path):
    """Some architectures list heads per layer: the cache is sized on the largest."""
    path = tmp_path / "model.gguf"
    _write_gguf(path, {"x.block_count": 4, "x.attention.head_count": 8, "x.attention.head_count_kv": [1, 2, 4, 2], "x.embedding_length": 1024})
    shape = mm.read_attention_shape(str(path))
    assert shape == AttentionShape(layers=4, kv_heads=4, key_length=128, value_length=128)


def test_not_a_gguf_gives_no_shape(tmp_path):
    path = tmp_path / "model.gguf"
    path.write_bytes(b"nope")
    assert mm.read_attention_shape(str(path)) is None


class _FakeFunction:
    """Stand-in for a ctypes function of the ggml library.

    Attributes:
        implementation: the Python callable run on call.
        restype: set by the caller, ignored.
        argtypes: set by the caller, ignored.
    """

    def __init__(self, implementation):
        self.implementation = implementation
        self.restype = None
        self.argtypes = None

    def __call__(self, *args):
        return self.implementation(*args)


def _fake_ggml(devices):
    """A ggml_function lookalike serving ``devices``: list of (name, total bytes)."""
    import ctypes

    def memory(index, free_pointer, total_pointer):
        ctypes.cast(total_pointer, ctypes.POINTER(ctypes.c_size_t)).contents.value = devices[index][1]

    table = {
        "ggml_backend_dev_count": _FakeFunction(lambda: len(devices)),
        "ggml_backend_dev_get": _FakeFunction(lambda index: index),
        "ggml_backend_dev_name": _FakeFunction(lambda index: devices[index][0].encode()),
        "ggml_backend_dev_memory": _FakeFunction(memory),
    }
    return table.get


def test_accelerator_memory_skips_processor_devices(monkeypatch):
    """BLAS and CPU are not where the model lives: the first GPU answers."""
    from core import runtime_info

    monkeypatch.setattr(runtime_info, "ggml_function", _fake_ggml([("BLAS", 0), ("CPU", 64 * mm.GIB), ("MTL0", 11 * mm.GIB)]))
    assert mm.accelerator_memory_bytes() == 11 * mm.GIB


def test_no_accelerator_gives_none(monkeypatch):
    from core import runtime_info

    monkeypatch.setattr(runtime_info, "ggml_function", _fake_ggml([("CPU", 64 * mm.GIB)]))
    assert mm.accelerator_memory_bytes() is None


def test_library_without_the_api_gives_none(monkeypatch):
    from core import runtime_info

    monkeypatch.setattr(runtime_info, "ggml_function", lambda name: None)
    assert mm.accelerator_memory_bytes() is None


def test_plan_for_model_on_a_16_gb_mac(tmp_path, monkeypatch):
    """End to end on a file: header read, size read, memory asked, plan made."""
    path = tmp_path / "model.gguf"
    _write_gguf(path, {"gemma3.block_count": 48, "gemma3.attention.head_count": 16, "gemma3.attention.head_count_kv": 8,
                       "gemma3.attention.key_length": 256, "gemma3.attention.value_length": 256, "gemma3.embedding_length": 3840})
    monkeypatch.setattr(mm.os.path, "getsize", lambda _path: GEMMA3_12B_BYTES)
    monkeypatch.setattr(mm, "accelerator_memory_bytes", lambda: int(10.67 * mm.GIB))
    plan = mm.plan_for_model(str(path), ceiling=16384, on_accelerator=True)
    assert plan.cache_type == "q8_0" and plan.n_ctx >= mm.MIN_USEFUL_CONTEXT


def test_plan_for_model_on_the_processor_keeps_the_old_rule(tmp_path, monkeypatch):
    path = tmp_path / "model.gguf"
    _write_gguf(path, {"x.block_count": 4, "x.attention.head_count": 8, "x.embedding_length": 1024})
    monkeypatch.setattr(mm, "accelerator_memory_bytes", lambda: pytest.fail("must not ask the accelerator"))
    plan = mm.plan_for_model(str(path), ceiling=16384, on_accelerator=False)
    assert (plan.n_ctx, plan.cache_type) == (16384, "f16")


def test_plan_for_missing_file_keeps_the_old_rule():
    plan = mm.plan_for_model("/nonexistent/model.gguf", ceiling=16384, on_accelerator=False)
    assert (plan.n_ctx, plan.cache_type) == (16384, "f16")


def test_backend_loads_with_the_planned_context_and_cache(tmp_path, monkeypatch):
    """The plan reaches llama.cpp: context and q8_0 cache types on a 16 GB Mac."""
    import llama_cpp

    import core.llm_backends as lb

    path = tmp_path / "model.gguf"
    _write_gguf(path, {"gemma3.context_length": 131072, "gemma3.block_count": 48, "gemma3.attention.head_count": 16,
                       "gemma3.attention.head_count_kv": 8, "gemma3.attention.key_length": 256,
                       "gemma3.attention.value_length": 256, "gemma3.embedding_length": 3840})
    received = {}

    def fake_llama(**kwargs):
        received.update(kwargs)
        return object()

    monkeypatch.setattr(llama_cpp, "Llama", fake_llama)
    monkeypatch.setattr(lb, "load_ggml_backend_plugins", list)
    monkeypatch.setattr(lb, "SHARED_MODELS", lb._SharedModelPool(idle_release_s=3600))
    monkeypatch.setattr(lb.LlamaCppBackend, "_adaptive_cap_from_db", lambda self, model_path: None)
    monkeypatch.setattr(mm.os.path, "getsize", lambda _path: GEMMA3_12B_BYTES)
    monkeypatch.setattr(mm, "accelerator_memory_bytes", lambda: int(10.67 * mm.GIB))

    lb.LlamaCppBackend(model_path=str(path), n_ctx=0, n_gpu_layers=-1)
    assert received["type_k"] == mm.GGML_TYPE_IDS["q8_0"] == received["type_v"]
    assert mm.MIN_USEFUL_CONTEXT <= received["n_ctx"] < 16384
    lb.SHARED_MODELS.clear()
