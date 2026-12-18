# mhw-15.23-mcp

An offline **Model Context Protocol (MCP)** server and hybrid symbol/offset/semantic index for **Monster Hunter: World – Iceborne (PC Steam build 15.23 / `15539686`)** modding.

- **Pure Python stdlib** (`sqlite3` + `json`), zero third-party dependencies required to run.
- **No game binaries or decompiled source code distributed** — only analysis metadata (symbols, call graph, string references, DTI `sizeof`/vftables, Capcom reflection property offsets, and optional static semantic navigation summaries + dense vectors).
- **Two operating modes** so you decide whether to use AI-generated navigation summaries at all:
  1. **Zero-AI Mode** (`mhw.db` only): traditional symbol, call-graph, string, and region lookup (7 tools, 0% LLM data).
  2. **Hybrid Mode** (`mhw.db` + `semantic_ai.db`): adds deterministic DTI `sizeof` / Capcom official reflection offsets / `r*` asset bridges + full-corpus static semantic search (`< 50 ms` average latency).

---

## Data Provenance & Limitations (Read This First)

Every record returned by `semantic_ai.db` carries an explicit `evidence_tier` and `review_status` so you can separate deterministic facts from static AI hints:

| Tier / Table | How It Was Produced | LLM Involved? | Reliability |
| :--- | :--- | :---: | :--- |
| `mhw.db` (`functions`, `calls`, `strings`, `data`) | Deterministic 15.11 → 15.23 binary migration & disassembly indexing (`187,603` functions, `403,158` call edges, `51,477` string refs) | **No (0%)** | Ground-truth VA (`ImageBase = 0x140000000`) |
| `class_layouts` (`2,080` classes) | Deterministic extraction from DTI allocator & vftable patterns (`sizeof`, `vft`, `ctor`, `dtor`) | **No (0%)** | Exact binary layout |
| `struct_fields` (`6,127` official named fields / `65,082` total offset slots) | `6,127` field names + exact byte offsets extracted deterministically from Capcom's own `populatePropertyList` reflection tables; remaining offsets from static read/write cross-references | **No** for `L2_ANCHORED` official fields | Exact byte offsets for `L2_ANCHORED` |
| `asset_bridges` (`626`) & `singletons` (`1,000`) | Deterministic extraction of `r*::vft` resource classes and top global singletons | **No (0%)** | Deterministic |
| `L3_VERIFIED` (`0` rows in public release) | Reserved for runtime-verified findings | — | Intentionally empty in the public database; you can promote verified entries to `L3_VERIFIED` locally during your own modding workflow (ranked highest by `search_semantic`) |
| `L2_ANCHORED` (`~16.7k` functions) | Deterministic reflection / DTI / asset-bridge anchors | **No (0%)** | Deterministic |
| `L1_STATIC_AI` (`~74.2k` functions) | Static LLM summarization of decompiled C for unnamed `FUN_*` and core functions, mechanically checked for offset grounding | **Yes (100%)** | **Navigation hint only.** In a 94-function blind evaluation, high-level functional direction was correct ~91.5% of the time and exact detail ~60.6%, with ~33% static detail/hallucination error. **Always verify in Ghidra/IDA/x64dbg before writing hooks.** |
| `L0_RULE` (`~71.8k` functions) | Deterministic x64 instruction pattern classifier (thunks, getters, empty stubs, DTI boilerplate) | **No (0%)** | Deterministic |

> **Want zero LLM guesses while keeping exact `sizeof` and Capcom reflection offsets?**
> Use `lookup_struct_field`, `lookup_asset_bridge`, `get_subsystem_atlas`, or pass `min_tier="L2_ANCHORED"` to `search_semantic`.

---

## Quick Start

### 1. Download Database Assets

Download the pre-built SQLite archives from **GitHub Releases** and extract them into `data/`:

- **`mhw-15.23-base-db.zip`** → `data/mhw.db` *(required; works standalone in Zero-AI Mode)*
- **`mhw-15.23-semantic-ai-db.zip`** → `data/semantic_ai.db` *(optional; enables deterministic offset ledger + hybrid semantic search + precomputed `bge-small-zh-v1.5` vectors)*

### 2. (Optional) Enable Local Vector Search

`semantic_ai.db` ships with precomputed 512-dim float16 embeddings (`bge-small-zh-v1.5`) for ~91k functions. To enable local dense RRF fusion (~`+7%` recall on pure-`L1` queries, `~45 ms` avg total latency on CPU, zero GPU/VRAM usage):

```bash
python scripts/setup_embed.py
```

If you skip this step, `mcp_server.py` automatically falls back to pure-stdlib BM25 + 1-hop call-graph rerank with zero errors.

### 3. Register in Your MCP Client

Add to Claude Desktop, Cursor, VS Code, Codex, or Antigravity MCP config:

```json
{
  "mcpServers": {
    "mhw-15.23": {
      "command": "python",
      "args": [
        "/path/to/mhw-15.23-mcp/server/mcp_server.py",
        "--db", "/path/to/mhw-15.23-mcp/data/mhw.db"
      ]
    }
  }
}
```

- `semantic_ai.db` is auto-detected from `data/semantic_ai.db` (override via `--ai-db` or `MHW_AI_DB`; pass `--ai-db ""` to force Zero-AI Mode).
- **Bring Your Own Findings (Overlay Packs)**: pass `--overlay /path/to/my-findings` (repeatable, or set `MHW_OVERLAYS`) to mount your own plain-text `L3_VERIFIED` symbols, verified offsets, and hot-reloaded `research.json` cards in memory without mutating the base databases. See [OVERLAYS.md](OVERLAYS.md).
- Both databases are opened read-only (`mode=ro`).

### 4. CLI Usage (Optional)

```bash
# Base symbol DB CLI
python server/mhwq.py search "sharpness"
python server/mhwq.py show 0x140439380
python server/mhwq.py stats

# Hybrid semantic & struct offset CLI
python server/semantic_query.py search "uPlayer stamina"
python server/semantic_query.py field --owner uPlayer --limit 20
python server/semantic_query.py asset rCharm
python server/semantic_query.py atlas player_core
python server/semantic_query.py stats
```

---

## Tool Overview (13 Base MCP Tools + Optional `search_research`)

See [TOOLS.md](TOOLS.md) for full parameter schemas and [OVERLAYS.md](OVERLAYS.md) for mounting local/private `L3_VERIFIED` overlay packs.

- **Base Disassembly (`mhw.db`, always available)**: `search_code`, `grep_code`, `get_function`, `list_region`, `call_graph`, `list_module`, `db_stats`
- **Offsets & Hybrid Semantic Sidecar (`semantic_ai.db`, optional)**: `search_semantic`, `lookup_struct_field`, `lookup_asset_bridge`, `get_subsystem_atlas`, `get_semantic_card`, `ai_db_stats`
- **Overlay Research Cards (`--overlay`, optional)**: `search_research` (enabled automatically when one or more Overlay Packs are mounted)

---

## Notes & Compatibility

- **Target binary**: Steam PC `MonsterHunterWorld.exe` version **15.23** (Build `15539686`, `ImageBase = 0x140000000`). Addresses are NOT directly compatible with 15.11 or other builds.
- **License**: Code and documentation are MIT-licensed. Monster Hunter: World is a trademark of Capcom Co., Ltd.; this project is an independent community modding tool and is not affiliated with Capcom.
