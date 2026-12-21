import re
import asyncio
from bs4 import BeautifulSoup
import urllib.parse
from .base import BaseScraper

class FasselHDScraper(BaseScraper):
    def __init__(self, db, source_name="fasselhd", log_callback=None):
        super().__init__(db, source_name, log_callback)
        self.base_url = "https://www.fasel-hd.cam"

    async def init_browser(self):
        from playwright.async_api import async_playwright
        self.playwright = await async_playwright().start()
        self.browser = await self.playwright.chromium.launch(
            headless=True,
            args=['--disable-blink-features=AutomationControlled']
        )
        self.context = await self.browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )
        await self.context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
        self.page = await self.context.new_page()

    async def run(self, category_urls=None, max_pages=5):
        fallback_urls = {
            # Movies Categories
            "English Movies (FasselHD)": "https://www.fasel-hd.cam/movies",
            "Arabic Movies (FasselHD)": "https://www.fasel-hd.cam/dubbed-movies",
            "Anime Movies (FasselHD)": "https://www.fasel-hd.cam/anime-movies",
            "Asian Movies (FasselHD)": "https://www.fasel-hd.cam/asian-movies",
            "Indian Movies (FasselHD)": "https://www.fasel-hd.cam/hindi",
            "Turkish Movies (FasselHD)": "https://www.fasel-hd.cam/movies",
            "Documentary Movies (FasselHD)": "https://www.fasel-hd.cam/movies",
            
            # Series Categories
            "English Series (FasselHD)": "https://www.fasel-hd.cam/series",
            "Arabic Series (FasselHD)": "https://www.fasel-hd.cam/recent_series",
            "Asian Series (FasselHD)": "https://www.fasel-hd.cam/asian-series",
            "Turkish Series (FasselHD)": "https://www.fasel-hd.cam/recent_series",
            "Indian Series (FasselHD)": "https://www.fasel-hd.cam/recent_series",
            "Ramadan Series 2025 (FasselHD)": "https://www.fasel-hd.cam/recent_series"
        }

        if category_urls is None:
            category_urls = fallback_urls
        else:
            normalized = {}
            for name, url in category_urls.items():
                if "fasselhd.com" in url or "GetmovieAll.php" in url:
                    if name in fallback_urls:
                        normalized[name] = fallback_urls[name]
                    else:
                        normalized[name] = "https://www.fasel-hd.cam/movies" if "Movie" in name else "https://www.fasel-hd.cam/series"
                else:
                    normalized[name] = url
            category_urls = normalized

        try:
            await self.init_browser()
            
            self.log("Opening FasselHD main page to clear Cloudflare protection...")
            await self.fetch_page(self.base_url)
            await asyncio.sleep(2)
            
            for cat_name, base_cat_url in category_urls.items():
                is_series = "Series" in cat_name or "مسلسلات" in cat_name
                
                if is_series:
                    cat = self.get_or_create_series_category(cat_name)
                    self.log(f"Syncing FasselHD Series category '{cat_name}'...")
                else:
                    cat = self.get_or_create_category(cat_name)
                    self.log(f"Syncing FasselHD Movie category '{cat_name}'...")

                base_url_clean = base_cat_url.rstrip('/')
                for page in range(1, max_pages + 1):
                    current_url = base_url_clean if page == 1 else f"{base_url_clean}/page/{page}"
                    self.log(f"Fetching page {page}: {current_url}")
                    
                    html_content = await self.fetch_page(current_url, wait_selector=".postDiv")
                    if not html_content:
                        self.log(f"Could not load page {page}, stopping category.")
                        break
                        
                    soup = BeautifulSoup(html_content, 'html.parser')
                    
                    # Only parse posts from the main list (#postList) to avoid syncing "Most Watched" sidebar/slider items repeatedly
                    post_container = soup.find(id="postList")
                    if post_container:
                        posts = post_container.find_all(class_="postDiv")
                    else:
                        # Fallback if postList id is missing
                        posts = soup.find_all(class_="postDiv")
                        
                    self.log(f"Found {len(posts)} items on page {page}.")
                    
                    if not posts:
                        self.log(f"No items found on page {page}, stopping category.")
                        break

                    for post in posts:
                        try:
                            a_tag = post.find("a", href=True)
                            if not a_tag:
                                continue
                            
                            detail_url = a_tag["href"]
                            if detail_url.startswith('/'):
                                detail_url = self.base_url + detail_url
                                
                            # Skip ad links
                            if any(x in detail_url.lower() for x in ["adexchangerapid", "visit.php", "/ad/", "onclick", "popads", "propeller"]):
                                self.log(f"Skipping advertising URL: {detail_url}")
                                continue

                            title_el = post.find(class_="h1") or post.find(class_="h4") or post.find("h3") or a_tag
                            title = title_el.text.strip() if title_el else "Unknown FasselHD Item"
                            title = re.sub(r'\s+', ' ', title).strip()
                            
                            # Skip ad titles
                            if any(x in title.lower() for x in ["فاصل إعلاني", "إعلان", "advertising", "sponsored"]):
                                self.log(f"Skipping advertising post: {title}")
                                continue

                            img_el = post.find("img")
                            poster = ""
                            if img_el:
                                poster = img_el.get("data-src") or img_el.get("data-lazy-src") or img_el.get("src") or ""
                                if poster and any(x in poster.lower() for x in ["blank.gif", "placeholder", "data:image/"]):
                                    alt_src = img_el.get("data-src") or img_el.get("data-lazy-src")
                                    if alt_src:
                                        poster = alt_src
                                
                            # ExtId from URL
                            ext_id = detail_url.rstrip('/').split('/')[-1]
                            
                            if is_series:
                                await self.sync_series_details(detail_url, title, poster, cat.id, ext_id, page=page)
                            else:
                                await self.sync_movie_details(detail_url, title, poster, cat.id, ext_id, page=page)
                        except Exception as item_err:
                            self.log(f"FasselHD item iteration error: {item_err}")
                            continue

        finally:
            await self.close_browser()

    async def sync_movie_details(self, detail_url, title, poster, category_id, ext_id, page=1):
        from ..db.models import Movie
        external_id = f"{self.source_name}_{ext_id}"
        existing = self.db.query(Movie).filter(Movie.external_id == external_id).first()
        
        # If movie is already synced with complete metadata, we can skip fetching details page entirely!
        if existing and existing.plot and existing.genre and existing.year and existing.rating not in ["8.0", "8", "", None]:
            self.log(f"Movie '{title}' already synced with full details (rating {existing.rating}). Skipping details page fetch.")
            self.add_movie(
                title=title,
                stream_url=detail_url,
                thumbnail=poster,
                category_id=category_id,
                external_id=ext_id,
                plot=existing.plot,
                rating=existing.rating,
                year=existing.year,
                genre=existing.genre
            )
            return

        self.log(f"Syncing FasselHD Movie: {title}")
        
        # Fetch the detail page to get full metadata (genres, year, rating, story)
        html = await self.fetch_page(detail_url, wait_selector=".singleDesc")
        
        plot = "مشاهدة وتحميل فيلم اون لاين بجودة عالية."
        genres = "Action, Drama"
        rating = "8.0"
        year = "2026"
        
        if html:
            soup = BeautifulSoup(html, 'html.parser')
            
            # Extract high-quality poster if available or fallback
            poster_div = soup.find(class_='posterImg')
            if poster_div:
                detail_img = poster_div.find('img')
                if detail_img:
                    alt_poster = detail_img.get('src') or detail_img.get('data-src') or detail_img.get('data-lazy-src')
                    if alt_poster and not any(x in alt_poster.lower() for x in ["blank.gif", "placeholder", "favicon"]):
                        poster = alt_poster

            # Extract story
            story_el = soup.find(class_='singleDesc')
            if story_el:
                plot = story_el.text.strip()
                
            info = soup.find(class_='singleInfo')
            if info:
                # Rating
                rating_match = re.search(r'(\d+(?:\.\d+)?)\s*/\s*10', info.text)
                if rating_match:
                    rating = rating_match.group(1)
                
                # Metadata lists
                genres_list = []
                for a in info.find_all('a', href=True):
                    href = a['href']
                    if 'cats' in href or 'categories' in href:
                        genres_list.append(urllib.parse.unquote(href.rstrip('/').split('/')[-1]))
                    elif 'years' in href and not year:
                        year = a.text.strip()
                        
                if genres_list:
                    genres = ", ".join(genres_list)

        # Look up IMDB rating for maximum accuracy
        imdb_rating = self.get_imdb_rating(title, year)
        if imdb_rating:
            self.log(f"Retrieved real IMDb rating for '{title}': {imdb_rating}")
            rating = imdb_rating

        # Ingest into DB
        self.add_movie(
            title=title,
            stream_url=detail_url,
            thumbnail=poster,
            category_id=category_id,
            external_id=ext_id,
            plot=plot,
            rating=rating,
            year=year,
            genre=genres
        )

    async def sync_series_details(self, detail_url, title, poster, category_id, ext_id, page=1):
        from ..db.models import Series, Episode
        external_id = f"{self.source_name}_{ext_id}"
        existing = self.db.query(Series).filter(Series.external_id == external_id).first()
        
        # If series is already synced with complete metadata, and we are past page 3 (where active ongoing shows reside),
        # we can skip loading the details page and fetching episodes to save time!
        if existing and existing.plot and existing.genre and existing.releaseDate and existing.rating not in ["8.0", "8", "", None]:
            if page > 3:
                ep_count = self.db.query(Episode).filter(Episode.series_id == existing.id).count()
                if ep_count > 0:
                    self.log(f"Series '{title}' already synced (archived page {page}, rating {existing.rating}). Skipping details page fetch.")
                    self.add_series(
                        title=title,
                        plot=existing.plot,
                        cover=poster,
                        rating=existing.rating,
                        genre=existing.genre,
                        releaseDate=existing.releaseDate,
                        category_id=category_id,
                        external_id=ext_id,
                        stream_url=detail_url
                    )
                    return

        self.log(f"Syncing FasselHD Series: {title}")
        
        # Fetch detail page
        html = await self.fetch_page(detail_url, wait_selector=".singleDesc")
        
        plot = "مشاهدة وتحميل مسلسل اون لاين بجودة عالية."
        genres = "Series"
        rating = "8.0"
        year = "2026"
        
        if html:
            soup = BeautifulSoup(html, 'html.parser')
            
            # Extract high-quality poster if available or fallback
            poster_div = soup.find(class_='posterImg')
            if poster_div:
                detail_img = poster_div.find('img')
                if detail_img:
                    alt_poster = detail_img.get('src') or detail_img.get('data-src') or detail_img.get('data-lazy-src')
                    if alt_poster and not any(x in alt_poster.lower() for x in ["blank.gif", "placeholder", "favicon"]):
                        poster = alt_poster

            # Extract story
            story_el = soup.find(class_='singleDesc')
            if story_el:
                plot = story_el.text.strip()
                
            info = soup.find(class_='singleInfo')
            if info:
                # Rating
                rating_match = re.search(r'(\d+(?:\.\d+)?)\s*/\s*10', info.text)
                if rating_match:
                    rating = rating_match.group(1)
                
                # Metadata lists
                genres_list = []
                for a in info.find_all('a', href=True):
                    href = a['href']
                    if 'cats' in href or 'categories' in href:
                        genres_list.append(urllib.parse.unquote(href.rstrip('/').split('/')[-1]))
                    elif 'years' in href and not year:
                        year = a.text.strip()
                        
                if genres_list:
                    genres = ", ".join(genres_list)

        # Look up IMDB rating
        imdb_rating = self.get_imdb_rating(title, year)
        if imdb_rating:
            self.log(f"Retrieved real IMDb rating for '{title}': {imdb_rating}")
            rating = imdb_rating
            
        series_db_id = self.add_series(
            title=title,
            plot=plot,
            cover=poster,
            rating=rating,
            genre=genres,
            releaseDate=year,
            category_id=category_id,
            external_id=ext_id,
            stream_url=detail_url
        )
        
        if not html:
            # Fallback single episode
            self.add_episode(
                series_id=series_db_id,
                title=f"{title} - الحلقة 1",
                season_number=1,
                episode_number=1,
                stream_url=detail_url,
                thumbnail=poster,
                external_id=f"{ext_id}_s1_e1"
            )
            return

        soup = BeautifulSoup(html, 'html.parser')
        
        # Scrape episode links on series details page
        # In FasselHD, episodes are listed inside a div class='episodes-list' or as links containing '/episodes/'
        episodes = []
        for a in soup.find_all('a', href=True):
            href = a['href']
            text = a.text.strip()
            if '/episodes/' in href or any(x in href for x in ["/watch/", "/episode/"]) and ("الحلقة" in text or "حلقة" in text):
                episodes.append((href, text))
                
        if not episodes:
            for a in soup.find_all('a', href=True):
                href = a['href']
                text = a.text.strip()
                match = re.search(r'(?:الحلقة|Episode|ep)\s*(\d+)', text, re.IGNORECASE)
                if match:
                    episodes.append((href, text))

        if not episodes:
            self.log("No episodes listed on series page. Registering default episode.")
            self.add_episode(
                series_id=series_db_id,
                title=f"{title} - الحلقة 1",
                season_number=1,
                episode_number=1,
                stream_url=detail_url,
                thumbnail=poster,
                external_id=f"{ext_id}_s1_e1"
            )
            return

        self.log(f"Found {len(episodes)} episodes for Series: {title}")
        for ep_href, ep_text in episodes:
            try:
                if ep_href.startswith('/'):
                    ep_href = self.base_url + ep_href
                    
                ep_num = 1
                # Try to get episode number from text
                ep_match = re.search(r'(?:الحلقة|Episode|ep)\s*(\d+)', ep_text, re.IGNORECASE)
                if ep_match:
                    ep_num = int(ep_match.group(1))
                elif ep_text.strip().isdigit():
                    ep_num = int(ep_text.strip())
                else:
                    # Try from unquoted href
                    unquoted_href = urllib.parse.unquote(ep_href)
                    ep_url_match = re.search(r'(?:الحلقة|Episode|ep)[-_\s]*(\d+)', unquoted_href, re.IGNORECASE)
                    if ep_url_match:
                        ep_num = int(ep_url_match.group(1))
                    else:
                        # Fallback to any trailing digit in URL
                        trailing_digits = re.findall(r'\b\d+\b', unquoted_href)
                        if trailing_digits:
                            ep_num = int(trailing_digits[-1])

                s_num = 1
                # Try to get season number from text
                s_match = re.search(r'(?:الموسم|Season|s)\s*(\d+)', ep_text, re.IGNORECASE)
                if s_match:
                    s_num = int(s_match.group(1))
                else:
                    # Try from unquoted href
                    unquoted_href = urllib.parse.unquote(ep_href)
                    s_url_match = re.search(r'(?:الموسم|Season|s)[-_\s]*(\d+)', unquoted_href, re.IGNORECASE)
                    if s_url_match:
                        s_num = int(s_url_match.group(1))
                    else:
                        # Convert Arabic word seasons
                        arabic_seasons = {
                            "الاول": 1, "الأول": 1, "الثاني": 2, "الثالث": 3, "الرابع": 4,
                            "الخامس": 5, "السادس": 6, "السابع": 7, "الثامن": 8, "التاسع": 9,
                            "العاشر": 10
                        }
                        for k, v in arabic_seasons.items():
                            if k in unquoted_href:
                                s_num = v
                                break
                    
                ep_title = f"{title} - الموسم {s_num} الحلقة {ep_num}"
                ep_ext_id = f"{ext_id}_s{s_num}_e{ep_num}"
                
                self.add_episode(
                    series_id=series_db_id,
                    title=ep_title,
                    season_number=s_num,
                    episode_number=ep_num,
                    stream_url=ep_href,
                    thumbnail=poster,
                    external_id=ep_ext_id
                )
            except Exception as ep_err:
                self.log(f"Episode ingestion error: {ep_err}")
                continue
