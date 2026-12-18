#!/usr/bin/env python3
"""Generic read-only Overlay Pack loader for mhw-15.23-mcp.

Allows mounting one or more external finding directories (`--overlay <dir>` or `MHW_OVERLAYS`)
on top of the immutable base `mhw.db` and `semantic_ai.db` without mutating any SQLite file.

Overlay Pack directory layout (all components optional):
  <overlay_dir>/
    overlay.json                   # optional metadata: {"name", "version", "build", "description"}
    concepts.json                  # optional incremental concept dictionary merged into base
    research.json                  # optional top-level research cards
    symbols.json                   # optional top-level L3 function & struct_field overrides
    domains/<domain>/
      research.json                # domain research cards (hot-reloaded by file mtime)
      symbols.json                 # domain L3_VERIFIED functions & verified struct_fields
    local/
      decomp_cache.db              # optional local decompiled C cache for readable view
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

RE_HEX_ADDR = re.compile(r"\b0x(14[0-9a-fA-F]{7})\b", re.I)


def parse_hex_addr(val: Any) -> int | None:
    if isinstance(val, int):
        return val if val >= 0 else None
    s = str(val or "").strip()
    if not s:
        return None
    try:
        return int(s, 16) if s.lower().startswith("0x") else int(s, 10)
    except ValueError:
        return None


def parse_overlay_env(env_val: str | None = None) -> list[str]:
    raw = os.environ.get("MHW_OVERLAYS", "") if env_val is None else env_val
    if not raw.strip():
        return []
    out = []
    for part in raw.split(os.pathsep):
        p = part.strip()
        if p:
            out.append(p)
    return out


class OverlayRegistry:
    """Manages ordered Overlay Packs with mtime-based hot-reload for research cards."""

    def __init__(self, overlay_dirs: list[str | Path] | None = None):
        self.dirs: list[Path] = []
        seen: set[str] = set()
        for d in (overlay_dirs or []):
            p = Path(d).expanduser().resolve()
            key = str(p).lower()
            if p.is_dir() and key not in seen:
                seen.add(key)
                self.dirs.append(p)

        self.packs: list[dict[str, Any]] = []
        self.concepts: dict[str, list[str]] = {}
        self.functions: dict[int, dict[str, Any]] = {}        # addr -> L3 override dict
        self.struct_fields: dict[tuple[str, int], dict[str, Any]] = {}  # (owner_lower, offset) -> field override
        self.data_symbols: dict[int, dict[str, Any]] = {}     # addr -> verified global/data symbol dict
        self.decomp_db_path: Path | None = None

        # Hot-reload cache for research.json files: path -> (mtime_ns, records)
        self._research_cache: dict[Path, tuple[int, list[dict[str, Any]]]] = {}
        self._research_records: list[dict[str, Any]] = []

        if self.dirs:
            self.load_static()
            self._refresh_research()

    @property
    def enabled(self) -> bool:
        return bool(self.dirs)

    def _iter_pack_files(self, pack_dir: Path, filename: str) -> list[tuple[str, Path]]:
        out: list[tuple[str, Path]] = []
        top = pack_dir / filename
        if top.is_file():
            out.append(("", top))
        dom_root = pack_dir / "domains"
        if dom_root.is_dir():
            for sub in sorted(dom_root.iterdir(), key=lambda x: x.name.lower()):
                if sub.is_dir():
                    f = sub / filename
                    if f.is_file():
                        out.append((sub.name, f))
        return out

    def load_static(self) -> None:
        self.packs.clear()
        self.concepts.clear()
        self.functions.clear()
        self.struct_fields.clear()
        self.data_symbols.clear()
        self.decomp_db_path = None

        for pdir in self.dirs:
            meta: dict[str, Any] = {"name": pdir.name, "path": str(pdir), "version": "", "build": "15.23"}
            mf = pdir / "overlay.json"
            if mf.is_file():
                try:
                    loaded = json.loads(mf.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        meta.update(loaded)
                        meta["path"] = str(pdir)
                except Exception:
                    pass

            # 1. Incremental concepts.json
            cf = pdir / "concepts.json"
            c_added = 0
            if cf.is_file():
                try:
                    cdata = json.loads(cf.read_text(encoding="utf-8"))
                    if isinstance(cdata, dict):
                        for k, vals in cdata.items():
                            if not isinstance(vals, list):
                                continue
                            cur = self.concepts.setdefault(str(k), [])
                            cur_low = {v.lower() for v in cur}
                            for v in vals:
                                sv = str(v).strip()
                                if sv and sv.lower() not in cur_low:
                                    cur.append(sv)
                                    cur_low.add(sv.lower())
                                    c_added += 1
                except Exception:
                    pass

            # 2. Symbols / L3 overrides, verified struct_fields & data_symbols
            f_cnt = 0
            sf_cnt = 0
            ds_cnt = 0
            domains_loaded: list[str] = []
            for dom_name, sym_file in self._iter_pack_files(pdir, "symbols.json"):
                if dom_name and dom_name not in domains_loaded:
                    domains_loaded.append(dom_name)
                try:
                    data = json.loads(sym_file.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                for fn in data.get("functions") or []:
                    if not isinstance(fn, dict):
                        continue
                    addr = parse_hex_addr(fn.get("addr"))
                    if addr is None:
                        continue
                    rec = dict(fn)
                    rec["addr_int"] = addr
                    rec["hex"] = f"0x{addr:x}"
                    rec.setdefault("domain", dom_name or meta["name"])
                    rec.setdefault("overlay", meta["name"])
                    rec.setdefault("evidence_tier", "L3_VERIFIED")
                    rec.setdefault("review_status", "verified_l3")
                    rec.setdefault("confidence", 0.99)
                    self.functions[addr] = rec
                    f_cnt += 1

                for sf in data.get("struct_fields") or []:
                    if not isinstance(sf, dict):
                        continue
                    owner = str(sf.get("owner_key") or sf.get("owner") or "").strip()
                    off = parse_hex_addr(sf.get("offset"))
                    if not owner or off is None:
                        continue
                    srec = dict(sf)
                    srec["owner_key"] = owner
                    srec["offset"] = off
                    srec.setdefault("evidence_tier", "L3_VERIFIED")
                    srec.setdefault("confidence", 0.99)
                    srec.setdefault("overlay", meta["name"])
                    self.struct_fields[(owner.lower(), off)] = srec
                    sf_cnt += 1

                for ds in data.get("data_symbols") or []:
                    if not isinstance(ds, dict):
                        continue
                    addr = parse_hex_addr(ds.get("addr"))
                    nm = str(ds.get("name") or "").strip()
                    if addr is None or not nm:
                        continue
                    drec = {
                        "addr_int": addr,
                        "address": f"0x{addr:x}",
                        "name": nm,
                        "type": str(ds.get("type") or ""),
                        "namespace": str(ds.get("ns") or ds.get("namespace") or (nm.split("::")[0] if "::" in nm else "Global")),
                        "domain": dom_name or meta["name"],
                        "overlay": meta["name"],
                        "evidence_tier": str(ds.get("evidence_tier") or "L3_VERIFIED"),
                    }
                    self.data_symbols[addr] = drec
                    ds_cnt += 1

            # 3. Optional local/decomp_cache.db (later overlay wins)
            local_dec = pdir / "local" / "decomp_cache.db"
            if local_dec.is_file():
                self.decomp_db_path = local_dec

            meta["domains"] = domains_loaded
            meta["l3_functions"] = f_cnt
            meta["struct_fields"] = sf_cnt
            meta["data_symbols"] = ds_cnt
            meta["concepts_terms"] = c_added
            self.packs.append(meta)

    def merge_concepts(self, base_concepts: dict[str, list[str]]) -> dict[str, list[str]]:
        if not self.concepts:
            return base_concepts
        merged: dict[str, list[str]] = {k: list(v) for k, v in base_concepts.items()}
        for k, vals in self.concepts.items():
            cur = merged.setdefault(k, [])
            cur_low = {v.lower() for v in cur}
            for v in vals:
                if v.lower() not in cur_low:
                    cur.append(v)
                    cur_low.add(v.lower())
        return merged

    def _refresh_research(self) -> list[dict[str, Any]]:
        if not self.dirs:
            return []
        current_files: list[tuple[str, str, Path]] = []
        for pdir in self.dirs:
            pack_name = pdir.name
            for dom_name, rf in self._iter_pack_files(pdir, "research.json"):
                current_files.append((pack_name, dom_name, rf))

        changed = len(current_files) != len(self._research_cache)
        live_paths: set[Path] = set()
        for pack_name, dom_name, rf in current_files:
            live_paths.add(rf)
            try:
                mtime = rf.stat().st_mtime_ns
            except OSError:
                continue
            cached = self._research_cache.get(rf)
            if cached is not None and cached[0] == mtime:
                continue
            changed = True
            recs: list[dict[str, Any]] = []
            try:
                raw = json.loads(rf.read_text(encoding="utf-8"))
                entries = (
                    raw
                    if isinstance(raw, list)
                    else (raw.get("records") or raw.get("notes") or raw.get("entries") or raw.get("cards") or [])
                )
                if isinstance(entries, list):
                    for item in entries:
                        if not isinstance(item, dict):
                            continue
                        rec = dict(item)
                        rec.setdefault("_overlay", pack_name)
                        if dom_name:
                            rec.setdefault("_domain", dom_name)
                        blob = json.dumps(rec, ensure_ascii=False)
                        rec["_blob_low"] = blob.lower()
                        rec["_addrs"] = {int(m.group(1), 16) for m in RE_HEX_ADDR.finditer(blob)}
                        recs.append(rec)
            except Exception:
                recs = []
            self._research_cache[rf] = (mtime, recs)

        for old_p in list(self._research_cache.keys()):
            if old_p not in live_paths:
                del self._research_cache[old_p]
                changed = True

        if changed:
            merged: list[dict[str, Any]] = []
            for _, _, rf in current_files:
                cached = self._research_cache.get(rf)
                if cached:
                    merged.extend(cached[1])
            self._research_records = merged
        return self._research_records

    def has_research(self) -> bool:
        return bool(self._refresh_research())

    @staticmethod
    def _clean_record(rec: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in rec.items() if not k.startswith("_")}

    def research_for_address(self, address: str | int, limit: int = 10) -> list[dict[str, Any]]:
        addr = parse_hex_addr(address)
        if addr is None:
            return []
        recs = self._refresh_research()
        out = [self._clean_record(r) for r in recs if addr in r.get("_addrs", ())]
        return out[:limit]

    def search_research(
        self,
        query: str,
        limit: int = 10,
        regex: bool = False,
        literal: bool = False,
    ) -> list[dict[str, Any]]:
        q = (query or "").strip()
        if not q:
            return []
        recs = self._refresh_research()
        if not recs:
            return []

        # Direct hex VA query shortcut
        m_va = RE_HEX_ADDR.fullmatch(q)
        if m_va:
            return self.research_for_address(int(m_va.group(1), 16), limit=limit)

        scored: list[tuple[float, dict[str, Any]]] = []
        if regex:
            try:
                rx = re.compile(q, re.IGNORECASE)
            except re.error:
                return []
            for r in recs:
                if rx.search(r["_blob_low"]):
                    scored.append((10.0, r))
        elif literal:
            ql = q.lower()
            for r in recs:
                if ql in r["_blob_low"]:
                    title = str(r.get("title") or r.get("topic") or "").lower()
                    scored.append((20.0 if ql in title else 10.0, r))
        else:
            toks = [t.lower() for t in re.split(r"[\s,，、/|:;()（）\[\]【】]+", q) if len(t) >= 2]
            if not toks:
                toks = [q.lower()]
            for r in recs:
                blob = r["_blob_low"]
                title = str(r.get("title") or r.get("topic") or "").lower()
                s = 0.0
                hits = 0
                for t in toks:
                    if t in title:
                        s += 6.0
                        hits += 1
                    elif t in blob:
                        s += 2.0
                        hits += 1
                if hits:
                    scored.append((s + hits * 1.5, r))

        scored.sort(key=lambda x: -x[0])
        return [self._clean_record(r) for _, r in scored[:limit]]

    def search_data_symbols(self, pattern: str, limit: int = 20, regex: bool = False) -> list[dict[str, Any]]:
        pat = (pattern or "").strip()
        if not pat or not self.data_symbols:
            return []
        out = []
        if regex:
            try:
                rx = re.compile(pat, re.IGNORECASE)
            except re.error:
                return []
            for d in self.data_symbols.values():
                if rx.search(d["name"]):
                    out.append(d)
                    if len(out) >= limit:
                        break
        else:
            pl = pat.lower()
            for d in self.data_symbols.values():
                if pl in d["name"].lower():
                    out.append(d)
                    if len(out) >= limit:
                        break
        return out

    def summary(self) -> dict[str, Any]:
        recs = self._refresh_research()
        return {
            "packs": self.packs,
            "total_l3_functions": len(self.functions),
            "total_struct_fields": len(self.struct_fields),
            "total_data_symbols": len(self.data_symbols),
            "total_research_cards": len(recs),
            "decomp_cache_overlay": str(self.decomp_db_path) if self.decomp_db_path else None,
        }
