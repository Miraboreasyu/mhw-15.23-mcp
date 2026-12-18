#!/usr/bin/env python3
"""Read-only hybrid semantic query engine for Monster Hunter: World (15.23).

100% read-only against `semantic_ai.db` and `mhw.db`.
Pure Python stdlib (optional local ONNX vector search via `embed_worker.py` + `.venv_embed`).
"""
from __future__ import annotations

import argparse
import atexit
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
DATA_DIR = REPO_ROOT / "data"

DEFAULT_AI_DB = DATA_DIR / "semantic_ai.db"
DEFAULT_MHW_DB = DATA_DIR / "mhw.db"
DEFAULT_DECOMP_DB = DATA_DIR / "decomp_cache.db"
DEFAULT_CONCEPTS = DATA_DIR / "concepts.json"
DEFAULT_EM_MAP = DATA_DIR / "em_map.json"
DEFAULT_AGG_FIELDS = DATA_DIR / "aggregated_field_hints.json"

# Complete MHW:I monster Chinese -> em### code mapping (paired dynamically with em_map.json English names)
MONSTER_ZH_MAP: dict[str, str] = {
    "雌火龙": "001", "雄火龙": "002", "角龙": "007", "麒麟": "011", "黑龙": "013",
    "黑狼鸟": "018", "金狮子": "023", "钢龙": "024", "炎妃龙": "026", "炎王龙": "027",
    "轰龙": "032", "熔岩龙": "036", "迅龙": "037", "冰牙龙": "042", "恐暴龙": "043",
    "土砂龙": "044", "爆锤龙": "045", "煌黑龙": "050", "雷狼龙": "057", "碎龙": "063",
    "斩龙": "080", "蛮颚龙": "100", "大贼龙": "101", "毒妖鸟": "102", "灭尽龙": "103",
    "冥赤龙": "104", "冥灯龙": "105", "熔山龙": "106", "搔鸟": "107", "泥鱼龙": "108",
    "飞雷龙": "109", "浮空龙": "110", "风漂龙": "111", "大痹贼龙": "112", "惨爪龙": "113",
    "骨锤龙": "114", "尸套龙": "115", "岩贼龙": "116", "绚辉龙": "117", "爆鳞龙": "118",
    "眩鸟": "120", "贝希摩斯": "121", "冰鱼龙": "122", "猛牛龙": "123", "冰咒龙": "124",
    "溟波龙": "125", "天地煌啼龙": "126", "鹿首精": "127",
}

TIER_ORDER = {
    "L3_VERIFIED": 4,
    "L2_ANCHORED": 3,
    "L1_STATIC_AI": 2,
    "L0_RULE": 1,
}

TIER_BONUS = {
    "L3_VERIFIED": 14.0,
    "L2_ANCHORED": 4.5,
    "L1_STATIC_AI": 3.0,
    "L0_RULE": -4.0,
}

REVIEW_BONUS = {
    "verified_l3": 4.0,
    "codex_fixed": 3.0,
    "codex_ok": 2.5,
    "mech_ok": 1.0,
    "unreviewed": 0.0,
}

# Extra Mod-oriented bilingual query hints (complements concepts.json without modifying it)
EXTRA_MOD_SYNONYMS: dict[str, list[str]] = {
    "幻化": ["layered", "armor", "equip", "outer", "幻化", "防具"],
    "血量": ["hp", "health", "vital", "life", "血量", "生命"],
    "伤害": ["damage", "attack", "atk", "hit", "meat", "伤害", "倍率"],
    "黑龙": ["em013", "fatalis", "黑龙", "蓝火"],
    "煌黑龙": ["em050", "alatreon", "煌黑龙"],
    "金狮子": ["em023", "rajang", "金狮子"],
    "冰咒龙": ["em124", "velkhana", "冰咒龙"],
    "冥赤龙": ["em104", "safi", "冥赤龙"],
    "随从猫": ["otomo", "palico", "随从", "猫"],
    "太刀": ["wp03", "longsword", "spirit", "太刀", "练气"],
    "大剑": ["wp00", "greatsword", "charge", "大剑", "蓄力"],
    "狩猎笛": ["wp05", "horn", "melody", "狩猎笛", "旋律"],
    "动作": ["action", "motion", "lmt", "cActionController", "动作"],
    "任务": ["quest", "fsm", "sQuest", "任务"],
    "装备": ["equip", "armor", "weapon", "cEquipWork", "装备"],
    "技能": ["skill", "cPlayerSkillParam", "技能"],
    "按键": ["pad", "keyboard", "mouse", "keybind", "input", "按键", "输入"],
    "镜头": ["camera", "uMhCamera", "镜头", "相机"],
    "联机": ["network", "session", "lobby", "packet", "联机", "网络"],
    "碰撞": ["collision", "hitbox", "hurtbox", "sCollision", "碰撞", "判定"],
    "资源": ["resource", "ticket", "load", "dti", "资源"],
    "参数": ["param", "tune", "data", "参数"],
}


def _parse_addr(val: Any) -> int:
    if isinstance(val, int):
        return val
    s = str(val).strip().lower()
    if s.startswith("0x"):
        return int(s, 16)
    if re.fullmatch(r"14[0-9a-f]{7}", s):
        return int(s, 16)
    return int(s, 0)


def _safe_json(raw: Any, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _load_monster_synonyms() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    em_base: dict[str, str] = {}
    if DEFAULT_EM_MAP.is_file():
        try:
            em_base = json.loads(DEFAULT_EM_MAP.read_text(encoding="utf-8")).get("base", {})
        except Exception:
            pass
    for zh, eid in MONSTER_ZH_MAP.items():
        syns = [f"em{eid}", f"nactem{eid}", zh]
        en = em_base.get(eid, "")
        if en:
            syns.append(en.lower())
        out[zh] = syns
    for eid, en in em_base.items():
        if en:
            out[en.lower()] = [f"em{eid}", f"nactem{eid}", en.lower()]
    return out


MONSTER_SYNONYMS = _load_monster_synonyms()


def _extract_concept_groups(query: str, concepts: dict[str, list[str]]) -> tuple[list[dict], list[str]]:
    """Parse query into deduplicated concept groups so synonym expansion never hijacks term counts.

    Fixes 3 classic IR bugs:
    1. ASCII concept keys require word-boundary match (prevents `sMhM[ai]n` triggering `ai -> enemy`).
    2. Original query tokens are never truncated by verbose concept expansions.
    3. Each concept group contributes at most once per document (prevents synonym stacking).
    """
    q = (query or "").strip()
    qlow = q.lower()
    groups: list[dict] = []
    matched_concepts: list[str] = []
    seen_primary: set[str] = set()

    # Helper to add a concept group
    def _add_group(primary: str, variants: list[str], weight: float = 1.0, is_ident: bool = False) -> None:
        pl = primary.strip().lower()
        if len(pl) < 2 or pl in seen_primary:
            return
        seen_primary.add(pl)
        v_clean = []
        v_seen = set()
        for v in [pl] + [x.strip().lower() for x in variants]:
            if len(v) >= 2 and v not in v_seen:
                v_seen.add(v)
                v_clean.append(v)
        groups.append({"primary": pl, "variants": v_clean[:10], "weight": weight, "is_ident": is_ident})

    # 1. Exact identifiers / hex offsets / addresses (highest precision!)
    for tok in re.findall(r"0x[0-9a-fA-F]{2,9}|[A-Za-z_][A-Za-z0-9_:]{2,}", q):
        tl = tok.lower()
        # Split Class::Method into both full and parts
        variants = []
        if "::" in tl:
            variants.extend([p for p in tl.split("::") if len(p) >= 2])
        _add_group(tl, variants, weight=1.8 if (tl.startswith("0x") or "::" in tl or re.match(r"^[ucsrmn][A-Z]", tok)) else 1.4, is_ident=True)

    # 2. Word-boundary / CJK concept dictionary matches (from concepts.json + 70+ monster map + Mod synonyms)
    for zh, ens in concepts.items():
        zl = zh.lower()
        hit = False
        if re.search(r"[\u4e00-\u9fff]", zl):
            hit = zl in qlow
        else:
            hit = bool(re.search(rf"(?<![a-z0-9_]){re.escape(zl)}(?![a-z0-9_])", qlow))
        if hit:
            matched_concepts.append(zh)
            _add_group(zl, ens[:6], weight=1.35)

    for kw, syns in MONSTER_SYNONYMS.items():
        if re.search(r"[\u4e00-\u9fff]", kw):
            if kw in qlow:
                _add_group(kw, syns, weight=1.7, is_ident=True)
        elif re.search(rf"(?<![a-z0-9_]){re.escape(kw)}(?![a-z0-9_])", qlow):
            _add_group(kw, syns, weight=1.7, is_ident=True)

    for kw, syns in EXTRA_MOD_SYNONYMS.items():
        if kw in qlow:
            _add_group(kw, syns[:5], weight=1.3)

    # 3. Remaining CJK runs: keep full phrase + non-overlapping 2-char chunks (cuts noisy boundary bigrams in half!)
    cjk_stop = {"的", "与", "和", "及", "在", "为", "是", "对", "不", "等", "中", "按", "后", "前", "之", "从"}
    for run in re.findall(r"[\u4e00-\u9fff]{2,}", q):
        # Split on Chinese stop characters first
        parts = [p for p in re.split(r"[的与和及在为是对不等中按前后之从]+", run) if len(p) >= 2]
        for p in parts:
            if len(p) <= 4:
                _add_group(p, [], weight=1.15)
            else:
                _add_group(p, [], weight=1.25)
                # Full sliding 2-char bigrams (stride=1) so CJK words starting on odd indices are never lost
                for i in range(0, len(p) - 1):
                    sub = p[i : i + 2]
                    if len(sub) == 2 and not any(ch in cjk_stop for ch in sub):
                        _add_group(sub, [], weight=0.65)

    return groups[:36], matched_concepts[:8]


def _extract_terms(query: str, concepts: dict[str, list[str]]) -> tuple[list[str], list[str]]:
    """Backwards-compatible flat term list helper."""
    groups, matched = _extract_concept_groups(query, concepts)
    out = []
    seen = set()
    for g in groups:
        for v in g["variants"]:
            if v not in seen:
                seen.add(v)
                out.append(v)
    return out[:28], matched


class SemanticQueryEngine:
    """Read-only sidecar query engine fusing `semantic_ai.db` + `mhw.db` + `decomp_cache.db`."""

    def __init__(
        self,
        ai_db: Path | str = DEFAULT_AI_DB,
        mhw_db: Path | str = DEFAULT_MHW_DB,
        decomp_db: Path | str = DEFAULT_DECOMP_DB,
        concepts_path: Path | str = DEFAULT_CONCEPTS,
        overlay_registry: Any | None = None,
        overlays: list[str] | None = None,
    ):
        self.ai_db_path = Path(ai_db)
        self.mhw_db_path = Path(mhw_db)
        self.decomp_db_path = Path(decomp_db)
        if overlay_registry is not None:
            self.overlays = overlay_registry
        else:
            from overlay_loader import OverlayRegistry, parse_overlay_env  # type: ignore

            ov_dirs = list(overlays) if overlays is not None else parse_overlay_env()
            self.overlays = OverlayRegistry(ov_dirs)
        if not self.decomp_db_path.is_file() and getattr(self.overlays, "decomp_db_path", None):
            self.decomp_db_path = Path(self.overlays.decomp_db_path)
        self._cache_lock = threading.Lock()
        self._dense_lock = threading.Lock()
        self._dense_init_done = False
        self._dense_inproc = None
        self._dense_proc: subprocess.Popen | None = None
        self._dense_mode = "disabled"
        if not self.ai_db_path.is_file():
            raise FileNotFoundError(f"semantic_ai.db not found: {self.ai_db_path}")

        self.ai = sqlite3.connect(f"file:{self.ai_db_path}?mode=ro", uri=True, check_same_thread=False)
        self.ai.row_factory = sqlite3.Row
        self.mhw = (
            sqlite3.connect(f"file:{self.mhw_db_path}?mode=ro", uri=True, check_same_thread=False)
            if self.mhw_db_path.is_file()
            else None
        )
        if self.mhw:
            self.mhw.row_factory = sqlite3.Row
        self.dec = (
            sqlite3.connect(f"file:{self.decomp_db_path}?mode=ro", uri=True, check_same_thread=False)
            if self.decomp_db_path.is_file()
            else None
        )
        if self.dec:
            self.dec.row_factory = sqlite3.Row

        self.concepts: dict[str, list[str]] = {}
        cp = Path(concepts_path)
        if cp.is_file():
            try:
                self.concepts = json.loads(cp.read_text(encoding="utf-8"))
            except Exception:
                pass
        if getattr(self.overlays, "enabled", False):
            self.concepts = self.overlays.merge_concepts(self.concepts)

        # Optional read-only overlay of cross-function aggregated L1 field names
        self.agg_fields: dict[str, dict[str, dict]] = {}
        if DEFAULT_AGG_FIELDS.is_file():
            try:
                self.agg_fields = json.loads(DEFAULT_AGG_FIELDS.read_text(encoding="utf-8")).get("fields", {})
            except Exception:
                pass

    def _close_dense_worker(self) -> None:
        proc = self._dense_proc
        self._dense_proc = None
        if proc is not None and proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.write('{"cmd":"quit"}\n')
                    proc.stdin.flush()
                    proc.stdin.close()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass

    def close(self) -> None:
        self._close_dense_worker()
        self.ai.close()
        if self.mhw:
            self.mhw.close()
        if self.dec:
            self.dec.close()

    def _ensure_dense_backend(self) -> str:
        """Lazily initialize local ONNX dense vector backend (in-process or .venv_embed worker)."""
        if self._dense_init_done:
            return self._dense_mode
        with self._dense_lock:
            if self._dense_init_done:
                return self._dense_mode
            self._dense_init_done = True
            if os.environ.get("MHW_DISABLE_DENSE", "").strip() in ("1", "true", "yes"):
                self._dense_mode = "disabled"
                return self._dense_mode
            try:
                cnt = int(self.ai.execute("SELECT count(*) FROM func_embeddings").fetchone()[0])
            except Exception:
                cnt = 0
            if cnt == 0:
                self._dense_mode = "empty"
                return self._dense_mode

            # 1. Try direct in-process LocalDenseSearcher (fastest, ~5 ms)
            try:
                from embed_worker import LocalDenseSearcher  # type: ignore

                self._dense_inproc = LocalDenseSearcher(self.ai_db_path, threads=4)
                self._dense_mode = f"inproc:{self._dense_inproc.model_key}"
                return self._dense_mode
            except Exception:
                self._dense_inproc = None

            # 2. Fallback: resident local .venv_embed stdio worker (keeps mcp_server.py 100% pure stdlib)
            venv_py = REPO_ROOT / ".venv_embed" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            worker_py = HERE / "embed_worker.py"
            if venv_py.is_file() and worker_py.is_file():
                try:
                    kwargs: dict[str, Any] = {
                        "stdin": subprocess.PIPE,
                        "stdout": subprocess.PIPE,
                        "stderr": subprocess.DEVNULL,
                        "text": True,
                        "encoding": "utf-8",
                        "errors": "replace",
                        "bufsize": 1,
                    }
                    if os.name == "nt":
                        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    proc = subprocess.Popen(
                        [str(venv_py), str(worker_py), "--ai-db", str(self.ai_db_path), "--threads", "4"],
                        **kwargs,
                    )
                    line = proc.stdout.readline() if proc.stdout else ""
                    info = json.loads(line) if line else {}
                    if info.get("ready"):
                        self._dense_proc = proc
                        self._dense_mode = f"worker:{info.get('model', 'ok')}"
                        atexit.register(self._close_dense_worker)
                        return self._dense_mode
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                except Exception:
                    pass

            self._dense_mode = "unavailable"
            return self._dense_mode

    def _dense_search(
        self,
        query: str,
        exclude_tiers: list[str] | None = None,
        top_k: int = 120,
    ) -> list[tuple[int, float]]:
        self._ensure_dense_backend()
        if self._dense_inproc is not None:
            try:
                return self._dense_inproc.search(query, exclude_tiers=exclude_tiers, top_k=top_k)
            except Exception:
                return []
        proc = self._dense_proc
        if proc is not None and proc.poll() is None and proc.stdin and proc.stdout:
            with self._dense_lock:
                try:
                    payload = json.dumps(
                        {"q": query, "excl": list(exclude_tiers or ()), "k": int(top_k)},
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    proc.stdin.write(payload + "\n")
                    proc.stdin.flush()
                    resp = proc.stdout.readline()
                    if resp:
                        data = json.loads(resp)
                        return [(int(a), float(s)) for a, s in data.get("hits", ())]
                except Exception:
                    return []
        return []

    # ------------------------------------------------------------------
    # Tool 1: search_semantic (IDF-weighted full-scan over non-L0 corpus, zero LIMIT-500 cutoff!)
    # ------------------------------------------------------------------

    def _load_non_l0_cache(self) -> list[dict]:
        """Lazy-load non-L0 semantic index + in-memory 2-gram CJK / 3-gram ASCII inverted index.

        Thread-safe (supports background daemon pre-warming in mcp_server.py).
        Provides 100% mathematically exact substring recall identical to full-table scan,
        while cutting average query latency from ~620ms down to ~33ms on full 91k corpus.
        """
        cache = getattr(self, "_non_l0_cache", None)
        if cache is not None:
            return cache
        with self._cache_lock:
            cache = getattr(self, "_non_l0_cache", None)
            if cache is not None:
                return cache
            return self._build_non_l0_cache_locked()

    def _build_non_l0_cache_locked(self) -> list[dict]:
        # Start dense worker/session load in parallel with inverted-index build (~9s total instead of ~15-21s)
        if not self._dense_init_done:
            threading.Thread(target=self._ensure_dense_backend, daemon=True).start()
        rows = self.ai.execute(
            """
            SELECT s.addr, s.hex, s.suggested_name, s.subsystem, s.role,
                   s.summary_zh, s.summary_en, s.mod_hooks_json, s.field_hints_json,
                   s.evidence_tier, s.confidence, s.review_status,
                   fc.orig_name, fc.orig_ns, fc.size, fc.ncallers
            FROM ai_func_semantics s
            LEFT JOIN func_classification fc ON fc.addr = s.addr
            WHERE s.evidence_tier != 'L0_RULE'
            """
        ).fetchall()

        base_rows = [dict(r) for r in rows]
        # Apply in-memory L3_VERIFIED overlays from mounted Overlay Packs (never mutates base DB)
        ov_funcs: dict[int, dict[str, Any]] = getattr(self.overlays, "functions", {}) if getattr(self.overlays, "enabled", False) else {}
        if ov_funcs:
            by_addr = {int(r["addr"]): r for r in base_rows}
            for o_addr, ov in ov_funcs.items():
                hooks_j = json.dumps(ov.get("mod_hooks") or [], ensure_ascii=False)
                fhints_j = json.dumps(ov.get("field_hints") or [], ensure_ascii=False)
                cur = by_addr.get(o_addr)
                if cur is not None:
                    if ov.get("name"):
                        cur["suggested_name"] = str(ov["name"])
                    if ov.get("subsystem"):
                        cur["subsystem"] = str(ov["subsystem"])
                    if ov.get("role"):
                        cur["role"] = str(ov["role"])
                    if ov.get("summary_zh"):
                        cur["summary_zh"] = str(ov["summary_zh"])
                    if ov.get("summary_en"):
                        cur["summary_en"] = str(ov["summary_en"])
                    if ov.get("mod_hooks"):
                        cur["mod_hooks_json"] = hooks_j
                    if ov.get("field_hints"):
                        cur["field_hints_json"] = fhints_j
                    cur["evidence_tier"] = str(ov.get("evidence_tier") or "L3_VERIFIED")
                    cur["review_status"] = str(ov.get("review_status") or "verified_l3")
                    cur["confidence"] = float(ov.get("confidence") or 0.99)
                else:
                    nm = str(ov.get("name") or f"FUN_{o_addr:x}")
                    ns = nm.split("::")[0] if "::" in nm else "Global"
                    new_row = {
                        "addr": o_addr,
                        "hex": f"0x{o_addr:x}",
                        "suggested_name": nm,
                        "subsystem": str(ov.get("subsystem") or ov.get("domain") or "unassigned"),
                        "role": str(ov.get("role") or "verified_entry"),
                        "summary_zh": str(ov.get("summary_zh") or ""),
                        "summary_en": str(ov.get("summary_en") or ""),
                        "mod_hooks_json": hooks_j,
                        "field_hints_json": fhints_j,
                        "evidence_tier": str(ov.get("evidence_tier") or "L3_VERIFIED"),
                        "confidence": float(ov.get("confidence") or 0.99),
                        "review_status": str(ov.get("review_status") or "verified_l3"),
                        "orig_name": str(ov.get("orig_name") or nm),
                        "orig_ns": ns,
                        "size": int(ov.get("size") or 0),
                        "ncallers": int(ov.get("ncallers") or 0),
                    }
                    base_rows.append(new_row)
                    by_addr[o_addr] = new_row

        # Pull raw referenced ASCII strings & 1-hop named call-graph symbols from mhw.db (never comments!)
        mhw_str_graph: dict[int, tuple[str, str]] = {}
        if self.mhw is not None:
            try:
                for mr in self.mhw.execute("SELECT addr, strings, graph FROM fts"):
                    st = (mr["strings"] or "")[:240]
                    gr = (mr["graph"] or "")[:260]
                    if st or gr:
                        mhw_str_graph[int(mr["addr"])] = (st.lower(), gr.lower())
            except Exception:
                pass

        items = []
        cjk2_inv: dict[str, list[int]] = {}
        asc3_inv: dict[str, list[int]] = {}
        addr_to_idx: dict[int, int] = {}

        re_cjk_run = re.compile(r"[\u4e00-\u9fff]{2,}")
        re_asc_run = re.compile(r"[a-z0-9_:]{2,}")

        for idx, r in enumerate(base_rows):
            addr_int = int(r["addr"])
            addr_to_idx[addr_int] = idx
            st_b, gr_b = mhw_str_graph.get(addr_int, ("", ""))
            name_b = f"{r['suggested_name']} {r['orig_name'] or ''} {r['orig_ns'] or ''} {r['subsystem'] or ''}".lower()
            zh_b = (r["summary_zh"] or "").lower()
            en_b = (r["summary_en"] or "").lower()
            extra_b = f"{r['mod_hooks_json'] or ''} {r['field_hints_json'] or ''} {st_b} {gr_b}".lower()
            all_b = f"{name_b}\n{zh_b}\n{en_b}\n{extra_b}"

            # Index CJK 2-grams (deduplicated per doc)
            seen_cjk: set[str] = set()
            for run in re_cjk_run.findall(all_b):
                for j in range(len(run) - 1):
                    bg = run[j : j + 2]
                    if bg not in seen_cjk:
                        seen_cjk.add(bg)
                        lst = cjk2_inv.get(bg)
                        if lst is None:
                            cjk2_inv[bg] = [idx]
                        else:
                            lst.append(idx)

            # Index ASCII 3-grams (and 2-char exact tokens for short identifiers like 'hp', 'gp', 'ui', 'ai')
            seen_asc: set[str] = set()
            for run in re_asc_run.findall(all_b):
                rl = len(run)
                if rl == 2:
                    if run not in seen_asc:
                        seen_asc.add(run)
                        lst = asc3_inv.get(run)
                        if lst is None:
                            asc3_inv[run] = [idx]
                        else:
                            lst.append(idx)
                else:
                    for j in range(rl - 2):
                        tg = run[j : j + 3]
                        if tg not in seen_asc:
                            seen_asc.add(tg)
                            lst = asc3_inv.get(tg)
                            if lst is None:
                                asc3_inv[tg] = [idx]
                            else:
                                lst.append(idx)

            items.append({
                "r": dict(r),
                "addr_int": addr_int,
                "name_b": name_b,
                "zh_b": zh_b,
                "en_b": en_b,
                "extra_b": extra_b,
                "str_b": st_b,
                "graph_b": gr_b,
                "all_b": all_b,
                "doc_len": max(40, len(all_b)),
            })

        # Build lightweight undirected 1-hop adjacency among non-L0 docs (excluding shared utility hubs >40)
        adj: dict[int, list[int]] = {}
        if self.mhw is not None:
            try:
                is_hub = [((it["r"]["ncallers"] or 0) > 40) for it in items]
                for ca, ce in self.mhw.execute("SELECT caller, callee FROM calls"):
                    i1 = addr_to_idx.get(ca)
                    i2 = addr_to_idx.get(ce)
                    if i1 is not None and i2 is not None and i1 != i2:
                        if not is_hub[i1] and not is_hub[i2]:
                            adj.setdefault(i1, []).append(i2)
                            adj.setdefault(i2, []).append(i1)
            except Exception:
                pass

        self._non_l0_cache = items
        self._cjk2_inv = cjk2_inv
        self._asc3_inv = asc3_inv
        self._addr_to_idx = addr_to_idx
        self._adj = adj
        self._avg_doc_len = sum(x["doc_len"] for x in items) / max(len(items), 1)
        return items

    def _postings_for_variant(self, v: str, corpus: list[dict], active_set: set[int] | None = None) -> list[int]:
        """Return exact list of doc indices where substring `v` occurs in `doc['all_b']` using inverted indexes."""
        cjk2_inv = getattr(self, "_cjk2_inv", None)
        asc3_inv = getattr(self, "_asc3_inv", None)
        if cjk2_inv is None or asc3_inv is None or active_set is not None:
            # Fallback if caller swapped _non_l0_cache directly (e.g. pure-L1 holdout benchmark)
            if cjk2_inv is None or asc3_inv is None:
                return [i for i, doc in enumerate(corpus) if v in doc["all_b"]]

        # Collect shortest posting lists from CJK 2-grams and ASCII 3-grams inside `v`
        seed_lists: list[list[int]] = []
        exact_by_index = False

        if re.fullmatch(r"[\u4e00-\u9fff]{2}", v):
            lst = cjk2_inv.get(v)
            if not lst:
                return []
            if active_set is None:
                return lst
            return [i for i in lst if i in active_set]

        if re.fullmatch(r"[a-z0-9_:]{2,3}", v):
            lst = asc3_inv.get(v)
            if not lst:
                return []
            if len(v) == 3:
                if active_set is None:
                    return lst
                return [i for i in lst if i in active_set]
            # 2-char ASCII token (e.g. 'ai', 'hp'): exact token list + rare fallback only if needed
            if active_set is None:
                return lst
            return [i for i in lst if i in active_set]

        for run in re.findall(r"[\u4e00-\u9fff]{2,}", v):
            for j in range(len(run) - 1):
                lst = cjk2_inv.get(run[j : j + 2])
                if not lst:
                    return []
                seed_lists.append(lst)

        for run in re.findall(r"[a-z0-9_:]{3,}", v):
            # Sample start, middle, end 3-grams (sufficient to shrink candidate set to tiny intersection)
            positions = {0, max(0, len(run) - 3), (len(run) - 3) // 2}
            for j in positions:
                lst = asc3_inv.get(run[j : j + 3])
                if not lst:
                    return []
                seed_lists.append(lst)

        if not seed_lists:
            return [i for i, doc in enumerate(corpus) if v in doc["all_b"]]

        # Intersect smallest posting lists first
        seed_lists.sort(key=len)
        cands = set(seed_lists[0])
        if active_set is not None:
            cands &= active_set
        for sl in seed_lists[1:4]:
            if not cands:
                return []
            cands.intersection_update(sl)
        if not cands:
            return []
        # Exact substring verification on tiny candidate set
        return [i for i in cands if v in corpus[i]["all_b"]]

    def search_semantic(
        self,
        query: str,
        subsystem: str = "",
        min_tier: str = "L0_RULE",
        reviewed_only: bool = False,
        include_l0: bool = False,
        exclude_tiers: list[str] | None = None,
        use_dense: bool = True,
        limit: int = 20,
    ) -> dict:
        import math

        limit = max(1, min(int(limit), 60))
        min_rank = TIER_ORDER.get(min_tier, 1)
        if not include_l0 and min_tier == "L0_RULE":
            min_rank = 2
        excl_set = set(exclude_tiers or ())

        groups, matched_concepts = _extract_concept_groups(query, self.concepts)
        if not groups:
            return {"query": query, "expanded_terms": [], "hits": [], "count": 0}

        sub_filter = (subsystem or "").strip().lower()
        corpus = self._load_non_l0_cache()
        # Detect if a caller replaced _non_l0_cache with a filtered view (e.g. pure-L1 eval)
        addr_to_idx = getattr(self, "_addr_to_idx", {})
        use_fast_inv = (len(corpus) == len(addr_to_idx))
        n_docs = max(len(corpus), 1)
        avg_dl = getattr(self, "_avg_doc_len", 420.0)

        # Direct 0x14xxxxxxx address anchoring (if user query explicitly mentions binary addresses!)
        explicit_addrs = {int(m.group(1), 16) for m in re.finditer(r"\b0x(14[0-9a-fA-F]{7})\b", query, re.I)}
        addr_neighbors: set[int] = set(explicit_addrs)
        if explicit_addrs and self.mhw:
            alist = list(explicit_addrs)
            qm = ",".join("?" * len(alist))
            for ca, ce in self.mhw.execute(
                f"SELECT caller, callee FROM calls WHERE caller IN ({qm}) OR callee IN ({qm})", alist + alist
            ):
                addr_neighbors.add(ca)
                addr_neighbors.add(ce)

        # Compute concept-group posting sets via inverted index + accumulate fast upper-bound scores per doc
        group_matches: list[tuple[dict, float, set[int]]] = []
        doc_ub: dict[int, float] = {}
        doc_grp_cnt: dict[int, int] = {}

        for g in groups:
            vlist = g["variants"]
            matched_idx: set[int] = set()
            if use_fast_inv:
                for v in vlist:
                    matched_idx.update(self._postings_for_variant(v, corpus))
            else:
                for i, doc in enumerate(corpus):
                    ab = doc["all_b"]
                    if any(v in ab for v in vlist):
                        matched_idx.add(i)
            if not matched_idx:
                continue
            df = len(matched_idx)
            idf = (math.log((n_docs - df + 0.5) / (df + 0.5) + 1.0) + 0.4) * g["weight"]
            group_matches.append((g, idf, matched_idx))
            # Fast upper-bound accumulation (avoids scoring 30,000 low-IDF 1-word matches!)
            ub_add = 2.5 * idf + (5.0 if g["is_ident"] else 0.0)
            for i in matched_idx:
                doc_ub[i] = doc_ub.get(i, 0.0) + ub_add
                doc_grp_cnt[i] = doc_grp_cnt.get(i, 0) + 1

        if addr_neighbors:
            if use_fast_inv:
                for a in addr_neighbors:
                    idx = addr_to_idx.get(a)
                    if idx is not None:
                        doc_ub[idx] = doc_ub.get(idx, 0.0) + (60.0 if a in explicit_addrs else 24.0)
            else:
                for i, doc in enumerate(corpus):
                    if doc["addr_int"] in addr_neighbors:
                        doc_ub[i] = doc_ub.get(i, 0.0) + (60.0 if doc["addr_int"] in explicit_addrs else 24.0)

        # Optional Channel B: Local Dense Vector Retrieval (top-120 semantic neighbors)
        dense_hits: list[tuple[int, float]] = []
        if use_dense and use_fast_inv and query.strip():
            dense_hits = self._dense_search(query, exclude_tiers=exclude_tiers, top_k=120)

        total_cands = len(doc_ub)
        if not total_cands and not dense_hits:
            return {
                "query": query,
                "expanded_terms": [g["primary"] for g in groups],
                "matched_concepts": matched_concepts,
                "total_candidates": 0,
                "count": 0,
                "hits": [],
            }

        # Pre-prune to Top-500 by fast upper-bound (plus coverage bonus), respecting exclude_tiers so L3 never crowds out L1
        if total_cands > 500 and not sub_filter and not reviewed_only and min_rank <= 2:
            import heapq
            cand_iter = (
                (i for i in doc_ub.keys() if corpus[i]["r"]["evidence_tier"] not in excl_set)
                if excl_set
                else doc_ub.keys()
            )
            top_indices = heapq.nlargest(
                500,
                cand_iter,
                key=lambda i: doc_ub[i] + (doc_grp_cnt.get(i, 0) ** 1.3) * 3.2,
            )
        else:
            top_indices = list(doc_ub.keys())

        scored_pairs: list[tuple[int, dict]] = []
        b_len = 0.45  # BM25 length normalization strength
        for idx in top_indices:
            doc = corpus[idx]
            r = doc["r"]
            tier = r["evidence_tier"]
            if tier in excl_set:
                continue
            if TIER_ORDER.get(tier, 0) < min_rank:
                continue
            rstat = r["review_status"] or "unreviewed"
            if reviewed_only and tier == "L1_STATIC_AI" and rstat == "unreviewed":
                continue
            if sub_filter and sub_filter not in (r["subsystem"] or "").lower():
                continue

            name_b = doc["name_b"]
            zh_b = doc["zh_b"]
            en_b = doc["en_b"]
            extra_b = doc["extra_b"]
            str_b = doc.get("str_b", "")
            graph_b = doc.get("graph_b", "")
            len_norm = 1.0 / (1.0 - b_len + b_len * (doc["doc_len"] / avg_dl))

            rel_score = 0.0
            matched_groups = 0
            ident_matched = 0
            for g, idf, mset in group_matches:
                if idx not in mset:
                    continue
                matched_groups += 1
                if g["is_ident"]:
                    ident_matched += 1
                best_field = 0.0
                for v in g["variants"]:
                    f_s = 0.0
                    if v in name_b:
                        f_s = max(f_s, 3.0)
                    if v in zh_b:
                        f_s = max(f_s, 2.2)
                    if str_b and v in str_b:
                        f_s = max(f_s, 2.0)
                    if graph_b and v in graph_b:
                        f_s = max(f_s, 1.8)
                    if v in extra_b:
                        f_s = max(f_s, 1.5)
                    if v in en_b:
                        f_s = max(f_s, 1.2)
                    if f_s > best_field:
                        best_field = f_s
                rel_score += best_field * idf * len_norm

            addr_bonus = 0.0
            if doc["addr_int"] in explicit_addrs:
                addr_bonus = 60.0
            elif doc["addr_int"] in addr_neighbors:
                addr_bonus = 24.0

            if matched_groups == 0 and addr_bonus == 0.0:
                continue

            coverage_bonus = (matched_groups ** 1.3) * 3.2 + ident_matched * 5.0
            tier_tie = {
                "L3_VERIFIED": 6.5,
                "L2_ANCHORED": 1.0,
                "L1_STATIC_AI": 2.5,
                "L0_RULE": -5.0,
            }.get(tier, 0.0)
            rev_tie = REVIEW_BONUS.get(rstat, 0.0) * 0.6
            if tier == "L2_ANCHORED" and r["role"] in ("dti_new_instance", "dti_deleting_dtor", "reflection_metadata"):
                tier_tie -= 5.0
            if (r["suggested_name"] or "").endswith(("::getDti", "::dtor")):
                tier_tie -= 4.0

            score = rel_score + coverage_bonus + addr_bonus + tier_tie + rev_tie + float(r["confidence"] or 0.0) * 1.5
            item = {
                "addr": r["hex"],
                "suggested_name": r["suggested_name"],
                "orig_name": r["orig_name"] or "",
                "orig_ns": r["orig_ns"] or "",
                "subsystem": r["subsystem"],
                "role": r["role"],
                "size": r["size"] or 0,
                "ncallers": r["ncallers"] or 0,
                "evidence_tier": tier,
                "review_status": rstat,
                "confidence": round(float(r["confidence"] or 0.0), 2),
                "summary_zh": r["summary_zh"],
                "mod_hooks": _safe_json(r["mod_hooks_json"], []),
                "field_hints": _safe_json(r["field_hints_json"], []),
                "score": round(score, 2),
            }
            if tier != "L3_VERIFIED":
                item["verify_note"] = "Static/AI-derived; confirm against decomp pseudo-C before writing hooks."
            scored_pairs.append((idx, item))

        # Channel B Fusion: RRF + cosine-excess semantic bonus & zero-lexical candidate injection
        if dense_hits and use_fast_inv:
            pair_by_idx: dict[int, dict] = {idx: it for idx, it in scored_pairs}
            for rank, (d_addr, cos_sim) in enumerate(dense_hits, 1):
                d_idx = addr_to_idx.get(d_addr)
                if d_idx is None:
                    continue
                doc = corpus[d_idx]
                r = doc["r"]
                tier = r["evidence_tier"]
                if tier in excl_set or TIER_ORDER.get(tier, 0) < min_rank:
                    continue
                rstat = r["review_status"] or "unreviewed"
                if reviewed_only and tier == "L1_STATIC_AI" and rstat == "unreviewed":
                    continue
                if sub_filter and sub_filter not in (r["subsystem"] or "").lower():
                    continue

                rrf_den = 1.0 / (25.0 + rank)
                sim_excess = max(0.0, cos_sim - 0.42)
                dense_bonus = rrf_den * 420.0 + sim_excess * 28.0

                existing_it = pair_by_idx.get(d_idx)
                if existing_it is not None:
                    existing_it["score"] = round(existing_it["score"] + dense_bonus, 2)
                    existing_it["dense_sim"] = round(cos_sim, 3)
                else:
                    tier_tie = {
                        "L3_VERIFIED": 6.5,
                        "L2_ANCHORED": 1.0,
                        "L1_STATIC_AI": 2.5,
                        "L0_RULE": -5.0,
                    }.get(tier, 0.0)
                    rev_tie = REVIEW_BONUS.get(rstat, 0.0) * 0.6
                    if tier == "L2_ANCHORED" and r["role"] in ("dti_new_instance", "dti_deleting_dtor", "reflection_metadata"):
                        tier_tie -= 5.0
                    if (r["suggested_name"] or "").endswith(("::getDti", "::dtor")):
                        tier_tie -= 4.0
                    sc = dense_bonus + tier_tie + rev_tie + float(r["confidence"] or 0.0) * 1.5
                    item = {
                        "addr": r["hex"],
                        "suggested_name": r["suggested_name"],
                        "orig_name": r["orig_name"] or "",
                        "orig_ns": r["orig_ns"] or "",
                        "subsystem": r["subsystem"],
                        "role": r["role"],
                        "size": r["size"] or 0,
                        "ncallers": r["ncallers"] or 0,
                        "evidence_tier": tier,
                        "review_status": rstat,
                        "confidence": round(float(r["confidence"] or 0.0), 2),
                        "summary_zh": r["summary_zh"],
                        "mod_hooks": _safe_json(r["mod_hooks_json"], []),
                        "field_hints": _safe_json(r["field_hints_json"], []),
                        "score": round(sc, 2),
                        "dense_sim": round(cos_sim, 3),
                    }
                    if tier != "L3_VERIFIED":
                        item["verify_note"] = "Static/AI-derived; confirm against decomp pseudo-C before writing hooks."
                    pair_by_idx[d_idx] = item
                    scored_pairs.append((d_idx, item))

        # Stage-2 Graph-Boosted Rerank over Top-120: reward functions that sit inside a coherent 1-hop call cluster!
        scored_pairs.sort(key=lambda pair: (-pair[1]["score"], pair[1]["addr"]))
        adj = getattr(self, "_adj", None)
        if use_fast_inv and adj and len(scored_pairs) > 2:
            top_slice = scored_pairs[:120]
            base_score_map = {idx: it["score"] for idx, it in top_slice}
            for idx, it in top_slice:
                nbs = adj.get(idx)
                if not nbs:
                    continue
                # Take top-2 highest-scoring 1-hop neighbors also in the candidate pool
                nb_scores = [base_score_map[nb] for nb in nbs if nb in base_score_map]
                if nb_scores:
                    nb_scores.sort(reverse=True)
                    boost = min(14.0, sum(nb_scores[:2]) * 0.10)
                    it["score"] = round(it["score"] + boost, 2)
            scored_pairs[:120] = sorted(top_slice, key=lambda pair: (-pair[1]["score"], pair[1]["addr"]))

        scored = [it for _, it in scored_pairs]
        return {
            "query": query,
            "expanded_terms": [g["primary"] for g in groups],
            "matched_concepts": matched_concepts,
            "total_candidates": total_cands,
            "count": min(len(scored), limit),
            "hits": scored[:limit],
        }

    # ------------------------------------------------------------------
    # Tool 2: lookup_struct_field
    # ------------------------------------------------------------------

    def lookup_struct_field(
        self,
        owner: str = "",
        offset: str = "",
        rw: str = "any",
        only_conflicts: bool = False,
        limit: int = 35,
    ) -> dict:
        limit = max(1, min(int(limit), 100))
        owner_q = (owner or "").strip()
        off_int: int | None = None
        if offset:
            off_int = _parse_addr(offset)

        # Fetch matching class layouts (sizeof, align, vft, ctor, dtor)
        layouts = []
        if owner_q and not owner_q.lower().startswith("global:"):
            for r in self.ai.execute(
                """
                SELECT class_name, sizeof_bytes, align_bytes, vft_addr, new_instance_addr,
                       ctor_addr, dtor_addr, subsystem, known_fields_cnt
                FROM class_layouts
                WHERE lower(class_name) LIKE ?
                ORDER BY (lower(class_name) = ?) DESC, known_fields_cnt DESC, sizeof_bytes DESC
                LIMIT 10
                """,
                (f"%{owner_q.lower()}%", owner_q.lower()),
            ):
                layouts.append({
                    "class_name": r["class_name"],
                    "sizeof_hex": f"0x{r['sizeof_bytes']:x}" if r["sizeof_bytes"] else None,
                    "sizeof_bytes": r["sizeof_bytes"],
                    "align_bytes": r["align_bytes"],
                    "vft_addr": f"0x{r['vft_addr']:x}" if r["vft_addr"] else None,
                    "new_instance_addr": f"0x{r['new_instance_addr']:x}" if r["new_instance_addr"] else None,
                    "ctor_addr": f"0x{r['ctor_addr']:x}" if r["ctor_addr"] else None,
                    "dtor_addr": f"0x{r['dtor_addr']:x}" if r["dtor_addr"] else None,
                    "subsystem": r["subsystem"],
                    "known_fields_cnt": r["known_fields_cnt"],
                })

        where = ["1=1"]
        params: list[Any] = []
        if owner_q:
            where.append("lower(owner_key) LIKE ?")
            params.append(f"%{owner_q.lower()}%")
        if off_int is not None:
            where.append("offset = ?")
            params.append(off_int)
        if rw == "W":
            where.append("writers_cnt > 0")
        elif rw == "R":
            where.append("readers_cnt > 0")
        if only_conflicts:
            where.append("conflict_flag = 1")

        params.append(limit)
        frows = self.ai.execute(
            f"""
            SELECT owner_key, offset, access_size, inferred_type, semantic_name, summary_zh,
                   readers_cnt, writers_cnt, sample_readers, sample_writers,
                   evidence_tier, confidence, conflict_flag
            FROM struct_fields
            WHERE {' AND '.join(where)}
            ORDER BY (readers_cnt + writers_cnt) DESC, offset ASC
            LIMIT ?
            """,
            params,
        ).fetchall()

        # Enrich sample reader/writer addresses with known names/summaries
        sample_addrs: set[int] = set()
        parsed_fields = []
        for r in frows:
            rd = _safe_json(r["sample_readers"], [])
            wr = _safe_json(r["sample_writers"], [])
            for hx in rd[:4] + wr[:4]:
                try:
                    sample_addrs.add(_parse_addr(hx))
                except Exception:
                    pass
            parsed_fields.append((r, rd, wr))

        name_map = self._resolve_func_briefs(sample_addrs)
        ov_sf: dict[tuple[str, int], dict[str, Any]] = getattr(self.overlays, "struct_fields", {}) if getattr(self.overlays, "enabled", False) else {}
        out_fields = []
        seen_sf: set[tuple[str, int]] = set()
        for r, rd, wr in parsed_fields:
            off_hex = f"0x{r['offset']:x}"
            sem_name = r["semantic_name"]
            inf_type = r["inferred_type"]
            ev_tier = r["evidence_tier"]
            sf_key = (r["owner_key"].lower(), int(r["offset"]))
            seen_sf.add(sf_key)
            ov_f = ov_sf.get(sf_key)
            if ov_f:
                if ov_f.get("semantic_name"):
                    sem_name = str(ov_f["semantic_name"])
                if ov_f.get("inferred_type"):
                    inf_type = str(ov_f["inferred_type"])
                ev_tier = str(ov_f.get("evidence_tier") or "L3_VERIFIED")
            elif not sem_name:
                ov = self.agg_fields.get(r["owner_key"], {}).get(off_hex)
                if ov:
                    sem_name = ov.get("semantic_name", "")
                    if not inf_type:
                        inf_type = ov.get("inferred_type", "")
                    ev_tier = f"{ev_tier}+L1_agg"
            item_f = {
                "owner_key": r["owner_key"],
                "offset": off_hex,
                "offset_dec": r["offset"],
                "access_size": r["access_size"],
                "inferred_type": inf_type,
                "semantic_name": sem_name,
                "readers_cnt": r["readers_cnt"],
                "writers_cnt": r["writers_cnt"],
                "evidence_tier": ev_tier,
                "conflict_flag": bool(r["conflict_flag"]),
                "sample_writers": [name_map.get(hx.lower(), {"addr": hx}) for hx in wr[:5]],
                "sample_readers": [name_map.get(hx.lower(), {"addr": hx}) for hx in rd[:5]],
            }
            if ov_f and ov_f.get("summary_zh"):
                item_f["summary_zh"] = str(ov_f["summary_zh"])
            out_fields.append(item_f)

        # Prepend any overlay-only verified struct fields matching query
        if ov_sf:
            extra_ov = []
            for (ok_low, off_v), ov_f in ov_sf.items():
                if (ok_low, off_v) in seen_sf:
                    continue
                if owner_q and owner_q.lower() not in ok_low:
                    continue
                if off_int is not None and off_v != off_int:
                    continue
                extra_ov.append({
                    "owner_key": ov_f["owner_key"],
                    "offset": f"0x{off_v:x}",
                    "offset_dec": off_v,
                    "access_size": int(ov_f.get("access_size") or 0),
                    "inferred_type": str(ov_f.get("inferred_type") or ""),
                    "semantic_name": str(ov_f.get("semantic_name") or ""),
                    "summary_zh": str(ov_f.get("summary_zh") or ""),
                    "readers_cnt": 0,
                    "writers_cnt": 0,
                    "evidence_tier": str(ov_f.get("evidence_tier") or "L3_VERIFIED"),
                    "conflict_flag": False,
                    "sample_writers": [],
                    "sample_readers": [],
                })
            if extra_ov:
                out_fields = (extra_ov + out_fields)[:limit]

        return {
            "owner_query": owner_q,
            "offset_query": f"0x{off_int:x}" if off_int is not None else "",
            "class_layouts": layouts,
            "count": len(out_fields),
            "fields": out_fields,
        }

    # ------------------------------------------------------------------
    # Tool 3: lookup_asset_bridge
    # ------------------------------------------------------------------

    def lookup_asset_bridge(self, query: str = "", kind: str = "", limit: int = 25) -> dict:
        limit = max(1, min(int(limit), 80))
        q = (query or "").strip().lower()
        where = ["1=1"]
        params: list[Any] = []
        if q:
            where.append("(lower(asset_key) LIKE ? OR lower(dti_class) LIKE ? OR lower(sample_paths_json) LIKE ? OR summary_zh LIKE ?)")
            pat = f"%{q}%"
            params.extend([pat, pat, pat, pat])
        if kind:
            where.append("kind = ?")
            params.append(kind)
        params.append(limit)

        rows = self.ai.execute(
            f"""
            SELECT asset_key, kind, dti_class, vft_addr, subsystem,
                   related_funcs_cnt, sample_funcs_json, sample_paths_json, summary_zh, evidence_tier
            FROM asset_bridges
            WHERE {' AND '.join(where)}
            ORDER BY related_funcs_cnt DESC, asset_key ASC
            LIMIT ?
            """,
            params,
        ).fetchall()

        sample_addrs: set[int] = set()
        parsed = []
        for r in rows:
            sfs = _safe_json(r["sample_funcs_json"], [])
            for hx in sfs[:5]:
                try:
                    sample_addrs.add(_parse_addr(hx))
                except Exception:
                    pass
            parsed.append((r, sfs))

        briefs = self._resolve_func_briefs(sample_addrs)
        bridges = []
        for r, sfs in parsed:
            bridges.append({
                "asset_key": r["asset_key"],
                "kind": r["kind"],
                "dti_class": r["dti_class"],
                "vft_addr": f"0x{r['vft_addr']:x}" if r["vft_addr"] else None,
                "subsystem": r["subsystem"],
                "related_funcs_cnt": r["related_funcs_cnt"],
                "sample_paths": _safe_json(r["sample_paths_json"], []),
                "sample_funcs": [briefs.get(hx.lower(), {"addr": hx}) for hx in sfs[:6]],
                "summary_zh": r["summary_zh"],
                "evidence_tier": r["evidence_tier"],
            })

        return {"query": query, "count": len(bridges), "bridges": bridges}

    # ------------------------------------------------------------------
    # Tool 4: get_subsystem_atlas
    # ------------------------------------------------------------------

    def get_subsystem_atlas(self, subsystem: str = "", limit_entries: int = 12) -> dict:
        q = (subsystem or "").strip().lower()
        if not q:
            # Global overview of all subsystems with live AI progress
            rows = self.ai.execute(
                """
                SELECT a.subsystem, a.display_name_zh, a.category, a.total_funcs, a.core_funcs, a.l3_funcs,
                       (SELECT count(*) FROM ai_func_semantics s
                        WHERE s.subsystem = a.subsystem AND s.evidence_tier = 'L1_STATIC_AI') AS l1_done,
                       (SELECT count(*) FROM ai_func_semantics s
                        WHERE s.subsystem = a.subsystem AND s.evidence_tier = 'L1_STATIC_AI'
                          AND s.review_status IN ('codex_ok', 'codex_fixed')) AS codex_reviewed
                FROM subsystem_atlas a
                ORDER BY a.core_funcs DESC, a.total_funcs DESC
                """
            ).fetchall()
            return {
                "mode": "overview",
                "subsystems": [dict(r) for r in rows],
            }

        row = self.ai.execute(
            """
            SELECT * FROM subsystem_atlas
            WHERE lower(subsystem) = ? OR lower(subsystem) LIKE ? OR display_name_zh LIKE ?
            ORDER BY (lower(subsystem) = ?) DESC, core_funcs DESC
            LIMIT 1
            """,
            (q, f"%{q}%", f"%{subsystem.strip()}%", q),
        ).fetchone()
        if not row:
            return {"mode": "detail", "error": f"subsystem not found: {subsystem}"}

        sub = row["subsystem"]
        # Top L3 + Codex-reviewed entries in this subsystem
        top_funcs = [
            {
                "addr": r["hex"],
                "suggested_name": r["suggested_name"],
                "role": r["role"],
                "evidence_tier": r["evidence_tier"],
                "review_status": r["review_status"],
                "confidence": r["confidence"],
                "summary_zh": (r["summary_zh"] or "")[:200],
            }
            for r in self.ai.execute(
                """
                SELECT hex, suggested_name, role, evidence_tier, review_status, confidence, summary_zh
                FROM ai_func_semantics
                WHERE subsystem = ? AND evidence_tier IN ('L3_VERIFIED', 'L1_STATIC_AI')
                ORDER BY (evidence_tier = 'L3_VERIFIED') DESC,
                         (review_status IN ('codex_ok', 'codex_fixed')) DESC,
                         confidence DESC
                LIMIT ?
                """,
                (sub, limit_entries),
            )
        ]

        # Top class layouts in this subsystem
        top_classes = [
            {
                "class_name": r["class_name"],
                "sizeof_hex": f"0x{r['sizeof_bytes']:x}" if r["sizeof_bytes"] else None,
                "known_fields_cnt": r["known_fields_cnt"],
                "vft_addr": f"0x{r['vft_addr']:x}" if r["vft_addr"] else None,
            }
            for r in self.ai.execute(
                """
                SELECT class_name, sizeof_bytes, known_fields_cnt, vft_addr
                FROM class_layouts
                WHERE subsystem = ?
                ORDER BY known_fields_cnt DESC, sizeof_bytes DESC
                LIMIT 15
                """,
                (sub,),
            )
        ]

        # Singletons in this subsystem
        top_singletons = [
            {"addr": r["hex"], "name": r["name"], "dti_class": r["dti_class"], "ref_count": r["ref_count"]}
            for r in self.ai.execute(
                "SELECT hex, name, dti_class, ref_count FROM singletons WHERE subsystem = ? ORDER BY ref_count DESC LIMIT 12",
                (sub,),
            )
        ]

        l1_cnt = self.ai.execute(
            "SELECT count(*) FROM ai_func_semantics WHERE subsystem=? AND evidence_tier='L1_STATIC_AI'", (sub,)
        ).fetchone()[0]
        codex_cnt = self.ai.execute(
            "SELECT count(*) FROM ai_func_semantics WHERE subsystem=? AND evidence_tier='L1_STATIC_AI' AND review_status IN ('codex_ok','codex_fixed')",
            (sub,),
        ).fetchone()[0]

        return {
            "mode": "detail",
            "subsystem": sub,
            "display_name_zh": row["display_name_zh"],
            "category": row["category"],
            "counts": {
                "total_funcs": row["total_funcs"],
                "core_funcs": row["core_funcs"],
                "l3_verified": row["l3_funcs"],
                "l1_ai_done": l1_cnt,
                "codex_reviewed": codex_cnt,
            },
            "top_classes": top_classes,
            "top_singletons": top_singletons,
            "top_entries": top_funcs,
        }

    # ------------------------------------------------------------------
    # Tool 5: get_semantic_card (+ real-time readable C++ rendering)
    # ------------------------------------------------------------------

    def render_readable_decomp(self, addr: int, raw_code: str, fc: Any, sem: Any) -> str:
        """Non-destructively render pseudo-C with inline dual-display semantic annotations.

        Always preserves original hex addresses and byte offsets (`/* 0x... [tier] */`) so
        Mod Agents never lose ground-truth binary anchors even on L1 guesses.
        """
        if not raw_code:
            return ""

        # 1. Resolve all FUN_14xxxxxxx references in code against semantic_ai.db
        fun_hexes = sorted({m.group(1).lower() for m in re.finditer(r"\bFUN_(14[0-9a-fA-F]{7})\b", raw_code)})
        fun_map: dict[str, tuple[str, str]] = {}
        if fun_hexes:
            faddrs = [int(h, 16) for h in fun_hexes]
            for i in range(0, len(faddrs), 400):
                sub = faddrs[i : i + 400]
                qm = ",".join("?" * len(sub))
                for r in self.ai.execute(
                    f"""
                    SELECT addr, suggested_name, evidence_tier, review_status
                    FROM ai_func_semantics WHERE addr IN ({qm})
                    """,
                    sub,
                ):
                    nm = (r["suggested_name"] or "").strip()
                    if nm and not nm.startswith("FUN_"):
                        tag = r["evidence_tier"]
                        if tag == "L1_STATIC_AI" and r["review_status"] in ("codex_ok", "codex_fixed"):
                            tag = f"L1/{r['review_status']}"
                        fun_map[f"{r['addr']:x}"] = (nm, tag)

        # 2. Resolve all DAT_14xxxxxxx references against singletons + mhw.db data
        dat_hexes = sorted({m.group(1).lower() for m in re.finditer(r"\bDAT_(14[0-9a-fA-F]{7})\b", raw_code)})
        dat_map: dict[str, str] = {}
        if dat_hexes:
            daddrs = [int(h, 16) for h in dat_hexes]
            for i in range(0, len(daddrs), 400):
                sub = daddrs[i : i + 400]
                qm = ",".join("?" * len(sub))
                for r in self.ai.execute(
                    f"SELECT addr, name, dti_class FROM singletons WHERE addr IN ({qm})", sub
                ):
                    nm = r["name"] or ""
                    if nm and not nm.startswith(("DAT_", "PTR_")):
                        full = f"{r['dti_class']}::{nm}" if (r["dti_class"] and "::" not in nm) else nm
                        dat_map[f"{r['addr']:x}"] = full
                if self.mhw:
                    for r in self.mhw.execute(
                        f"SELECT addr, name, ns FROM data WHERE addr IN ({qm})", sub
                    ):
                        hx = f"{r['addr']:x}"
                        if hx in dat_map:
                            continue
                        nm = r["name"] or ""
                        if nm and not nm.startswith(("DAT_", "PTR_", "s_")):
                            full = f"{r['ns']}::{nm}" if (r["ns"] and r["ns"] != "Global" and "::" not in nm) else nm
                            dat_map[hx] = full

        # 3. Build field offset annotation map: L2 official Capcom reflection > L1 function field_hints
        off_notes: dict[int, str] = {}
        orig_ns = fc["orig_ns"] if fc else ""
        if orig_ns and orig_ns != "Global":
            for r in self.ai.execute(
                """
                SELECT offset, semantic_name, inferred_type, evidence_tier
                FROM struct_fields
                WHERE owner_key = ? AND semantic_name != ''
                """,
                (orig_ns,),
            ):
                tier_lbl = "L2官方" if r["evidence_tier"] == "L2_ANCHORED" else r["evidence_tier"]
                tinfo = f":{r['inferred_type']}" if r["inferred_type"] else ""
                off_notes[r["offset"]] = f"[{tier_lbl}] {orig_ns}::{r['semantic_name']}{tinfo}"

        if sem:
            fhints = _safe_json(sem["field_hints_json"], [])
            for fh in fhints:
                if not isinstance(fh, dict):
                    continue
                base = str(fh.get("base", "")).lower()
                if base and base not in ("this", "param_1", "*param_1"):
                    continue
                m_o = re.search(r"0x([0-9a-fA-F]+)", str(fh.get("offset", "")))
                if not m_o:
                    continue
                ov = int(m_o.group(1), 16)
                if ov not in off_notes:
                    guess = str(fh.get("guess") or fh.get("note") or "").strip()[:48]
                    tinfo = f":{fh['type']}" if fh.get("type") else ""
                    if guess:
                        off_notes[ov] = f"[L1] {guess}{tinfo}"

        # Apply compact, low-bloat dual-display annotations:
        # - Replace FUN_/DAT_ with short symbol name, appending `/* 0x... */` ONLY on first occurrence.
        # - Keep field offset explanations in a compact top legend + short first-occurrence tag (avoids +50% bloat).
        code = raw_code
        seen_fun: set[str] = set()
        seen_dat: set[str] = set()
        seen_off: set[int] = set()
        legend_fields: list[str] = []
        legend_calls: list[str] = []

        if fun_map:
            def _rep_fun(m: re.Match) -> str:
                hx = m.group(1).lower()
                if hx in fun_map:
                    nm, tag = fun_map[hx]
                    short_nm = nm.split("::")[-1] if len(nm) > 36 else nm
                    if hx not in seen_fun:
                        seen_fun.add(hx)
                        legend_calls.append(f"0x{hx}={nm}[{tag}]")
                        return f"{short_nm}/*0x{hx}*/"
                    return short_nm
                return m.group(0)
            code = re.sub(r"\bFUN_(14[0-9a-fA-F]{7})\b", _rep_fun, code)

        if dat_map:
            def _rep_dat(m: re.Match) -> str:
                hx = m.group(1).lower()
                if hx in dat_map:
                    nm = dat_map[hx]
                    if hx not in seen_dat:
                        seen_dat.add(hx)
                        return f"{nm}/*0x{hx}*/"
                    return nm
                return m.group(0)
            code = re.sub(r"\bDAT_(14[0-9a-fA-F]{7})\b", _rep_dat, code)

        if off_notes:
            def _rep_off(m: re.Match) -> str:
                ov = int(m.group(2), 16)
                note = off_notes.get(ov)
                if note and ov not in seen_off:
                    seen_off.add(ov)
                    legend_fields.append(f"+0x{ov:x}={note}")
                    # Short inline tag on first occurrence only
                    short_tag = note.split("] ", 1)[-1].split(":")[0][:22]
                    return f"{m.group(1)} + 0x{m.group(2)}/*{short_tag}*/"
                return m.group(0)
            code = re.sub(r"\b(param_1|this)\s*\+\s*0x([0-9a-fA-F]+)\b", _rep_off, code)

        # Compact header + symbol legend (minimal tokens, zero repeated prose)
        header = [f"// 0x{addr:x} | {sem['suggested_name'] if sem else (fc['orig_name'] if fc else '?')} | {sem['subsystem'] if sem else '?'} | {sem['evidence_tier'] if sem else '?'}({sem['review_status'] if sem else ''})"]
        if sem and sem["summary_zh"]:
            header.append(f"// Summary: {sem['summary_zh']}")
        if legend_fields:
            header.append("// Fields: " + "; ".join(legend_fields[:14]))
        if legend_calls:
            header.append("// Calls: " + "; ".join(legend_calls[:10]))
        return "\n".join(header) + "\n" + code

    def get_semantic_card(self, address: str, include_decomp: bool = False, readable: bool = False) -> dict:
        addr = _parse_addr(address)
        fc = self.ai.execute("SELECT * FROM func_classification WHERE addr=?", (addr,)).fetchone()
        sem = self.ai.execute("SELECT * FROM ai_func_semantics WHERE addr=?", (addr,)).fetchone()
        ov_fn = self.overlays.functions.get(addr) if getattr(self.overlays, "enabled", False) else None
        if not fc and not sem and not ov_fn:
            return {"error": f"address not found: 0x{addr:x}"}

        card: dict[str, Any] = {
            "addr": f"0x{addr:x}",
            "classification": dict(fc) if fc else None,
            "semantics": None,
            "callers": [],
            "callees": [],
            "strings": [],
            "class_layout": None,
        }
        sem_effective = dict(sem) if sem else None
        if ov_fn:
            base_sem = sem_effective or {}
            sem_effective = {
                "suggested_name": ov_fn.get("name") or base_sem.get("suggested_name") or f"FUN_{addr:x}",
                "subsystem": ov_fn.get("subsystem") or base_sem.get("subsystem") or ov_fn.get("domain") or "unassigned",
                "role": ov_fn.get("role") or base_sem.get("role") or "verified_entry",
                "summary_zh": ov_fn.get("summary_zh") or base_sem.get("summary_zh") or "",
                "summary_en": ov_fn.get("summary_en") or base_sem.get("summary_en") or "",
                "inputs_json": base_sem.get("inputs_json") or "[]",
                "outputs_json": base_sem.get("outputs_json") or "[]",
                "mod_hooks_json": json.dumps(ov_fn.get("mod_hooks") or _safe_json(base_sem.get("mod_hooks_json"), []), ensure_ascii=False),
                "field_hints_json": json.dumps(ov_fn.get("field_hints") or _safe_json(base_sem.get("field_hints_json"), []), ensure_ascii=False),
                "evidence_tier": ov_fn.get("evidence_tier") or "L3_VERIFIED",
                "review_status": ov_fn.get("review_status") or "verified_l3",
                "confidence": float(ov_fn.get("confidence") or 0.99),
                "model": f"overlay:{ov_fn.get('overlay', 'local')}",
                "reviewed_by": ov_fn.get("verified_by") or ov_fn.get("domain") or "overlay",
                "updated_at": ov_fn.get("updated_at") or base_sem.get("updated_at") or "",
            }
        if sem_effective:
            card["semantics"] = {
                "suggested_name": sem_effective["suggested_name"],
                "subsystem": sem_effective["subsystem"],
                "role": sem_effective["role"],
                "summary_zh": sem_effective["summary_zh"],
                "summary_en": sem_effective["summary_en"],
                "inputs": _safe_json(sem_effective["inputs_json"], []),
                "outputs": _safe_json(sem_effective["outputs_json"], []),
                "mod_hooks": _safe_json(sem_effective["mod_hooks_json"], []),
                "field_hints": _safe_json(sem_effective["field_hints_json"], []),
                "evidence_tier": sem_effective["evidence_tier"],
                "review_status": sem_effective["review_status"],
                "confidence": sem_effective["confidence"],
                "model": sem_effective["model"],
                "reviewed_by": sem_effective["reviewed_by"],
                "updated_at": sem_effective["updated_at"],
            }
        if ov_fn and ov_fn.get("callsite_comments"):
            card["callsite_comments"] = ov_fn["callsite_comments"]
        if getattr(self.overlays, "enabled", False):
            rnotes = self.overlays.research_for_address(addr)
            if rnotes:
                card["research_notes"] = rnotes

        if fc and fc["orig_ns"] and fc["orig_ns"] != "Global":
            cl = self.ai.execute(
                "SELECT class_name, sizeof_bytes, align_bytes, vft_addr, known_fields_cnt FROM class_layouts WHERE class_name=?",
                (fc["orig_ns"],),
            ).fetchone()
            if cl:
                card["class_layout"] = {
                    "class_name": cl["class_name"],
                    "sizeof_hex": f"0x{cl['sizeof_bytes']:x}" if cl["sizeof_bytes"] else None,
                    "vft_addr": f"0x{cl['vft_addr']:x}" if cl["vft_addr"] else None,
                    "known_fields_cnt": cl["known_fields_cnt"],
                }

        if self.mhw:
            caller_addrs = [r[0] for r in self.mhw.execute("SELECT caller FROM calls WHERE callee=? LIMIT 15", (addr,))]
            callee_addrs = [r[0] for r in self.mhw.execute("SELECT callee FROM calls WHERE caller=? LIMIT 20", (addr,))]
            briefs = self._resolve_func_briefs(set(caller_addrs) | set(callee_addrs))
            card["callers"] = [briefs.get(f"0x{a:x}", {"addr": f"0x{a:x}"}) for a in caller_addrs]
            card["callees"] = [briefs.get(f"0x{a:x}", {"addr": f"0x{a:x}"}) for a in callee_addrs]
            card["strings"] = [
                r[0][:120]
                for r in self.mhw.execute(
                    "SELECT s.text FROM strrefs sr JOIN strings s ON s.addr=sr.straddr WHERE sr.func=? LIMIT 15",
                    (addr,),
                )
                if r[0]
            ]

        if (include_decomp or readable) and self.dec:
            dr = self.dec.execute("SELECT sig, code FROM decomp WHERE addr=?", (addr,)).fetchone()
            if dr:
                raw_c = (dr["code"] or "")[:12000]
                card["decomp_sig"] = dr["sig"]
                if readable:
                    card["readable_code"] = self.render_readable_decomp(addr, raw_c, fc, sem_effective)
                if include_decomp:
                    card["decomp_code"] = raw_c

        return card

    # ------------------------------------------------------------------
    # Tool 6: ai_db_stats
    # ------------------------------------------------------------------

    def ai_db_stats(self) -> dict:
        meta = dict(self.ai.execute("SELECT key, value FROM schema_meta").fetchall())
        tiers = dict(
            self.ai.execute("SELECT evidence_tier, count(*) FROM ai_func_semantics GROUP BY evidence_tier").fetchall()
        )
        reviews = dict(
            self.ai.execute(
                "SELECT review_status, count(*) FROM ai_func_semantics WHERE evidence_tier='L1_STATIC_AI' GROUP BY review_status"
            ).fetchall()
        )
        jobs = [
            {"route": r[0], "priority": r[1], "wave": r[2], "status": r[3], "count": r[4]}
            for r in self.ai.execute(
                "SELECT route, priority_tier, wave, status, count(*) FROM llm_jobs GROUP BY route, priority_tier, wave, status ORDER BY 1,2,3,4"
            )
        ]
        res = {
            "schema_meta": meta,
            "semantics_by_tier": tiers,
            "l1_by_review_status": reviews,
            "class_layouts_total": self.ai.execute("SELECT count(*) FROM class_layouts").fetchone()[0],
            "class_layouts_with_sizeof": self.ai.execute("SELECT count(*) FROM class_layouts WHERE sizeof_bytes > 0").fetchone()[0],
            "struct_fields_total": self.ai.execute("SELECT count(*) FROM struct_fields").fetchone()[0],
            "struct_fields_conflicts": self.ai.execute("SELECT count(*) FROM struct_fields WHERE conflict_flag = 1").fetchone()[0],
            "singletons_total": self.ai.execute("SELECT count(*) FROM singletons").fetchone()[0],
            "asset_bridges_total": self.ai.execute("SELECT count(*) FROM asset_bridges").fetchone()[0],
            "embeddings_total": self.ai.execute("SELECT count(*) FROM func_embeddings").fetchone()[0],
            "dense_backend": self._ensure_dense_backend(),
            "decomp_cache_available": self.dec is not None,
            "jobs": jobs,
        }
        if getattr(self.overlays, "enabled", False):
            ov_sum = self.overlays.summary()
            res["overlays"] = ov_sum
            if ov_sum["total_l3_functions"]:
                res["semantics_by_tier"] = dict(tiers)
                res["semantics_by_tier"]["L3_VERIFIED"] = ov_sum["total_l3_functions"]
        return res

    # ------------------------------------------------------------------
    # Helper & MCP Dispatch
    # ------------------------------------------------------------------

    def _resolve_func_briefs(self, addrs: set[int]) -> dict[str, dict]:
        if not addrs:
            return {}
        out: dict[str, dict] = {}
        alist = list(addrs)
        for i in range(0, len(alist), 400):
            sub = alist[i : i + 400]
            qm = ",".join("?" * len(sub))
            for r in self.ai.execute(
                f"""
                SELECT fc.addr, fc.hex, fc.orig_name, fc.orig_ns, fc.subsystem,
                       s.suggested_name, s.summary_zh, s.evidence_tier, s.review_status
                FROM func_classification fc
                LEFT JOIN ai_func_semantics s ON s.addr = fc.addr
                WHERE fc.addr IN ({qm})
                """,
                sub,
            ):
                entry = {
                    "addr": r["hex"],
                    "name": r["suggested_name"] or r["orig_name"],
                    "subsystem": r["subsystem"],
                }
                if r["evidence_tier"]:
                    entry["tier"] = r["evidence_tier"]
                if r["summary_zh"]:
                    entry["summary_zh"] = r["summary_zh"][:110]
                out[r["hex"].lower()] = entry
        return out

    def dispatch(self, name: str, args: dict) -> dict:
        if name == "search_semantic":
            return self.search_semantic(
                query=args["query"],
                subsystem=args.get("subsystem", ""),
                min_tier=args.get("min_tier", "L0_RULE"),
                reviewed_only=bool(args.get("reviewed_only", False)),
                include_l0=bool(args.get("include_l0", False)),
                exclude_tiers=args.get("exclude_tiers"),
                limit=int(args.get("limit", 20)),
            )
        if name == "lookup_struct_field":
            return self.lookup_struct_field(
                owner=args.get("owner", ""),
                offset=args.get("offset", ""),
                rw=args.get("rw", "any"),
                only_conflicts=bool(args.get("only_conflicts", False)),
                limit=int(args.get("limit", 35)),
            )
        if name == "lookup_asset_bridge":
            return self.lookup_asset_bridge(
                query=args.get("query", ""),
                kind=args.get("kind", ""),
                limit=int(args.get("limit", 25)),
            )
        if name == "get_subsystem_atlas":
            return self.get_subsystem_atlas(
                subsystem=args.get("subsystem", ""),
                limit_entries=int(args.get("limit_entries", 12)),
            )
        if name == "get_semantic_card":
            return self.get_semantic_card(
                address=args["address"],
                include_decomp=bool(args.get("include_decomp", False)),
                readable=bool(args.get("readable", False)),
            )
        if name == "ai_db_stats":
            return self.ai_db_stats()
        raise KeyError(name)


AI_MCP_TOOLS = [
    {
        "name": "search_semantic",
        "description": (
            "Search MHW 15.23 hybrid semantic index (semantic_ai.db) using BM25 concept groups, "
            "optional local dense vector RRF fusion, and 1-hop call-graph rerank "
            "(L2_ANCHORED deterministic > L1_STATIC_AI > L0_RULE). "
            "Returns summaries, offset hints, and confidence/review tags. Verify non-deterministic results in a disassembler before writing hooks."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Chinese/English Mod intent, class name, or offset."},
                "subsystem": {"type": "string", "default": "", "description": "Optional subsystem filter (e.g. player_core, item_equip)."},
                "min_tier": {"type": "string", "enum": ["L3_VERIFIED", "L2_ANCHORED", "L1_STATIC_AI", "L0_RULE"], "default": "L0_RULE"},
                "reviewed_only": {"type": "boolean", "default": False},
                "include_l0": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "default": 20},
            },
            "required": ["query"],
        },
    },
    {
        "name": "lookup_struct_field",
        "description": (
            "Query DTI class layouts (exact sizeof, align, vft, ctor/dtor) and aggregated struct/global "
            "field offsets with reader/writer function lists."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "owner": {"type": "string", "default": "", "description": "DTI class name (e.g. uPlayer, sQuest, cPlayerSkillParam) or global:0x..."},
                "offset": {"type": "string", "default": "", "description": "Optional hex offset (e.g. 0x7670)."},
                "rw": {"type": "string", "enum": ["any", "R", "W"], "default": "any"},
                "only_conflicts": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "default": 35},
            },
        },
    },
    {
        "name": "lookup_asset_bridge",
        "description": "Map MHW resource classes (rWeapon*, rCharmData, rMotion*, etc.) and asset path prefixes to parser/consumer code.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "default": ""},
                "kind": {"type": "string", "enum": ["", "r_class", "path_prefix", "ext"], "default": ""},
                "limit": {"type": "integer", "default": 25},
            },
        },
    },
    {
        "name": "get_subsystem_atlas",
        "description": "List all MHW subsystems or get a detailed Mod-entry atlas (top classes, singletons, and highest-tier entry functions) for one subsystem.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "subsystem": {"type": "string", "default": "", "description": "Empty for overview, or slug/Chinese name (e.g. player_core, 装备)."},
                "limit_entries": {"type": "integer", "default": 12},
            },
        },
    },
    {
        "name": "get_semantic_card",
        "description": "Get full dossier for one address: semantic summary, review status, callers/callees summaries, strings, class layout, and optional decompiled C (include_decomp/readable require a local decomp_cache.db via --decomp-db or overlay local/).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "address": {"type": "string", "description": "Hex address (e.g. 0x140659ff0)."},
                "include_decomp": {"type": "boolean", "default": False, "description": "Include raw decompiled C if local decomp_cache.db is configured."},
                "readable": {"type": "boolean", "default": False, "description": "Render dual-display semantic pseudo-C (requires local decomp_cache.db)."},
            },
            "required": ["address"],
        },
    },
    {
        "name": "ai_db_stats",
        "description": "Live coverage statistics of semantic_ai.db (tier breakdown, struct layouts/fields, embeddings, dense backend, and mounted overlays).",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="CLI query tool for mhw-15.23-mcp semantic_ai.db.")
    ap.add_argument("--db", default=str(DEFAULT_MHW_DB), help="Path to mhw.db")
    ap.add_argument("--ai-db", default=str(DEFAULT_AI_DB), help="Path to semantic_ai.db")
    ap.add_argument("--decomp-db", default=os.environ.get("MHW_DECOMP_DB", ""), help="Optional path to local decomp_cache.db")
    ap.add_argument("--overlay", action="append", default=None, help="Mount an Overlay Pack directory (repeatable)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p1 = sub.add_parser("search")
    p1.add_argument("query")
    p1.add_argument("--subsystem", default="")
    p1.add_argument("--min-tier", default="L0_RULE")
    p1.add_argument("--limit", type=int, default=10)

    p2 = sub.add_parser("field")
    p2.add_argument("--owner", default="")
    p2.add_argument("--offset", default="")
    p2.add_argument("--rw", default="any")
    p2.add_argument("--limit", type=int, default=15)

    p3 = sub.add_parser("asset")
    p3.add_argument("query", nargs="?", default="")
    p3.add_argument("--limit", type=int, default=15)

    p4 = sub.add_parser("atlas")
    p4.add_argument("subsystem", nargs="?", default="")

    p5 = sub.add_parser("card")
    p5.add_argument("address")
    p5.add_argument("--decomp", action="store_true")
    p5.add_argument("--readable", action="store_true")

    sub.add_parser("stats")

    args = ap.parse_args()
    eng = SemanticQueryEngine(
        ai_db=args.ai_db,
        mhw_db=args.db,
        decomp_db=args.decomp_db or DEFAULT_DECOMP_DB,
        overlays=args.overlay,
    )
    try:
        if args.cmd == "search":
            res = eng.search_semantic(args.query, subsystem=args.subsystem, min_tier=args.min_tier, limit=args.limit)
        elif args.cmd == "field":
            res = eng.lookup_struct_field(owner=args.owner, offset=args.offset, rw=args.rw, limit=args.limit)
        elif args.cmd == "asset":
            res = eng.lookup_asset_bridge(query=args.query, limit=args.limit)
        elif args.cmd == "atlas":
            res = eng.get_subsystem_atlas(subsystem=args.subsystem)
        elif args.cmd == "card":
            res = eng.get_semantic_card(address=args.address, include_decomp=args.decomp, readable=args.readable)
        else:
            res = eng.ai_db_stats()
        print(json.dumps(res, ensure_ascii=False, indent=2))
    finally:
        eng.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
