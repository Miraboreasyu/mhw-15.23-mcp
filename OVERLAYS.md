# Overlay Packs (`--overlay`)

Keep the public `mhw.db` and `semantic_ai.db` databases **read-only and immutable**, while mounting your own local or private reverse-engineering findings as modular, Git-friendly plain-text packs.

When mounted, overlay records are merged **in memory** at runtime:
- `domains/*/symbols.json` entries are promoted to **`L3_VERIFIED`** (highest rank in `search_semantic`, `get_semantic_card`, `lookup_struct_field`, and `get_function`).
- `domains/*/research.json` cards automatically enable the 14th MCP tool **`search_research`** and **hot-reload by file mtime** without restarting the server.
- `concepts.json` merges additively into the base bilingual concept dictionary.
- `local/decomp_cache.db` (if present on your machine) automatically unlocks `get_semantic_card(..., readable=true)`.

---

## Directory Layout

All components are optional; you can mount either a multi-domain repository or a single-domain folder:

```text
my-findings/
├── overlay.json                   # Optional manifest
├── concepts.json                  # Optional incremental concept mappings
├── domains/
│   ├── combat/
│   │   ├── research.json          # Research cards (hot-reloaded)
│   │   └── symbols.json           # Verified L3 functions & struct fields
│   └── ui_input/
│       ├── research.json
│       └── symbols.json
└── local/                         # Git-ignored machine-local binaries
    └── decomp_cache.db            # Optional local Ghidra decomp SQLite
```

*(A single-domain pack may also place `research.json` and `symbols.json` directly at the pack root.)*

---

## File Schemas

### `overlay.json` (optional)
```json
{
  "name": "my-mhw-findings",
  "version": "1.0.0",
  "build": "15.23",
  "description": "Personal runtime-verified findings"
}
```

### `domains/<domain>/symbols.json`
```json
{
  "domain": "combat",
  "functions": [
    {
      "addr": "0x140439380",
      "name": "uPlayer::updateStamina",
      "subsystem": "player_core",
      "role": "state_update",
      "summary_zh": "更新玩家耐力消耗与回复状态",
      "summary_en": "Updates player stamina drain and regeneration",
      "mod_hooks": ["Hook entry to scale stamina drain"],
      "field_hints": ["param_1+0x120"],
      "comments": [{"type": "VERIFIED", "text": "Confirmed via live debugger"}],
      "callsite_comments": [{"addr": "0x1404393c4", "text": "Drain multiplier read"}],
      "confidence": 1.0
    }
  ],
  "struct_fields": [
    {
      "owner_key": "uPlayer",
      "offset": "0x120",
      "semantic_name": "mStaminaCurrent",
      "inferred_type": "f32",
      "summary_zh": "当前耐力值（实机验证）"
    }
  ],
  "data_symbols": [
    {
      "addr": "0x1451c4480",
      "name": "sMhRender::Instance",
      "type": "pointer",
      "ns": "sMhRender"
    }
  ]
}
```

### `domains/<domain>/research.json`
Either a JSON array of card objects or `{"records": [...]}`:
```json
{
  "records": [
    {
      "id": "combat-stamina-01",
      "title": "Player Stamina Drain Pipeline",
      "status": "verified",
      "addresses": ["0x140439380"],
      "summary": "Verified in 15.23 live session."
    }
  ]
}
```

---

## Mounting & Load Order

Pass `--overlay` one or more times (or set `MHW_OVERLAYS` separated by `;` on Windows / `:` on Linux/macOS). **Later overlays override earlier ones** on the same address or `(owner_key, offset)`:

```json
{
  "mcpServers": {
    "mhw-15.23": {
      "command": "python",
      "args": [
        "/path/to/mhw-15.23-mcp/server/mcp_server.py",
        "--db", "/path/to/mhw-15.23-mcp/data/mhw.db",
        "--overlay", "/path/to/shared-community-pack",
        "--overlay", "/path/to/my-private-findings"
      ]
    }
  }
}
```
