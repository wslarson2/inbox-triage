"""Search by meaning. Every message gets a small local embedding (bge-small, CPU,
via fastembed/onnxruntime — nothing leaves the server). Results are blended with
the keyword search (reciprocal-rank fusion), so exact words still win when they match.
"""
import os
import threading
import time

import numpy as np

MODEL = os.environ.get("EMBED_MODEL", "BAAI/bge-small-en-v1.5")
CACHE = os.environ.get("EMBED_CACHE", "/data/models")
BATCH = 64

_model = None
_lock = threading.Lock()
_index = {"ids": np.zeros(0, dtype=np.int64), "vecs": np.zeros((0, 384), dtype=np.float32), "loaded": False}
state = {"ready": False, "error": None, "embedded": 0}

SCHEMA = "CREATE TABLE IF NOT EXISTS embeddings (message_id INTEGER PRIMARY KEY REFERENCES messages (id) ON DELETE CASCADE, vec BLOB NOT NULL)"


def model():
    global _model
    if _model is None:
        from fastembed import TextEmbedding
        os.makedirs(CACHE, exist_ok=True)
        _model = TextEmbedding(MODEL, cache_dir=CACHE, threads=2)
    return _model


def _norm(v: np.ndarray) -> np.ndarray:
    v = np.asarray(v, dtype=np.float32)
    n = np.linalg.norm(v, axis=-1, keepdims=True)
    return v / np.maximum(n, 1e-9)


def doc_text(m: dict) -> str:
    who = m.get("sender_name") or m.get("sender") or ""
    if m.get("source") == "sms":
        head = f"Text {'from Scott to' if m.get('direction') == 'out' else 'from'} {who if m.get('direction') != 'out' else (m.get('recipients') or '')}"
    else:
        head = f"Email from {who}: {m.get('subject') or ''}"
    return f"{head}\n{m.get('summary') or ''}\n{(m.get('body') or '')[:800]}".strip()


def load(con):
    con.execute(SCHEMA)
    rows = con.execute("SELECT message_id, vec FROM embeddings").fetchall()
    with _lock:
        if rows:
            _index["ids"] = np.array([r[0] for r in rows], dtype=np.int64)
            _index["vecs"] = np.vstack([np.frombuffer(r[1], dtype=np.float32) for r in rows])
        _index["loaded"] = True
    state["embedded"] = len(rows)


def embed_pending(con, n: int = BATCH) -> int:
    rows = [dict(r) for r in con.execute(
        "SELECT m.* FROM messages m LEFT JOIN embeddings e ON e.message_id=m.id "
        "WHERE e.message_id IS NULL ORDER BY m.ts DESC LIMIT ?", (n,))]
    if not rows:
        return 0
    vecs = _norm(np.array(list(model().embed([doc_text(r) for r in rows], batch_size=32))))
    con.executemany("INSERT OR REPLACE INTO embeddings (message_id, vec) VALUES (?, ?)",
                    [(r["id"], v.tobytes()) for r, v in zip(rows, vecs)])
    con.commit()
    with _lock:
        _index["ids"] = np.concatenate([_index["ids"], np.array([r["id"] for r in rows], dtype=np.int64)])
        _index["vecs"] = np.vstack([_index["vecs"], vecs]) if len(_index["vecs"]) else vecs
    state["embedded"] += len(rows)
    return len(rows)


def nearest(query: str, k: int = 100) -> list[int]:
    with _lock:
        ids, vecs = _index["ids"], _index["vecs"]
    if not len(ids) or not query.strip():
        return []
    q = _norm(np.array(list(model().query_embed([query]))[0]))
    scores = vecs @ q
    top = np.argsort(-scores)[:k]
    return [int(ids[i]) for i in top if scores[i] > 0.35]


def loop(db_connect):
    con = db_connect()
    try:
        load(con)
        model()
        state["ready"] = True
    except Exception as e:
        state["error"] = f"{type(e).__name__}: {e}"
        print(f"[semantic] disabled: {state['error']}", flush=True)
        return
    while True:
        try:
            if not embed_pending(con):
                time.sleep(30)
        except Exception as e:
            state["error"] = f"{type(e).__name__}: {e}"
            time.sleep(120)
