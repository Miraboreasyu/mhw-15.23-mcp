#!/usr/bin/env python3
"""mhwq - semantic query over the annotated Monster Hunter: World binary.

Commands:
  search "<query>" [-n N] [--module ROOT] [--json]
  show <hexaddr>
  module <root> [-n N]
  grep "<pattern>" [--scope all|names|comments|strings|data|locals] [-E] [-n N] [--json]
  stats
"""
import argparse
import json
import math
import os
import re
import sqlite3
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(os.path.dirname(HERE), "data")
DB = os.environ.get("MHW_DB", os.path.join(DATA_DIR, "mhw.db"))
CONCEPTS = os.path.join(DATA_DIR, "concepts.json")


def load_concepts():
    if os.path.exists(CONCEPTS):
        return json.load(open(CONCEPTS, encoding="utf-8"))
    return {}


def expand(query, concepts):
    """Return (terms, matched_zh_concepts)."""
    q = query.lower().strip()
    terms = []
    hits = []
    for zh, ens in concepts.items():
        if zh.lower() in q:
            hits.append(zh)
            terms.extend(ens)
    # also expand english synonyms if query exactly matches a concept value
    for zh, ens in concepts.items():
        if q in [e.lower() for e in ens]:
            terms.extend(ens)
            hits.append(zh)
    for tok in re.findall(r"[a-zA-Z0-9_]+", q):
        terms.append(tok.lower())
    out = []
    for t in terms:
        if len(t) >= 2 and t not in out:
            out.append(t)
    return out, hits


def token_weights(fullname, params, comments, strings, module, terms, graph=""):
    name = (fullname or "").lower()
    par = (params or "").lower()
    com = (comments or "").lower()
    st = (strings or "").lower()
    mod = (module or "").lower()
    g = (graph or "").lower()
    score = 0.0
    for t in terms:
        if t in name:
            score += 6.0
        if t in par:
            score += 1.5
        if t in com:
            score += 2.5
        if t in st:
            score += 1.5
        if t in mod:
            score += 2.0
        if t in g:
            score += 1.0
    # Thin wrappers (DTI ctor/getter/dtor, populatePropertyList) are noisy: they are
    # generated boilerplate, not the logic a human is looking for.
    if "::~" in name or name.endswith("~"):
        score -= 6.0
    else:
        for suffix in ("::ctor", "::getdti", "::ctorinstance", "::ctorinstancearray",
                       "::getdtiinstance", "::newinstance", "::populatepropertylist",
                       "::createui", "::checkdtimatch"):
            if name.endswith(suffix):
                score -= 2.0 if suffix in ("::ctor", "::getdti") else 1.5
                break
    return score


def cmd_search(args):
    concepts = load_concepts()
    terms, zh = expand(args.query, concepts)
    if not terms:
        print("no search terms")
        return
    db = sqlite3.connect(DB)
    db.row_factory = sqlite3.Row
    match = " OR ".join('"%s"' % t.replace('"', "") for t in terms)
    sql = """SELECT f.addr, f.fullname, f.params, f.module, f.ncallers, f.ncallees,
                    fts.comment, fts.strings, fts.graph, bm25(fts) AS rank
             FROM fts JOIN functions f ON f.addr = fts.addr
             WHERE fts MATCH ?"""
    if args.module:
        sql += " AND f.module LIKE ?"
        rows = db.execute(sql + " ORDER BY rank LIMIT 500",
                          (match, "%" + args.module + "%")).fetchall()
    else:
        rows = db.execute(sql + " ORDER BY rank LIMIT 500", (match,)).fetchall()
    scored = []
    for r in rows:
        nm0 = r["fullname"] or ""
        # CRT / imported-DLL helpers are noise for Chinese concept queries
        if zh and (nm0.startswith("Global::_") or ".DLL::" in nm0):
            continue
        s = token_weights(r["fullname"], r["params"], r["comment"], r["strings"],
                          r["module"], terms, r["graph"])
        s += min(3.0, -r["rank"]) if r["rank"] else 0
        s += min(1.5, 0.4 * math.log2(1 + (r["ncallers"] or 0)))
        nm = r["fullname"] or ""
        # CRT/runtime helpers under Global:: (__vcrt_*, _crt_*, capture_current_context)
        # collide with concept tokens such as crit/capture but are never the game logic.
        if zh and ("capture_" in nm or "__vcrt" in nm):
            s -= 6.0
        # transitional: names polluted by a bad signature column should never rank
        if ",undefined," in nm:
            s -= 3.0
        scored.append((s, r))
    scored.sort(key=lambda x: -x[0])
    top = scored[:args.n]

    if args.json:
        out = []
        for s, r in top:
            out.append({"addr": hex(r["addr"]), "name": r["fullname"],
                        "module": r["module"], "score": round(s, 1),
                        "comment": (r["comment"] or "")[:300],
                        "strings": (r["strings"] or "")[:300]})
        print(json.dumps({"terms": terms, "concepts": zh, "results": out},
                         ensure_ascii=False, indent=1))
        return

    print(f"terms: {', '.join(terms)}" + (f"  (concept: {', '.join(zh)})" if zh else ""))
    for s, r in top:
        cm = (r["comment"] or "").replace("\n", " ")
        st = (r["strings"] or "").replace("\n", " ")
        extra = []
        if cm:
            extra.append("// " + cm[:120])
        if st:
            extra.append("str: " + st[:100])
        print(f"\n{hex(r['addr'])}  {r['fullname']}   [{r['module']}]  score={s:.1f}"
              f"  in={r['ncallers']} out={r['ncallees']}")
        if extra:
            print("    " + " | ".join(extra))

    # data symbols matching query text
    like = "%" + args.query + "%"
    drows = db.execute(
        "SELECT addr, name, type, ns FROM data WHERE name LIKE ? LIMIT 15",
        (like,)).fetchall()
    if drows:
        print("\n-- data symbols --")
        for d in drows:
            print(f"{hex(d['addr'])}  {d['name']}  ({d['type']}, {d['ns']})")


def cmd_show(args):
    db = sqlite3.connect(DB)
    db.row_factory = sqlite3.Row
    addr = int(args.addr, 16) if not args.addr.startswith("0x") else int(args.addr, 16)
    f = db.execute("SELECT * FROM functions WHERE addr=?", (addr,)).fetchone()
    if not f:
        print("no function at", hex(addr))
        return
    print(f"{hex(f['addr'])}  {f['fullname']}")
    print(f"  module={f['module']}  ns={f['ns']}  source={f['source']}  "
          f"size={f['size']}  params={f['nparams']}  ret={f['ret']}")
    if f["params"]:
        print(f"  params: {f['params']}")
    print(f"  callers={f['ncallers']} callees={f['ncallees']} strings={f['nstrings']}")

    cms = db.execute(
        "SELECT type,text FROM comments WHERE func=? AND text NOT LIKE 'IMAGE_%' "
        "AND text NOT LIKE '% .text%' AND text NOT LIKE '% .rdata%' "
        "AND text NOT LIKE '% .data%' AND text NOT LIKE '% .pdata%'",
        (addr,)).fetchall()
    if cms:
        print("\ncomments:")
        for c in cms:
            print(f"  [{c['type']}] {c['text'][:400]}")

    strs = db.execute(
        "SELECT s.text FROM strrefs r JOIN strings s ON s.addr=r.straddr "
        "WHERE r.func=? LIMIT 15", (addr,)).fetchall()
    if strs:
        print("\nstrings:")
        for s in strs:
            print(f"  {s['text'][:160]}")

    loc = db.execute(
        "SELECT var,type,comment FROM locals WHERE func=? AND comment!='' LIMIT 15",
        (addr,)).fetchall()
    if loc:
        print("\nlocals:")
        for l in loc:
            print(f"  {l['var']}: {l['type']}  // {l['comment'][:120]}")

    callees = db.execute(
        "SELECT f.addr,f.fullname FROM calls c JOIN functions f ON f.addr=c.callee "
        "WHERE c.caller=? LIMIT 25", (addr,)).fetchall()
    if callees:
        print("\ncalls:")
        for c in callees:
            print(f"  -> {hex(c['addr'])} {c['fullname']}")
    callers = db.execute(
        "SELECT f.addr,f.fullname FROM calls c JOIN functions f ON f.addr=c.caller "
        "WHERE c.callee=? LIMIT 25", (addr,)).fetchall()
    if callers:
        print("\ncallers:")
        for c in callers:
            print(f"  <- {hex(c['addr'])} {c['fullname']}")


def cmd_module(args):
    db = sqlite3.connect(DB)
    db.row_factory = sqlite3.Row
    root = args.root
    rows = db.execute(
        "SELECT addr, fullname, size, ncallers FROM functions "
        "WHERE ns=? OR ns LIKE ? ORDER BY ncallers DESC LIMIT ?",
        (root, root + "::%", args.n)).fetchall()
    total = db.execute(
        "SELECT COUNT(*) FROM functions WHERE ns=? OR ns LIKE ?",
        (root, root + "::%")).fetchone()[0]
    print(f"{root}: {total} functions (showing {len(rows)} by caller count)")
    for r in rows:
        print(f"  {hex(r['addr'])}  {r['fullname']}  callers={r['ncallers']}")


def cmd_grep(args):
    from mcp_server import Index
    idx = Index(DB)
    r = idx.grep_code(args.pattern, args.scope, args.regex, args.n)
    if args.json:
        print(json.dumps(r, ensure_ascii=False, indent=1))
        return
    if "error" in r:
        print("error:", r["error"])
        return
    print("counts:", ", ".join("%s=%d" % (k, v) for k, v in r["counts"].items()) or "0")
    for m in r["matches"][:args.n]:
        kind = m["kind"]
        if kind == "function":
            print(f"  {m['address']}  fn   {m['name']}")
        elif kind == "comment":
            print(f"  {m['address']}  cmt  {m['name']}  | {m['text'][:110]}")
        elif kind == "string":
            refs = ", ".join(x["name"] for x in m.get("referenced_by", []) if x["name"])
            print(f"  {m['address']}  str  {m['text'][:90]}  -> {refs[:90]}")
        elif kind == "data":
            print(f"  {m['address']}  data {m['name']}  ({m.get('type','')})")
        elif kind == "local":
            print(f"  {m['address']}  loc  {m['name']}  {m.get('var','')}: {m['text'][:80]}")

def cmd_stats(args):
    db = sqlite3.connect(DB)
    for t in ("functions", "comments", "calls", "strings", "strrefs", "data", "locals"):
        print(t, db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
    print("named", db.execute(
        "SELECT COUNT(*) FROM functions WHERE name NOT LIKE 'FUN_%'").fetchone()[0])
    print("modules:")
    for r in db.execute(
            "SELECT module, COUNT(*) c FROM functions WHERE module!='' "
            "GROUP BY module ORDER BY c DESC LIMIT 25"):
        print(f"  {r[0]}: {r[1]}")


def main():
    global DB
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=DB, help="path to mhw.db")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("search")
    s.add_argument("query")
    s.add_argument("-n", type=int, default=20)
    s.add_argument("--module")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_search)
    s = sub.add_parser("show")
    s.add_argument("addr")
    s.set_defaults(func=cmd_show)
    s = sub.add_parser("module")
    s.add_argument("root")
    s.add_argument("-n", type=int, default=40)
    s.set_defaults(func=cmd_module)
    s = sub.add_parser("grep")
    s.add_argument("pattern")
    s.add_argument("--scope", default="all",
                   choices=["all", "names", "comments", "strings", "data", "locals"])
    s.add_argument("-E", "--regex", action="store_true")
    s.add_argument("-n", type=int, default=40)
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_grep)
    s = sub.add_parser("stats")
    s.set_defaults(func=cmd_stats)
    args = ap.parse_args()
    DB = args.db
    if not os.path.exists(DB):
        print("database not found:", DB)
        return 1
    args.func(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
