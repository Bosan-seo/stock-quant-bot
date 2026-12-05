"""
Unified SQLite (WAL mode) Storage Engine for AI Quant Bot v2.0.
Tables:
  - settings: key-value user preferences (e.g., analysis_style)
  - watchlist: US & KR tracked tickers
  - portfolio: user holdings with avg_price, quantity, stop_loss, target_price
  - signals: generated buy/sell signals and T+5 / T+20 forward returns

Automatically migrates legacy watchlist.json and user_config.json on first init.
"""
import os
import json
import gzip
import base64
import sqlite3
import logging
import threading
from datetime import datetime
from typing import Dict, Any, List, Optional, Tuple

logger = logging.getLogger(__name__)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DB_PATH = os.path.join(PROJECT_ROOT, "data", "quant_bot.db")
KNOWLEDGE_SEED_PATH = os.path.join(PROJECT_ROOT, "knowledge", "seed_knowledge.json.gz")
LEGACY_WATCHLIST_JSON = os.path.join(PROJECT_ROOT, "watchlist.json")
LEGACY_USER_CONFIG_JSON = os.path.join(PROJECT_ROOT, "user_config.json")

_DB_LOCK = threading.Lock()
_INITIALIZED_PATHS = set()


def get_db_path() -> str:
    """Return active SQLite DB path (supports TEST_DB_PATH override for isolated tests)."""
    return os.environ.get("QUANT_BOT_DB_PATH", DEFAULT_DB_PATH)


def get_connection(db_path: Optional[str] = None) -> sqlite3.Connection:
    """Create a thread-safe SQLite connection configured with WAL mode."""
    target_path = db_path or get_db_path()
    os.makedirs(os.path.dirname(target_path), exist_ok=True)
    conn = sqlite3.connect(target_path, timeout=15.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


def init_db(db_path: Optional[str] = None) -> str:
    """Initialize SQLite schema and migrate legacy JSON files if needed."""
    target_path = db_path or get_db_path()
    with _DB_LOCK:
        conn = get_connection(target_path)
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS watchlist (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    market TEXT NOT NULL,
                    ticker TEXT NOT NULL,
                    name TEXT NOT NULL,
                    added_at TEXT NOT NULL,
                    UNIQUE(market, ticker)
                );

                CREATE TABLE IF NOT EXISTS portfolio (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    market TEXT NOT NULL,
                    ticker TEXT NOT NULL,
                    name TEXT NOT NULL,
                    avg_price REAL NOT NULL,
                    quantity REAL NOT NULL,
                    stop_loss REAL,
                    target_price REAL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(market, ticker)
                );

                CREATE TABLE IF NOT EXISTS signals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    market TEXT NOT NULL,
                    ticker TEXT NOT NULL,
                    name TEXT NOT NULL,
                    grade TEXT NOT NULL,
                    quant_score INTEGER NOT NULL,
                    entry_price REAL NOT NULL,
                    created_at TEXT NOT NULL,
                    price_5d REAL,
                    return_5d REAL,
                    price_20d REAL,
                    return_20d REAL
                );

                CREATE TABLE IF NOT EXISTS knowledge_docs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    filename TEXT NOT NULL,
                    file_type TEXT NOT NULL,
                    file_hash TEXT UNIQUE NOT NULL,
                    char_count INTEGER NOT NULL,
                    image_count INTEGER DEFAULT 0,
                    summary TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS knowledge_chunks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    doc_id INTEGER NOT NULL,
                    chunk_index INTEGER NOT NULL,
                    chunk_type TEXT NOT NULL,
                    content TEXT NOT NULL,
                    embedding BLOB,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(doc_id) REFERENCES knowledge_docs(id) ON DELETE CASCADE
                );
                """
            )
            conn.commit()
            if target_path not in _INITIALIZED_PATHS:
                _migrate_legacy_json(conn, target_path)
                _seed_knowledge_from_bundle(conn, target_path)
                _INITIALIZED_PATHS.add(target_path)
        finally:
            conn.close()
    return target_path


def _migrate_legacy_json(conn: sqlite3.Connection, target_path: str) -> None:
    """Migrate legacy watchlist.json and user_config.json once when tables are empty."""
    # Only auto-migrate for the default DB path (avoid polluting test DBs unless wanted)
    if os.path.abspath(target_path) != os.path.abspath(DEFAULT_DB_PATH):
        return

    now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # 1. Migrate user_config.json -> settings
    cur = conn.execute("SELECT COUNT(*) AS cnt FROM settings")
    if cur.fetchone()["cnt"] == 0 and os.path.exists(LEGACY_USER_CONFIG_JSON):
        try:
            with open(LEGACY_USER_CONFIG_JSON, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            if isinstance(cfg, dict):
                for k, v in cfg.items():
                    conn.execute(
                        "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                        (str(k), str(v)),
                    )
                conn.commit()
                logger.info("Migrated legacy user_config.json to SQLite settings table.")
        except Exception as e:
            logger.warning(f"Legacy user_config.json migration warning: {e}")

    # 2. Migrate watchlist.json -> watchlist
    cur = conn.execute("SELECT COUNT(*) AS cnt FROM watchlist")
    if cur.fetchone()["cnt"] == 0 and os.path.exists(LEGACY_WATCHLIST_JSON):
        try:
            with open(LEGACY_WATCHLIST_JSON, "r", encoding="utf-8") as f:
                wl = json.load(f)
            if isinstance(wl, dict):
                for mkt in ("us", "kr"):
                    for ticker in wl.get(mkt, []):
                        t_clean = str(ticker).strip().upper() if mkt == "us" else str(ticker).strip()
                        if t_clean:
                            conn.execute(
                                "INSERT OR IGNORE INTO watchlist (market, ticker, name, added_at) VALUES (?, ?, ?, ?)",
                                (mkt, t_clean, t_clean, now_iso),
                            )
                conn.commit()
                logger.info("Migrated legacy watchlist.json to SQLite watchlist table.")
        except Exception as e:
            logger.warning(f"Legacy watchlist.json migration warning: {e}")


def ensure_initialized(db_path: Optional[str] = None) -> str:
    """Ensure schema exists for the active DB path."""
    target_path = db_path or get_db_path()
    if target_path not in _INITIALIZED_PATHS or not os.path.exists(target_path):
        init_db(target_path)
    return target_path


# ---------------- Settings Operations ----------------

def get_setting(key: str, default: Optional[str] = None) -> Optional[str]:
    ensure_initialized()
    with _DB_LOCK:
        conn = get_connection()
        try:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default
        finally:
            conn.close()


def set_setting(key: str, value: str) -> bool:
    ensure_initialized()
    with _DB_LOCK:
        conn = get_connection()
        try:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )
            conn.commit()
            return True
        except Exception as e:
            logger.error(f"Failed to set setting {key}: {e}")
            return False
        finally:
            conn.close()


# ---------------- Watchlist Operations ----------------

def db_get_watchlist(market: str = "all") -> List[Dict[str, Any]]:
    ensure_initialized()
    with _DB_LOCK:
        conn = get_connection()
        try:
            if market in ("us", "kr"):
                rows = conn.execute(
                    "SELECT id, market, ticker, name, added_at FROM watchlist WHERE market = ? ORDER BY id ASC",
                    (market,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, market, ticker, name, added_at FROM watchlist ORDER BY market ASC, id ASC"
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def db_add_watchlist(market: str, ticker: str, name: str) -> bool:
    ensure_initialized()
    now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _DB_LOCK:
        conn = get_connection()
        try:
            cur = conn.execute(
                "INSERT OR IGNORE INTO watchlist (market, ticker, name, added_at) VALUES (?, ?, ?, ?)",
                (market.lower(), ticker, name or ticker, now_iso),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()


def db_remove_watchlist(market: str, ticker: str) -> bool:
    ensure_initialized()
    with _DB_LOCK:
        conn = get_connection()
        try:
            cur = conn.execute(
                "DELETE FROM watchlist WHERE market = ? AND ticker = ?",
                (market.lower(), ticker),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()


# ---------------- Portfolio Operations ----------------

def db_upsert_portfolio(
    market: str,
    ticker: str,
    name: str,
    avg_price: float,
    quantity: float,
    stop_loss: Optional[float] = None,
    target_price: Optional[float] = None,
) -> bool:
    ensure_initialized()
    now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _DB_LOCK:
        conn = get_connection()
        try:
            conn.execute(
                """
                INSERT INTO portfolio (market, ticker, name, avg_price, quantity, stop_loss, target_price, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(market, ticker) DO UPDATE SET
                    name = excluded.name,
                    avg_price = excluded.avg_price,
                    quantity = excluded.quantity,
                    stop_loss = COALESCE(excluded.stop_loss, portfolio.stop_loss),
                    target_price = COALESCE(excluded.target_price, portfolio.target_price),
                    updated_at = excluded.updated_at
                """,
                (market.lower(), ticker, name, float(avg_price), float(quantity), stop_loss, target_price, now_iso),
            )
            conn.commit()
            return True
        except Exception as e:
            logger.error(f"Failed to upsert portfolio {ticker}: {e}")
            return False
        finally:
            conn.close()


def db_remove_portfolio(ticker: str, market: Optional[str] = None) -> bool:
    ensure_initialized()
    with _DB_LOCK:
        conn = get_connection()
        try:
            if market:
                cur = conn.execute(
                    "DELETE FROM portfolio WHERE market = ? AND ticker = ?",
                    (market.lower(), ticker),
                )
            else:
                cur = conn.execute(
                    "DELETE FROM portfolio WHERE UPPER(ticker) = UPPER(?) OR UPPER(name) = UPPER(?)",
                    (ticker, ticker),
                )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()


def db_get_portfolio(market: str = "all") -> List[Dict[str, Any]]:
    ensure_initialized()
    with _DB_LOCK:
        conn = get_connection()
        try:
            if market in ("us", "kr"):
                rows = conn.execute(
                    "SELECT * FROM portfolio WHERE market = ? ORDER BY id ASC",
                    (market,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM portfolio ORDER BY market ASC, id ASC").fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


# ---------------- Signals & Backtest Operations ----------------

def db_record_signal(
    market: str,
    ticker: str,
    name: str,
    grade: str,
    quant_score: int,
    entry_price: float,
    dedupe_same_day: bool = True,
) -> Optional[int]:
    """Record a buy/recommend signal (avoiding duplicate entries on the same calendar day)."""
    ensure_initialized()
    today_prefix = datetime.now().strftime("%Y-%m-%d")
    now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _DB_LOCK:
        conn = get_connection()
        try:
            if dedupe_same_day:
                existing = conn.execute(
                    "SELECT id FROM signals WHERE market = ? AND ticker = ? AND created_at LIKE ?",
                    (market.lower(), ticker, f"{today_prefix}%"),
                ).fetchone()
                if existing:
                    return existing["id"]

            cur = conn.execute(
                """
                INSERT INTO signals (market, ticker, name, grade, quant_score, entry_price, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (market.lower(), ticker, name, grade, int(quant_score), float(entry_price), now_iso),
            )
            conn.commit()
            return cur.lastrowid
        except Exception as e:
            logger.error(f"Failed to record signal for {ticker}: {e}")
            return None
        finally:
            conn.close()


def db_get_pending_signals() -> List[Dict[str, Any]]:
    """Return signals missing either price_5d or price_20d."""
    ensure_initialized()
    with _DB_LOCK:
        conn = get_connection()
        try:
            rows = conn.execute(
                "SELECT * FROM signals WHERE price_5d IS NULL OR price_20d IS NULL ORDER BY id ASC"
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def db_update_signal_outcome(
    signal_id: int,
    price_5d: Optional[float] = None,
    return_5d: Optional[float] = None,
    price_20d: Optional[float] = None,
    return_20d: Optional[float] = None,
) -> bool:
    ensure_initialized()
    with _DB_LOCK:
        conn = get_connection()
        try:
            conn.execute(
                """
                UPDATE signals
                SET price_5d = COALESCE(?, price_5d),
                    return_5d = COALESCE(?, return_5d),
                    price_20d = COALESCE(?, price_20d),
                    return_20d = COALESCE(?, return_20d)
                WHERE id = ?
                """,
                (price_5d, return_5d, price_20d, return_20d, signal_id),
            )
            conn.commit()
            return True
        except Exception as e:
            logger.error(f"Failed to update signal {signal_id}: {e}")
            return False
        finally:
            conn.close()


def db_get_signal_stats() -> Dict[str, Any]:
    """Compute aggregated win-rate and average return statistics for T+5 and T+20."""
    ensure_initialized()
    with _DB_LOCK:
        conn = get_connection()
        try:
            total = conn.execute("SELECT COUNT(*) AS cnt FROM signals").fetchone()["cnt"]
            rows_5d = conn.execute(
                "SELECT return_5d FROM signals WHERE return_5d IS NOT NULL"
            ).fetchall()
            rows_20d = conn.execute(
                "SELECT return_20d FROM signals WHERE return_20d IS NOT NULL"
            ).fetchall()
            recent_rows = conn.execute(
                "SELECT market, ticker, name, grade, quant_score, entry_price, created_at, return_5d, return_20d "
                "FROM signals ORDER BY id DESC LIMIT 10"
            ).fetchall()

            def calc_metrics(rets: List[float]) -> Dict[str, Any]:
                if not rets:
                    return {"count": 0, "win_rate": 0.0, "avg_return": 0.0}
                wins = sum(1 for r in rets if r > 0)
                return {
                    "count": len(rets),
                    "win_rate": round((wins / len(rets)) * 100, 1),
                    "avg_return": round(sum(rets) / len(rets), 2),
                }

            return {
                "total_signals": total,
                "t5": calc_metrics([float(r["return_5d"]) for r in rows_5d]),
                "t20": calc_metrics([float(r["return_20d"]) for r in rows_20d]),
                "recent": [dict(r) for r in recent_rows],
            }
        finally:
            conn.close()


# ---------------- Knowledge Base (RAG) Operations ----------------

def _seed_knowledge_from_bundle(conn: sqlite3.Connection, target_path: str) -> None:
    """Seed pre-built knowledge docs/chunks from compressed bundle into default DB when empty."""
    if os.path.abspath(target_path) != os.path.abspath(DEFAULT_DB_PATH):
        return
    if not os.path.exists(KNOWLEDGE_SEED_PATH):
        return

    cur = conn.execute("SELECT COUNT(*) AS cnt FROM knowledge_docs")
    if cur.fetchone()["cnt"] > 0:
        return

    try:
        with gzip.open(KNOWLEDGE_SEED_PATH, "rt", encoding="utf-8") as f:
            bundle = json.load(f)

        doc_id_map: Dict[int, int] = {}
        for doc in bundle.get("docs", []):
            c = conn.execute(
                """
                INSERT OR IGNORE INTO knowledge_docs
                    (filename, file_type, file_hash, char_count, image_count, summary, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    doc["filename"], doc["file_type"], doc["file_hash"],
                    doc["char_count"], doc.get("image_count", 0),
                    doc.get("summary", ""), doc["created_at"],
                ),
            )
            if c.lastrowid:
                doc_id_map[doc["id"]] = c.lastrowid

        for ch in bundle.get("chunks", []):
            new_doc_id = doc_id_map.get(ch["doc_id"])
            if not new_doc_id:
                continue
            emb_blob = base64.b64decode(ch["embedding_b64"]) if ch.get("embedding_b64") else None
            conn.execute(
                """
                INSERT INTO knowledge_chunks (doc_id, chunk_index, chunk_type, content, embedding, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (new_doc_id, ch["chunk_index"], ch["chunk_type"], ch["content"], emb_blob, ch["created_at"]),
            )

        playbook = bundle.get("trading_playbook")
        if playbook:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES ('trading_playbook', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (playbook,),
            )
        conn.commit()
        logger.info(f"Seeded {len(doc_id_map)} knowledge docs from {KNOWLEDGE_SEED_PATH}.")
    except Exception as e:
        logger.warning(f"Knowledge seed import warning: {e}")


def export_knowledge_seed(seed_path: str = KNOWLEDGE_SEED_PATH) -> str:
    """Export knowledge_docs, knowledge_chunks, and trading_playbook to compressed JSON for deployment."""
    ensure_initialized()
    os.makedirs(os.path.dirname(seed_path), exist_ok=True)
    with _DB_LOCK:
        conn = get_connection()
        try:
            docs = [dict(r) for r in conn.execute("SELECT * FROM knowledge_docs ORDER BY id ASC").fetchall()]
            chunk_rows = conn.execute("SELECT * FROM knowledge_chunks ORDER BY id ASC").fetchall()
            chunks = []
            for r in chunk_rows:
                d = dict(r)
                emb = d.pop("embedding", None)
                d["embedding_b64"] = base64.b64encode(emb).decode("ascii") if emb else ""
                chunks.append(d)
            pb_row = conn.execute("SELECT value FROM settings WHERE key = 'trading_playbook'").fetchone()
            playbook = pb_row["value"] if pb_row else ""
        finally:
            conn.close()

    bundle = {"docs": docs, "chunks": chunks, "trading_playbook": playbook}
    with gzip.open(seed_path, "wt", encoding="utf-8") as f:
        json.dump(bundle, f, ensure_ascii=False)
    return seed_path


def import_knowledge_seed_bytes(raw_gz_bytes: bytes) -> Dict[str, Any]:
    """Import compressed knowledge seed JSON (.json.gz) into the active SQLite DB."""
    ensure_initialized()
    bundle = json.loads(gzip.decompress(raw_gz_bytes).decode("utf-8"))
    imported_docs = 0
    imported_chunks = 0

    with _DB_LOCK:
        conn = get_connection()
        try:
            doc_id_map: Dict[int, int] = {}
            for doc in bundle.get("docs", []):
                existing = conn.execute(
                    "SELECT id FROM knowledge_docs WHERE file_hash = ?",
                    (doc["file_hash"],),
                ).fetchone()
                if existing:
                    continue
                c = conn.execute(
                    """
                    INSERT INTO knowledge_docs
                        (filename, file_type, file_hash, char_count, image_count, summary, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        doc["filename"], doc["file_type"], doc["file_hash"],
                        doc["char_count"], doc.get("image_count", 0),
                        doc.get("summary", ""), doc["created_at"],
                    ),
                )
                if c.lastrowid:
                    doc_id_map[doc["id"]] = c.lastrowid
                    imported_docs += 1

            for ch in bundle.get("chunks", []):
                new_doc_id = doc_id_map.get(ch["doc_id"])
                if not new_doc_id:
                    continue
                emb_blob = base64.b64decode(ch["embedding_b64"]) if ch.get("embedding_b64") else None
                conn.execute(
                    """
                    INSERT INTO knowledge_chunks (doc_id, chunk_index, chunk_type, content, embedding, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (new_doc_id, ch["chunk_index"], ch["chunk_type"], ch["content"], emb_blob, ch["created_at"]),
                )
                imported_chunks += 1

            playbook = bundle.get("trading_playbook")
            if playbook:
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES ('trading_playbook', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (playbook,),
                )
            conn.commit()
        finally:
            conn.close()

    return {
        "status": "seed_imported",
        "docs_imported": imported_docs,
        "chunks_imported": imported_chunks,
    }


def db_get_knowledge_doc_by_hash(file_hash: str) -> Optional[Dict[str, Any]]:
    ensure_initialized()
    with _DB_LOCK:
        conn = get_connection()
        try:
            row = conn.execute("SELECT * FROM knowledge_docs WHERE file_hash = ?", (file_hash,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()


def db_insert_knowledge_doc(
    filename: str,
    file_type: str,
    file_hash: str,
    char_count: int,
    image_count: int,
    summary: str,
    chunks: List[Dict[str, Any]],
) -> int:
    ensure_initialized()
    now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _DB_LOCK:
        conn = get_connection()
        try:
            # Replace if filename exists with old hash or insert fresh
            cur = conn.execute(
                """
                INSERT INTO knowledge_docs (filename, file_type, file_hash, char_count, image_count, summary, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (filename, file_type, file_hash, char_count, image_count, summary, now_iso),
            )
            doc_id = cur.lastrowid
            for idx, ch in enumerate(chunks):
                conn.execute(
                    """
                    INSERT INTO knowledge_chunks (doc_id, chunk_index, chunk_type, content, embedding, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (doc_id, idx, ch.get("chunk_type", "text"), ch["content"], ch.get("embedding"), now_iso),
                )
            conn.commit()
            return doc_id
        finally:
            conn.close()


def db_list_knowledge_docs() -> List[Dict[str, Any]]:
    ensure_initialized()
    with _DB_LOCK:
        conn = get_connection()
        try:
            rows = conn.execute(
                """
                SELECT d.*, COUNT(c.id) AS chunk_count
                FROM knowledge_docs d
                LEFT JOIN knowledge_chunks c ON c.doc_id = d.id
                GROUP BY d.id
                ORDER BY d.id ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def db_load_all_knowledge_chunks() -> List[Dict[str, Any]]:
    ensure_initialized()
    with _DB_LOCK:
        conn = get_connection()
        try:
            rows = conn.execute(
                """
                SELECT c.id, c.doc_id, d.filename, c.chunk_index, c.chunk_type, c.content, c.embedding
                FROM knowledge_chunks c
                JOIN knowledge_docs d ON d.id = c.doc_id
                ORDER BY c.id ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()
