from abc import ABC, abstractmethod
from sqlalchemy.orm import Session
from ..db.models import Category, Movie
from playwright.async_api import async_playwright
import asyncio
from ..core.config import settings

class BaseScraper(ABC):
    def __init__(self, db: Session, source_name: str, log_callback=None):
        self.db = db
        self.source_name = source_name
        self.log_callback = log_callback
        self.playwright = None
        self.browser = None
        self.context = None
        self.page = None

    @abstractmethod
    async def run(self):
        pass

    def log(self, message: str):
        if self.log_callback:
            self.log_callback(message)
        else:
            msg = f"[{self.source_name.upper()}] {message}"
            try:
                print(msg)
            except UnicodeEncodeError:
                try:
                    print(msg.encode('ascii', errors='replace').decode('ascii'))
                except:
                    pass

    async def init_browser(self):
        self.playwright = await async_playwright().start()
        launch_args = [
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-default-apps",
            "--mute-audio",
            "--no-first-run",
            "--renderer-process-limit=1",
        ]
        self.browser = await self.playwright.chromium.launch(headless=True, args=launch_args)
        self.context = await self.browser.new_context(user_agent=settings.USER_AGENT)
        self.page = await self.context.new_page()
        # Abort heavy static media/images/fonts to cut RAM & speed up page loads on cloud containers
        try:
            async def _block_heavy(route):
                if route.request.resource_type in ("image", "media", "font"):
                    await route.abort()
                else:
                    await route.continue_()
            await self.page.route("**/*", _block_heavy)
        except Exception:
            pass

    async def close_browser(self):
        if self.page:
            try: await self.page.close()
            except: pass
        if self.browser:
            try: await self.browser.close()
            except: pass
        if self.playwright:
            try: await self.playwright.stop()
            except: pass
        self.page = None
        self.browser = None
        self.context = None
        self.playwright = None

    async def _http_fallback_fetch(self, url: str) -> str:
        import httpx
        try:
            headers = {
                "User-Agent": settings.USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9,ar;q=0.8",
            }
            async with httpx.AsyncClient(timeout=20.0, follow_redirects=True, verify=False) as client:
                resp = await client.get(url, headers=headers)
                if resp.status_code == 200 and len(resp.text) > 500:
                    return resp.text
        except Exception as http_err:
            self.log(f"HTTP fallback fetch failed on {url}: {http_err}")
        return ""

    async def fetch_page(self, url: str, wait_selector: str = None) -> str:
        """Professional headless fetch reusing the browser page with Docker-safe fallback."""
        import urllib.parse
        url = urllib.parse.unquote(url)
        
        # Verify browser is still connected; if not, rebuild it
        if self.browser and not self.browser.is_connected():
            self.log("Browser disconnected before navigation. Re-initializing browser...")
            await self.close_browser()
            
        if not self.page:
            try:
                await self.init_browser()
            except Exception as init_err:
                self.log(f"Playwright browser launch failed ({init_err}), trying direct HTTP fetch...")
                return await self._http_fallback_fetch(url)
            
        try:
            try:
                await self.page.goto(url, timeout=25000, wait_until="domcontentloaded")
            except Exception as e:
                self.log(f"Navigation warning on {url} (DOM timeout): {e}")
                err_str = str(e).lower()
                if "closed" in err_str or "detached" in err_str or "navigation" in err_str:
                    raise
                
            if wait_selector:
                try: 
                    await self.page.wait_for_selector(wait_selector, timeout=8000)
                except:
                    pass
                    
            content = await self.page.content()
            return content
        except Exception as e:
            self.log(f"Scrape fetch error on {url}: {e}")
            err_str = str(e).lower()
            if "closed" in err_str or "detached" in err_str or "not opened" in err_str or "context" in err_str or "crashed" in err_str:
                self.log("Playwright browser session died. Resetting and falling back to HTTP fetch...")
                await self.close_browser()
            return await self._http_fallback_fetch(url)

    def get_or_create_category(self, name: str) -> Category:
        """Professional atomic get/create for movie categories."""
        try:
            cat = self.db.query(Category).filter(Category.name == name).first()
            if not cat:
                cat = Category(name=name, source=self.source_name, type="movie")
                self.db.add(cat)
                self.db.commit()
                self.db.refresh(cat)
            elif cat.type != "movie":
                cat.type = "movie"
                self.db.commit()
            return cat
        except Exception as e:
            self.db.rollback()
            self.log(f"DB Error in get_or_create_category: {e}")
            raise

    def get_or_create_series_category(self, name: str) -> Category:
        """Professional atomic get/create for series categories."""
        try:
            cat = self.db.query(Category).filter(Category.name == name).first()
            if not cat:
                cat = Category(name=name, source=self.source_name, type="series")
                self.db.add(cat)
                self.db.commit()
                self.db.refresh(cat)
            elif cat.type != "series":
                cat.type = "series"
                self.db.commit()
            return cat
        except Exception as e:
            self.db.rollback()
            self.log(f"DB Error in get_or_create_series_category: {e}")
            raise

    def add_movie(self, title, stream_url, thumbnail, category_id, external_id, plot=None, rating=None, year=None, genre=None):
        """Standardized movie ingestion into the professional database."""
        try:
            # Ignore advertising items
            title_lower = title.lower()
            stream_url_lower = stream_url.lower() if stream_url else ""
            if "فاصل إعلاني" in title_lower or "إعلان" in title_lower or "adexchangerapid" in stream_url_lower or "visit.php" in stream_url_lower:
                self.log(f"Ignoring ad-infected movie title: {title}")
                return
                
            # Clean external_id
            external_id = f"{self.source_name}_{external_id}"
            
            # Avoid duplicates
            existing = self.db.query(Movie).filter(Movie.external_id == external_id).first()
            if existing:
                existing.title = title
                existing.stream_url = stream_url
                existing.thumbnail = thumbnail
                existing.source = self.source_name
                
                # Prevent demoting specific categories to generic ones (e.g. English Movies (EgyDead))
                should_update_category = True
                try:
                    new_cat = self.db.query(Category).filter(Category.id == category_id).first()
                    old_cat = self.db.query(Category).filter(Category.id == existing.category_id).first()
                    if old_cat and new_cat:
                        if "English Movies" in new_cat.name and any(spec in old_cat.name for spec in ["Netflix Movies", "Family Movies", "Asian Movies", "Indian Movies", "Turkish Movies", "Movie Series"]):
                            should_update_category = False
                except Exception:
                    pass
                    
                if should_update_category:
                    existing.category_id = category_id

                if plot is not None: existing.plot = plot
                if rating is not None: existing.rating = str(rating)
                if year is not None: existing.year = str(year)
                if genre is not None: existing.genre = genre
                if not existing.container_extension:
                    existing.container_extension = "mp4"
            else:
                movie = Movie(
                    title=title,
                    stream_url=stream_url,
                    thumbnail=thumbnail,
                    category_id=category_id,
                    source=self.source_name,
                    external_id=external_id,
                    container_extension="mp4",
                    plot=plot,
                    rating=str(rating) if rating is not None else None,
                    year=str(year) if year is not None else None,
                    genre=genre
                )
                self.db.add(movie)
                
            self.db.commit()
        except Exception as e:
            self.db.rollback()
            self.log(f"DB Error in add_movie: {e}")
            raise

    def add_series(self, title, plot, cover, rating, genre, releaseDate, category_id, external_id, stream_url=None):
        """Standardized series ingestion into the professional database."""
        try:
            # Ignore advertising items
            title_lower = title.lower()
            if "فاصل إعلاني" in title_lower or "إعلان" in title_lower:
                self.log(f"Ignoring ad-infected series title: {title}")
                return None
                
            # Clean external_id
            external_id = f"{self.source_name}_{external_id}"
            
            # Intercept Ramadan series titles and re-route them to the "رمضان" category
            if "رمضان" in title:
                from ..db.models import Category
                ramadan_cat = self.db.query(Category).filter(Category.name == "رمضان", Category.type == "series").first()
                if not ramadan_cat:
                    ramadan_cat = Category(name="رمضان", source=self.source_name, type="series")
                    self.db.add(ramadan_cat)
                    self.db.commit()
                    self.db.refresh(ramadan_cat)
                category_id = ramadan_cat.id
            
            # Avoid duplicates
            from ..db.models import Series
            existing = self.db.query(Series).filter(Series.external_id == external_id).first()
            if existing:
                existing.title = title
                existing.plot = plot
                existing.cover = cover
                existing.rating = str(rating) if rating is not None else None
                existing.genre = genre
                existing.releaseDate = str(releaseDate) if releaseDate is not None else None
                existing.category_id = category_id
                existing.source = self.source_name
                if stream_url:
                    existing.stream_url = stream_url
            else:
                series = Series(
                    title=title,
                    plot=plot,
                    cover=cover,
                    rating=str(rating) if rating is not None else None,
                    genre=genre,
                    releaseDate=str(releaseDate) if releaseDate is not None else None,
                    category_id=category_id,
                    source=self.source_name,
                    external_id=external_id,
                    stream_url=stream_url
                )
                self.db.add(series)
                
            self.db.commit()
            
            series_obj = self.db.query(Series).filter(Series.external_id == external_id).first()
            return series_obj.id
        except Exception as e:
            self.db.rollback()
            self.log(f"DB Error in add_series: {e}")
            raise

    def add_episode(self, series_id, title, season_number, episode_number, stream_url, thumbnail, external_id, plot=None, rating=None, duration=None):
        """Standardized episode ingestion into the professional database."""
        try:
            # Ignore advertising items
            title_lower = title.lower()
            stream_url_lower = stream_url.lower() if stream_url else ""
            if "فاصل إعلاني" in title_lower or "إعلان" in title_lower or "adexchangerapid" in stream_url_lower or "visit.php" in stream_url_lower:
                self.log(f"Ignoring ad-infected episode title: {title}")
                return
                
            # Clean external_id
            external_id = f"{self.source_name}_{external_id}"
            
            from ..db.models import Episode
            existing = self.db.query(Episode).filter(Episode.external_id == external_id).first()
            if not existing:
                existing = self.db.query(Episode).filter(
                    Episode.series_id == series_id,
                    Episode.season_number == int(season_number),
                    Episode.episode_number == int(episode_number)
                ).first()
                
            if existing:
                existing.series_id = series_id
                existing.title = title
                existing.season_number = int(season_number)
                existing.episode_number = int(episode_number)
                existing.stream_url = stream_url
                existing.thumbnail = thumbnail
                existing.plot = plot
                existing.rating = str(rating) if rating is not None else None
                existing.duration = str(duration) if duration is not None else None
            else:
                episode = Episode(
                    series_id=series_id,
                    title=title,
                    season_number=int(season_number),
                    episode_number=int(episode_number),
                    stream_url=stream_url,
                    thumbnail=thumbnail,
                    external_id=external_id,
                    plot=plot,
                    rating=str(rating) if rating is not None else None,
                    duration=str(duration) if duration is not None else None,
                    container_extension="mp4"
                )
                self.db.add(episode)
                
            self.db.commit()
        except Exception as e:
            self.db.rollback()
            self.log(f"DB Error in add_episode: {e}")
            raise

    def get_imdb_rating(self, title: str, year: str = None) -> str:
        """Fetch IMDb rating from public OMDb API using the highly stable thewdb key."""
        import requests
        import re
        
        t = title.strip()
        
        if not year:
            year_match = re.search(r'\b(19\d\d|20\d\d)\b', t)
            year = year_match.group(1) if year_match else None
            
        if year:
            t = t.replace(year, "")
            
        stop_words = [
            "فيلم", "مسلسل", "مترجم", "مدبلج", "اون لاين", "اونلاين", 
            "بجودة", "عالية", "كامل", "تحميل", "مشاهدة", "مترجمة", "مدبلجة",
            "HD", "1080p", "720p", "4k", "BluRay", "ويب ديل", "WEBRip"
        ]
        for w in stop_words:
            t = re.sub(rf'\b{w}\b', '', t, flags=re.IGNORECASE)
            t = t.replace(w, "")
            
        t = re.sub(r'الموسم\s*\d+', '', t)
        t = re.sub(r'الموسم\s*(الاول|الأول|الثاني|الثالث|الرابع|الخامس|السادس|السابع|الثامن|التاسع|العاشر)', '', t)
        t = re.sub(r'\bج\s*\d+\b', '', t)
        
        t = re.sub(r'[^\w\s\'-]', ' ', t)
        t = re.sub(r'\s+', ' ', t).strip()
        
        english_parts = re.findall(r'[A-Za-z0-9\s\'-]+', t)
        english_title = ""
        if english_parts:
            candidates = [p.strip() for p in english_parts if p.strip()]
            if candidates:
                candidates.sort(key=len, reverse=True)
                english_title = candidates[0]
                
        query_title = english_title if (english_title and len(english_title) > 2) else t
        query_title = re.sub(r'\s+', ' ', query_title).strip()
        
        if not query_title:
            return None
            
        self.log(f"Fetching IMDb rating for '{query_title}'" + (f" ({year})" if year else ""))
        try:
            url = "http://www.omdbapi.com/"
            params = {
                "t": query_title,
                "apikey": "thewdb"
            }
            if year:
                params["y"] = year
                
            res = requests.get(url, params=params, timeout=5)
            if res.status_code == 200:
                data = res.json()
                rating = data.get("imdbRating")
                if rating and rating != "N/A":
                    self.log(f"Found IMDb rating: {rating} for '{query_title}'")
                    return str(rating)
                    
            if year:
                params.pop("y", None)
                res = requests.get(url, params=params, timeout=5)
                if res.status_code == 200:
                    data = res.json()
                    rating = data.get("imdbRating")
                    if rating and rating != "N/A":
                        self.log(f"Found IMDb rating (without year): {rating} for '{query_title}'")
                        return str(rating)
        except Exception as e:
            self.log(f"IMDb rating lookup failed: {e}")
            
        return None

