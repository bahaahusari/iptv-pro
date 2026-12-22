import threading
import time
import asyncio
from datetime import datetime, timezone, timedelta
from app.db.session import SessionLocal
from app.db.models import SyncSchedule
from app.services.sync_manager import sync_manager
from app.core.config import settings


def get_scheduler_now() -> datetime:
    """Returns current datetime in the configured scheduler timezone (default Asia/Jerusalem)."""
    tz_name = getattr(settings, "TIMEZONE", None) or "Asia/Jerusalem"
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(tz_name))
    except Exception:
        # Fallback to UTC+2 if tzdata package is unavailable on Windows
        return datetime.now(timezone(timedelta(hours=2)))


class BackgroundScheduler:
    def __init__(self):
        self._thread = None
        self._stop_event = threading.Event()
        self._loop = None
        # Track last run: schedule_id -> YYYY-MM-DD string to avoid double triggers in the same day
        self._last_triggered = {}

    def set_loop(self, loop):
        """Pass the main asyncio event loop so the thread can schedule async tasks thread-safely."""
        self._loop = loop

    def get_clock_info(self) -> dict:
        now = get_scheduler_now()
        return {
            "timezone": getattr(settings, "TIMEZONE", "Asia/Jerusalem"),
            "current_time": now.strftime("%H:%M"),
            "current_datetime": now.strftime("%Y-%m-%d %H:%M:%S"),
            "running": bool(self._thread and self._thread.is_alive()),
        }

    def trigger_schedule_obj(self, sched: SyncSchedule) -> bool:
        sources_list = [s.strip() for s in (sched.sources or "").split(",") if s.strip()]
        sync_movies_bool = bool(sched.sync_movies)
        sync_series_bool = bool(sched.sync_series)
        max_pages_int = int(sched.max_pages or 5)
        series_ids_list = (
            [int(sid) for sid in sched.series_ids.split(",") if sid.strip().isdigit()]
            if sched.series_ids
            else None
        )
        if not self._loop:
            print("[SCHEDULER] ERROR: Main asyncio event loop not set. Cannot run scheduled sync.")
            return False

        def _launch(
            pages=max_pages_int,
            srcs=sources_list,
            movies=sync_movies_bool,
            series=sync_series_bool,
            sids=series_ids_list,
        ):
            print(
                f"[SCHEDULER] Launching sync via sync_manager (sources={srcs}, "
                f"movies={movies}, series={series}, max_pages={pages}, series_ids={sids})"
            )
            sync_manager.start_sync(
                max_pages=pages,
                sources=srcs,
                sync_movies=movies,
                sync_series=series,
                series_ids=sids,
            )

        self._loop.call_soon_threadsafe(_launch)
        return True

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="sync-scheduler")
        self._thread.start()
        now = get_scheduler_now()
        print(
            f"[SCHEDULER] Background sync scheduler daemon started "
            f"(tz={settings.TIMEZONE}, now={now.strftime('%Y-%m-%d %H:%M')})."
        )

    def stop(self):
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=3)
            print("[SCHEDULER] Background sync scheduler daemon thread stopped.")

    def _run_loop(self):
        while not self._stop_event.is_set():
            try:
                now = get_scheduler_now()
                current_date_str = now.strftime("%Y-%m-%d")
                now_minutes = now.hour * 60 + now.minute

                db = SessionLocal()
                try:
                    schedules = db.query(SyncSchedule).filter(SyncSchedule.enabled == 1).all()
                    for sched in schedules:
                        if not sched.time or ":" not in sched.time:
                            continue
                        try:
                            hh, mm = [int(p) for p in sched.time.strip().split(":")[:2]]
                        except ValueError:
                            continue
                        sched_minutes = hh * 60 + mm
                        # 2-minute window so minor thread/container wake jitter never misses a run
                        diff = now_minutes - sched_minutes
                        if 0 <= diff <= 2:
                            if self._last_triggered.get(sched.id) != current_date_str:
                                self._last_triggered[sched.id] = current_date_str
                                print(
                                    f"[SCHEDULER] Schedule matched! ID={sched.id}, Time={sched.time} "
                                    f"(local {now.strftime('%H:%M')} {settings.TIMEZONE}), Sources={sched.sources}"
                                )
                                self.trigger_schedule_obj(sched)
                except Exception as db_err:
                    print(f"[SCHEDULER] Database query error: {db_err}")
                finally:
                    db.close()

            except Exception as e:
                print(f"[SCHEDULER] Unexpected loop error: {e}")

            self._stop_event.wait(15)


scheduler_service = BackgroundScheduler()
