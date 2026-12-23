import os
import sqlite3
import tempfile
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import sessionmaker, Session
from .models import Base
from ..core.config import settings
from .firestore_sync import firestore_sync, ALL_TABLES

_MEMORY_KEEPER_CONN = None

if settings.DB_BACKEND.lower() == "firestore":
    # Ephemeral local SQLite cache in temp dir (rebuilt from Cloud Firestore on every startup).
    # Keeps RAM footprint minimal (<90 MB) for 512 MB free cloud tiers like Render.com.
    _CACHE_DB_PATH = os.path.join(tempfile.gettempdir(), f"iptv_firestore_cache_{os.getpid()}.db")
    for _ext in ("", "-wal", "-shm"):
        try:
            if os.path.exists(_CACHE_DB_PATH + _ext):
                os.remove(_CACHE_DB_PATH + _ext)
        except Exception:
            pass

    engine = create_engine(
        f"sqlite:///{_CACHE_DB_PATH}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _set_cache_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA synchronous=OFF")
        cursor.execute("PRAGMA temp_store=FILE")
        cursor.close()
else:
    engine = create_engine(
        settings.DATABASE_URL, connect_args={"check_same_thread": False}
    )

    @event.listens_for(engine, "connect")
    def set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


# --- Automatic Firestore Dirty-Table Tracking ---
def _extract_bulk_table_name(ctx):
    for path in (
        ("primary_table", "name"),
        ("mapper", "local_table", "name"),
        ("mapper", "persist_selectable", "name"),
        ("update_stmt", "table", "name"),
        ("delete_stmt", "table", "name"),
    ):
        cur = ctx
        for attr in path:
            cur = getattr(cur, attr, None)
            if cur is None:
                break
        if isinstance(cur, str):
            return cur
    return None


if settings.DB_BACKEND.lower() == "firestore":
    @event.listens_for(Session, "before_flush")
    def _track_orm_dirty(session, flush_context, instances):
        dirty = session.info.setdefault("dirty_tables", set())
        for obj in list(session.new) + list(session.dirty) + list(session.deleted):
            tbl = getattr(obj, "__tablename__", None)
            if tbl in ALL_TABLES:
                dirty.add(tbl)

    @event.listens_for(Session, "after_bulk_delete")
    def _track_bulk_delete(delete_context):
        dirty = delete_context.session.info.setdefault("dirty_tables", set())
        tbl = _extract_bulk_table_name(delete_context)
        if tbl in ALL_TABLES:
            dirty.add(tbl)

    @event.listens_for(Session, "after_bulk_update")
    def _track_bulk_update(update_context):
        dirty = update_context.session.info.setdefault("dirty_tables", set())
        tbl = _extract_bulk_table_name(update_context)
        if tbl in ALL_TABLES:
            dirty.add(tbl)

    @event.listens_for(Session, "do_orm_execute")
    def _track_core_dml(orm_execute_state):
        if orm_execute_state.is_delete or orm_execute_state.is_update or orm_execute_state.is_insert:
            tbl = getattr(getattr(orm_execute_state.statement, "table", None), "name", None)
            if not tbl:
                for m in getattr(orm_execute_state, "all_mappers", ()) or ():
                    t_name = getattr(getattr(m, "local_table", None), "name", None)
                    if t_name in ALL_TABLES:
                        orm_execute_state.session.info.setdefault("dirty_tables", set()).add(t_name)
            elif tbl in ALL_TABLES:
                orm_execute_state.session.info.setdefault("dirty_tables", set()).add(tbl)

    @event.listens_for(Session, "after_commit")
    def _flush_to_firestore_after_commit(session):
        dirty = session.info.pop("dirty_tables", None)
        if dirty:
            firestore_sync.mark_dirty(set(dirty))

    @event.listens_for(Session, "after_rollback")
    def _clear_dirty_after_rollback(session):
        session.info.pop("dirty_tables", None)


def init_db():
    Base.metadata.create_all(bind=engine)

    # Schema migrations for existing SQLite files
    if settings.DB_BACKEND.lower() != "firestore":
        inspector = inspect(engine)
        columns = [c["name"] for c in inspector.get_columns("categories")]
        if "type" not in columns:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE categories ADD COLUMN type VARCHAR DEFAULT 'movie'"))
        if "sync_subtitles" not in columns:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE categories ADD COLUMN sync_subtitles INTEGER DEFAULT 0"))

        columns_movies = [c["name"] for c in inspector.get_columns("movies")]
        if "subtitle_url" not in columns_movies:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE movies ADD COLUMN subtitle_url VARCHAR NULL"))

        columns_sched = [c["name"] for c in inspector.get_columns("sync_schedules")]
        if "series_ids" not in columns_sched:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE sync_schedules ADD COLUMN series_ids VARCHAR NULL"))
    else:
        firestore_sync.attach_engine(engine)
        firestore_sync.bootstrap_from_firestore()

    # Seed default admin user if none exists
    from .models import User
    db = SessionLocal()
    try:
        admin_exists = db.query(User).filter(User.role == "admin").first()
        if not admin_exists:
            username = settings.XTREAM_USER or "admin"
            password = settings.XTREAM_PASS or "admin"
            default_admin = User(
                username=username,
                password=password,
                role="admin",
                status="Active"
            )
            db.add(default_admin)
            db.commit()
            print(f"INFO: Seeded default administrator user '{username}' into the database.")
    except Exception as e:
        print(f"ERROR: Failed to seed default administrator user: {e}")
    finally:
        db.close()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
