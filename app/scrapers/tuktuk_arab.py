from .base import BaseScraper
from bs4 import BeautifulSoup
import urllib.parse
import re

class TuktukArabScraper(BaseScraper):
    def __init__(self, db, source_name="tuktukarab", log_callback=None):
        super().__init__(db, source_name, log_callback)
        self.base_url = "https://tuk.tuktukarab.store"

    async def run(self, category_urls=None, max_pages=5):
        if category_urls is None:
            category_urls = {
                "English Movies (tuktukarab)": f"{self.base_url}/category/movies-2/",
                "English Series (tuktukarab)": f"{self.base_url}/channel/full-series-1/",
                "Netflix Series (tuktukarab)": f"{self.base_url}/channel/series-netflix-2/"
            }
            
        try:
            for cat_name, start_url in category_urls.items():
                self.check_cancelled()
                is_series = ("series" in cat_name.lower() or "series" in start_url.lower() or "channel" in start_url.lower())
                
                if is_series:
                    cat = self.get_or_create_series_category(cat_name)
                    self.log(f"Syncing TuktukArab Series category '{cat_name}' via Playwright...")
                else:
                    cat = self.get_or_create_category(cat_name)
                    self.log(f"Syncing TuktukArab Movie category '{cat_name}' via Playwright...")
                    
                for page in range(1, max_pages + 1):
                    if page == 1:
                        page_url = start_url
                    else:
                        parsed = urllib.parse.urlparse(start_url)
                        if parsed.query:
                            qs = urllib.parse.parse_qs(parsed.query)
                            qs['pagenum'] = [str(page)]
                            new_query = urllib.parse.urlencode(qs, doseq=True)
                            page_url = urllib.parse.urlunparse((
                                parsed.scheme,
                                parsed.netloc,
                                parsed.path,
                                parsed.params,
                                new_query,
                                parsed.fragment
                            ))
                        else:
                            path = parsed.path.rstrip('/')
                            new_path = f"{path}/page/{page}/"
                            page_url = urllib.parse.urlunparse((
                                parsed.scheme,
                                parsed.netloc,
                                new_path,
                                parsed.params,
                                parsed.query,
                                parsed.fragment
                            ))
                    self.log(f"Fetching {page_url} ...")
                    
                    html = await self.fetch_page(page_url, wait_selector=".Block--Item")
                    if not html:
                        self.log(f"TuktukArab HTML fetch failed at page {page}.")
                        break
                        
                    soup = BeautifulSoup(html, 'html.parser')
                    items = soup.find_all('div', class_='Block--Item')
                    self.log(f"Found {len(items)} items on TuktukArab page {page}")
                    
                    if not items:
                        self.log(f"No items found on page {page}, stopping category.")
                        break
                    
                    for item in items:
                        try:
                            a_el = item.find('a')
                            if not a_el: continue
                            title = a_el.get('title') or a_el.text.strip()
                            url = a_el['href']
                            
                            if url.startswith('/'):
                                url = self.base_url + url
                            
                            img_el = a_el.find('img')
                            img = ""
                            if img_el:
                                img = img_el.get('data-src') or img_el.get('src') or ""
                            
                            ext_id = url.rstrip('/').split('/')[-1]
                            
                            # Dynamic classification of movie vs series
                            decoded_url = urllib.parse.unquote(url).lower()
                            title_lower = title.lower()
                            
                            is_item_series = False
                            if "/series/" in decoded_url or "مسلسل" in title_lower or "مسلسل" in decoded_url:
                                is_item_series = True
                            elif "فيلم" in title_lower or "فيلم" in decoded_url or "/movies/" in decoded_url:
                                is_item_series = False
                            elif any(x in title_lower for x in ["الموسم", "الحلقة", "حلقة"]):
                                is_item_series = True
                            else:
                                is_item_series = is_series
                            
                            if is_item_series:
                                if cat.type == "series":
                                    target_cat_id = cat.id
                                else:
                                    target_cat = self.get_or_create_series_category("English Series (tuktukarab)")
                                    target_cat_id = target_cat.id
                                await self.sync_series_details(url, title, img, target_cat_id, ext_id)
                            else:
                                if cat.type == "movie":
                                    target_cat_id = cat.id
                                else:
                                    target_cat = self.get_or_create_category("English Movies (tuktukarab)")
                                    target_cat_id = target_cat.id
                                await self.sync_movie_details(url, title, img, target_cat_id, ext_id)
                        except Exception as e:
                            self.log(f"TuktukArab item parse error: {e}")
                            continue
        finally:
            await self.close_browser()

    async def sync_movie_details(self, movie_url, title, cover, category_id, ext_id):
        from ..db.models import Movie
        external_id = f"{self.source_name}_{ext_id}"
        existing = self.db.query(Movie).filter(Movie.external_id == external_id).first()
        
        if existing and existing.plot and existing.genre and existing.year:
            current_rating = existing.rating
            if not current_rating or current_rating in ["8.0", "8", ""]:
                real_rating = self.get_imdb_rating(existing.title or title, existing.year)
                if real_rating and real_rating != "8.0":
                    existing.rating = real_rating
                    try:
                        self.db.commit()
                    except Exception as e:
                        self.db.rollback()
                        self.log(f"DB Error committing rating in tuktuk_arab: {e}")
            
            self.add_movie(
                title=existing.title,
                stream_url=movie_url,
                thumbnail=existing.thumbnail,
                category_id=category_id,
                external_id=ext_id,
                plot=existing.plot,
                rating=existing.rating,
                year=existing.year,
                genre=existing.genre
            )
            return

        self.log(f"Fetching Movie details from: {movie_url}")
        html = await self.fetch_page(movie_url)
        
        fallback_plot = f"شاهد {title} اون لاين بجودة عالية."
        fallback_year = None
        match_y = re.search(r'\b(19\d\d|20\d\d)\b', title)
        if match_y:
            fallback_year = match_y.group(1)
            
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
                genre=""
            )
            return

        soup = BeautifulSoup(html, 'html.parser')
        
        plot = ""
        desc_el = soup.find('div', class_='story') or soup.find('p', class_='description') or soup.find('div', class_='description')
        if desc_el:
            plot = desc_el.text.strip()
        if not plot:
            plot = fallback_plot
            
        genres = []
        for g_a in soup.find_all('a'):
            g_href = g_a.get('href') or ""
            if "/genre/" in g_href:
                g_text = g_a.text.strip()
                if g_text and g_text not in genres:
                    genres.append(g_text)
        genre = ", ".join(genres) if genres else ""
        
        year = fallback_year
        for y_a in soup.find_all('a'):
            y_href = y_a.get('href') or ""
            if "/release-year/" in y_href:
                y_text = y_a.text.strip()
                if re.match(r'^\d{4}$', y_text):
                    year = y_text
                    break

        rating = self.get_imdb_rating(title, year)
        
        self.add_movie(
            title=title,
            stream_url=movie_url,
            thumbnail=cover,
            category_id=category_id,
            external_id=ext_id,
            plot=plot,
            rating=rating,
            year=year,
            genre=genre
        )

    async def sync_series_details(self, series_url, title, cover, category_id, ext_id):
        self.log(f"Fetching Series details from: {series_url}")
        html = await self.fetch_page(series_url)
        if not html:
            self.log(f"Failed to fetch series page: {series_url}")
            return
            
        soup = BeautifulSoup(html, 'html.parser')
        
        plot = ""
        desc_el = soup.find('div', class_='story') or soup.find('p', class_='description') or soup.find('div', class_='description')
        if desc_el:
            plot = desc_el.text.strip()
        if not plot:
            plot = f"شاهد مسلسل {title} اون لاين بجودة عالية."
            
        genres = []
        for g_a in soup.find_all('a'):
            g_href = g_a.get('href') or ""
            if "/genre/" in g_href:
                g_text = g_a.text.strip()
                if g_text and g_text not in genres:
                    genres.append(g_text)
        genre = ", ".join(genres) if genres else "Series"
        
        year = None
        match_y = re.search(r'\b(19\d\d|20\d\d)\b', title)
        if match_y:
            year = match_y.group(1)
        for y_a in soup.find_all('a'):
            y_href = y_a.get('href') or ""
            if "/release-year/" in y_href:
                y_text = y_a.text.strip()
                if re.match(r'^\d{4}$', y_text):
                    year = y_text
                    break
                    
        rating = self.get_imdb_rating(title, year)
        
        series_id = self.add_series(
            title=title,
            plot=plot,
            cover=cover,
            rating=rating,
            genre=genre,
            releaseDate=year,
            category_id=category_id,
            external_id=ext_id,
            stream_url=series_url
        )
        
        seasons_sec = soup.find('section', class_='allseasonss')
        season_urls = []
        if seasons_sec:
            for s_a in seasons_sec.find_all('a'):
                s_href = s_a.get('href')
                s_title = s_a.get('title') or s_a.text.strip()
                if s_href:
                    if s_href.startswith('/'):
                        s_href = self.base_url + s_href
                    season_urls.append((s_href, s_title))
                    
        if not season_urls:
            season_urls.append((series_url, title))
            
        for s_url, s_title in season_urls:
            await self.ingest_season_episodes(s_url, s_title, series_id, cover)

    async def ingest_season_episodes(self, season_url, season_title, series_id, default_cover):
        self.log(f"Fetching Season episodes from: {season_url}")
        html = await self.fetch_page(season_url)
        if not html:
            self.log(f"Failed to fetch season episodes page: {season_url}")
            return
            
        soup = BeautifulSoup(html, 'html.parser')
        
        ep_container = soup.find(class_="allepcont")
        if not ep_container:
            self.log(f"No allepcont container found on season page: {season_url}")
            return
            
        ep_links = ep_container.find_all('a')
        self.log(f"Found {len(ep_links)} episode links on season page.")
        
        for ep_a in ep_links:
            ep_url = ep_a.get('href')
            if not ep_url:
                continue
            if ep_url.startswith('/'):
                ep_url = self.base_url + ep_url
                
            ep_title = ep_a.get('title') or ep_a.text.strip()
            if not ep_title:
                h2 = ep_a.find('h2')
                if h2:
                    ep_title = h2.text.strip()
                    
            if not ep_title:
                ep_title = "Episode"
                
            ep_thumb = default_cover
            img_tag = ep_a.find('img')
            if img_tag:
                ep_thumb = img_tag.get('data-src') or img_tag.get('src') or default_cover
                
            s_num, ep_num = self.parse_season_episode(ep_title, ep_url, season_title)
            
            cleaned_title = ep_title.replace("تحميل", "").replace("مشاهدة", "").replace("اون لاين", "").strip()
            ep_ext_id = ep_url.rstrip('/').split('/')[-1]
            
            self.add_episode(
                series_id=series_id,
                title=cleaned_title,
                season_number=s_num,
                episode_number=ep_num,
                stream_url=ep_url,
                thumbnail=ep_thumb,
                external_id=ep_ext_id,
                plot="",
                rating="8.0",
                duration=None
            )

    def parse_season_episode(self, title, url=None, season_context=None):
        arabic_ordinals = {
            "الأولى": 1, "الاولى": 1, "الأول": 1, "الاول": 1,
            "الثانية": 2, "الثاني": 2,
            "الثالثة": 3, "الثالث": 3,
            "الرابعة": 4, "الرابع": 4,
            "الخامسة": 5, "الخامس": 5,
            "السادسة": 6, "السادس": 6,
            "السابعة": 7, "السابع": 7,
            "الثامنة": 8, "الثامن": 8,
            "التاسعة": 9, "التاسع": 9,
            "العاشرة": 10, "العاشر": 10,
            "الحادية عشر": 11, "الحادي عشر": 11,
            "الثانية عشر": 12, "الثاني عشر": 12,
            "الثالثة عشر": 13, "الثالث عشر": 13,
            "الرابعة عشر": 14, "الرابع عشر": 14,
            "الخامسة عشر": 15, "الخامس عشر": 15,
            "السادسة عشر": 16, "السادس عشر": 16,
            "السابعة عشر": 17, "السابع عشر": 17,
            "الثامنة عشر": 18, "الثامن عشر": 18,
            "التاسعة عشر": 19, "التاسع عشر": 19,
            "العشرون": 20
        }
        
        season_num = 1
        
        if season_context:
            m_s = re.search(r'الموسم\s*(\d+)', season_context)
            if m_s:
                season_num = int(m_s.group(1))
            else:
                for k, v in arabic_ordinals.items():
                    if k in season_context:
                        season_num = v
                        break
        else:
            m_s = re.search(r'الموسم\s*(\d+)', title)
            if m_s:
                season_num = int(m_s.group(1))
            else:
                for k, v in arabic_ordinals.items():
                    if f"الموسم {k}" in title:
                        season_num = v
                        break
                        
        if season_num == 1 and url:
            decoded_url = urllib.parse.unquote(url)
            m_url = re.search(r'الموسم-(\d+)|season-(\d+)', decoded_url, re.IGNORECASE)
            if m_url:
                season_num = int(m_url.group(1) or m_url.group(2))
            else:
                for k, v in arabic_ordinals.items():
                    if f"الموسم-{k}" in decoded_url:
                        season_num = v
                        break
                        
        ep_num = 1
        m_ep = re.search(r'الحلقة\s*(\d+)', title)
        if m_ep:
            ep_num = int(m_ep.group(1))
        else:
            for k, v in arabic_ordinals.items():
                if f"الحلقة {k}" in title:
                    ep_num = v
                    break
                    
        return season_num, ep_num
