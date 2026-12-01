#!/usr/bin/env python3
"""Check whether this container can run faster-whisper on the GPU.

Run it after a GPU deploy, inside the worker image:

    docker compose exec -T worker python scripts/gpu_preflight.py

Exit code 0 means CUDA is usable; anything else means the worker will fall back
to the CPU (see app/audio/transcribe.py), so you can fix the image before
sending voice notes through it.
"""
from __future__ import annotations

import ctypes
import shutil
import sys

failures: list[str] = []


def check(label: str, fn) -> None:
    try:
        detail = fn()
    except Exception as exc:  # noqa: BLE001 - report, never crash the probe
        failures.append(label)
        print(f"FAIL  {label}: {exc}")
        return
    print(f"OK    {label}: {detail}")


def driver() -> str:
    path = shutil.which("nvidia-smi")
    if not path:
        raise RuntimeError("nvidia-smi is not in PATH (is the GPU exposed to the container?)")
    import subprocess
    out = subprocess.run([path, "--query-gpu=name,memory.total,memory.used",
                          "--format=csv,noheader"], capture_output=True, text=True, check=True)
    return out.stdout.strip()


def torch_info() -> str:
    """torch is installed from the CPU wheel index on purpose (embeddings run on
    CPU), so it is reported but never gates the GPU check: Whisper runs on
    CTranslate2, not torch."""
    import torch
    if not torch.cuda.is_available():
        return f"{torch.__version__} (CPU build; embeddings stay on CPU by design)"
    free, total = torch.cuda.mem_get_info()
    return (f"{torch.__version__} | cuda build {torch.version.cuda} | "
            f"{torch.cuda.get_device_name(0)} | free {free / 2**30:.1f} of {total / 2**30:.1f} GiB")


def ctranslate2_cuda() -> str:
    import ctranslate2
    count = ctranslate2.get_cuda_device_count()
    if count < 1:
        raise RuntimeError("ctranslate2 sees no CUDA device")
    return f"{count} device(s), ctranslate2 {ctranslate2.__version__}"


def shared_library(name: str) -> str:
    ctypes.CDLL(name)
    return name


def main() -> int:
    check("nvidia-smi", driver)
    try:
        print(f"INFO  torch: {torch_info()}")
    except Exception as exc:  # noqa: BLE001 - informational only
        print(f"INFO  torch: unavailable ({exc})")
    check("ctranslate2 cuda", ctranslate2_cuda)
    for lib in ("libcublas.so.12", "libcudnn_ops.so.9", "libcudnn.so.9"):
        check(f"shared library {lib}", lambda lib=lib: shared_library(lib))
    if failures:
        print("\nRESULT: GPU is NOT usable -> faster-whisper will fall back to cpu/int8")
        print("missing:", ", ".join(failures))
        return 1
    print("\nRESULT: GPU is usable; STT_DEVICE=cuda with STT_COMPUTE_TYPE=float16 will work")
    return 0


if __name__ == "__main__":
    sys.exit(main())
