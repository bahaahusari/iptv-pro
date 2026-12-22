from .base import BaseScraper
from bs4 import BeautifulSoup
import re
from urllib.parse import urlparse

class CimaNowScraper(BaseScraper):
    def __init__(self, db, source_name="cimanow", log_callback=None):
        super().__init__(db, source_name, log_callback)
        self.base_url = "https://cimanow.cc"

    def parse_title_and_season(self, title: str):
        season_num = 1
        # Check for "ج1" / "ج 1" / "ج2" etc
        match = re.search(r'\bج\s*(\d+)\b', title)
        if match:
            season_num = int(match.group(1))
            title = re.sub(r'\bج\s*\d+\b', '', title)
        else:
            # Check for "الموسم 1" / "الموسم الاول" etc
            match = re.search(r'الموسم\s*(\d+)', title)
            if match:
                season_num = int(match.group(1))
                title = re.sub(r'الموسم\s*\d+', '', title)
            else:
                arabic_seasons = {
                    "الاول": 1, "الأول": 1, "الثاني": 2, "الثانية": 2, "الثالث": 3, "الرابع": 4,
                    "الخامس": 5, "السادس": 6, "السابع": 7, "الثامن": 8, "التاسع": 9, "العاشر": 10
                }
                for word, s_val in arabic_seasons.items():
                    if f"الجزء {word}" in title or f"الموسم {word}" in title or f"ج {word}" in title:
                        season_num = s_val
                        title = title.replace(f"الجزء {word}", "").replace(f"الموسم {word}", "").replace(f"ج {word}", "")
                        break
                        
        title = re.sub(r'\s+', ' ', title).strip()
        title = title.strip('-').strip()
        return title, season_num

    def slugify_arabic(self, text: str) -> str:
        text = re.sub(r'[^\w\s]', '', text)
        text = re.sub(r'\s+', '-', text)
        return text.strip('-').lower()

    async def run(self, category_urls=None, max_pages=5):
        if category_urls is None:
            category_urls = {
                "Arabic Movies (CimaNow)": "https://cimanow.cc/category/%d8%a7%d9%81%d9%84%d8%a7%d9%85-%d8%b9%d8%b1%d8%a8%d9%8a%d8%a9/",
                "English Movies (CimaNow)": "https://cimanow.cc/category/%d8%a7%d9%81%d9%84%d8%a7%d9%85-%d8%a7%d8%ac%d9%86%d8%a8%d9%8a%d8%a9/",
                "Anime Movies (CimaNow)": "https://cimanow.cc/category/%d8%a7%d9%81%d9%84%d8%a7%d9%85-%d8%a7%d9%86%d9%8a%d9%85%d9%8a%d8%b4%d9%86/",
                "Arabic Series (CimaNow)": "https://cimanow.cc/category/%d9%85%d8%b3%d9%84%d8%b3%d9%84%d8%a7%d8%aa-%d8%b9%d8%b1%d8%a8%d9%8a%d8%a9/",
                "Turkish Series (CimaNow)": "https://cimanow.cc/category/%d9%85%d8%b3%d9%84%d8%b3%d9%84%d8%a7%d8%aa-%d8%aa%d8%b1%d9%83%d9%8a%d8%a9/",
                "English Series (CimaNow)": "https://cimanow.cc/category/%d9%85%d8%b3%d9%84%d8%b3%d9%84%d8%a7%d8%aa-%d8%a7%d8%ac%d9%86%d8%a8%d9%8a%d8%a9/",
                "Anime Series (CimaNow)": "https://cimanow.cc/category/%d9%85%d8%b3%d9%84%d8%b3%d9%84%d8%a7%d8%aa-%d8%a7%d9%86%d9%8a%d9%85%d9%8a%d8%b4%d9%86/"
            }

        try:
            for cat_name, start_url in category_urls.items():
                self.check_cancelled()
                is_series = ("Series" in cat_name or "مسلسلات" in cat_name or "series" in start_url.lower())
                
                if is_series:
                    cat = self.get_or_create_series_category(cat_name)
                    self.log(f"Syncing CimaNow Series category '{cat_name}' via Playwright...")
                else:
                    cat = self.get_or_create_category(cat_name)
                    self.log(f"Syncing CimaNow Movie category '{cat_name}' via Playwright...")

                for page in range(1, max_pages + 1):
                    if page == 1:
                        page_url = start_url
                    else:
                        page_url = f"{start_url.rstrip('/')}/page/{page}/"
                    
                    self.log(f"Fetching {page_url} ...")
                    html = await self.fetch_page(page_url, wait_selector="article, .item, .box")
                    if not html:
                        self.log(f"CimaNow HTML fetch failed at page {page}.")
                        break
                    
                    soup = BeautifulSoup(html, 'html.parser')
                    
                    # Extract items
                    items = []
                    seen_hrefs = set()
                    
                    # Find article tags
                    for article in soup.find_all('article'):
                        a_tag = article.find('a')
                        if not a_tag:
                            continue
                        img_tag = article.find('img')
                        if not img_tag:
                            continue
                        
                        href = a_tag.get('href')
                        if not href or '/category/' in href or '/release-year/' in href or '/actor/' in href:
                            continue
                            
                        if href in seen_hrefs:
                            continue
                        seen_hrefs.add(href)
                        
                        title = img_tag.get('alt') or img_tag.get('title') or ""
                        title = title.strip()
                        if not title:
                            title_el = article.find(['h2', 'h3', 'h4', 'strong'])
                            if title_el:
                                title = title_el.text.strip()
                            else:
                                title = a_tag.text.strip()
                                
                        title = re.sub(r'\s+', ' ', title).strip()
                        
                        # Fix Arabic title issues
                        if not title:
                            title = "CimaNow Content"
                            
                        img = img_tag.get('data-src') or img_tag.get('data-lazy-src') or img_tag.get('src') or ""
                        if "loading.svg" in img or "data:image" in img:
                            img = img_tag.get('data-lazy-src') or img_tag.get('src') or img
                            
                        if not img.startswith('http') and img:
                            img = img_tag.get('data-dot') or img
                            
                        # Extract year/rating if available
                        year = ""
                        genre = ""
                        for li in article.find_all('li'):
                            txt = li.text.strip()
                            if re.match(r'^\d{4}$', txt):
                                year = txt
                            elif '،' in txt or ',' in txt or any(g in txt for g in ['دراما', 'اكشن', 'رعب', 'كوميدي', 'خيال', 'جريمة', 'تشويق']):
                                genre = txt
                                
                        items.append({
                            "title": title,
                            "href": href,
                            "img": img,
                            "year": year,
                            "genre": genre
                        })
                        
                    self.log(f"Found {len(items)} items on CimaNow page {page}")
                    if not items:
                        self.log(f"No items found on page {page}, stopping category.")
                        break
                        
                    for item in items:
                        try:
                            if is_series:
                                cleaned_title, season_num = self.parse_title_and_season(item["title"])
                                ext_id = self.slugify_arabic(cleaned_title)
                                await self.sync_series_details(item["href"], cleaned_title, item["img"], item["genre"], item["year"], cat.id, ext_id, season_num)
                            else:
                                parsed_url = urlparse(item["href"])
                                path_parts = [p for p in parsed_url.path.split('/') if p]
                                ext_id = path_parts[-1] if path_parts else "cima_" + str(hash(item["href"]))
                                await self.sync_movie_details(
                                    movie_url=item["href"],
                                    title=item["title"],
                                    cover=item["img"],
                                    genre=item["genre"],
                                    year=item["year"],
                                    category_id=cat.id,
                                    ext_id=ext_id
                                )
                        except Exception as item_err:
                            self.log(f"Error ingesting item {item['title']}: {item_err}")
        finally:
            await self.close_browser()

    async def sync_movie_details(self, movie_url, title, cover, genre, year, category_id, ext_id):
        from ..db.models import Movie
        external_id = f"{self.source_name}_{ext_id}"
        existing = self.db.query(Movie).filter(Movie.external_id == external_id).first()
        
        if existing and existing.plot:
            self.add_movie(
                title=existing.title,
                stream_url=movie_url,
                thumbnail=existing.thumbnail,
                category_id=category_id,
                external_id=ext_id,
                plot=existing.plot,
                rating=existing.rating,
                year=existing.year,
                genre=existing.genre or genre
            )
            return

        self.log(f"Fetching Movie details from: {movie_url}")
        html = await self.fetch_page(movie_url)
        
        # Fallbacks
        fallback_year = year or None
        if not fallback_year:
            match_y = re.search(r'\b(19\d\d|20\d\d)\b', title)
            if match_y:
                fallback_year = match_y.group(1)
                
        fallback_plot = f"شاهد {title} اون لاين بجودة عالية."
        
        if not html:
            self.add_movie(
                title=title,
                stream_url=movie_url,
                thumbnail=cover,
                category_id=category_id,
                external_id=ext_id,
                plot=fallback_plot,
                rating="8.0",
                year=fallback_year,
                genre=genre
            )
            return

        soup = BeautifulSoup(html, 'html.parser')
        
        # Check description
        plot = ""
        desc_el = soup.find('div', class_='story') or soup.find('p', class_='description') or soup.find('div', class_='description')
        if desc_el:
            plot = desc_el.text.strip()
        if not plot:
            plot = fallback_plot
            
        # Try to find IMDb rating on page
        rating = "8.0"
        match_rating = re.search(r'IMDb\s*:\s*(\d+(\.\d+)?)', html, re.IGNORECASE)
        if match_rating:
            rating = match_rating.group(1)
        else:
            # fallback rating search in elements
            rate_el = soup.find(string=re.compile(r'IMDb', re.IGNORECASE))
            if rate_el:
                match_r = re.search(r'(\d+(\.\d+)?)', rate_el)
                if match_r:
                    rating = match_r.group(1)
                    
        self.add_movie(
            title=title,
            stream_url=movie_url,
            thumbnail=cover,
            category_id=category_id,
            external_id=ext_id,
            plot=plot,
            rating=rating,
            year=fallback_year,
            genre=genre
        )
        self.log(f"Ingested CimaNow Movie with rich details: {title} (Rating: {rating}, Year: {fallback_year}, Genre: {genre})")

    async def sync_series_details(self, series_url, title, cover, genre, release_date, category_id, ext_id, initial_season_num):
        self.log(f"Fetching Series details from: {series_url}")
        html = await self.fetch_page(series_url)
        if not html:
            self.log(f"Failed to fetch series page: {series_url}")
            return
            
        soup = BeautifulSoup(html, 'html.parser')
        
        # Check description
        plot = ""
        desc_el = soup.find('div', class_='story') or soup.find('p', class_='description') or soup.find('div', class_='description')
        if desc_el:
            plot = desc_el.text.strip()
            
        # Try schema or fallback genre if not present
        if not genre:
            genre = "Series"
            
        self.log(f"Ingesting Series: {title} (Year: {release_date})")
        series_id = self.add_series(
            title=title,
            plot=plot,
            cover=cover,
            rating=None,
            genre=genre,
            releaseDate=release_date,
            category_id=category_id,
            external_id=ext_id,
            stream_url=series_url
        )
        
        # Ingest current page episodes
        await self.ingest_cimanow_season_episodes(soup, series_id, initial_season_num, cover)
        
        # Fetch other seasons dynamically if present in seasons section
        seasons_section = soup.find('section', {'aria-label': 'seasons'})
        if seasons_section:
            links = seasons_section.find_all('a')
            for a in links:
                s_href = a.get('href')
                s_text = a.text.strip()
                if s_href and s_href != series_url:
                    _, s_num = self.parse_title_and_season(s_text)
                    self.log(f"Fetching other Season {s_num} page: {s_href}")
                    s_html = await self.fetch_page(s_href)
                    if s_html:
                        s_soup = BeautifulSoup(s_html, 'html.parser')
                        await self.ingest_cimanow_season_episodes(s_soup, series_id, s_num, cover)

    async def ingest_cimanow_season_episodes(self, soup, series_id, season_num, cover):
        episodes = []
        for tab in soup.find_all('ul', class_='tabcontent'):
            for li in tab.find_all('li'):
                a_tag = li.find('a')
                if not a_tag:
                    continue
                href = a_tag.get('href')
                text = a_tag.text.strip()
                if href:
                    if any(x in href for x in ['/category/', '/release-year/', '/actor/', '/selary/', '/tags/', '/author/']):
                        continue
                    ep_num_match = re.search(r'\d+', text)
                    ep_num = int(ep_num_match.group(0)) if ep_num_match else len(episodes) + 1
                    episodes.append({
                        "href": href,
                        "num": ep_num,
                        "text": text
                    })
                    
        if not episodes:
            for a_tag in soup.find_all('a'):
                href = a_tag.get('href')
                text = a_tag.text.strip()
                if href and ('حلقة' in text or 'الحلقة' in text or 'ep' in text.lower()):
                    if any(x in href for x in ['/category/', '/release-year/', '/actor/', '/selary/', '/tags/', '/author/']):
                        continue
                    ep_num_match = re.search(r'\d+', text)
                    ep_num = int(ep_num_match.group(0)) if ep_num_match else len(episodes) + 1
                    episodes.append({
                        "href": href,
                        "num": ep_num,
                        "text": text
                    })
                    
        self.log(f"Ingesting {len(episodes)} episodes for Season {season_num}")
        for ep in episodes:
            parsed_ep = urlparse(ep["href"])
            ep_parts = [p for p in parsed_ep.path.split('/') if p]
            ep_ext_id = ep_parts[-1] if ep_parts else f"ep_{series_id}_{season_num}_{ep['num']}"
            
            # Ensure unique external_id per season
            ep_ext_id = f"s{season_num}_{ep_ext_id}"
            ep_title = f"Season {season_num} Episode {ep['num']}"
            
            self.add_episode(
                series_id=series_id,
                title=ep_title,
                season_number=season_num,
                episode_number=ep['num'],
                stream_url=ep["href"],
                thumbnail=cover,
                external_id=ep_ext_id
            )
