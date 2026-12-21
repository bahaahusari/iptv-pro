import threading
import time
import asyncio
from datetime import datetime
from app.db.session import SessionLocal
from app.db.models import SyncSchedule
from app.services.sync_manager import sync_manager

class BackgroundScheduler:
    def __init__(self):
        self._thread = None
        self._stop_event = threading.Event()
        self._loop = None

    def set_loop(self, loop):
        """Pass the main asyncio event loop so the thread can schedule async tasks safe-threadly."""
        self._loop = loop

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()
        print("[SCHEDULER] Background sync scheduler daemon thread started.")

    def stop(self):
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=3)
            print("[SCHEDULER] Background sync scheduler daemon thread stopped.")

    def _run_loop(self):
        # Track last run: schedule_id -> YYYY-MM-DD string to avoid double triggers in the same minute
        last_triggered = {}
        
        while not self._stop_event.is_set():
            try:
                now = datetime.now()
                current_time_str = now.strftime("%H:%M")
                current_date_str = now.strftime("%Y-%m-%d")
                
                db = SessionLocal()
                try:
                    schedules = db.query(SyncSchedule).filter(SyncSchedule.enabled == 1).all()
                    for sched in schedules:
                        if sched.time == current_time_str:
                            if last_triggered.get(sched.id) != current_date_str:
                                last_triggered[sched.id] = current_date_str
                                
                                print(f"[SCHEDULER] Schedule matched! ID: {sched.id}, Time: {sched.time}, Sources: {sched.sources}")
                                
                                # Convert sources comma string to list
                                sources_list = [s.strip() for s in sched.sources.split(",") if s.strip()]
                                sync_movies_bool = bool(sched.sync_movies)
                                sync_series_bool = bool(sched.sync_series)
                                max_pages_int = sched.max_pages
                                series_ids_list = [int(sid) for sid in sched.series_ids.split(",") if sid.strip().isdigit()] if sched.series_ids else None
                                
                                # Schedule the sync_manager.start_sync on the main asyncio thread
                                if self._loop:
                                    def trigger(pages=max_pages_int, srcs=sources_list, movies=sync_movies_bool, series=sync_series_bool, sids=series_ids_list):
                                        print(f"[SCHEDULER] Launching sync via sync_manager on the main event loop...")
                                        sync_manager.start_sync(
                                            max_pages=pages,
                                            sources=srcs,
                                            sync_movies=movies,
                                            sync_series=series,
                                            series_ids=sids
                                        )
                                    self._loop.call_soon_threadsafe(trigger)
                                else:
                                    print("[SCHEDULER] ERROR: Main asyncio event loop not set. Cannot run scheduled sync.")
                except Exception as db_err:
                    print(f"[SCHEDULER] Database query error: {db_err}")
                finally:
                    db.close()
                    
            except Exception as e:
                print(f"[SCHEDULER] Unexpected loop error: {e}")
                
            # Sleep 15 seconds to check periodically without hammering the CPU
            time.sleep(15)

scheduler_service = BackgroundScheduler()
