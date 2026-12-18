#!/usr/bin/env python3
"""End-to-end verification for mhw-15.23-mcp in Zero-AI, Hybrid, and Overlay modes."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_PY = REPO_ROOT / "server" / "mcp_server.py"


def run_mcp_session(
    db_path: Path,
    ai_db_path: str,
    reqs: list[dict],
    overlays: list[str] | None = None,
    timeout: int = 35,
) -> list[dict]:
    stdin_payload = "\n".join(json.dumps(r, ensure_ascii=False) for r in reqs) + "\n"
    cmd = [sys.executable, str(SERVER_PY), "--db", str(db_path), "--ai-db", ai_db_path]
    for ov in (overlays or []):
        cmd.extend(["--overlay", ov])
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

    # 2. Hybrid Mode (with semantic_ai.db, no overlays)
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

        # 3. Synthetic Overlay Pack Mode (verifies dynamic 14th tool + L3_VERIFIED promotion)
        with tempfile.TemporaryDirectory() as td:
            ov = Path(td) / "demo_pack"
            dom = ov / "domains" / "demo_domain"
            dom.mkdir(parents=True, exist_ok=True)
            (ov / "overlay.json").write_text(json.dumps({"name": "demo_pack", "version": "1.0", "build": "15.23"}), encoding="utf-8")
            (ov / "concepts.json").write_text(json.dumps({"示例词条": ["DemoSyntheticToken"]}), encoding="utf-8")
            (dom / "research.json").write_text(
                json.dumps({"records": [{"id": "demo-01", "title": "Synthetic Overlay Test Card 0x140659ff0", "summary": "UniqueOverlayMarker99"}]}),
                encoding="utf-8",
            )
            (dom / "symbols.json").write_text(
                json.dumps({
                    "domain": "demo_domain",
                    "functions": [{
                        "addr": "0x140659ff0",
                        "name": "DemoOverlay::VerifiedEntry",
                        "subsystem": "player_core",
                        "summary_zh": "测试合成 L3 覆盖条目 UniqueOverlayMarker99",
                        "summary_en": "Synthetic L3 overlay promotion test entry",
                        "mod_hooks": ["Synthetic hook entry"],
                    }],
                    "struct_fields": [{
                        "owner_key": "uPlayer",
                        "offset": "0x13ed0",
                        "semantic_name": "mSyntheticVerifiedField",
                        "inferred_type": "u32",
                        "summary_zh": "测试合成验证字段",
                    }],
                    "data_symbols": [{
                        "addr": "0x145999000",
                        "name": "DemoOverlay::SyntheticGlobalSingleton",
                        "type": "pointer",
                        "ns": "DemoOverlay",
                    }],
                }),
                encoding="utf-8",
            )
            reqs_ov = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "search_research", "arguments": {"query": "UniqueOverlayMarker99"}}},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "search_semantic", "arguments": {"query": "UniqueOverlayMarker99", "min_tier": "L3_VERIFIED"}}},
                {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "lookup_struct_field", "arguments": {"owner": "uPlayer", "offset": "0x13ed0"}}},
                {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "get_semantic_card", "arguments": {"address": "0x140659ff0"}}},
                {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "grep_code", "arguments": {"pattern": "SyntheticGlobalSingleton", "scope": "data"}}},
            ]
            r_ov = run_mcp_session(db_path, str(ai_path), reqs_ov, overlays=[str(ov)])
            ov_tools = [t["name"] for t in r_ov[1]["result"]["tools"]]
            assert len(ov_tools) == 14 and "search_research" in ov_tools
            sr = json.loads(r_ov[2]["result"]["content"][0]["text"])
            assert sr["count"] == 1 and sr["records"][0]["id"] == "demo-01"
            ss_l3 = json.loads(r_ov[3]["result"]["content"][0]["text"])
            assert ss_l3["count"] >= 1 and ss_l3["hits"][0]["evidence_tier"] == "L3_VERIFIED"
            assert ss_l3["hits"][0]["suggested_name"] == "DemoOverlay::VerifiedEntry"
            sf_l3 = json.loads(r_ov[4]["result"]["content"][0]["text"])
            assert any(f["semantic_name"] == "mSyntheticVerifiedField" and f["evidence_tier"] == "L3_VERIFIED" for f in sf_l3["fields"])
            card = json.loads(r_ov[5]["result"]["content"][0]["text"])
            assert card["semantics"]["evidence_tier"] == "L3_VERIFIED" and len(card.get("research_notes", [])) == 1
            gd = json.loads(r_ov[6]["result"]["content"][0]["text"])
            assert gd["counts"]["data"] == 1 and gd["matches"][0]["name"] == "DemoOverlay::SyntheticGlobalSingleton"
            print("[PASS] Overlay Pack Mode: 14 tools, search_research, L3_VERIFIED promotion, struct_field, data_symbols & card enrichment OK")
    else:
        print(f"[SKIP] Hybrid/Overlay Mode (no {ai_path})")

    print("\nALL PUBLIC MCP E2E TESTS PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
