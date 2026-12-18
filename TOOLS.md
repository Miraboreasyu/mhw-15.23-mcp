# MCP Tool Reference (13 Tools)

Protocol: MCP `2024-11-05` over stdio (newline-delimited JSON-RPC 2.0, UTF-8). All virtual addresses (VA) are hex strings under `ImageBase = 0x140000000` (MHW:I Steam 15.23).

---

## 1. Base Disassembly Tools (`mhw.db`)

Always available, even without `semantic_ai.db` (Zero-AI Mode).

| Tool | Purpose | Key Parameters |
| :--- | :--- | :--- |
| `search_code` | Keyword / concept search across named functions, comments, strings, data symbols, and address clusters | `query` *(required)*, `limit` (default 8), `module` |
| `grep_code` | Literal substring or regex grep over names, comments, strings, data symbols, and locals | `pattern` *(required)*, `scope` (`all`/`names`/`comments`/`strings`/`data`/`locals`), `regex` (bool), `limit` (default 40) |
| `get_function` | Full disassembly metadata for one VA: signature, module, callers, callees, comments, strings, locals | `address` *(required, e.g. `"0x140439380"`)* |
| `list_region` | List functions inside a VA range `[start, end]` | `start`, `end`, `limit` (default 60), `named_only` (bool) |
| `call_graph` | Direct 1-hop callers and/or callees | `address` *(required)*, `direction` (`callers`/`callees`/`both`) |
| `list_module` | List functions under a namespace root (e.g. `nActEm023`, `uPlayer`, `sQuest`) sorted by caller count | `root` *(required)*, `limit` (default 40) |
| `db_stats` | Function/comment/edge counts and top modules in `mhw.db` | — |

---

## 2. Deterministic Offset Ledger & Hybrid Semantic Tools (`semantic_ai.db`)

Automatically mounted read-only when `data/semantic_ai.db` is present.

| Tool | Purpose | Key Parameters |
| :--- | :--- | :--- |
| `lookup_struct_field` | Query DTI class layout (`sizeof`, `align`, `vft`, `ctor`, `dtor` for 2,080 classes) and 65,082 struct/global offset slots (incl. 6,127 Capcom official reflection property names) with reader/writer functions | `owner` (e.g. `uPlayer`, `sQuest`, `global:0x...`), `offset` (e.g. `0x120`), `rw` (`any`/`R`/`W`), `only_conflicts` (bool), `limit` (default 35) |
| `lookup_asset_bridge` | Map MHW resource classes (`615` `r*::vft`, e.g. `rWeapon*`, `rCharmData`) and path prefixes to loader/consumer functions | `query`, `kind` (`r_class`/`path_prefix`/`ext`), `limit` (default 25) |
| `get_subsystem_atlas` | Without args: returns overview of all 25 subsystems. With `subsystem`: returns core classes, singletons, and top entry functions | `subsystem` (e.g. `player_core`, `monster_ai`, `item_equip`), `limit_entries` (default 12) |
| `search_semantic` | Hybrid bilingual search (BM25 concept groups + raw strings/call-graph symbols + optional `bge-small-zh-v1.5` vector RRF + 1-hop graph rerank) across ~162k functions (incl. unnamed `FUN_*`) | `query` *(required)*, `subsystem`, `min_tier` (`L3_VERIFIED`/`L2_ANCHORED`/`L1_STATIC_AI`/`L0_RULE`; `L3_VERIFIED` ships empty for local promotion during your own modding), `reviewed_only` (bool), `include_l0` (bool), `limit` (default 20) |
| `get_semantic_card` | Single-function dossier: semantic summary, offset hints, class layout, strings, and 1-hop caller/callee summaries | `address` *(required)* |
| `ai_db_stats` | Live tier counts, layout/field counts, embedding count, and active dense backend status | — |

---

## 3. Optional Overlay Tool (`--overlay`)

Automatically enabled only when one or more Overlay Packs are mounted (see [OVERLAYS.md](OVERLAYS.md)):

| Tool | Purpose | Key Parameters |
| :--- | :--- | :--- |
| `search_research` | Search hot-reloaded `domains/*/research.json` cards by Chinese/English keywords or exact VA | `query`, `address`, `limit` (default 10) |

---

## 4. Recommended Modding Workflow

1. **Locate candidate functions**:
   - Known class/symbol: `list_module("uPlayer")` or `grep_code("L2SnakeFire", scope="names")`.
   - Unknown or unnamed `FUN_*`: `search_semantic("weapon sharpness consumption")` or `get_subsystem_atlas("player_core")`.
2. **Inspect memory layout & readers/writers**:
   - `lookup_struct_field(owner="uPlayer")` → exact `sizeof = 0x13ee0`, official reflection field names, and every function reading/writing each offset.
   - `lookup_asset_bridge("rCharm")` → resource vftable and consumer code.
3. **Verify before hooking**:
   - Use `get_function` + `call_graph` + `list_region`, then verify the exact instructions, calling convention, and offsets in Ghidra / IDA / x64dbg against your own 15.23 dump before writing hooks.
