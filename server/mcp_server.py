#!/usr/bin/env python3
"""MCP server exposing the MHW 15.23 semantic index to an LLM.

Transport: stdio, newline-delimited JSON-RPC 2.0 (MCP 2024-11-05).
Stdlib only: sqlite3 + json, so any Python 3.9+ can run it.

Tools:
  search_code   natural-language / keyword search over functions and data
  grep_code     literal substring / regex grep over names, comments, strings, data
  get_function  full record for one address (signature, comments, strings, graph)
  list_region   functions inside an address range (for "the code around X")
  call_graph    direct callers / callees
  list_module   functions under a namespace root
  db_stats      coverage and module table

Usage:
  python mcp_server.py [--db PATH]
"""
import argparse
import json
import math
import os
import re
import sys
import sqlite3
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
try:
    from semantic_query import AI_MCP_TOOLS, SemanticQueryEngine  # type: ignore
except Exception:
    AI_MCP_TOOLS = []
    SemanticQueryEngine = None
try:
    from overlay_loader import OverlayRegistry, parse_overlay_env  # type: ignore
except Exception:
    OverlayRegistry = None
    parse_overlay_env = lambda _=None: []  # noqa: E731

try:
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

DATA_DIR = os.path.join(os.path.dirname(HERE), "data")
DB_PATH = os.environ.get("MHW_DB", os.path.join(DATA_DIR, "mhw.db"))
AI_DB_PATH = os.environ.get("MHW_AI_DB", os.path.join(DATA_DIR, "semantic_ai.db"))
CONCEPTS_PATH = os.path.join(DATA_DIR, "concepts.json")

SUFFIX_PENALTY = ("::ctor", "::~", "::getdti", "::ctorinstance", "::ctorinstancearray",
                  "::getdtiinstance", "::newinstance", "::populatepropertylist",
                  "::createui", "::checkdtimatch")

LOADER_PREFIXES = (".text", ".rdata", ".data", ".pdata", "IMAGE_", "Library Function",
                   "Multiple Matches", "__cdecl", "thunk")


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def load_concepts():
    if os.path.exists(CONCEPTS_PATH):
        with open(CONCEPTS_PATH, encoding="utf-8") as f:
            return json.load(f)
    return {}


def expand(query, concepts):
    q = query.lower().strip()
    terms, hits = [], []
    for zh, ens in concepts.items():
        if zh.lower() in q:
            hits.append(zh)
            terms.extend(ens)
    for zh, ens in concepts.items():
        if q in [e.lower() for e in ens]:
            terms.append(q)
            hits.append(zh)
    for tok in re.findall(r"[a-zA-Z0-9_]+", q):
        terms.append(tok.lower())
    out = []
    for t in terms:
        if len(t) >= 2 and t not in out:
            out.append(t)
    return out, hits


def score_row(fullname, params, comment, strings, module, terms, graph, rank=0.0):
    name = (fullname or "").lower()
    par = (params or "").lower()
    com = (comment or "").lower()
    st = (strings or "").lower()
    mod = (module or "").lower()
    g = (graph or "").lower()
    s = 0.0
    for t in terms:
        if t in name:
            s += 6.0
        if t in par:
            s += 1.5
        if t in com:
            s += 2.5
        if t in st:
            s += 1.5
        if t in mod:
            s += 2.0
        if t in g:
            s += 1.0
    if "::~" in name or name.endswith("~"):
        s -= 6.0
    elif name.endswith(SUFFIX_PENALTY):
        if name.endswith(("::ctor", "::getdti")):
            s -= 2.0
        else:
            s -= 1.5
    if rank:
        s += min(3.0, -rank)
    return s


class Index:
    def __init__(self, path, ai_db_path=None, overlay_dirs=None, decomp_db_path=None):
        self.path = path
        ov_list = list(overlay_dirs) if overlay_dirs is not None else parse_overlay_env()
        self.overlays = OverlayRegistry(ov_list) if OverlayRegistry is not None else None
        self.concepts = load_concepts()
        if self.overlays is not None and self.overlays.enabled:
            self.concepts = self.overlays.merge_concepts(self.concepts)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.create_function(
            "regexp", 2,
            lambda pat, s: 1 if s and re.search(pat, s, re.IGNORECASE) else 0)
        self.ai_engine = None
        ai_path = AI_DB_PATH if ai_db_path is None else ai_db_path
        if SemanticQueryEngine is not None and ai_path and os.path.isfile(ai_path):
            try:
                kw = {"ai_db": ai_path, "mhw_db": path, "overlay_registry": self.overlays}
                if decomp_db_path:
                    kw["decomp_db"] = decomp_db_path
                self.ai_engine = SemanticQueryEngine(**kw)
                # Pre-warm inverted index in background so MCP startup stays instant (<50ms)
                t = threading.Thread(target=self._prewarm_ai_index, daemon=True)
                t.start()
            except Exception as e:
                log("semantic_ai sidecar disabled: %r" % e)
                self.ai_engine = None

    def _prewarm_ai_index(self):
        try:
            if self.ai_engine is not None:
                self.ai_engine._load_non_l0_cache()
        except Exception as e:
            log("semantic_ai prewarm error: %r" % e)

    def fts(self, terms, module=None, limit=500):
        match = " OR ".join('"%s"' % t.replace('"', "") for t in terms)
        sql = """SELECT f.addr, f.fullname, f.params, f.module, f.ncallers, f.ncallees,
                        fts.comment, fts.strings, fts.graph, bm25(fts) AS rank
                 FROM fts JOIN functions f ON f.addr = fts.addr
                 WHERE fts MATCH ?"""
        args = [match]
        if module:
            sql += " AND f.module LIKE ?"
            args.append("%" + module + "%")
        return self.db.execute(sql + " ORDER BY rank LIMIT ?", args + [limit]).fetchall()

    # ---- tools -------------------------------------------------------------
    def search_code(self, query, limit=8, module=None):
        limit = max(1, min(int(limit), 30))
        terms, zh = expand(query, self.concepts)
        if not terms:
            g = self.grep_code(query, "all", False, min(limit, 20))
            out_fb = {"query": query, "grep_fallback": True, "results": g["matches"],
                      "hint": "没有识别到概念词，已退化为子串检索；也可直接调用 grep_code(pattern, regex=true)。",
                      "known_concepts": list(self.concepts)[:40]}
            if self.overlays is not None and self.overlays.enabled:
                rnotes = self.overlays.search_research(query, limit)
                if rnotes:
                    out_fb["research_notes"] = rnotes
            return out_fb

        rows = self.fts(terms, module)
        scored = []
        for r in rows:
            nm = r["fullname"] or ""
            if zh and (nm.startswith("Global::_") or ".DLL::" in nm):
                continue
            s = score_row(nm, r["params"], r["comment"], r["strings"], r["module"],
                          terms, r["graph"], r["rank"])
            # widely called game code is more likely to be the feature than a leaf stub
            s += min(1.5, 0.4 * math.log2(1 + (r["ncallers"] or 0)))
            if zh and ("capture_" in nm or "__vcrt" in nm):
                s -= 6.0
            scored.append((s, r))
        scored.sort(key=lambda x: -x[0])
        # diversify: do not return five destructors of the same class
        seen = {}
        reranked = []
        for s, r in scored:
            full = r["fullname"] or ""
            key = full.rsplit("::", 1)[0] if "::" in full else full
            s2 = s - 3.0 * seen.get(key, 0)
            seen[key] = seen.get(key, 0) + 1
            reranked.append((s2, r))
        reranked.sort(key=lambda x: -x[0])
        scored = reranked

        results = []
        regions = {}
        for s, r in scored[:limit]:
            cm = (r["comment"] or "").strip()
            st = (r["strings"] or "").strip()
            results.append({
                "address": hex(r["addr"]),
                "name": r["fullname"],
                "module": r["module"],
                "score": round(s, 1),
                "callers": r["ncallers"],
                "callees": r["ncallees"],
                "evidence": {"comment": cm[:240], "strings": st[:200]},
            })
            g = regions.setdefault(r["module"], {"module": r["module"], "count": 0,
                                                 "lo": r["addr"], "hi": r["addr"]})
            g["count"] += 1
            g["lo"] = min(g["lo"], r["addr"])
            g["hi"] = max(g["hi"], r["addr"])

        # data symbols are often the mod-relevant knobs (tables, arrays, params)
        dres = []
        seen_d_addrs = set()
        if self.overlays is not None and self.overlays.enabled and query.split():
            for d in self.overlays.search_data_symbols(query.split()[0], limit=5):
                seen_d_addrs.add(d["address"].lower())
                dres.append({"address": d["address"], "name": d["name"],
                             "type": d["type"], "namespace": d["namespace"],
                             "evidence_tier": d["evidence_tier"]})
        try:
            for d in self.db.execute(
                    "SELECT addr, name, type, ns FROM data WHERE name LIKE ? LIMIT 5",
                    ("%" + query.split()[0] + "%",)):
                hx = hex(d["addr"]).lower()
                if hx in seen_d_addrs:
                    continue
                dres.append({"address": hx, "name": d["name"],
                             "type": d["type"], "namespace": d["ns"]})
        except Exception:
            pass

        out = {"query": query,
               "expanded_terms": terms, "concepts": zh,
               "results": results,
               "regions": [dict(g, lo=hex(g["lo"]), hi=hex(g["hi"]))
                           for g in regions.values()]}
        if self.overlays is not None and self.overlays.enabled:
            rnotes = self.overlays.search_research(query, limit)
            if rnotes:
                out["research_notes"] = rnotes
        if dres:
            out["data_symbols"] = dres
        if not results:
            out["hint"] = "换个说法（中文概念 + 英文关键词）或去掉 module 过滤再试。"
            out["grep_fallback"] = self.grep_code(query, "all", False, min(limit, 10))
        return out

    def grep_code(self, pattern, scope="all", regex=False, limit=40):
        """Literal substring (or regex) grep over names, comments, strings, data, locals."""
        pat = (pattern or "").strip()
        if not pat:
            return {"error": "pattern is empty"}
        if len(pat) > 200:
            return {"error": "pattern too long (max 200 chars)"}
        try:
            limit = max(1, min(int(limit), 200))
        except (TypeError, ValueError):
            limit = 40
        scopes = {"names", "comments", "strings", "data", "locals"}
        scope = (scope or "all").lower()
        want = scopes if scope == "all" else ({scope} & scopes)
        if not want:
            return {"error": "scope must be one of all, names, comments, strings, data, locals"}
        if regex:
            try:
                rx = re.compile(pat, re.IGNORECASE)
            except re.error as e:
                return {"error": "bad regex: %s" % e}
            expr = lambda col: "%s REGEXP ?" % col
        else:
            rx = re.compile(re.escape(pat), re.IGNORECASE)
            expr = lambda col: "instr(lower(%s), lower(?)) > 0" % col

        def snip(text):
            t = text or ""
            m = rx.search(t)
            if not m:
                return t[:120]
            a = max(0, m.start() - 50)
            b = min(len(t), m.end() + 70)
            return ("..." if a else "") + t[a:b] + ("..." if b < len(t) else "")

        matches = []
        counts = {}
        if "names" in want:
            rows = self.db.execute(
                "SELECT addr, fullname, module FROM functions WHERE " + expr("fullname") +
                " ORDER BY addr LIMIT ?", (pat, limit)).fetchall()
            counts["names"] = len(rows)
            for r in rows:
                matches.append({"kind": "function", "address": hex(r["addr"]),
                                "name": r["fullname"], "module": r["module"],
                                "text": snip(r["fullname"])})
        if "comments" in want and len(matches) < limit * 2:
            rows = self.db.execute(
                "SELECT c.addr, c.func, c.type, c.text, f.fullname FROM comments c "
                "LEFT JOIN functions f ON f.addr=c.func WHERE " + expr("c.text") +
                " ORDER BY c.addr LIMIT ?", (pat, limit)).fetchall()
            counts["comments"] = len(rows)
            for r in rows:
                matches.append({"kind": "comment", "address": hex(r["addr"]),
                                "function": hex(r["func"]), "name": r["fullname"],
                                "comment_type": r["type"], "text": snip(r["text"])})
        if "strings" in want and len(matches) < limit * 3:
            rows = self.db.execute(
                "SELECT addr, text FROM strings WHERE " + expr("text") +
                " ORDER BY addr LIMIT ?", (pat, min(limit, 60))).fetchall()
            counts["strings"] = len(rows)
            for r in rows:
                refs = self.db.execute(
                    "SELECT f.addr, f.fullname FROM strrefs s JOIN functions f "
                    "ON f.addr=s.func WHERE s.straddr=? LIMIT 3", (r["addr"],)).fetchall()
                matches.append({"kind": "string", "address": hex(r["addr"]),
                                "text": snip(r["text"]),
                                "referenced_by": [{"address": hex(x["addr"]),
                                                   "name": x["fullname"]} for x in refs]})
        if "data" in want and len(matches) < limit * 4:
            ov_data = (
                self.overlays.search_data_symbols(pat, limit=limit, regex=regex)
                if (self.overlays is not None and self.overlays.enabled)
                else []
            )
            seen_d_addrs = set()
            d_cnt = 0
            for d in ov_data:
                hx = d["address"].lower()
                seen_d_addrs.add(hx)
                d_cnt += 1
                matches.append({"kind": "data", "address": hx,
                                "name": d["name"], "type": d["type"],
                                "namespace": d["namespace"],
                                "evidence_tier": d["evidence_tier"],
                                "text": snip(d["name"])})
            rows = self.db.execute(
                "SELECT addr, name, type, ns FROM data WHERE " + expr("name") +
                " ORDER BY addr LIMIT ?", (pat, limit)).fetchall()
            for r in rows:
                hx = hex(r["addr"]).lower()
                if hx in seen_d_addrs:
                    continue
                d_cnt += 1
                matches.append({"kind": "data", "address": hx,
                                "name": (r["ns"] + "::" if r["ns"] else "") + r["name"],
                                "type": r["type"], "text": snip(r["name"])})
            counts["data"] = d_cnt
        if "locals" in want and len(matches) < limit * 5:
            rows = self.db.execute(
                "SELECT l.func, l.var, l.type, l.comment, f.fullname FROM locals l "
                "JOIN functions f ON f.addr=l.func WHERE " + expr("l.comment") +
                " ORDER BY l.func LIMIT ?", (pat, min(limit, 60))).fetchall()
            counts["locals"] = len(rows)
            for r in rows:
                matches.append({"kind": "local", "address": hex(r["func"]),
                                "name": r["fullname"], "var": r["var"],
                                "text": snip(r["comment"])})

        out_g = {"pattern": pat, "regex": bool(regex), "scope": scope,
                 "counts": counts, "matches": matches[:limit * 5],
                 "hint": "literal substring by default; set regex=true for regex syntax. "
                         "Addresses are VA; use get_function for details."}
        if self.overlays is not None and self.overlays.enabled and scope in ("all", "comments"):
            rnotes = self.overlays.search_research(pat, limit, regex=regex, literal=not regex)
            if rnotes:
                out_g["research_notes"] = rnotes
        return out_g

    def get_function(self, address):
        try:
            addr = int(address, 16)
        except (TypeError, ValueError):
            return {"error": "address must be hex like 0x140439380"}
        f = self.db.execute("SELECT * FROM functions WHERE addr=?", (addr,)).fetchone()
        ov_fn = self.overlays.functions.get(addr) if (self.overlays is not None and self.overlays.enabled) else None
        if not f:
            if ov_fn:
                res_ov = {"address": hex(addr), "name": ov_fn.get("name"),
                          "imported_function_missing": True,
                          "overlay_l3": {k: v for k, v in ov_fn.items() if k not in ("addr_int",)},
                          "note": "Entry provided by mounted Overlay Pack (not present in base mhw.db function table)."}
                rnotes = self.overlays.research_for_address(addr)
                if rnotes:
                    res_ov["research_notes"] = rnotes
                return res_ov
            nxt = self.db.execute(
                "SELECT addr, fullname FROM functions WHERE addr>=? ORDER BY addr LIMIT 1",
                (addr,)).fetchone()
            err_res = {"error": "no function at %s" % hex(addr),
                       "nearest": dict(nxt) if nxt else None}
            if self.overlays is not None and self.overlays.enabled:
                rnotes = self.overlays.research_for_address(addr)
                if rnotes:
                    err_res["research_notes"] = rnotes
            return err_res

        comments = []
        for c in self.db.execute(
                "SELECT type, text FROM comments WHERE func=? ORDER BY addr LIMIT 12", (addr,)):
            t = (c["text"] or "").strip()
            if not t or t.startswith(LOADER_PREFIXES) or " .text" in t:
                continue
            comments.append({"type": c["type"], "text": t[:500]})

        strings = [s["text"][:200] for s in self.db.execute(
            "SELECT s.text FROM strrefs r JOIN strings s ON s.addr=r.straddr "
            "WHERE r.func=? LIMIT 12", (addr,))]

        locals_ = []
        for r in self.db.execute(
                "SELECT var, type, comment FROM locals WHERE func=? AND comment!='' LIMIT 10",
                (addr,)):
            locals_.append({"var": r["var"], "type": r["type"], "comment": r["comment"][:200]})

        calls = self.names([r["callee"] for r in self.db.execute(
            "SELECT callee FROM calls WHERE caller=? LIMIT 25", (addr,))])
        callers = self.names([r["caller"] for r in self.db.execute(
            "SELECT caller FROM calls WHERE callee=? LIMIT 25", (addr,))])

        sig = self.db.execute(
            "SELECT name, ret, params FROM src_sig WHERE src=?", (addr,)).fetchone()

        res_fn = {
            "address": hex(f["addr"]),
            "name": (ov_fn.get("name") if (ov_fn and ov_fn.get("name")) else f["fullname"]),
            "module": f["module"],
            "namespace": f["ns"],
            "size": f["size"],
            "source": f["source"],
            "signature": {"return": f["ret"], "params": f["params"] or "()"},
            "old_signature": dict(sig) if sig else None,
            "callers": callers,
            "callees": calls,
            "comments": comments,
            "strings": strings,
            "locals": locals_,
        }
        if ov_fn:
            if ov_fn.get("name") and ov_fn.get("name") != f["fullname"]:
                res_fn["base_name"] = f["fullname"]
            if ov_fn.get("summary_zh"):
                res_fn["overlay_summary_zh"] = ov_fn["summary_zh"]
            if ov_fn.get("comments"):
                res_fn["comments"] = list(ov_fn["comments"]) + res_fn["comments"]
            if ov_fn.get("callsite_comments"):
                res_fn["callsite_comments"] = ov_fn["callsite_comments"]
            res_fn["evidence_tier"] = ov_fn.get("evidence_tier", "L3_VERIFIED")
        if self.overlays is not None and self.overlays.enabled:
            rnotes = self.overlays.research_for_address(addr)
            if rnotes:
                res_fn["research_notes"] = rnotes
        return res_fn

    def names(self, addrs):
        out = []
        for a in addrs:
            r = self.db.execute("SELECT fullname FROM functions WHERE addr=?", (a,)).fetchone()
            out.append({"address": hex(a), "name": r["fullname"] if r else None})
        return out

    def list_region(self, start, end, limit=60, named_only=False):
        try:
            lo, hi = int(start, 16), int(end, 16)
        except (TypeError, ValueError):
            return {"error": "start/end must be hex"}
        sql = ("SELECT addr, fullname, ns, size, ncallers FROM functions "
               "WHERE addr BETWEEN ? AND ?")
        if named_only:
            sql += " AND fullname NOT LIKE 'FUN_%'"
        rows = self.db.execute(sql + " ORDER BY addr LIMIT ?", (lo, hi, min(limit, 200))).fetchall()
        return {"start": hex(lo), "end": hex(hi),
                "functions": [{"address": hex(r["addr"]), "name": r["fullname"],
                               "namespace": r["ns"], "size": r["size"],
                               "callers": r["ncallers"]} for r in rows]}

    def call_graph(self, address, direction="both"):
        try:
            addr = int(address, 16)
        except (TypeError, ValueError):
            return {"error": "address must be hex"}
        out = {"address": hex(addr), "name": None, "callers": [], "callees": []}
        f = self.db.execute("SELECT fullname FROM functions WHERE addr=?", (addr,)).fetchone()
        if f:
            out["name"] = f["fullname"]
        if direction in ("callers", "both"):
            out["callers"] = self.names([r["caller"] for r in self.db.execute(
                "SELECT caller FROM calls WHERE callee=? LIMIT 40", (addr,))])
        if direction in ("callees", "both"):
            out["callees"] = self.names([r["callee"] for r in self.db.execute(
                "SELECT callee FROM calls WHERE caller=? LIMIT 40", (addr,))])
        return out

    def list_module(self, root, limit=40):
        rows = self.db.execute(
            "SELECT addr, fullname, ns, size, ncallers FROM functions "
            "WHERE ns = ? OR ns LIKE ? ORDER BY ncallers DESC LIMIT ?",
            (root, root + "::%", min(limit, 200))).fetchall()
        return {"root": root,
                "functions": [{"address": hex(r["addr"]), "name": r["fullname"],
                               "namespace": r["ns"], "size": r["size"],
                               "callers": r["ncallers"]} for r in rows]}

    def db_stats(self):
        def one(sql, *a):
            return self.db.execute(sql, a).fetchone()[0]
        mods = [{"module": r["module"], "functions": r["n"]} for r in self.db.execute(
            "SELECT module, COUNT(*) n FROM functions GROUP BY module ORDER BY n DESC LIMIT 25")]
        return {
            "binary": "MonsterHunterWorld.exe 15.23 (image base 0x140000000)",
            "functions": one("SELECT COUNT(*) FROM functions"),
            "named": one("SELECT COUNT(*) FROM functions WHERE fullname NOT LIKE 'FUN_%'"),
            "with_namespace": one("SELECT COUNT(*) FROM functions WHERE ns != ''"),
            "comments": one("SELECT COUNT(*) FROM comments"),
            "call_edges": one("SELECT COUNT(*) FROM calls"),
            "strings": one("SELECT COUNT(*) FROM strings"),
            "data_symbols": one("SELECT COUNT(*) FROM data"),
            "modules": mods,
            "usage": "地址都是 VA（0x14xxxxxxx）；详情用 get_function，区域用 list_region。",
        }

    def tools_list(self):
        if self.overlays is not None and self.overlays.enabled:
            return [RESEARCH_TOOL] + list(TOOLS)
        return list(TOOLS)

    def dispatch(self, name, args):
        if name == "search_research":
            if self.overlays is None or not self.overlays.enabled:
                return {"error": "No overlay packs mounted (pass --overlay <dir> or set MHW_OVERLAYS)"}
            address = args.get("address")
            lim = max(1, min(int(args.get("limit", 10)), 30))
            notes = self.overlays.research_for_address(address, limit=lim) if address else self.overlays.search_research(args.get("query", ""), limit=lim)
            return {"build": "MHW 15.23 / 15539686", "records": notes, "count": len(notes)}
        if name == "search_code":
            return self.search_code(args.get("query", ""), args.get("limit", 8),
                                    args.get("module"))
        if name == "grep_code":
            return self.grep_code(args.get("pattern", ""), args.get("scope", "all"),
                                  args.get("regex", False), args.get("limit", 40))
        if name == "get_function":
            return self.get_function(args.get("address", ""))
        if name == "list_region":
            return self.list_region(args.get("start", ""), args.get("end", ""),
                                    args.get("limit", 60), args.get("named_only", False))
        if name == "call_graph":
            return self.call_graph(args.get("address", ""), args.get("direction", "both"))
        if name == "list_module":
            return self.list_module(args.get("root", ""), args.get("limit", 40))
        if name == "db_stats":
            return self.db_stats()
        if name in AI_TOOL_NAMES:
            if self.ai_engine is None:
                return {"error": "semantic_ai.db sidecar not mounted (place semantic_ai.db in data/ or pass --ai-db)"}
            return self.ai_engine.dispatch(name, args)
        raise KeyError(name)


AI_TOOL_NAMES = {t["name"] for t in AI_MCP_TOOLS}


RESEARCH_TOOL = {
    "name": "search_research",
    "description": "Search mounted Overlay Pack research cards by Chinese/English keywords or exact VA (hot-reloaded from domains/*/research.json).",
    "inputSchema": {"type": "object", "properties": {
        "query": {"type": "string"}, "address": {"type": "string"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 30, "default": 10}}},
}


TOOLS = [
    {"name": "search_code",
     "description": ("Search the annotated Monster Hunter: World 15.23 disassembly by "
                     "natural language or keywords (Chinese concepts and English both "
                     "work, e.g. '怪物出招', 'hate/target', 'sharpness'). Returns ranked "
                     "functions with address, module, and evidence (comments/strings)."),
     "inputSchema": {"type": "object", "properties": {
         "query": {"type": "string"},
         "limit": {"type": "integer", "minimum": 1, "maximum": 30, "default": 8},
         "module": {"type": "string",
                    "description": "optional module filter, e.g. '怪物' or 'nActEm023'"}},
         "required": ["query"]}},
    {"name": "grep_code",
     "description": ("Exact substring (or regex) grep over the index, like ripgrep: function "
                     "names, semantic comments, referenced strings, data symbol names, and "
                     "local-variable comments. Use when natural-language search misses "
                     "because the term is not in concepts.json (e.g. an item name, an "
                     "in-game string, a partial identifier)."),
     "inputSchema": {"type": "object", "properties": {
         "pattern": {"type": "string", "description": "literal substring, or regex when regex=true"},
         "scope": {"type": "string",
                   "enum": ["all", "names", "comments", "strings", "data", "locals"],
                   "default": "all"},
         "regex": {"type": "boolean", "default": False},
         "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 40}},
         "required": ["pattern"]}},
    {"name": "get_function",
     "description": ("Full record for one function address: signature, module, callers, "
                     "callees, semantic comments, referenced strings, locals, and the "
                     "original 15.11 signature when known."),
     "inputSchema": {"type": "object", "properties": {
         "address": {"type": "string", "description": "VA in hex, e.g. 0x140439380"}},
         "required": ["address"]}},
    {"name": "list_region",
     "description": ("List functions inside an address range. Use when a feature is known "
                     "to live in a code region and you want the neighbourhood."),
     "inputSchema": {"type": "object", "properties": {
         "start": {"type": "string"}, "end": {"type": "string"},
         "limit": {"type": "integer", "default": 60},
         "named_only": {"type": "boolean", "default": False}},
         "required": ["start", "end"]}},
    {"name": "call_graph",
     "description": "Direct callers and/or callees of a function (one hop).",
     "inputSchema": {"type": "object", "properties": {
         "address": {"type": "string"},
         "direction": {"type": "string", "enum": ["callers", "callees", "both"],
                       "default": "both"}},
         "required": ["address"]}},
    {"name": "list_module",
     "description": ("List functions under a namespace root (e.g. nActEm023, nQuestFSM, "
                     "cThinkMgr), ordered by caller count."),
     "inputSchema": {"type": "object", "properties": {
         "root": {"type": "string"},
         "limit": {"type": "integer", "default": 40}},
         "required": ["root"]}},
    {"name": "db_stats",
     "description": "Index coverage: function/comment/edge counts and the module table.",
     "inputSchema": {"type": "object", "properties": {}}},
] + list(AI_MCP_TOOLS)


def send(msg):
    sys.stdout.write(json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def main():
    global DB_PATH, AI_DB_PATH
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DB_PATH)
    ap.add_argument("--ai-db", default=AI_DB_PATH)
    ap.add_argument("--decomp-db", default=os.environ.get("MHW_DECOMP_DB", ""))
    ap.add_argument("--overlay", action="append", default=None,
                    help="Mount an Overlay Pack directory (repeatable; later overrides earlier). Also reads MHW_OVERLAYS.")
    args = ap.parse_args()
    if not os.path.exists(args.db):
        log("database not found: " + args.db + " -- pass --db PATH or set MHW_DB "
            "(this server needs the 250 MB mhw.db that ships next to it)")
        sys.exit(2)
    ov_dirs = list(args.overlay) if args.overlay else parse_overlay_env()
    index = Index(args.db, ai_db_path=args.ai_db, overlay_dirs=ov_dirs, decomp_db_path=args.decomp_db or None)
    ov_cnt = len(index.overlays.packs) if (index.overlays is not None and index.overlays.enabled) else 0
    log("mhw-mcp ready db=%s functions=%d ai_sidecar=%s overlays=%d" % (
        args.db, index.db_stats()["functions"], bool(index.ai_engine), ov_cnt))

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as e:
            send({"jsonrpc": "2.0", "id": None,
                  "error": {"code": -32700, "message": "parse error: %s" % e}})
            continue

        method = req.get("method")
        rid = req.get("id")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "mhw-15.23-index", "version": "1.0.0"}}})
        elif method in ("notifications/initialized", "initialized"):
            continue
        elif method == "ping":
            send({"jsonrpc": "2.0", "id": rid, "result": {}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": rid, "result": {"tools": index.tools_list()}})
        elif method == "tools/call":
            params = req.get("params") or {}
            name = params.get("name")
            try:
                result = index.dispatch(name, params.get("arguments") or {})
                send({"jsonrpc": "2.0", "id": rid, "result": {
                    "content": [{"type": "text", "text": json.dumps(
                        result, ensure_ascii=False, indent=1)}],
                    "isError": False}})
            except KeyError:
                send({"jsonrpc": "2.0", "id": rid, "error": {
                    "code": -32602, "message": "unknown tool: %s" % name}})
            except Exception as e:
                log("tool error: %r" % e)
                send({"jsonrpc": "2.0", "id": rid, "result": {
                    "content": [{"type": "text", "text": "internal error: %s" % e}],
                    "isError": True}})
        else:
            send({"jsonrpc": "2.0", "id": rid, "error": {
                "code": -32601, "message": "method not found: %s" % method}})

    if index.ai_engine is not None:
        index.ai_engine.close()


if __name__ == "__main__":
    main()
