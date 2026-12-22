import gc
import hashlib
import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlalchemy import text
from sqlalchemy.engine import Engine

from ..core.config import settings
from .firestore_client import FirestoreRestClient

META_COLLECTION = "iptv_meta"
MOVIE_CHUNKS_COLLECTION = "iptv_movie_chunks"
SERIES_CHUNKS_COLLECTION = "iptv_series_chunks"
EPISODE_CHUNKS_COLLECTION = "iptv_episode_chunks"

ALL_TABLES = (
    "categories",
    "custom_sources",
    "sync_schedules",
    "users",
    "channels",
    "series",
    "movies",
    "episodes",
)

TABLE_COLUMNS: Dict[str, List[str]] = {
    "categories": ["id", "name", "source", "type", "order", "target_url", "sync_subtitles"],
    "custom_sources": [
        "id", "name", "display_name", "type", "url", "username", "password",
        "item_selector", "title_selector", "link_selector", "image_selector",
        "next_selector", "ruleset_yaml", "requires_resolver", "enabled",
    ],
    "sync_schedules": [
        "id", "time", "sources", "sync_movies", "sync_series", "max_pages", "enabled", "series_ids",
    ],
    "users": [
        "id", "username", "password", "role", "status", "exp_date", "max_connections", "created_at",
    ],
    "channels": [
        "id", "name", "stream_url", "logo", "category_id", "source",
        "external_id", "channel_number", "added_at",
    ],
    "series": [
        "id", "title", "plot", "cover", "rating", "genre", "releaseDate",
        "category_id", "stream_url", "source", "external_id", "last_modified",
    ],
    "movies": [
        "id", "title", "stream_url", "thumbnail", "category_id", "source",
        "external_id", "added_at", "year", "rating", "plot", "genre",
        "container_extension", "subtitle_url",
    ],
    "episodes": [
        "id", "series_id", "title", "season_number", "episode_number",
        "stream_url", "thumbnail", "external_id", "added_at",
        "container_extension", "plot", "rating", "duration",
    ],
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha1(text_val: str) -> str:
    return hashlib.sha1(text_val.encode("utf-8")).hexdigest()


def _normalize_row(table: str, row: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for col in TABLE_COLUMNS[table]:
        v = row.get(col)
        if isinstance(v, datetime):
            v = v.isoformat()
        out[col] = v
    return out


def pack_rows_into_chunks(
    rows: List[Dict[str, Any]],
    max_bytes: Optional[int] = None,
    group_by_key: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Packs a list of dicts into compact JSON string chunks, each guaranteed <= max_bytes
    (default 420 KB, well under Firestore's 1 MiB document limit).
    """
    limit = max_bytes or settings.FIRESTORE_MAX_CHUNK_BYTES
    if not rows:
        return []

    if group_by_key:
        rows = sorted(rows, key=lambda r: (r.get(group_by_key) or 0, r.get("season_number") or 0, r.get("episode_number") or 0, r.get("id") or 0))
    else:
        rows = sorted(rows, key=lambda r: r.get("id") or 0)

    chunks: List[Dict[str, Any]] = []
    cur_items: List[Dict[str, Any]] = []
    cur_bytes = 2  # "[]"

    def flush_chunk():
        nonlocal cur_items, cur_bytes
        if not cur_items:
            return
        chunk_id = f"chunk_{len(chunks):04d}"
        payload = json.dumps(cur_items, ensure_ascii=False, separators=(",", ":"))
        ids = [it.get("id") for it in cur_items if it.get("id") is not None]
        meta: Dict[str, Any] = {
            "chunk_id": chunk_id,
            "count": len(cur_items),
            "min_id": min(ids) if ids else 0,
            "max_id": max(ids) if ids else 0,
            "hash": _sha1(payload),
            "updated_at": _now_iso(),
            "payload": payload,
        }
        if group_by_key:
            meta["series_ids"] = sorted({int(it[group_by_key]) for it in cur_items if it.get(group_by_key) is not None})
        chunks.append(meta)
        cur_items = []
        cur_bytes = 2

    for item in rows:
        encoded = json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        item_len = len(encoded) + 1  # comma
        if cur_items and (cur_bytes + item_len > limit):
            flush_chunk()
        cur_items.append(item)
        cur_bytes += item_len

    flush_chunk()
    return chunks


def build_episode_index(episode_chunks: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """
    Builds a compact lookup index:
      { "<series_id>": { "c": ["chunk_0001", ...], "e": 24, "s": 2 } }
    so both the Web Dashboard and Python can fetch a series' episodes in 1-2 reads
    and show episode/season counts on the Series table without loading 59k episodes.
    """
    per_series_chunks: Dict[int, List[str]] = {}
    per_series_ep_count: Dict[int, int] = {}
    per_series_seasons: Dict[int, Set[int]] = {}

    for ch in episode_chunks:
        cid = ch["chunk_id"]
        items = json.loads(ch["payload"])
        for ep in items:
            sid = ep.get("series_id")
            if sid is None:
                continue
            sid_int = int(sid)
            if sid_int not in per_series_chunks:
                per_series_chunks[sid_int] = []
                per_series_ep_count[sid_int] = 0
                per_series_seasons[sid_int] = set()
            if cid not in per_series_chunks[sid_int]:
                per_series_chunks[sid_int].append(cid)
            per_series_ep_count[sid_int] += 1
            if ep.get("season_number") is not None:
                per_series_seasons[sid_int].add(int(ep["season_number"]))

    index: Dict[str, Dict[str, Any]] = {}
    for sid_int, cids in per_series_chunks.items():
        index[str(sid_int)] = {
            "c": cids,
            "e": per_series_ep_count[sid_int],
            "s": len(per_series_seasons[sid_int]) or 1,
        }
    return index


def compute_stats_and_next_ids(all_data: Dict[str, List[Dict[str, Any]]]) -> Tuple[Dict[str, Any], Dict[str, int]]:
    movies = all_data.get("movies", [])
    series = all_data.get("series", [])
    episodes = all_data.get("episodes", [])
    channels = all_data.get("channels", [])
    categories = all_data.get("categories", [])

    movies_by_source: Dict[str, int] = {}
    movie_cat_counts: Dict[int, int] = {}
    for m in movies:
        src = m.get("source") or "unknown"
        movies_by_source[src] = movies_by_source.get(src, 0) + 1
        cid = m.get("category_id")
        if cid is not None:
            movie_cat_counts[int(cid)] = movie_cat_counts.get(int(cid), 0) + 1

    series_cat_counts: Dict[int, int] = {}
    for s in series:
        cid = s.get("category_id")
        if cid is not None:
            series_cat_counts[int(cid)] = series_cat_counts.get(int(cid), 0) + 1

    channel_cat_counts: Dict[int, int] = {}
    for ch in channels:
        cid = ch.get("category_id")
        if cid is not None:
            channel_cat_counts[int(cid)] = channel_cat_counts.get(int(cid), 0) + 1

    category_counts: Dict[str, int] = {}
    for cat in categories:
        cid = cat.get("id")
        if cid is None:
            continue
        cid_int = int(cid)
        ctype = cat.get("type") or "movie"
        if ctype == "series":
            category_counts[str(cid_int)] = series_cat_counts.get(cid_int, 0)
        elif ctype == "live":
            category_counts[str(cid_int)] = channel_cat_counts.get(cid_int, 0)
        else:
            category_counts[str(cid_int)] = movie_cat_counts.get(cid_int, 0)

    stats = {
        "movies_total": len(movies),
        "movies_by_source": movies_by_source,
        "series_total": len(series),
        "episodes_total": len(episodes),
        "channels_total": len(channels),
        "categories_total": len(categories),
        "category_counts": category_counts,
    }

    next_ids: Dict[str, int] = {}
    for tbl in ALL_TABLES:
        rows = all_data.get(tbl, [])
        max_id = max((int(r["id"]) for r in rows if r.get("id") is not None), default=0)
        next_ids[tbl] = max_id + 1

    return stats, next_ids


class FirestoreSyncEngine:
    """
    Bidirectional sync engine between Firestore (cloud single source of truth) and
    the Python backend's fast in-memory SQLite query engine.
    - Cold start: downloads ~139 compact chunk docs in ~2-3s (0.28% of daily free reads).
    - Writes: tracks dirty tables and compares chunk hashes so only changed chunks write.
    - Remote edits from Firebase Web Dashboard: polls iptv_meta/state (1 read every 30s)
      and selectively reloads only tables whose version increased.
    """

    def __init__(self, client: Optional[FirestoreRestClient] = None):
        self.client = client or FirestoreRestClient()
        self.engine: Optional[Engine] = None
        self._lock = threading.RLock()
        self._dirty_tables: Set[str] = set()
        self._flush_timer: Optional[threading.Timer] = None
        self._stop_event = threading.Event()
        self._poll_thread: Optional[threading.Thread] = None
        self._suppress_dirty = False
        self._is_bootstrapped = False
        self._bulk_sync_active = False
        self._preserved_settings_extra: Dict[str, Any] = {}

        # Track last-synced hashes and versions to avoid redundant writes/reads
        self._known_catalog_version: int = 0
        self._known_chunk_versions: Dict[str, int] = {t: 0 for t in ALL_TABLES}
        self._known_chunk_versions["settings"] = 0
        self._known_doc_hashes: Dict[str, str] = {}
        self._known_chunk_lists: Dict[str, List[str]] = {
            "movies": [],
            "series": [],
            "episodes": [],
        }

    def attach_engine(self, engine: Engine) -> None:
        self.engine = engine

    def _read_table_rows(self, table: str) -> List[Dict[str, Any]]:
        assert self.engine is not None
        cols = TABLE_COLUMNS[table]
        quoted_cols = ", ".join(f'"{c}"' for c in cols)
        with self.engine.connect() as conn:
            result = conn.execute(text(f'SELECT {quoted_cols} FROM "{table}" ORDER BY id ASC'))
            rows = []
            for r in result.fetchall():
                d = {cols[i]: r[i] for i in range(len(cols))}
                rows.append(_normalize_row(table, d))
            return rows

    def _replace_table_rows(self, table: str, rows: List[Dict[str, Any]]) -> None:
        assert self.engine is not None
        cols = TABLE_COLUMNS[table]
        quoted_cols = ", ".join(f'"{c}"' for c in cols)
        placeholders = ", ".join(f":c{i}" for i in range(len(cols)))
        insert_sql = text(f'INSERT OR REPLACE INTO "{table}" ({quoted_cols}) VALUES ({placeholders})')

        prev_suppress = self._suppress_dirty
        self._suppress_dirty = True
        try:
            with self.engine.begin() as conn:
                conn.execute(text(f'DELETE FROM "{table}"'))
                if rows:
                    batch_params = []
                    for r in rows:
                        params = {}
                        for i, col in enumerate(cols):
                            params[f"c{i}"] = r.get(col)
                        batch_params.append(params)
                    # Insert in batches of 1000 for speed
                    for i in range(0, len(batch_params), 1000):
                        conn.execute(insert_sql, batch_params[i : i + 1000])
        finally:
            self._suppress_dirty = prev_suppress

    def _fetch_chunks_parallel(self, collection: str, chunk_ids: List[str]) -> Tuple[List[Dict[str, Any]], Dict[str, str]]:
        if not chunk_ids:
            return [], {}

        def fetch_one(cid: str):
            return cid, self.client.get_doc(collection, cid)

        rows: List[Dict[str, Any]] = []
        hashes: Dict[str, str] = {}
        with ThreadPoolExecutor(max_workers=min(10, len(chunk_ids))) as pool:
            for cid, doc in pool.map(fetch_one, chunk_ids):
                if not doc:
                    continue
                payload = doc.get("payload", "[]")
                hashes[f"{collection}/{cid}"] = doc.get("hash") or _sha1(payload)
                try:
                    items = json.loads(payload)
                    if isinstance(items, list):
                        rows.extend(items)
                except Exception as e:
                    print(f"WARNING: Failed to parse {collection}/{cid}: {e}")
        return rows, hashes

    def _load_meta_table(self, doc_id: str) -> Tuple[List[Dict[str, Any]], str]:
        doc = self.client.get_doc(META_COLLECTION, doc_id)
        if not doc:
            return [], ""
        payload = doc.get("payload", "[]")
        doc_hash = doc.get("hash") or _sha1(payload)
        try:
            items = json.loads(payload)
            return (items if isinstance(items, list) else []), doc_hash
        except Exception as e:
            print(f"WARNING: Failed to parse {META_COLLECTION}/{doc_id}: {e}")
            return [], doc_hash

    def _compute_stats_and_next_ids_sql(self) -> Tuple[Dict[str, Any], Dict[str, int]]:
        """Computes exact overview stats and next_ids using SQL aggregates (zero RAM overhead)."""
        assert self.engine is not None
        with self.engine.connect() as conn:
            movies_total = int(conn.execute(text("SELECT COUNT(*) FROM movies")).scalar() or 0)
            series_total = int(conn.execute(text("SELECT COUNT(*) FROM series")).scalar() or 0)
            episodes_total = int(conn.execute(text("SELECT COUNT(*) FROM episodes")).scalar() or 0)
            channels_total = int(conn.execute(text("SELECT COUNT(*) FROM channels")).scalar() or 0)
            categories_total = int(conn.execute(text("SELECT COUNT(*) FROM categories")).scalar() or 0)

            movies_by_source: Dict[str, int] = {}
            for src, cnt in conn.execute(text("SELECT COALESCE(source, 'unknown'), COUNT(*) FROM movies GROUP BY source")):
                movies_by_source[str(src or "unknown")] = int(cnt)

            movie_cat_counts = {
                int(cid): int(cnt)
                for cid, cnt in conn.execute(text("SELECT category_id, COUNT(*) FROM movies WHERE category_id IS NOT NULL GROUP BY category_id"))
            }
            series_cat_counts = {
                int(cid): int(cnt)
                for cid, cnt in conn.execute(text("SELECT category_id, COUNT(*) FROM series WHERE category_id IS NOT NULL GROUP BY category_id"))
            }
            channel_cat_counts = {
                int(cid): int(cnt)
                for cid, cnt in conn.execute(text("SELECT category_id, COUNT(*) FROM channels WHERE category_id IS NOT NULL GROUP BY category_id"))
            }

            category_counts: Dict[str, int] = {}
            for cid, ctype in conn.execute(text("SELECT id, COALESCE(type, 'movie') FROM categories")):
                cid_int = int(cid)
                if ctype == "series":
                    category_counts[str(cid_int)] = series_cat_counts.get(cid_int, 0)
                elif ctype == "live":
                    category_counts[str(cid_int)] = channel_cat_counts.get(cid_int, 0)
                else:
                    category_counts[str(cid_int)] = movie_cat_counts.get(cid_int, 0)

            next_ids: Dict[str, int] = {}
            for tbl in ALL_TABLES:
                max_id = conn.execute(text(f'SELECT COALESCE(MAX(id), 0) FROM "{tbl}"')).scalar() or 0
                next_ids[tbl] = int(max_id) + 1

        stats = {
            "movies_total": movies_total,
            "movies_by_source": movies_by_source,
            "series_total": series_total,
            "episodes_total": episodes_total,
            "channels_total": channels_total,
            "categories_total": categories_total,
            "category_counts": category_counts,
        }
        return stats, next_ids

    def _insert_table_rows_batch(self, table: str, rows: List[Dict[str, Any]]) -> None:
        if not rows:
            return
        assert self.engine is not None
        cols = TABLE_COLUMNS[table]
        quoted_cols = ", ".join(f'"{c}"' for c in cols)
        placeholders = ", ".join(f":c{i}" for i in range(len(cols)))
        insert_sql = text(f'INSERT OR REPLACE INTO "{table}" ({quoted_cols}) VALUES ({placeholders})')

        prev_suppress = self._suppress_dirty
        self._suppress_dirty = True
        try:
            with self.engine.begin() as conn:
                batch_params = [{f"c{i}": r.get(col) for i, col in enumerate(cols)} for r in rows]
                for i in range(0, len(batch_params), 500):
                    conn.execute(insert_sql, batch_params[i : i + 500])
        finally:
            self._suppress_dirty = prev_suppress

    def _stream_chunks_into_table(self, table: str, collection: str, chunk_ids: List[str]) -> Tuple[int, Dict[str, str]]:
        """Streams chunk documents into SQLite a few at a time so peak RAM stays <90 MB."""
        assert self.engine is not None
        prev_suppress = self._suppress_dirty
        self._suppress_dirty = True
        try:
            with self.engine.begin() as conn:
                conn.execute(text(f'DELETE FROM "{table}"'))
        finally:
            self._suppress_dirty = prev_suppress

        if not chunk_ids:
            return 0, {}

        total_rows = 0
        hashes: Dict[str, str] = {}
        batch_size = 4  # Keep at most 4 chunks (~1.6 MB) in RAM concurrently

        def fetch_one(cid: str):
            return cid, self.client.get_doc(collection, cid)

        with ThreadPoolExecutor(max_workers=batch_size) as pool:
            for i in range(0, len(chunk_ids), batch_size):
                slice_ids = chunk_ids[i : i + batch_size]
                for cid, doc in pool.map(fetch_one, slice_ids):
                    if not doc:
                        continue
                    payload = doc.get("payload", "[]")
                    hashes[f"{collection}/{cid}"] = doc.get("hash") or _sha1(payload)
                    try:
                        items = json.loads(payload)
                        if isinstance(items, list) and items:
                            self._insert_table_rows_batch(table, items)
                            total_rows += len(items)
                    except Exception as e:
                        print(f"WARNING: Failed to parse {collection}/{cid}: {e}")
        gc.collect()
        return total_rows, hashes

    def _load_settings_doc(self) -> None:
        doc = self.client.get_doc(META_COLLECTION, "settings")
        if not doc:
            return
        if doc.get("app_name"):
            settings.APP_NAME = str(doc["app_name"])
        if doc.get("port"):
            try:
                settings.PORT = int(doc["port"])
            except Exception:
                pass
        if doc.get("user_agent"):
            settings.USER_AGENT = str(doc["user_agent"])
        if doc.get("default_referer"):
            settings.DEFAULT_REFERER = str(doc["default_referer"])
        if doc.get("backend_url"):
            settings.BACKEND_URL = str(doc["backend_url"])
        if doc.get("timezone"):
            settings.TIMEZONE = str(doc["timezone"])
        if doc.get("allowed_admin_emails"):
            val = doc["allowed_admin_emails"]
            if isinstance(val, list):
                settings.ALLOWED_ADMIN_EMAILS = ",".join(str(x) for x in val if x)
            else:
                settings.ALLOWED_ADMIN_EMAILS = str(val)
        # Preserve any extra web-side fields (e.g. backend_url, allowed_admin_emails, timezone)
        for k, v in doc.items():
            if k not in ("_doc_id", "version", "app_name", "port", "user_agent", "default_referer", "updated_at"):
                self._preserved_settings_extra[k] = v

    def set_bulk_sync_active(self, active: bool) -> None:
        with self._lock:
            self._bulk_sync_active = active
            if not active and self._dirty_tables:
                if self._flush_timer:
                    self._flush_timer.cancel()
                    self._flush_timer = None
                threading.Thread(target=self.flush_dirty, daemon=True).start()

    def bootstrap_from_firestore(self) -> bool:
        """
        Loads the complete database from Firestore into the attached SQLAlchemy engine.
        Returns True if Firestore had existing data, False if Firestore was empty.
        """
        assert self.engine is not None
        t0 = time.time()
        try:
            state = self.client.get_doc(META_COLLECTION, "state")
        except Exception as e:
            print(f"WARNING: Could not connect to Firestore on startup: {e}")
            return False

        if not state:
            print("INFO: Firestore database has no iptv_meta/state yet (empty database).")
            self._is_bootstrapped = True
            return False

        with self._lock:
            self._known_catalog_version = int(state.get("catalog_version") or 1)
            cv = state.get("chunk_versions") or {}
            for k in list(self._known_chunk_versions.keys()):
                self._known_chunk_versions[k] = int(cv.get(k) or 1)

            movie_chunks = list(state.get("movie_chunks") or [])
            series_chunks = list(state.get("series_chunks") or [])
            episode_chunks = list(state.get("episode_chunks") or [])
            self._known_chunk_lists = {
                "movies": movie_chunks,
                "series": series_chunks,
                "episodes": episode_chunks,
            }

            # Load singleton tables in parallel
            meta_tables = ["categories", "custom_sources", "sync_schedules", "users", "channels"]
            with ThreadPoolExecutor(max_workers=6) as pool:
                meta_futures = {t: pool.submit(self._load_meta_table, t) for t in meta_tables}
                settings_fut = pool.submit(self._load_settings_doc)
                for t, fut in meta_futures.items():
                    rows, h = fut.result()
                    self._known_doc_hashes[f"{META_COLLECTION}/{t}"] = h
                    self._replace_table_rows(t, rows)
                settings_fut.result()

            # Load chunked tables with streaming low-RAM inserts
            series_count, s_hashes = self._stream_chunks_into_table("series", SERIES_CHUNKS_COLLECTION, series_chunks)
            self._known_doc_hashes.update(s_hashes)

            movie_count, m_hashes = self._stream_chunks_into_table("movies", MOVIE_CHUNKS_COLLECTION, movie_chunks)
            self._known_doc_hashes.update(m_hashes)

            episode_count, e_hashes = self._stream_chunks_into_table("episodes", EPISODE_CHUNKS_COLLECTION, episode_chunks)
            self._known_doc_hashes.update(e_hashes)

            self._is_bootstrapped = True
            elapsed = time.time() - t0
            print(
                f"INFO: Bootstrapped from Firestore ({settings.FIREBASE_PROJECT_ID}) in {elapsed:.2f}s "
                f"[movies={movie_count}, series={series_count}, episodes={episode_count}]"
            )
            return True

    def mark_dirty(self, tables: Set[str], immediate: bool = False) -> None:
        if self._suppress_dirty or not tables:
            return
        with self._lock:
            self._dirty_tables.update(tables)
            if immediate:
                if self._flush_timer:
                    self._flush_timer.cancel()
                    self._flush_timer = None
                threading.Thread(target=self.flush_dirty, daemon=True).start()
                return
            if self._flush_timer is None:
                # Batch longer (30s) during active crawler sync to prevent RAM spikes & save free-tier writes
                delay = 30.0 if self._bulk_sync_active else settings.FIRESTORE_FLUSH_DEBOUNCE_SECONDS
                self._flush_timer = threading.Timer(delay, self._timer_flush_callback)
                self._flush_timer.daemon = True
                self._flush_timer.start()

    def _timer_flush_callback(self) -> None:
        with self._lock:
            self._flush_timer = None
        self.flush_dirty()

    def flush_dirty(self, force_tables: Optional[Set[str]] = None) -> int:
        """
        Flushes all dirty tables to Firestore using content-hash diffing so
        unchanged chunk documents are skipped (minimizing free-tier writes).
        Returns the total number of Firestore write/delete ops performed.
        """
        if self.engine is None:
            return 0

        with self._lock:
            if force_tables:
                tables_to_flush = set(force_tables)
                self._dirty_tables.difference_update(force_tables)
            else:
                tables_to_flush = set(self._dirty_tables)
                self._dirty_tables.clear()

        if not tables_to_flush:
            return 0

        try:
            with self._lock:
                writes: List[Dict[str, Any]] = []
                now_iso = _now_iso()

                # Compute exact stats & next_ids via SQL aggregates (0 MB Python dict overhead!)
                stats, next_ids = self._compute_stats_and_next_ids_sql()

                # Singleton meta tables (read ONLY dirty tables)
                for t in ("categories", "custom_sources", "sync_schedules", "users", "channels"):
                    if t in tables_to_flush:
                        rows = self._read_table_rows(t)
                        payload = json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
                        h = _sha1(payload)
                        key = f"{META_COLLECTION}/{t}"
                        if self._known_doc_hashes.get(key) != h:
                            self._known_chunk_versions[t] = self._known_chunk_versions.get(t, 0) + 1
                            writes.append({
                                "op": "set",
                                "collection": META_COLLECTION,
                                "doc_id": t,
                                "data": {
                                    "version": self._known_chunk_versions[t],
                                    "count": len(rows),
                                    "hash": h,
                                    "updated_at": now_iso,
                                    "payload": payload,
                                },
                            })
                            self._known_doc_hashes[key] = h

                # Settings doc (preserve backend_url, timezone, allowed_admin_emails)
                if "settings" in tables_to_flush:
                    self._known_chunk_versions["settings"] = self._known_chunk_versions.get("settings", 0) + 1
                    allowed_emails = [
                        e.strip().lower()
                        for e in str(settings.ALLOWED_ADMIN_EMAILS or "").split(",")
                        if e.strip()
                    ]
                    settings_data = {
                        **self._preserved_settings_extra,
                        "version": self._known_chunk_versions["settings"],
                        "app_name": settings.APP_NAME,
                        "port": settings.PORT,
                        "user_agent": settings.USER_AGENT,
                        "default_referer": settings.DEFAULT_REFERER,
                        "backend_url": settings.BACKEND_URL,
                        "timezone": settings.TIMEZONE,
                        "allowed_admin_emails": allowed_emails or ["bahaa.hosary@gmail.com"],
                        "updated_at": now_iso,
                    }
                    writes.append({
                        "op": "set",
                        "collection": META_COLLECTION,
                        "doc_id": "settings",
                        "data": settings_data,
                    })

                # Chunked tables helper (read ONLY dirty chunked tables!)
                chunked_specs = [
                    ("movies", MOVIE_CHUNKS_COLLECTION, None),
                    ("series", SERIES_CHUNKS_COLLECTION, None),
                    ("episodes", EPISODE_CHUNKS_COLLECTION, "series_id"),
                ]
                for tbl, coll, group_key in chunked_specs:
                    if tbl not in tables_to_flush:
                        continue
                    rows = self._read_table_rows(tbl)
                    new_chunks = pack_rows_into_chunks(rows, group_by_key=group_key)
                    del rows
                    gc.collect()
                    new_ids = [ch["chunk_id"] for ch in new_chunks]
                    old_ids = list(self._known_chunk_lists.get(tbl, []))
                    changed_any = False

                    for ch in new_chunks:
                        cid = ch["chunk_id"]
                        key = f"{coll}/{cid}"
                        if self._known_doc_hashes.get(key) != ch["hash"]:
                            writes.append({
                                "op": "set",
                                "collection": coll,
                                "doc_id": cid,
                                "data": ch,
                            })
                            self._known_doc_hashes[key] = ch["hash"]
                            changed_any = True

                    for stale_id in set(old_ids) - set(new_ids):
                        writes.append({
                            "op": "delete",
                            "collection": coll,
                            "doc_id": stale_id,
                        })
                        self._known_doc_hashes.pop(f"{coll}/{stale_id}", None)
                        changed_any = True

                    if tbl == "episodes" and (changed_any or not old_ids):
                        ep_index = build_episode_index(new_chunks)
                        ep_idx_payload = json.dumps(ep_index, ensure_ascii=False, separators=(",", ":"))
                        writes.append({
                            "op": "set",
                            "collection": META_COLLECTION,
                            "doc_id": "episode_index",
                            "data": {
                                "version": self._known_chunk_versions.get("episodes", 0) + 1,
                                "hash": _sha1(ep_idx_payload),
                                "updated_at": now_iso,
                                "payload": ep_idx_payload,
                            },
                        })

                    if changed_any or new_ids != old_ids:
                        self._known_chunk_versions[tbl] = self._known_chunk_versions.get(tbl, 0) + 1
                    self._known_chunk_lists[tbl] = new_ids

                if not writes:
                    return 0

                self._known_catalog_version += 1
                writes.append({
                    "op": "set",
                    "collection": META_COLLECTION,
                    "doc_id": "state",
                    "data": {
                        "schema_version": 1,
                        "catalog_version": self._known_catalog_version,
                        "updated_at": now_iso,
                        "updated_by": "python",
                        "next_ids": next_ids,
                        "stats": stats,
                        "chunk_versions": dict(self._known_chunk_versions),
                        "movie_chunks": list(self._known_chunk_lists["movies"]),
                        "series_chunks": list(self._known_chunk_lists["series"]),
                        "episode_chunks": list(self._known_chunk_lists["episodes"]),
                    },
                })

                self.client.batch_commit(writes)
                print(
                    f"INFO: Flushed {len(writes)} Firestore ops for tables {sorted(tables_to_flush)} "
                    f"(catalog_version={self._known_catalog_version})"
                )
                return len(writes)
        except Exception as e:
            print(f"ERROR: Firestore flush failed for {sorted(tables_to_flush)}: {e}")
            # Re-queue dirty tables so next flush retries
            with self._lock:
                self._dirty_tables.update(tables_to_flush)
            return 0

    def push_sync_status(self, status_dict: Dict[str, Any], recent_logs: List[str]) -> None:
        try:
            self.client.set_doc(
                META_COLLECTION,
                "sync_status",
                {
                    "status": status_dict.get("status", "idle"),
                    "progress": int(status_dict.get("progress", 0)),
                    "started_at": status_dict.get("started_at") or "",
                    "ended_at": status_dict.get("ended_at") or "",
                    "log_count": int(status_dict.get("log_count", 0)),
                    "recent_logs": recent_logs[-100:],
                    "updated_at": _now_iso(),
                },
            )
        except Exception as e:
            print(f"WARNING: Failed to push sync_status to Firestore: {e}")

    def poll_remote_changes(self) -> bool:
        """
        Lightweight 1-read check of iptv_meta/state. If the Firebase Web Dashboard
        edited any table, selectively reloads only those changed tables.
        """
        if self.engine is None or not self._is_bootstrapped:
            return False
        try:
            state = self.client.get_doc(META_COLLECTION, "state")
            if not state:
                return False
            remote_ver = int(state.get("catalog_version") or 0)
            if remote_ver <= self._known_catalog_version:
                return False

            with self._lock:
                # Don't overwrite uncommitted local dirty changes
                if self._dirty_tables:
                    return False

                remote_cv = state.get("chunk_versions") or {}
                changed_tables: List[str] = []

                for t in ("categories", "custom_sources", "sync_schedules", "users", "channels"):
                    if int(remote_cv.get(t) or 0) > self._known_chunk_versions.get(t, 0):
                        rows, h = self._load_meta_table(t)
                        self._known_doc_hashes[f"{META_COLLECTION}/{t}"] = h
                        self._replace_table_rows(t, rows)
                        self._known_chunk_versions[t] = int(remote_cv.get(t) or 0)
                        changed_tables.append(t)

                if int(remote_cv.get("settings") or 0) > self._known_chunk_versions.get("settings", 0):
                    self._load_settings_doc()
                    self._known_chunk_versions["settings"] = int(remote_cv.get("settings") or 0)
                    changed_tables.append("settings")

                chunk_map = [
                    ("movies", MOVIE_CHUNKS_COLLECTION, "movie_chunks"),
                    ("series", SERIES_CHUNKS_COLLECTION, "series_chunks"),
                    ("episodes", EPISODE_CHUNKS_COLLECTION, "episode_chunks"),
                ]
                for tbl, coll, state_key in chunk_map:
                    if int(remote_cv.get(tbl) or 0) > self._known_chunk_versions.get(tbl, 0):
                        cids = list(state.get(state_key) or [])
                        _, hashes = self._stream_chunks_into_table(tbl, coll, cids)
                        self._known_doc_hashes.update(hashes)
                        self._known_chunk_lists[tbl] = cids
                        self._known_chunk_versions[tbl] = int(remote_cv.get(tbl) or 0)
                        changed_tables.append(tbl)

                self._known_catalog_version = remote_ver
                if changed_tables:
                    print(
                        f"INFO: Pulled remote Firestore changes from Web Dashboard "
                        f"(v{remote_ver}): {changed_tables}"
                    )
                return bool(changed_tables)
        except Exception as e:
            print(f"WARNING: Firestore remote poll error: {e}")
            return False

    def start_background_poller(self) -> None:
        if self._poll_thread and self._poll_thread.is_alive():
            return
        self._stop_event.clear()

        def _loop():
            interval = max(10, int(settings.FIRESTORE_POLL_INTERVAL_SECONDS))
            while not self._stop_event.wait(interval):
                self.poll_remote_changes()

        self._poll_thread = threading.Thread(target=_loop, daemon=True, name="firestore-poller")
        self._poll_thread.start()
        print(f"INFO: Firestore remote-change poller started (every {settings.FIRESTORE_POLL_INTERVAL_SECONDS}s, 1 read/poll).")

    def stop(self) -> None:
        self._stop_event.set()
        if self._flush_timer:
            self._flush_timer.cancel()
            self._flush_timer = None
        # Final flush of any pending dirty tables before exit
        self.flush_dirty()
        if self._poll_thread:
            self._poll_thread.join(timeout=3)


def migrate_sqlite_to_firestore(
    sqlite_path: str = "iptv_pro.db",
    dry_run: bool = False,
    clear_stale_chunks: bool = True,
) -> Dict[str, Any]:
    """
    Migrates all tables from a local SQLite database into Firestore using the
    free-tier chunked schema (~139 total docs for ~94k rows).
    """
    conn = sqlite3.connect(sqlite_path)
    conn.row_factory = sqlite3.Row
    all_data: Dict[str, List[Dict[str, Any]]] = {}

    for tbl in ALL_TABLES:
        cols = TABLE_COLUMNS[tbl]
        quoted = ", ".join(f'"{c}"' for c in cols)
        try:
            cur = conn.execute(f'SELECT {quoted} FROM "{tbl}" ORDER BY id ASC')
            all_data[tbl] = [_normalize_row(tbl, dict(r)) for r in cur.fetchall()]
        except sqlite3.OperationalError:
            all_data[tbl] = []
    conn.close()

    stats, next_ids = compute_stats_and_next_ids(all_data)
    movie_chunks = pack_rows_into_chunks(all_data["movies"])
    series_chunks = pack_rows_into_chunks(all_data["series"])
    episode_chunks = pack_rows_into_chunks(all_data["episodes"], group_by_key="series_id")
    episode_index = build_episode_index(episode_chunks)

    now_iso = _now_iso()
    writes: List[Dict[str, Any]] = []

    for tbl in ("categories", "custom_sources", "sync_schedules", "users", "channels"):
        payload = json.dumps(all_data[tbl], ensure_ascii=False, separators=(",", ":"))
        writes.append({
            "op": "set",
            "collection": META_COLLECTION,
            "doc_id": tbl,
            "data": {
                "version": 1,
                "count": len(all_data[tbl]),
                "hash": _sha1(payload),
                "updated_at": now_iso,
                "payload": payload,
            },
        })

    writes.append({
        "op": "set",
        "collection": META_COLLECTION,
        "doc_id": "settings",
        "data": {
            "version": 1,
            "app_name": settings.APP_NAME,
            "port": settings.PORT,
            "user_agent": settings.USER_AGENT,
            "default_referer": settings.DEFAULT_REFERER,
            "backend_url": f"http://localhost:{settings.PORT}",
            "updated_at": now_iso,
        },
    })

    ep_idx_payload = json.dumps(episode_index, ensure_ascii=False, separators=(",", ":"))
    writes.append({
        "op": "set",
        "collection": META_COLLECTION,
        "doc_id": "episode_index",
        "data": {
            "version": 1,
            "hash": _sha1(ep_idx_payload),
            "updated_at": now_iso,
            "payload": ep_idx_payload,
        },
    })

    writes.append({
        "op": "set",
        "collection": META_COLLECTION,
        "doc_id": "sync_status",
        "data": {
            "status": "idle",
            "progress": 0,
            "started_at": "",
            "ended_at": "",
            "log_count": 0,
            "recent_logs": [],
            "updated_at": now_iso,
        },
    })

    for ch in movie_chunks:
        writes.append({"op": "set", "collection": MOVIE_CHUNKS_COLLECTION, "doc_id": ch["chunk_id"], "data": ch})
    for ch in series_chunks:
        writes.append({"op": "set", "collection": SERIES_CHUNKS_COLLECTION, "doc_id": ch["chunk_id"], "data": ch})
    for ch in episode_chunks:
        writes.append({"op": "set", "collection": EPISODE_CHUNKS_COLLECTION, "doc_id": ch["chunk_id"], "data": ch})

    writes.append({
        "op": "set",
        "collection": META_COLLECTION,
        "doc_id": "state",
        "data": {
            "schema_version": 1,
            "catalog_version": 1,
            "updated_at": now_iso,
            "updated_by": "migration",
            "next_ids": next_ids,
            "stats": stats,
            "chunk_versions": {t: 1 for t in (*ALL_TABLES, "settings")},
            "movie_chunks": [c["chunk_id"] for c in movie_chunks],
            "series_chunks": [c["chunk_id"] for c in series_chunks],
            "episode_chunks": [c["chunk_id"] for c in episode_chunks],
        },
    })

    # Verify every doc payload size is safely below 1 MiB
    max_payload_bytes = 0
    for w in writes:
        p = w["data"].get("payload")
        if isinstance(p, str):
            b = len(p.encode("utf-8"))
            if b > max_payload_bytes:
                max_payload_bytes = b
            if b > 900_000:
                raise ValueError(f"Document {w['collection']}/{w['doc_id']} payload too large ({b} bytes)!")

    summary = {
        "rows": {t: len(all_data[t]) for t in ALL_TABLES},
        "total_rows": sum(len(v) for v in all_data.values()),
        "movie_chunks": len(movie_chunks),
        "series_chunks": len(series_chunks),
        "episode_chunks": len(episode_chunks),
        "total_firestore_docs": len(writes),
        "max_doc_payload_kb": round(max_payload_bytes / 1024, 1),
        "free_tier_write_pct": round((len(writes) / 20000) * 100, 2),
        "dry_run": dry_run,
    }

    if dry_run:
        return summary

    client = FirestoreRestClient()
    try:
        # Clean up any stale chunks from prior migrations if requested
        if clear_stale_chunks:
            stale_deletes: List[Dict[str, Any]] = []
            for coll, valid_ids in [
                (MOVIE_CHUNKS_COLLECTION, {c["chunk_id"] for c in movie_chunks}),
                (SERIES_CHUNKS_COLLECTION, {c["chunk_id"] for c in series_chunks}),
                (EPISODE_CHUNKS_COLLECTION, {c["chunk_id"] for c in episode_chunks}),
            ]:
                try:
                    existing = client.list_docs(coll)
                    for doc in existing:
                        did = doc.get("_doc_id")
                        if did and did not in valid_ids:
                            stale_deletes.append({"op": "delete", "collection": coll, "doc_id": did})
                except Exception:
                    pass
            if stale_deletes:
                client.batch_commit(stale_deletes)

        # Commit in batches (with state doc last so readers see consistent snapshot)
        client.batch_commit(writes)
    finally:
        client.close()

    return summary


# Global singleton sync engine
firestore_sync = FirestoreSyncEngine()
