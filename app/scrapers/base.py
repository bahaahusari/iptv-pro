from abc import ABC, abstractmethod
from urllib.parse import urlparse
from sqlalchemy.orm import Session
from ..db.models import Category, Movie
from playwright.async_api import async_playwright
import asyncio
import httpx
from ..core.config import settings


def normalize_http_url(url: str) -> str:
    """Ensures non-ASCII characters (e.g. Arabic slugs/queries) are properly RFC-3986 percent-encoded without double-encoding."""
    if not url:
        return url
    from urllib.parse import urlsplit, urlunsplit, quote, unquote
    parts = urlsplit(url.strip())
    path = quote(unquote(parts.path), safe="/:@!$&'()*+,;=-._~")
    # Preserve query delimiters (&, =, +) while encoding raw Arabic UTF-8 bytes
    query = quote(unquote(parts.query), safe="=&+/:@!$'()*,;-._~")
    return urlunsplit((parts.scheme, parts.netloc, path, query, parts.fragment))


def is_cloudflare_challenge(status_code: int, html: str) -> bool:
    if not html:
        return status_code in (403, 503)
    low = html[:8000].lower()
    if status_code in (403, 503) and (
        "just a moment..." in low
        or "attention required! | cloudflare" in low
        or "cf-browser-verification" in low
        or "cf-turnstile" in low
        or "_cf_chl_opt" in low
    ):
        return True
    if "<title>just a moment...</title>" in low or "<title>attention required! | cloudflare</title>" in low:
        return True
    return False


def decode_html_bytes(raw: bytes, content_type: str = "") -> str:
    ct_low = (content_type or "").lower()
    if "windows-1256" in ct_low or "cp1256" in ct_low:
        return raw.decode("windows-1256", errors="replace")
    head_ascii = raw[:2048].decode("ascii", errors="ignore").lower()
    if "windows-1256" in head_ascii or "cp1256" in head_ascii:
        return raw.decode("windows-1256", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("windows-1256", errors="replace")


class BaseScraper(ABC):
    def __init__(self, db: Session, source_name: str, log_callback=None):
        self.db = db
        self.source_name = source_name
        self.log_callback = log_callback
        self.playwright = None
        self.browser = None
        self.context = None
        self.page = None
        self.http_client: httpx.AsyncClient = None
        self.cffi_session = None
        self.cancel_requested = False
        self.items_processed = 0
        self.added_count = 0
        self.updated_count = 0
        self._browser_failed_hosts = set()

        try:
            from ..services.sync_manager import sync_manager
            sync_manager.register_scraper(self)
        except Exception:
            pass

    @abstractmethod
    async def run(self):
        pass

    def check_cancelled(self):
        if self.cancel_requested:
            raise asyncio.CancelledError("Sync stopped by administrator")
        try:
            from ..services.sync_manager import sync_manager
            if sync_manager.cancel_requested:
                self.cancel_requested = True
                raise asyncio.CancelledError("Sync stopped by administrator")
        except asyncio.CancelledError:
            raise
        except Exception:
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
                except Exception:
                    pass

    async def get_cffi_session(self):
        if self.cffi_session is None:
            try:
                from curl_cffi.requests import AsyncSession
                self.cffi_session = AsyncSession(
                    impersonate="chrome120",
                    verify=False,
                    timeout=15,
                    headers={
                        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                        "Accept-Language": "ar,en-US;q=0.9,en;q=0.8",
                    },
                )
            except Exception:
                self.cffi_session = False
        return self.cffi_session if self.cffi_session is not False else None

    async def get_http_client(self) -> httpx.AsyncClient:
        if self.http_client is None or self.http_client.is_closed:
            headers = {
                "User-Agent": settings.USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "ar,en-US;q=0.9,en;q=0.8",
            }
            self.http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(15.0, connect=8.0),
                follow_redirects=True,
                verify=False,
                headers=headers,
            )
        return self.http_client

    async def close_http_client(self):
        if self.cffi_session and self.cffi_session is not False:
            try:
                await self.cffi_session.close()
            except Exception:
                pass
        self.cffi_session = None
        if self.http_client and not self.http_client.is_closed:
            try:
                await self.http_client.aclose()
            except Exception:
                pass
        self.http_client = None

    async def init_browser(self):
        """Launches headless Chromium with Docker-safe low-RAM flags (just like local, safe on cloud)."""
        self.check_cancelled()
        if self.page and self.browser and self.browser.is_connected():
            return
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
        await self.close_http_client()
        if self.page:
            try:
                await self.page.close()
            except Exception:
                pass
        if self.browser:
            try:
                await self.browser.close()
            except Exception:
                pass
        if self.playwright:
            try:
                await self.playwright.stop()
            except Exception:
                pass
        self.page = None
        self.browser = None
        self.context = None
        self.playwright = None
        try:
            from ..services.sync_manager import sync_manager
            sync_manager.unregister_scraper(self)
        except Exception:
            pass

    async def http_get(self, url: str, headers: dict = None) -> tuple[int, str, dict]:
        """Performs a fast async GET using Chrome BoringSSL TLS (curl_cffi) with httpx fallback."""
        self.check_cancelled()
        cffi = await self.get_cffi_session()
        if cffi is not None:
            resp = await cffi.get(url, headers=headers, allow_redirects=True)
            self.check_cancelled()
            ct = resp.headers.get("content-type", "") if resp.headers else ""
            text = decode_html_bytes(resp.content, ct)
            cookies = dict(cffi.cookies.items()) if hasattr(cffi.cookies, "items") else {}
            return resp.status_code, text, cookies

        client = await self.get_http_client()
        resp = await client.get(url, headers=headers)
        self.check_cancelled()
        text = decode_html_bytes(resp.content, resp.headers.get("content-type", ""))
        cookies = dict(client.cookies.items())
        return resp.status_code, text, cookies

    async def fetch_page(self, url: str, wait_selector: str = None, use_browser: bool = False) -> str:
        """
        Two-tier page fetcher:
          1) Fast Chrome-TLS async HTTP (curl_cffi / httpx, ~0.3s/page, 0 MB Chromium RAM).
          2) Automatic Playwright Chromium fallback (just like local) when HTTP returns 403/empty
             or when JS DOM rendering (`use_browser=True`) is needed.
        """
        self.check_cancelled()
        url = normalize_http_url(url)
        host = urlparse(url).netloc.lower()

        # Tier 1: Fast Chrome-TLS HTTP (unless caller explicitly requested browser rendering)
        if not use_browser:
            try:
                status_code, text, _ = await self.http_get(url)
                if status_code == 200 and len(text) > 400 and not is_cloudflare_challenge(status_code, text):
                    return text
                self.log(f"HTTP returned {status_code} on {url}, trying headless browser fallback...")
            except asyncio.CancelledError:
                raise
            except Exception as http_err:
                self.log(f"HTTP fetch warning on {url} ({http_err}), trying headless browser fallback...")

        # Tier 2: Playwright Chromium fallback (same behavior as local, cached if host fails on cloud IP)
        if host in self._browser_failed_hosts:
            self.log(f"Skipping {url}: host '{host}' blocked cloud IP earlier in this sync.")
            return ""

        self.check_cancelled()
        try:
            await self.init_browser()
            await self.page.goto(url, timeout=18000, wait_until="domcontentloaded")
            self.check_cancelled()
            if wait_selector:
                try:
                    await self.page.wait_for_selector(wait_selector, timeout=6000)
                except Exception:
                    pass
            content = await self.page.content()
            if is_cloudflare_challenge(200, content):
                self._browser_failed_hosts.add(host)
                self.log(f"Host '{host}' blocked cloud IP with interactive anti-bot page (run sync locally or use non-blocked source).")
                return ""
            return content
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.log(f"Browser fetch error on {url}: {e}")
            await self.close_browser()
            return ""

    def get_or_create_category(self, name: str) -> Category:
        self.check_cancelled()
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
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.db.rollback()
            self.log(f"DB Error in get_or_create_category: {e}")
            raise

    def get_or_create_series_category(self, name: str) -> Category:
        self.check_cancelled()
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
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.db.rollback()
            self.log(f"DB Error in get_or_create_series_category: {e}")
            raise

    def add_movie(self, title, stream_url, thumbnail, category_id, external_id, plot=None, rating=None, year=None, genre=None):
        self.check_cancelled()
        try:
            title_lower = (title or "").lower()
            stream_url_lower = stream_url.lower() if stream_url else ""
            if "فاصل إعلاني" in title_lower or "إعلان" in title_lower or "adexchangerapid" in stream_url_lower or "visit.php" in stream_url_lower:
                return

            external_id = f"{self.source_name}_{external_id}"
            existing = self.db.query(Movie).filter(Movie.external_id == external_id).first()
            if existing:
                existing.title = title
                existing.stream_url = stream_url
                if thumbnail:
                    existing.thumbnail = thumbnail
                existing.source = self.source_name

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
                if plot is not None:
                    existing.plot = plot
                if rating is not None:
                    existing.rating = str(rating)
                if year is not None:
                    existing.year = str(year)
                if genre is not None:
                    existing.genre = genre
                if not existing.container_extension:
                    existing.container_extension = "mp4"
                self.updated_count += 1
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
                    genre=genre,
                )
                self.db.add(movie)
                self.added_count += 1

            self.db.commit()
            self.items_processed += 1
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.db.rollback()
            self.log(f"DB Error in add_movie: {e}")
            raise

    def add_series(self, title, plot, cover, rating, genre, releaseDate, category_id, external_id, stream_url=None):
        self.check_cancelled()
        try:
            title_lower = (title or "").lower()
            if "فاصل إعلاني" in title_lower or "إعلان" in title_lower:
                return None

            external_id = f"{self.source_name}_{external_id}"
            if "رمضان" in (title or ""):
                ramadan_cat = self.db.query(Category).filter(Category.name == "رمضان", Category.type == "series").first()
                if not ramadan_cat:
                    ramadan_cat = Category(name="رمضان", source=self.source_name, type="series")
                    self.db.add(ramadan_cat)
                    self.db.commit()
                    self.db.refresh(ramadan_cat)
                category_id = ramadan_cat.id

            from ..db.models import Series
            existing = self.db.query(Series).filter(Series.external_id == external_id).first()
            if existing:
                existing.title = title
                if plot:
                    existing.plot = plot
                if cover:
                    existing.cover = cover
                if rating is not None:
                    existing.rating = str(rating)
                if genre:
                    existing.genre = genre
                if releaseDate is not None:
                    existing.releaseDate = str(releaseDate)
                existing.category_id = category_id
                existing.source = self.source_name
                if stream_url:
                    existing.stream_url = stream_url
                self.db.commit()
                self.items_processed += 1
                self.updated_count += 1
                return existing.id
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
                    stream_url=stream_url,
                )
                self.db.add(series)
                self.db.commit()
                self.db.refresh(series)
                self.items_processed += 1
                self.added_count += 1
                return series.id
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.db.rollback()
            self.log(f"DB Error in add_series: {e}")
            raise

    def add_episode(self, series_id, title, season_number, episode_number, stream_url, thumbnail, external_id, plot=None, rating=None, duration=None):
        self.check_cancelled()
        try:
            title_lower = (title or "").lower()
            stream_url_lower = stream_url.lower() if stream_url else ""
            if "فاصل إعلاني" in title_lower or "إعلان" in title_lower or "adexchangerapid" in stream_url_lower or "visit.php" in stream_url_lower:
                return

            external_id = f"{self.source_name}_{external_id}"
            from ..db.models import Episode
            existing = self.db.query(Episode).filter(Episode.external_id == external_id).first()
            if not existing:
                existing = self.db.query(Episode).filter(
                    Episode.series_id == series_id,
                    Episode.season_number == int(season_number),
                    Episode.episode_number == int(episode_number),
                ).first()

            if existing:
                existing.series_id = series_id
                existing.title = title
                existing.season_number = int(season_number)
                existing.episode_number = int(episode_number)
                existing.stream_url = stream_url
                if thumbnail:
                    existing.thumbnail = thumbnail
                if plot is not None:
                    existing.plot = plot
                if rating is not None:
                    existing.rating = str(rating)
                if duration is not None:
                    existing.duration = str(duration)
                self.updated_count += 1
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
                    container_extension="mp4",
                )
                self.db.add(episode)
                self.added_count += 1

            self.db.commit()
            self.items_processed += 1
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.db.rollback()
            self.log(f"DB Error in add_episode: {e}")
            raise

    def get_imdb_rating(self, title: str, year: str = None) -> str:
        return "8.0"
