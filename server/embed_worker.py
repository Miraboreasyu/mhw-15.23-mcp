#!/usr/bin/env python3
"""Low-latency local ONNX dense vector searcher & optional stdio worker.

Self-contained query-time module (requires numpy, onnxruntime, tokenizers).
Used either in-process or automatically spawned from `.venv_embed` by `semantic_query.py`
so `mcp_server.py` stays 100% pure Python stdlib.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
DEFAULT_AI_DB = REPO_ROOT / "data" / "semantic_ai.db"
MODELS_DIR = REPO_ROOT / "models"

MODEL_SPECS = {
    "bge-small-zh-v1.5": {
        "onnx_file": "onnx/model.onnx",
        "tokenizer_file": "tokenizer.json",
        "dim": 512,
        "pooling": "cls",
        "query_prefix": "为这个句子生成表示以用于检索相关文章：",
        "max_len": 256,
        "lowercase": True,
    },
    "bge-base-zh-v1.5": {
        "onnx_file": "onnx/model.onnx",
        "tokenizer_file": "tokenizer.json",
        "dim": 768,
        "pooling": "cls",
        "query_prefix": "为这个句子生成表示以用于检索相关文章：",
        "max_len": 256,
        "lowercase": True,
    },
    "multilingual-e5-small": {
        "onnx_file": "onnx/model.onnx",
        "tokenizer_file": "onnx/tokenizer.json",
        "dim": 384,
        "pooling": "mean",
        "query_prefix": "query: ",
        "max_len": 256,
        "lowercase": False,
    },
}

TIER_TO_CODE = {"L0_RULE": 0, "L1_STATIC_AI": 1, "L2_ANCHORED": 2, "L3_VERIFIED": 3}


def normalize_for_embed(text: str, lowercase: bool = True) -> str:
    if not text:
        return ""
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", s)
    s = s.replace("::", " ").replace("_", " ")
    s = re.sub(r"\s+", " ", s).strip()
    return s.lower() if lowercase else s


def pad_encodings(encs, max_len: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    seq_len = min(max_len, max((len(e.ids) for e in encs), default=1))
    bs = len(encs)
    ids = np.zeros((bs, seq_len), dtype=np.int64)
    mask = np.zeros((bs, seq_len), dtype=np.int64)
    tids = np.zeros((bs, seq_len), dtype=np.int64)
    for i, e in enumerate(encs):
        n = min(seq_len, len(e.ids))
        ids[i, :n] = e.ids[:n]
        mask[i, :n] = e.attention_mask[:n]
        tids[i, :n] = e.type_ids[:n]
    return ids, mask, tids


def pool_and_norm(hidden: np.ndarray, mask: np.ndarray, pooling: str) -> np.ndarray:
    if pooling == "cls":
        emb = hidden[:, 0, :]
    else:
        m = mask[:, :, None].astype(np.float32)
        emb = (hidden * m).sum(axis=1) / np.clip(m.sum(axis=1), 1e-9, None)
    norms = np.linalg.norm(emb, axis=1, keepdims=True)
    return (emb / np.clip(norms, 1e-12, None)).astype(np.float32)


class LocalDenseSearcher:
    """In-memory float32 BLAS dot-product searcher over `semantic_ai.db::func_embeddings`."""

    def __init__(self, ai_db: Path | str = DEFAULT_AI_DB, threads: int = 4):
        self.ai_db_path = Path(ai_db)
        conn = sqlite3.connect(f"file:{self.ai_db_path}?mode=ro", uri=True)
        meta = conn.execute(
            "SELECT model, dim, count(*) FROM func_embeddings GROUP BY model, dim ORDER BY count(*) DESC LIMIT 1"
        ).fetchone()
        if not meta or int(meta[2]) == 0:
            conn.close()
            raise RuntimeError("func_embeddings table is empty")

        self.model_key = str(meta[0])
        self.dim = int(meta[1])
        if self.model_key not in MODEL_SPECS:
            conn.close()
            raise RuntimeError(f"Unsupported embedding model in DB: {self.model_key}")
        self.spec = MODEL_SPECS[self.model_key]

        mdir = MODELS_DIR / self.model_key
        onnx_path = mdir / self.spec["onnx_file"]
        tok_path = mdir / self.spec["tokenizer_file"]
        if not onnx_path.is_file() or not tok_path.is_file():
            conn.close()
            raise FileNotFoundError(f"Local ONNX model files missing under {mdir}")

        rows = conn.execute(
            """
            SELECT e.addr, e.vec, COALESCE(s.evidence_tier, 'L1_STATIC_AI')
            FROM func_embeddings e
            LEFT JOIN ai_func_semantics s ON s.addr = e.addr
            WHERE e.model = ? AND e.dim = ?
            ORDER BY e.addr
            """,
            (self.model_key, self.dim),
        ).fetchall()
        conn.close()

        n = len(rows)
        self.addrs = np.empty(n, dtype=np.int64)
        self.tier_codes = np.empty(n, dtype=np.uint8)
        raw_buf = bytearray(n * self.dim * 2)
        stride = self.dim * 2
        for i, (addr, blob, tier) in enumerate(rows):
            self.addrs[i] = int(addr)
            self.tier_codes[i] = TIER_TO_CODE.get(tier, 1)
            raw_buf[i * stride : (i + 1) * stride] = blob
        self.matrix = np.frombuffer(raw_buf, dtype=np.float16).reshape(n, self.dim).astype(np.float32)

        so = ort.SessionOptions()
        so.log_severity_level = 3
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        so.intra_op_num_threads = max(1, min(int(threads), os.cpu_count() or 4))
        self.sess = ort.InferenceSession(str(onnx_path), sess_options=so, providers=["CPUExecutionProvider"])
        self.in_names = {i.name for i in self.sess.get_inputs()}
        tok = Tokenizer.from_file(str(tok_path))
        self.ctok = tok.compile() if hasattr(tok, "compile") else tok

        self._encode_query("warmup")

    def _encode_query(self, query: str) -> np.ndarray:
        q_txt = self.spec["query_prefix"] + normalize_for_embed(query, self.spec["lowercase"])
        encs = self.ctok.encode_batch([q_txt])
        ids, mask, tids = pad_encodings(encs, self.spec["max_len"])
        feed = {"input_ids": ids, "attention_mask": mask}
        if "token_type_ids" in self.in_names:
            feed["token_type_ids"] = tids
        hidden = self.sess.run(None, feed)[0]
        return pool_and_norm(hidden, mask, self.spec["pooling"])[0]

    def search(
        self,
        query: str,
        exclude_tiers: list[str] | None = None,
        top_k: int = 120,
    ) -> list[tuple[int, float]]:
        q_vec = self._encode_query(query)
        scores = self.matrix @ q_vec
        if exclude_tiers:
            excl_codes = [TIER_TO_CODE[t] for t in exclude_tiers if t in TIER_TO_CODE]
            if excl_codes:
                scores = scores.copy()
                for c in excl_codes:
                    scores[self.tier_codes == c] = -1e9
        k = max(1, min(int(top_k), len(scores)))
        if k < len(scores):
            part = np.argpartition(scores, -k)[-k:]
            order = part[np.argsort(-scores[part])]
        else:
            order = np.argsort(-scores)
        out: list[tuple[int, float]] = []
        for idx in order:
            sc = float(scores[idx])
            if sc <= -1e8:
                continue
            out.append((int(self.addrs[idx]), round(sc, 4)))
        return out


def main() -> int:
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Resident stdio worker for LocalDenseSearcher.")
    ap.add_argument("--ai-db", default=str(DEFAULT_AI_DB))
    ap.add_argument("--threads", type=int, default=4)
    args = ap.parse_args()

    t0 = time.perf_counter()
    try:
        searcher = LocalDenseSearcher(args.ai_db, threads=args.threads)
    except Exception as e:
        sys.stdout.write(json.dumps({"ready": False, "error": str(e)}, ensure_ascii=False) + "\n")
        sys.stdout.flush()
        return 1

    sys.stdout.write(
        json.dumps(
            {
                "ready": True,
                "model": searcher.model_key,
                "dim": searcher.dim,
                "count": int(len(searcher.addrs)),
                "load_s": round(time.perf_counter() - t0, 2),
            },
            ensure_ascii=False,
        )
        + "\n"
    )
    sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            if req.get("cmd") == "quit":
                break
            hits = searcher.search(
                str(req.get("q", "")),
                exclude_tiers=req.get("excl") or None,
                top_k=int(req.get("k", 120)),
            )
            sys.stdout.write(json.dumps({"hits": hits}, ensure_ascii=False, separators=(",", ":")) + "\n")
        except Exception as e:
            sys.stdout.write(json.dumps({"hits": [], "error": str(e)}, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
