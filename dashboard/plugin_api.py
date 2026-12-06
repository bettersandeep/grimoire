"""Desktop API for Grimoire: read the saved catalog and queries, change learning settings and merges.

Hermes imports this file standalone and serves it at /api/plugins/grimoire. It loads the sibling
store, learning and commands modules by path, and opens the profile's plugin database per request.
Checks and charts made on the page run on the page's own locked, read-only DuckDB engine, so they
never touch the chat's engine and cost no model tokens. The chat process applies merges and forgets.
"""

import hashlib
import importlib.util
import re
import sys
import threading
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path

from fastapi import APIRouter, Body, HTTPException

_ROOT = Path(__file__).resolve().parents[1]
_PKG = "_grimoire_dashboard_" + hashlib.sha256(str(_ROOT).encode()).hexdigest()[:12]


def _load(name):
    full = f"{_PKG}.{name}"
    if full in sys.modules:
        return sys.modules[full]
    if _PKG not in sys.modules:  # an empty package, so relative imports inside the modules resolve
        pkg = importlib.util.module_from_spec(importlib.util.spec_from_loader(_PKG, loader=None, is_package=True))
        pkg.__path__ = [str(_ROOT)]
        sys.modules[_PKG] = pkg
    spec = importlib.util.spec_from_file_location(full, _ROOT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[full] = module
    spec.loader.exec_module(module)
    return module


store = _load("store")
learning = _load("learning")
report = _load("report")
engine = _load("engine")
builder = _load("builder")
tools = _load("tools")
commands = _load("commands")
router = APIRouter()
PAGE_ENGINES = 4  # files with an open engine on the page; the least recently used one closes first
_engines = OrderedDict()  # dataset -> [Engine or None, its lock]
_engines_lock = threading.Lock()  # guards the dict only; each file's work holds that file's own lock
_inited_dbs = set()  # DB file paths already initialized; avoids DDL + write-lock on every 5s poll


def _db():
    from plugins.plugin_storage import plugin_db  # follows the active profile on every call
    db = plugin_db("grimoire")
    key = store.data_dir(db) or id(db)
    if key not in _inited_dbs:
        store.init(db)
        _inited_dbs.add(key)
    return db


def _version():
    return commands.version()


def _merge_lines(merges):
    out = []
    for (tbl, col), mapping in merges.items():
        name = col if "." not in tbl else f"{tbl.split('.', 1)[1]}.{col}"
        out += [{"column": name, "from": a, "to": b} for a, b in mapping.items()]
    return out


@router.get("/summary")
def summary():
    db = _db()
    learn = store.get_setting(db, "learn", "off") == "on"
    datasets = []
    added = dict(db.execute("SELECT name, attached_at FROM datasets").fetchall())
    for name, path, kind in store.datasets(db):
        used = db.execute(f"SELECT count(*) FROM queries WHERE {store.READS}", (name,)).fetchone()[0]
        datasets.append({
            "name": name, "path": path, "kind": kind, "added_at": added.get(name),
            "rows": store.get_json(db, f"rows:{name}", None), "queries": used,
            "missing": not Path(path).exists() and not any(ch in path for ch in "*?["),
            "notes": [{"column": col, "note": text} for _t, col, text in store.notes(db, name)],
            "merges": _merge_lines(store.merges(db, name)),
            "issues": store.get_json(db, f"issues:{name}", []),
            "health": store.get_json(db, f"health:{name}", None),
        })
    pending = [{"dataset": d, "column": c, "from": a, "to": b} for d, _t, c, a, b in store.pending_merges(db)]
    return {
        "version": _version(), "learn": learn,
        "predict": learn and store.get_setting(db, "predict", "off") == "on",
        "learn_style": store.get_setting(db, "learn_style", "plain"),
        "predictions": store.get_json(db, "predictions", {"asked": 0, "close": 0}),
        "datasets": datasets, "pending": pending,
        "metrics": [{"name": n, "expression": e} for n, e in store.metrics(db).items()],
        "about": store.get_setting(db, "about_card", "") != "hidden",
    }


@router.get("/queries")
def queries(dataset: str | None = None, limit: int = 30):
    db = _db()
    limit = max(1, min(limit, 100))
    if dataset:
        records = store.queries_for(db, dataset, limit)[::-1]
    else:
        records = store.recent_query_records(db, limit)
    out = []
    for q in records:
        q["total_rows"] = len(q["rows"])
        chart = report.chart_data(q)  # heatmap, histogram or scatter, from all rows; the page draws it
        if chart:
            q["chart"] = chart
        q["rows"] = q["rows"][:50]
        out.append(q)
    return {"queries": out}


@router.get("/queries/{qid}/explain")
def explain(qid: str):
    db = _db()
    q = store.get_query(db, qid)
    if q is None:
        raise HTTPException(404, f"No query {qid}.")
    steps = store.get_json(db, f"steps:{q['id']}", [])  # saved when the chat computed them (needs DuckDB)
    plain = ("In plain words:\n" + "\n".join(steps) + "\n\n") if steps else ""
    return {"id": q["id"], "text": plain + learning.explain(q["sql"], q["question"], q["columns"])}


@router.post("/settings")
def settings(body: dict = Body(...)):
    db = _db()
    if "learn" in body:
        store.set_setting(db, "learn", "on" if body["learn"] else "off")
        if not body["learn"]:
            store.set_setting(db, "predict", "off")
    if body.get("learn_style") in ("plain", "sql"):
        store.set_setting(db, "learn_style", body["learn_style"])
    if body.get("hide_about"):
        store.set_setting(db, "about_card", "hidden")
    if "predict" in body:
        if body["predict"] and store.get_setting(db, "learn", "off") != "on":
            raise HTTPException(400, "Turn on learning mode first.")
        store.set_setting(db, "predict", "on" if body["predict"] else "off")
    return summary()


@router.post("/merges/approve")
def approve():
    store.approve_merges(_db())
    return summary()


@router.post("/merges/reject")
def reject():
    store.reject_merges(_db())
    return summary()


def _evict_engine(name):
    with _engines_lock:
        entry = _engines.get(name)
        if entry is None:
            return
        if entry[1].acquire(blocking=False):
            _engines.pop(name, None)
            eng = entry[0]
            entry[0] = None
            entry[1].release()
            if eng is not None:
                eng.close()


@router.post("/datasets/{name}/forget")
def forget(name: str):
    counts = store.forget_dataset(_db(), name)
    _evict_engine(name)
    if not any(counts.values()):
        raise HTTPException(404, f"Nothing saved for {name}.")
    return summary()


@contextmanager
def _page_engine(db, name):
    """The page's engine for one saved file, rebuilt when the file or its merges change. Work on one file
    waits only for other work on that file, so a slow check never blocks the rest of the page."""
    paths = {n: p for n, p, _k in store.datasets(db)}
    if name not in paths:
        raise HTTPException(404, f"No file named {name}.")
    evict = []
    with _engines_lock:
        entry = _engines.setdefault(name, [None, threading.Lock()])
        _engines.move_to_end(name)
        for old in list(_engines)[:-PAGE_ENGINES]:
            if _engines[old][1].acquire(blocking=False):  # never close an engine that is in use
                popped = _engines.pop(old)
                if popped[0] is not None:
                    evict.append(popped[0])
                popped[1].release()
    for old_eng in evict:
        old_eng.close()
    with entry[1]:
        merges = store.merges(db, name)
        eng = entry[0]
        if eng is None or eng.datasets[name][0] != paths[name] or not eng.fresh(name) or eng.merges(name) != merges:
            if eng is not None:
                eng.close()
            eng = engine.Engine(memory_share=PAGE_ENGINES * 2)
            eng.load_scan(paths[name], store.get_json(db, f"scan:{name}"))  # the chat read the whole file already
            eng.attach(paths[name], name, merges=merges)  # refuses private folders, like the chat
            entry[0] = eng
        yield eng


@router.post("/datasets/{name}/check")
def check(name: str):
    """Find data problems and score the file's health; the page asks for this for files not checked yet."""
    db = _db()
    try:
        with _page_engine(db, name) as eng:
            tables = eng.tables(name)
            if len(tables) != 1:
                raise HTTPException(400, f"{name} has {len(tables)} tables; ask in a chat to check one.")
            tools._quality(db, eng, name, tables[0])
    except engine.EngineError as exc:
        raise HTTPException(400, str(exc)) from exc
    return summary()


@router.get("/datasets/{name}/columns")
def columns(name: str):
    db = _db()
    try:
        with _page_engine(db, name) as eng:
            return {"tables": [{"table": ref, "columns": [{"name": c, "type": t, "kind": builder.kind(t)}
                                                          for c, t in eng.schema(engine.sql_ref(ref))]}
                               for ref in eng.tables(name)]}
    except engine.EngineError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/charts")
def chart(body: dict = Body(...)):
    """Build, run and save a chart query from the page's choices; returns its query id."""
    db = _db()
    name = str(body.get("dataset") or "")
    try:
        with _page_engine(db, name) as eng:
            refs = eng.tables(name)
            ref = body.get("table") or refs[0]
            if not isinstance(ref, str) or ref not in refs:
                raise HTTPException(400, f"No table {ref} in {name}.")
            table = engine.sql_ref(ref)
            sql, purpose = builder.build(table, dict(eng.schema(table)), body)
            cols, rows, truncated = eng.query(sql)
    except (engine.EngineError, builder.BuildError) as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"id": store.save_query(db, "desktop", sql, purpose, cols, rows, truncated, datasets=[name])}
