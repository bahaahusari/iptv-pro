import asyncio
from datetime import datetime
from sqlalchemy.orm import Session
from app.db.session import SessionLocal
from app.scrapers.egydead import EgyDeadScraper
from app.scrapers.tuk_cam import TukCamScraper
from app.scrapers.cimanow import CimaNowScraper

class SyncManager:
    def __init__(self):
        self._stored_status = "idle"
        self._stored_progress = 0
        self.logs = []
        self.started_at = None
        self.ended_at = None
        self.active_tasks = {}
        self.task_counter = 0
        self.cancel_requested = False
        self.active_scrapers = set()
        self._last_firestore_status_push = 0.0

    def register_scraper(self, scraper):
        self.active_scrapers.add(scraper)

    def unregister_scraper(self, scraper):
        self.active_scrapers.discard(scraper)

    @property
    def status(self):
        active = [t for t in self.active_tasks.values() if not t['task'].done()]
        if active:
            return "running"
        return self._stored_status

    @status.setter
    def status(self, val):
        self._stored_status = val

    @property
    def progress(self):
        active = [t for t in self.active_tasks.values() if not t['task'].done()]
        if not active:
            return self._stored_progress
        return int(sum(t['progress'] for t in active) / len(active))

    @progress.setter
    def progress(self, val):
        curr_task = asyncio.current_task()
        found = False
        for t_id, t_info in list(self.active_tasks.items()):
            if t_info['task'] == curr_task:
                t_info['progress'] = val
                found = True
                break
        if not found:
            self._stored_progress = val

    def _register_task(self, coro, name="sync") -> bool:
        # Single-flight guard: prevent overlapping crawler jobs from piling up on cloud instances
        active = [t for t in self.active_tasks.values() if not t['task'].done()]
        if active:
            try:
                coro.close()
            except Exception:
                pass
            return False

        self.cancel_requested = False
        self.task_counter += 1
        t_id = self.task_counter

        self.logs = []
        self.started_at = datetime.now().isoformat()
        self.ended_at = None
        try:
            from app.core.config import settings
            if settings.DB_BACKEND.lower() == "firestore":
                from app.db.firestore_sync import firestore_sync
                firestore_sync.set_bulk_sync_active(True)
        except Exception:
            pass
            
        loop = asyncio.get_running_loop()
        task = loop.create_task(coro)
        
        self.active_tasks[t_id] = {
            'task': task,
            'progress': 0,
            'name': name
        }
        
        task.add_done_callback(lambda t: self._on_task_done(t_id))
        return True

    def _on_task_done(self, t_id):
        t_info = self.active_tasks.get(t_id)
        if t_info:
            task = t_info['task']
            try:
                if self.cancel_requested or task.cancelled():
                    self.log(f"Task {t_info['name']} (ID: {t_id}) stopped.")
                    self._stored_status = "idle"
                    self.ended_at = datetime.now().isoformat()
                elif task.exception():
                    self.log(f"Task {t_info['name']} (ID: {t_id}) failed with error: {task.exception()}")
                    self._stored_status = "failed"
                    self.ended_at = datetime.now().isoformat()
                else:
                    self.log(f"Task {t_info['name']} (ID: {t_id}) completed successfully.")
                    active = [t for t_id_key, t in self.active_tasks.items() if t_id_key != t_id and not t['task'].done()]
                    if not active:
                        self._stored_status = "completed"
                        self.ended_at = datetime.now().isoformat()
            except Exception as e:
                self.log(f"Error handling task completion: {e}")
            finally:
                # Prune finished tasks from active_tasks dict
                for k in [k for k, v in list(self.active_tasks.items()) if v['task'].done()]:
                    self.active_tasks.pop(k, None)
                try:
                    from app.core.config import settings
                    if settings.DB_BACKEND.lower() == "firestore":
                        from app.db.firestore_sync import firestore_sync
                        import threading
                        if not self.active_tasks:
                            firestore_sync.set_bulk_sync_active(False)
                        threading.Thread(
                            target=firestore_sync.push_sync_status,
                            args=(self.get_status(), list(self.logs)),
                            daemon=True,
                        ).start()
                except Exception:
                    pass

    def log(self, message: str):
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        log_line = f"[{timestamp}] {message}"
        self.logs.append(log_line)
        try:
            print(log_line)  # Also print to stdout/console for standard visibility
        except UnicodeEncodeError:
            try:
                print(log_line.encode('ascii', errors='replace').decode('ascii'))
            except:
                pass

    def get_status(self):
        return {
            "status": self.status,
            "progress": self.progress,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "log_count": len(self.logs)
        }

    def get_logs(self, since_line: int = 0):
        return self.logs[since_line:]

    def start_sync(self, max_pages: int = 10, sources: list = None, sync_movies: bool = True, sync_series: bool = True, series_ids: list = None) -> bool:
        return self._register_task(
            self._run_sync(max_pages, sources, sync_movies, sync_series, series_ids),
            name="full_sync"
        )

    def stop_sync(self) -> bool:
        self.cancel_requested = True
        active = [t for t in self.active_tasks.values() if not t['task'].done()]

        # Forcefully abort any active scraper HTTP clients & browsers immediately
        for sc in list(self.active_scrapers):
            sc.cancel_requested = True
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(sc.close_browser())
            except Exception:
                pass

        for t in active:
            t['task'].cancel()

        self._stored_status = "idle"
        self._stored_progress = 0
        self.ended_at = datetime.now().isoformat()
        self.log("All active synchronization tasks stopped by administrator.")
        try:
            from app.core.config import settings
            if settings.DB_BACKEND.lower() == "firestore":
                from app.db.firestore_sync import firestore_sync
                import threading
                firestore_sync.set_bulk_sync_active(False)
                threading.Thread(
                    target=firestore_sync.push_sync_status,
                    args=(self.get_status(), list(self.logs)),
                    daemon=True,
                ).start()
        except Exception:
            pass
        return True

    async def _pull_latest_firestore(self):
        try:
            from app.core.config import settings
            if settings.DB_BACKEND.lower() == "firestore":
                from app.db.firestore_sync import firestore_sync
                await asyncio.to_thread(firestore_sync.poll_remote_changes)
        except Exception as e:
            self.log(f"Firestore pre-sync pull skipped: {e}")

    async def _run_sync(self, max_pages: int, sources: list, sync_movies: bool = True, sync_series: bool = True, series_ids: list = None):
        await self._pull_latest_firestore()
        if series_ids and not sync_movies:
            self.log(f"Starting background synchronization task for specific series IDs: {series_ids}")
            try:
                self.progress = 10
                await self._run_series_sync(series_ids)
                self.progress = 100
                self.status = "completed"
                self.ended_at = datetime.now().isoformat()
                self.log("Background synchronization for specific series completed successfully.")
            except Exception as e:
                self.log(f"Sync task error: {e}")
                self.status = "failed"
            return

        if series_ids and sync_movies:
            self.log(f"Will sync movies first, then specific series IDs: {series_ids}")
            # Avoid crawling all series when explicit series_ids are specified
            sync_series_for_sources = False
        else:
            sync_series_for_sources = sync_series
        sync_series = sync_series_for_sources

        if sources is None:
            sources = ["egydead", "tukcam", "tuktukarab"]
            
        self.log(f"Starting background synchronization task (sources: {sources}, max_pages: {max_pages}, movies: {sync_movies}, series: {sync_series}, specific series count: 0)")
        db = SessionLocal()
        
        try:
            total_sources = len(sources)
            for i, src in enumerate(sources):
                self.progress = int((i / total_sources) * 100)
                if src == "egydead":
                    self.log("Launching EgyDead scraper...")
                    egy_categories = {}
                    if sync_movies:
                        egy_categories.update({
                            "English Movies (EgyDead)": "https://egydead.ca/Movies",
                            "Netflix Movies (EgyDead)": "https://egydead.ca/Netflix",
                            "Family Movies (EgyDead)": "https://egydead.ca/Family-movies",
                            "Asian Movies (EgyDead)": "https://egydead.ca/asian-movies",
                            "Indian Movies (EgyDead)": "https://egydead.ca/indian-movies",
                            "Turkish Movies (EgyDead)": "https://egydead.ca/turkish-movies",
                            "Movie Series (EgyDead)": "https://egydead.ca/Movie_Series"
                        })
                    if sync_series:
                        egy_categories.update({
                            "English Series (EgyDead)": "https://egydead.ca/series-Movies"
                            # "Turkish Series (EgyDead)": "https://egydead.ca/turkish-series",
                            # "Arabic Series (EgyDead)": "https://egydead.ca/arabic-series",
                            # "Netflix Series (EgyDead)": "https://egydead.ca/Netflix-series"
                        })
                    
                    if not egy_categories:
                        self.log("No EgyDead content types selected, skipping.")
                        continue
                        
                    scraper = EgyDeadScraper(db, log_callback=self.log)
                    await scraper.run(category_urls=egy_categories, max_pages=max_pages)
                    self.log("EgyDead scraper synchronization complete.")
                elif src == "tukcam":
                    if not sync_movies:
                        self.log("TukCam scraper only supports movies, skipping.")
                        continue
                    self.log("Launching TukCam scraper...")
                    tuk_categories = {
                        "Movies (TukCam)": "https://tukcima.com/category/movies/"
                    }
                    scraper = TukCamScraper(db, log_callback=self.log)
                    await scraper.run(category_urls=tuk_categories, max_pages=max_pages)
                    self.log("TukCam scraper synchronization complete.")
                elif src == "cimanow":
                    self.log("CimaNow source is currently disabled (upstream Cloudflare Turnstile protection), skipping.")
                    continue
                elif src == "tuktukarab":
                    self.log("Launching TuktukArab scraper...")
                    tuktuk_categories = {}
                    if sync_movies:
                        tuktuk_categories["English Movies (tuktukarab)"] = "https://tuk.tuktukarab.store/category/movies-2/"
                        tuktuk_categories["BluRay Movies (tuktukarab)"] = "https://tuk.tuktukarab.store/filtering/?category=2&quality=179"
                    if sync_series:
                        tuktuk_categories["English Series (tuktukarab)"] = "https://tuk.tuktukarab.store/channel/full-series-1/"
                        tuktuk_categories["Netflix Series (tuktukarab)"] = "https://tuk.tuktukarab.store/channel/series-netflix-2/"
                    
                    if not tuktuk_categories:
                        self.log("No TuktukArab content types selected, skipping.")
                        continue
                        
                    from app.scrapers.tuktuk_arab import TuktukArabScraper
                    scraper = TuktukArabScraper(db, log_callback=self.log)
                    await scraper.run(category_urls=tuktuk_categories, max_pages=max_pages)
                    self.log("TuktukArab scraper synchronization complete.")
                elif src == "fasselhd":
                    self.log("FasselHD source is currently disabled (upstream Cloudflare interactive challenge), skipping.")
                    continue
                else:
                    # Check custom sources from DB
                    from app.db.models import CustomSource, Category
                    custom_src = db.query(CustomSource).filter(CustomSource.name == src, CustomSource.enabled == 1).first()
                    if custom_src:
                        if custom_src.type == "html":
                            self.log(f"Launching Generic HTML scraper for custom source: {custom_src.display_name}")
                            # Fetch categories defined for this custom source
                            cat_query = db.query(Category).filter(Category.source == custom_src.name)
                            if not sync_movies and sync_series:
                                cat_query = cat_query.filter(Category.type == "series")
                            elif sync_movies and not sync_series:
                                cat_query = cat_query.filter(Category.type == "movie")
                            
                            cats = cat_query.all()
                            category_urls = {c.name: (c.target_url or custom_src.url) for c in cats if (c.target_url or custom_src.url)}
                            if not category_urls and custom_src.url:
                                category_urls = {custom_src.display_name or custom_src.name: custom_src.url}
                            
                            if not category_urls:
                                self.log(f"No configured categories with target URLs found for {custom_src.display_name}, skipping.")
                                continue
                                
                            from app.scrapers.generic_html import GenericHTMLScraper
                            scraper = GenericHTMLScraper(db, custom_src, log_callback=self.log)
                            await scraper.run(category_urls=category_urls, max_pages=max_pages)
                            self.log(f"Generic HTML scraper for {custom_src.display_name} complete.")
                        elif custom_src.type == "xtream":
                            self.log(f"Launching Xtream Provider scraper for custom source: {custom_src.display_name}")
                            from app.scrapers.xtream_provider import XtreamProviderScraper
                            scraper = XtreamProviderScraper(db, source_config=custom_src, source_name=custom_src.name, log_callback=self.log)
                            await scraper.run()
                            self.log(f"Xtream Provider scraper for {custom_src.display_name} complete.")
                        elif custom_src.type == "m3u":
                            self.log(f"Launching M3U Playlist scraper for custom source: {custom_src.display_name}")
                            from app.scrapers.m3u_scraper import M3UScraper
                            scraper = M3UScraper(db, source_config=custom_src, source_name=custom_src.name, log_callback=self.log)
                            await scraper.run()
                            self.log(f"M3U Playlist scraper for {custom_src.display_name} complete.")
                    else:
                        self.log(f"Unknown or disabled source: {src}")
            
            if series_ids:
                await self._run_series_sync(series_ids)
            
            # Now sync subtitles for any synced categories
            from app.db.models import Category
            cats_with_subs = db.query(Category).filter(Category.sync_subtitles == 1, Category.type == "movie").all()
            for cat in cats_with_subs:
                await self._sync_subtitles_for_category(db, cat.id)
                
            self.progress = 100
            self.status = "completed"
            self.ended_at = datetime.now().isoformat()
            self.log("Background synchronization completed successfully.")
            
        except asyncio.CancelledError:
            self.status = "idle"
            self.ended_at = datetime.now().isoformat()
            self.log("Synchronization task stopped by administrator.")
        except Exception as e:
            self.status = "failed"
            self.ended_at = datetime.now().isoformat()
            self.log(f"Synchronization failed with error: {e}")
        finally:
            db.close()

    def start_category_sync(self, category_id: int, max_pages: int = 5) -> bool:
        return self._register_task(
            self._run_category_sync(category_id, max_pages),
            name=f"category_sync_{category_id}"
        )

    async def _run_category_sync(self, category_id: int, max_pages: int):
        self.log(f"Starting background category sync for category ID: {category_id}")
        await self._pull_latest_firestore()
        db = SessionLocal()
        
        try:
            from app.db.models import Category, CustomSource
            cat = db.query(Category).filter(Category.id == category_id).first()
            if not cat:
                self.log(f"Category with ID {category_id} not found.")
                self.status = "failed"
                self.ended_at = datetime.now().isoformat()
                return

            self.log(f"Found Category: '{cat.name}' | Source: {cat.source} | Type: {cat.type}")
            
            # 1. Resolve Target URL
            target_url = cat.target_url
            if not target_url:
                mappings = {
                    "egydead": {
                        "English Movies (EgyDead)": "https://egydead.ca/Movies",
                        "Netflix Movies (EgyDead)": "https://egydead.ca/Netflix",
                        "Family Movies (EgyDead)": "https://egydead.ca/Family-movies",
                        "Asian Movies (EgyDead)": "https://egydead.ca/asian-movies",
                        "Indian Movies (EgyDead)": "https://egydead.ca/indian-movies",
                        "Turkish Movies (EgyDead)": "https://egydead.ca/turkish-movies",
                        "Movie Series (EgyDead)": "https://egydead.ca/Movie_Series",
                        "English Series (EgyDead)": "https://egydead.ca/series-Movies",
                    },
                    "tukcam": {
                        "Movies (TukCam)": "https://tukcima.com/category/movies/"
                    },
                    "cimanow": {
                        "Arabic Movies (CimaNow)": "https://cimanow.cc/category/%d8%a7%d9%84%d8%a7%d9%81%d9%84%d8%a7%d9%85-%d8%b9%d8%b1%d8%a8%d9%8a%d8%a9/",
                        "English Movies (CimaNow)": "https://cimanow.cc/category/%d8%a7%d9%84%d8%a7%d9%81%d9%84%d8%a7%d9%85-%d8%a7%d8%ac%d9%86%d8%a8%d9%8a%d8%a9/",
                        "Anime Movies (CimaNow)": "https://cimanow.cc/category/%d8%a7%d9%81%d9%84%d8%a7%d9%85-%d8%a7%d9%86%d9%8a%d9%85%d9%8a%d8%b4%d9%86/",
                        "Arabic Series (CimaNow)": "https://cimanow.cc/category/%d9%85%d8%b3%d9%84%d8%b3%d9%84%d8%a7%d8%aa-%d8%b9%d8%b1%d8%a8%d9%8a%d8%a9/",
                        "Turkish Series (CimaNow)": "https://cimanow.cc/category/%d9%85%d8%b3%d9%84%d8%b3%d9%84%d8%a7%d8%aa-%d8%aa%d8%b1%d9%83%d9%8a%d8%a9/",
                        "English Series (CimaNow)": "https://cimanow.cc/category/%d9%85%d8%b3%d9%84%d8%b3%d9%84%d8%a7%d8%aa-%d8%a7%d8%ac%d9%86%d8%a8%d9%8a%d8%a9/",
                        "Anime Series (CimaNow)": "https://cimanow.cc/category/%d9%85%d8%b3%d9%84%d8%b3%d9%84%d8%a7%d8%aa-%d8%a7%d9%86%d9%8a%d9%85%d9%8a%d8%b4%d9%86/"
                    },
                    "tuktukarab": {
                        "English Movies (tuktukarab)": "https://tuk.tuktukarab.store/category/movies-2/",
                        "BluRay Movies (tuktukarab)": "https://tuk.tuktukarab.store/filtering/?category=2&quality=179",
                        "English Series (tuktukarab)": "https://tuk.tuktukarab.store/channel/full-series-1/",
                        "Netflix Series (tuktukarab)": "https://tuk.tuktukarab.store/channel/series-netflix-2/"
                    },
                    "fasselhd": {
                        "English Movies (FasselHD)": "https://www.fasel-hd.cam/movies",
                        "Arabic Movies (FasselHD)": "https://www.fasel-hd.cam/dubbed-movies",
                        "Anime Movies (FasselHD)": "https://www.fasel-hd.cam/anime-movies",
                        "Asian Movies (FasselHD)": "https://www.fasel-hd.cam/asian-movies",
                        "Indian Movies (FasselHD)": "https://www.fasel-hd.cam/hindi",
                        "Turkish Movies (FasselHD)": "https://www.fasel-hd.cam/movies",
                        "Documentary Movies (FasselHD)": "https://www.fasel-hd.cam/movies",
                        "English Series (FasselHD)": "https://www.fasel-hd.cam/series",
                        "Arabic Series (FasselHD)": "https://www.fasel-hd.cam/recent_series",
                        "Asian Series (FasselHD)": "https://www.fasel-hd.cam/asian-series",
                        "Turkish Series (FasselHD)": "https://www.fasel-hd.cam/recent_series",
                        "Indian Series (FasselHD)": "https://www.fasel-hd.cam/recent_series",
                        "Ramadan Series 2025 (FasselHD)": "https://www.fasel-hd.cam/recent_series"
                    }
                }
                src_map = mappings.get(cat.source, {})
                target_url = src_map.get(cat.name)
                
                # Fallback if name was changed in dashboard or custom source has a base URL
                if not target_url:
                    if cat.source == "egydead":
                        target_url = "https://egydead.ca/series-Movies" if cat.type == "series" else "https://egydead.ca/Movies"
                    elif cat.source == "cimanow":
                        target_url = "https://cimanow.cc/category/%d9%85%d8%b3%d9%84%d8%b3%d9%84%d8%a7%d8%aa-%d8%a7%d8%ac%d9%86%d8%a8%d9%8a%d8%a9/" if cat.type == "series" else "https://cimanow.cc/category/%d8%a7%d9%84%d8%a7%d9%81%d9%84%d8%a7%d9%85-%d8%a7%d8%ac%d9%86%d8%a8%d9%8a%d8%a9/"
                    elif cat.source == "tuktukarab":
                        target_url = "https://tuk.tuktukarab.store/channel/full-series-1/" if cat.type == "series" else "https://tuk.tuktukarab.store/category/movies-2/"
                    elif cat.source == "tukcam":
                        target_url = "https://tukcima.com/category/movies/"
                    elif cat.source == "fasselhd":
                        target_url = "https://www.fasel-hd.cam/recent_series" if cat.type == "series" else "https://www.fasel-hd.cam/movies"
                    else:
                        custom_src_lookup = db.query(CustomSource).filter(CustomSource.name == cat.source).first()
                        if custom_src_lookup and custom_src_lookup.url:
                            target_url = custom_src_lookup.url

            if not target_url and cat.type != "live":
                self.log(f"Error: Category '{cat.name}' does not have a configured target URL.")
                self.status = "failed"
                self.ended_at = datetime.now().isoformat()
                return

            if target_url:
                self.log(f"Resolved sync URL for Category '{cat.name}': {target_url}")
            self.progress = 10

            # 2. Match Scraper and Run
            if cat.source == "egydead":
                scraper = EgyDeadScraper(db, log_callback=self.log)
                await scraper.run(category_urls={cat.name: target_url}, max_pages=max_pages)
            elif cat.source == "tukcam":
                scraper = TukCamScraper(db, log_callback=self.log)
                await scraper.run(category_urls={cat.name: target_url}, max_pages=max_pages)
            elif cat.source == "cimanow":
                scraper = CimaNowScraper(db, log_callback=self.log)
                await scraper.run(category_urls={cat.name: target_url}, max_pages=max_pages)
            elif cat.source == "tuktukarab":
                from app.scrapers.tuktuk_arab import TuktukArabScraper
                scraper = TuktukArabScraper(db, log_callback=self.log)
                await scraper.run(category_urls={cat.name: target_url}, max_pages=max_pages)
            elif cat.source == "fasselhd":
                from app.scrapers.fassel_hd import FasselHDScraper
                scraper = FasselHDScraper(db, log_callback=self.log)
                await scraper.run(category_urls={cat.name: target_url}, max_pages=max_pages)
            else:
                # Custom Source
                custom_src = db.query(CustomSource).filter(CustomSource.name == cat.source, CustomSource.enabled == 1).first()
                if custom_src:
                    if custom_src.type == "html":
                        from app.scrapers.generic_html import GenericHTMLScraper
                        scraper = GenericHTMLScraper(db, custom_src, log_callback=self.log)
                        await scraper.run(category_urls={cat.name: target_url}, max_pages=max_pages)
                    elif custom_src.type == "xtream":
                        from app.scrapers.xtream_provider import XtreamProviderScraper
                        scraper = XtreamProviderScraper(db, source_config=custom_src, source_name=custom_src.name, log_callback=self.log)
                        await scraper.run()
                    elif custom_src.type == "m3u":
                        from app.scrapers.m3u_scraper import M3UScraper
                        scraper = M3UScraper(db, source_config=custom_src, source_name=custom_src.name, log_callback=self.log)
                        await scraper.run(target_category_name=cat.name)
                else:
                    self.log(f"Custom source '{cat.source}' is disabled or not found.")
                    self.status = "failed"
                    self.ended_at = datetime.now().isoformat()
                    return

            # Sync subtitles for this category if enabled
            await self._sync_subtitles_for_category(db, category_id)

            self.progress = 100
            self.status = "completed"
            self.ended_at = datetime.now().isoformat()
            self.log(f"Background Category sync for '{cat.name}' completed successfully.")

        except asyncio.CancelledError:
            self.status = "idle"
            self.ended_at = datetime.now().isoformat()
            self.log("Category synchronization stopped by administrator.")
        except Exception as e:
            self.status = "failed"
            self.ended_at = datetime.now().isoformat()
            self.log(f"Category synchronization failed with error: {e}")
        finally:
            db.close()

    def start_series_sync(self, series_ids: list) -> bool:
        return self._register_task(
            self._run_series_sync(series_ids),
            name=f"series_sync_{len(series_ids)}_items"
        )

    def start_subtitle_sync(self, category_id: int) -> bool:
        return self._register_task(
            self._run_subtitle_sync(category_id),
            name=f"subtitle_sync_{category_id}"
        )

    async def _run_subtitle_sync(self, category_id: int):
        self.log(f"Starting background subtitle sync for category ID: {category_id}")
        db = SessionLocal()
        try:
            self.progress = 10
            await self._sync_subtitles_for_category(db, category_id)
            self.progress = 100
            self.status = "completed"
            self.ended_at = datetime.now().isoformat()
            self.log("Background subtitle sync completed successfully.")
        except Exception as e:
            self.log(f"Subtitle sync error: {e}")
            self.status = "failed"
        finally:
            db.close()

    async def _run_series_sync(self, series_ids: list):
        self.log(f"Starting background TV Series sync for {len(series_ids)} selected series.")
        db = SessionLocal()
        
        try:
            from app.db.models import Series, CustomSource
            series_list = db.query(Series).filter(Series.id.in_(series_ids)).all()
            
            custom_sources = {cs.name: cs for cs in db.query(CustomSource).filter(CustomSource.enabled == 1).all()}
            
            if not series_list:
                self.log("No valid TV Series found for the selected IDs.")
                self.status = "failed"
                self.ended_at = datetime.now().isoformat()
                return
                
            from collections import defaultdict
            grouped = defaultdict(list)
            
            for s in series_list:
                url = s.stream_url or ""
                source = s.source or ""
                
                # Map cimacitybest to cimanow
                if source == "cimacitybest":
                    source = "cimanow"
                    s.source = "cimanow"
                    db.commit()
                
                if not url:
                    ext_clean = s.external_id or ""
                    for prefix in ["cimanow_", "egydead_", "fasselhd_", "tuktukarab_", "cimacitybest_"]:
                        if ext_clean.startswith(prefix):
                            ext_clean = ext_clean.replace(prefix, "")
                            
                    if source == "cimanow" and ext_clean:
                        url = f"https://cimanow.cc/series/{ext_clean}/"
                    elif source == "egydead" and ext_clean:
                        url = f"https://egydead.ca/titles/{ext_clean}"
                    elif source == "fasselhd" and ext_clean:
                        url = f"https://fasselhd.bar/series/{ext_clean}/"
                    elif source == "tuktukarab" and ext_clean:
                        url = f"https://tuk.tuktukarab.xyz/series/{ext_clean}/"
                        
                    if url:
                        s.stream_url = url
                        db.commit()
                        self.log(f"Reconstructed stream URL for '{s.title}': {url}")
                        
                if not url:
                    self.log(f"Skipping series '{s.title}': No stream URL or reconstructible source identifier found.")
                    continue
                    
                if "cimanow" in url:
                    grouped["cimanow"].append(s)
                elif "egydead" in url:
                    grouped["egydead"].append(s)
                elif "fasel" in url or "fassel" in url:
                    grouped["fasselhd"].append(s)
                elif "tuktuk" in url or "tuk." in url:
                    grouped["tuktukarab"].append(s)
                elif source in custom_sources:
                    grouped[source].append(s)
                elif source == "custom" or source == "generic" or "shahied4u" in url:
                    grouped["generic_custom"].append(s)
                else:
                    # Let's fallback to generic_custom if the URL is somewhat valid looking
                    if url and "http" in url:
                        grouped["generic_custom"].append(s)
                    else:
                        self.log(f"Skipping series '{s.title}': Source site not recognized from URL '{url}'.")

            total_to_sync = sum(len(lst) for lst in grouped.values())
            if total_to_sync == 0:
                self.log("No series have a valid supported scraper URL (cimanow, egydead, fasselhd, tuktukarab, or custom source).")
                self.status = "completed"
                self.ended_at = datetime.now().isoformat()
                return
                
            synced_count = 0
            
            for source, items in grouped.items():
                self.log(f"Initializing {source} scraper for {len(items)} series...")
                
                scraper = None
                if source == "cimanow":
                    from app.scrapers.cimanow import CimaNowScraper
                    scraper = CimaNowScraper(db, log_callback=self.log)
                elif source == "egydead":
                    from app.scrapers.egydead import EgyDeadScraper
                    scraper = EgyDeadScraper(db, log_callback=self.log)
                elif source == "fasselhd":
                    from app.scrapers.fassel_hd import FasselHDScraper
                    scraper = FasselHDScraper(db, log_callback=self.log)
                elif source == "tuktukarab":
                    from app.scrapers.tuktuk_arab import TuktukArabScraper
                    scraper = TuktukArabScraper(db, log_callback=self.log)
                elif source in custom_sources:
                    from app.scrapers.generic_html import GenericHTMLScraper
                    scraper = GenericHTMLScraper(db, custom_sources[source], log_callback=self.log)
                elif source == "generic_custom":
                    from app.scrapers.generic_html import GenericHTMLScraper
                    class DummySource:
                        name = "custom"
                        display_name = "Custom Source"
                        item_selector = ""
                        title_selector = ""
                        link_selector = ""
                        image_selector = ""
                        next_selector = ""
                        ruleset_yaml = ""
                    scraper = GenericHTMLScraper(db, DummySource(), log_callback=self.log)
                    
                if not scraper:
                    continue
                    
                await scraper.init_browser()
                try:
                    for s in items:
                        self.log(f"Syncing '{s.title}' from source URL: {s.stream_url}")
                        
                        ext_id = s.external_id or ""
                        if ext_id.startswith("custom_"):
                            ext_id = ext_id.replace("custom_", "")
                        elif ext_id.startswith(f"{source}_"):
                            ext_id = ext_id.replace(f"{source}_", "")
                            
                        if not ext_id:
                            import uuid
                            ext_id = uuid.uuid4().hex[:8]
                            
                        s.source = source
                        s.external_id = f"{source}_{ext_id}"
                        db.commit()
                        
                        try:
                            if source == "cimanow":
                                await scraper.sync_series_details(
                                    series_url=s.stream_url,
                                    title=s.title,
                                    cover=s.cover or "",
                                    genre=s.genre or "",
                                    release_date=s.releaseDate or "",
                                    category_id=s.category_id,
                                    ext_id=ext_id,
                                    initial_season_num=1
                                )
                            elif source == "egydead":
                                await scraper.sync_series_details(
                                    series_url=s.stream_url,
                                    category_id=s.category_id,
                                    ext_id=ext_id
                                )
                            elif source == "fasselhd":
                                await scraper.sync_series_details(
                                    detail_url=s.stream_url,
                                    title=s.title,
                                    poster=s.cover or "",
                                    category_id=s.category_id,
                                    ext_id=ext_id,
                                    page=1
                                )
                            elif source == "tuktukarab":
                                await scraper.sync_series_details(
                                    series_url=s.stream_url,
                                    title=s.title,
                                    cover=s.cover or "",
                                    category_id=s.category_id,
                                    ext_id=ext_id
                                )
                            elif source in custom_sources or source == "generic_custom":
                                await scraper.scrape_series_detail_episodes(s.stream_url, s.id, s.title)
                        except Exception as detail_err:
                            self.log(f"Error scraping details for '{s.title}': {detail_err}")
                            
                        synced_count += 1
                        self.progress = int((synced_count / total_to_sync) * 100)
                finally:
                    await scraper.close_browser()
                    
            self.progress = 100
            self.status = "completed"
            self.ended_at = datetime.now().isoformat()
            self.log(f"TV Series sync task finished: {synced_count} series updated.")
            
        except asyncio.CancelledError:
            self.status = "idle"
            self.ended_at = datetime.now().isoformat()
            self.log("TV Series synchronization stopped by administrator.")
        except Exception as e:
            self.status = "failed"
            self.ended_at = datetime.now().isoformat()
            self.log(f"TV Series synchronization failed with error: {e}")
        finally:
            db.close()

    async def _sync_subtitles_for_category(self, db: Session, category_id: int):
        from app.db.models import Movie, Category
        from app.services.subtitles import download_arabic_subtitle
        
        cat = db.query(Category).filter(Category.id == category_id).first()
        if not cat or cat.sync_subtitles != 1 or cat.type != "movie":
            return
            
        self.log(f"Auto-syncing Arabic subtitles for movies in Category '{cat.name}'...")
        movies_to_sync = db.query(Movie).filter(
            Movie.category_id == category_id,
            Movie.subtitle_url == None
        ).all()
        
        if not movies_to_sync:
            self.log(f"No movies in Category '{cat.name}' missing subtitles.")
            return
            
        self.log(f"Found {len(movies_to_sync)} movies to search subtitles for.")
        for idx, m in enumerate(movies_to_sync):
            self.log(f"[{idx+1}/{len(movies_to_sync)}] Searching subtitles for: {m.title}")
            try:
                sub_url = await download_arabic_subtitle(m.id, m.title, m.year)
                if sub_url:
                    m.subtitle_url = sub_url
                    db.commit()
                    self.log(f"Successfully saved subtitle for: {m.title}")
                else:
                    self.log(f"No subtitle found or download failed for: {m.title}")
            except Exception as e:
                self.log(f"Failed to sync subtitles for '{m.title}': {e}")

# Singleton instance of SyncManager
sync_manager = SyncManager()
