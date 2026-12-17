#!/usr/bin/env python3
"""End-to-end verification for mhw-15.23-mcp in both Zero-AI Mode and Hybrid Mode."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_PY = REPO_ROOT / "server" / "mcp_server.py"


def run_mcp_session(db_path: Path, ai_db_path: str, reqs: list[dict], timeout: int = 35) -> list[dict]:
    stdin_payload = "\n".join(json.dumps(r, ensure_ascii=False) for r in reqs) + "\n"
    cmd = [sys.executable, str(SERVER_PY), "--db", str(db_path), "--ai-db", ai_db_path]
    proc = subprocess.run(
        cmd,
        input=stdin_payload,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=timeout,
    )
    assert proc.returncode == 0, f"mcp_server exited {proc.returncode}: {proc.stderr}"
    return [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    db_path = Path(os.environ.get("MHW_DB", REPO_ROOT / "data" / "mhw.db"))
    ai_path = Path(os.environ.get("MHW_AI_DB", REPO_ROOT / "data" / "semantic_ai.db"))
    assert db_path.is_file(), f"mhw.db not found at {db_path}"

    # 1. Zero-AI Mode (--ai-db "")
    reqs_zero = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "db_stats", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "search_code", "arguments": {"query": "sharpness", "limit": 5}}},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "search_semantic", "arguments": {"query": "uPlayer", "limit": 3}}},
    ]
    resps = run_mcp_session(db_path, "", reqs_zero)
    assert len(resps) == 5
    tools = [t["name"] for t in resps[1]["result"]["tools"]]
    assert len(tools) == 13 and "search_research" not in tools, f"unexpected tools: {tools}"
    stats = json.loads(resps[2]["result"]["content"][0]["text"])
    assert stats["functions"] == 187603
    sc = json.loads(resps[3]["result"]["content"][0]["text"])
    assert len(sc.get("results", [])) >= 1
    deg = json.loads(resps[4]["result"]["content"][0]["text"])
    assert "error" in deg, "expected graceful degradation error when sidecar disabled"
    print(f"[PASS] Zero-AI Mode: {stats['functions']:,} funcs, search_code OK, sidecar degrades cleanly")

    # 2. Hybrid Mode (with semantic_ai.db)
    if ai_path.is_file():
        reqs_hyb = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "ai_db_stats", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "lookup_struct_field", "arguments": {"owner": "uPlayer", "limit": 8}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "lookup_asset_bridge", "arguments": {"query": "rCharm", "limit": 5}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "search_semantic", "arguments": {"query": "大剑 蓄力", "limit": 5}}},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "search_semantic", "arguments": {"query": "rCharm", "min_tier": "L2_ANCHORED", "limit": 5}}},
        ]
        resps2 = run_mcp_session(db_path, str(ai_path), reqs_hyb)
        assert len(resps2) == 6
        ai_st = json.loads(resps2[1]["result"]["content"][0]["text"])
        assert ai_st["semantics_by_tier"].get("L3_VERIFIED", 0) == 0, f"L3 leaked: {ai_st['semantics_by_tier']}"
        assert ai_st["class_layouts_with_sizeof"] >= 2000
        assert ai_st["embeddings_total"] >= 85000
        up = json.loads(resps2[2]["result"]["content"][0]["text"])
        assert any(cl["class_name"] == "uPlayer" and cl["sizeof_bytes"] == 0x13EE0 for cl in up["class_layouts"])
        ab = json.loads(resps2[3]["result"]["content"][0]["text"])
        assert ab["count"] >= 1
        ss = json.loads(resps2[4]["result"]["content"][0]["text"])
        assert ss["count"] >= 1 and all(h["evidence_tier"] != "L3_VERIFIED" for h in ss["hits"])
        l2 = json.loads(resps2[5]["result"]["content"][0]["text"])
        assert l2["count"] >= 1 and all(h["evidence_tier"] == "L2_ANCHORED" for h in l2["hits"])
        print(
            f"[PASS] Hybrid Mode: tiers={ai_st['semantics_by_tier']}, "
            f"embeddings={ai_st['embeddings_total']:,}, backend={ai_st['dense_backend']}, "
            f"uPlayer sizeof=0x13ee0, L2-only filter OK"
        )
    else:
        print(f"[SKIP] Hybrid Mode (no {ai_path})")

    print("\nALL PUBLIC MCP E2E TESTS PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
