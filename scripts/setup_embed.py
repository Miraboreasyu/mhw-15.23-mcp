#!/usr/bin/env python3
"""Optional setup helper: install local ONNX query runtime into `.venv_embed` and download
the `Xenova/bge-small-zh-v1.5` ONNX model (~93 MB) for hybrid dense semantic search.

If you skip this script, `mcp_server.py` still works out of the box using pure Python stdlib
(BM25 + 1-hop call-graph rerank).
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
VENV_DIR = REPO_ROOT / ".venv_embed"
MODEL_DIR = REPO_ROOT / "models" / "bge-small-zh-v1.5"


def run(cmd: list[str]) -> None:
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True)


def main() -> int:
    uv = shutil.which("uv")
    if uv:
        run([uv, "venv", "--python", "3.12", str(VENV_DIR)])
        vpy = VENV_DIR / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        run([uv, "pip", "install", "--python", str(vpy), "numpy", "onnxruntime", "tokenizers", "huggingface-hub"])
    else:
        run([sys.executable, "-m", "venv", str(VENV_DIR)])
        vpy = VENV_DIR / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        run([str(vpy), "-m", "pip", "install", "-U", "numpy", "onnxruntime", "tokenizers", "huggingface-hub"])

    dl_code = (
        "from pathlib import Path; from huggingface_hub import hf_hub_download; "
        f"d = Path(r'{MODEL_DIR}'); d.mkdir(parents=True, exist_ok=True); "
        "[hf_hub_download('Xenova/bge-small-zh-v1.5', f, local_dir=str(d)) "
        "for f in ('onnx/model.onnx', 'tokenizer.json', 'config.json')]; "
        "print('Model ready under', d)"
    )
    run([str(vpy), "-c", dl_code])
    print("\nDone! `mcp_server.py` will automatically detect `.venv_embed` and enable dense hybrid search.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
