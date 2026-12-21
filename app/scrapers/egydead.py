from .base import BaseScraper
from bs4 import BeautifulSoup
import asyncio
import re
import json

class EgyDeadScraper(BaseScraper):
    def __init__(self, db, source_name="egydead", log_callback=None):
        super().__init__(db, source_name, log_callback)
        self.base_url = "https://egydead.ca"

    async def run(self, category_urls=None, max_pages=50):
        if category_urls is None:
            category_urls = {
                "English Movies (EgyDead)": f"{self.base_url}/Movies",
                "Netflix Movies (EgyDead)": f"{self.base_url}/Netflix",
                "Family Movies (EgyDead)": f"{self.base_url}/Family-movies",
                "Asian Movies (EgyDead)": f"{self.base_url}/asian-movies",
                "Indian Movies (EgyDead)": f"{self.base_url}/indian-movies",
                "Turkish Movies (EgyDead)": f"{self.base_url}/turkish-movies",
                "Movie Series (EgyDead)": f"{self.base_url}/Movie_Series",
                "English Series (EgyDead)": f"{self.base_url}/series-Movies",
                "Turkish Series (EgyDead)": f"{self.base_url}/turkish-series",
                "Arabic Series (EgyDead)": f"{self.base_url}/arabic-series",
                "Netflix Series (EgyDead)": f"{self.base_url}/Netflix-series"
            }
            
        try:
            await self.init_browser()
            for cat_name, start_url in category_urls.items():
                is_series = ("Series" in cat_name or "مسلسلات" in cat_name or "series" in start_url.lower()) and "Movie Series" not in cat_name and "movie_series" not in start_url.lower()
                
                if is_series:
                    cat = self.get_or_create_series_category(cat_name)
                    self.log(f"Syncing EgyDead Series category '{cat_name}' via Playwright...")
                else:
                    cat = self.get_or_create_category(cat_name)
                    self.log(f"Syncing EgyDead Movie category '{cat_name}' via Playwright...")
                    
                for page in range(1, max_pages + 1):
                    if page == 1:
                        page_url = start_url
                    else:
                        page_url = f"{start_url}?page={page}"
                    self.log(f"Fetching {page_url} ...")
                    
                    html = await self.fetch_page(page_url, wait_selector=".aspect-poster")
                    if not html: 
                        self.log(f"EgyDead HTML fetch failed at page {page}.")
                        break
                    
                    soup = BeautifulSoup(html, 'html.parser')
                    items = []
                    for div in soup.find_all('div'):
                        classes = div.get('class', [])
                        if 'aspect-poster' in classes:
                            items.append(div)
                    self.log(f"Found {len(items)} items on EgyDead page {page}")
                    
                    if not items:
                        self.log(f"No items found on page {page}, stopping category.")
                        break
                    
                    for item in items:
                        try:
                            a_title = item.find('a', href=lambda h: h and '/titles/' in h)
                            a_watch = item.find('a', href=lambda h: h and '/watch/' in h)
                            
                            if is_series:
                                if not a_title: continue
                                url = a_title['href']
                            else:
                                if not a_watch and not a_title: continue
                                url = (a_watch or a_title)['href']
                            
                            # Filter out relative URLs if they happen
                            if url.startswith('/'):
                                url = self.base_url + url
                            
                            img_el = item.find('img')
                            img = ""
                            title = ""
                            if img_el:
                                img = img_el.get('src') or img_el.get('data-src') or ""
                                title = img_el.get('alt') or ""
                                if title.startswith("Poster for "):
                                    title = title[len("Poster for "):]
                                title = title.strip()
                            
                            if not title and a_title:
                                title = a_title.text.strip()
                            
                            ext_id = url.rstrip('/').split('/')[-1]
                            
                            if is_series:
                                await self.sync_series_details(url, cat.id, ext_id)
                            else:
                                detail_url = a_title['href'] if a_title else url
                                if detail_url.startswith('/'):
                                    detail_url = self.base_url + detail_url
                                await self.sync_movie_details(detail_url, url, img, title, cat.id, ext_id)
                        except Exception as e:
                            self.log(f"EgyDead item parse error: {e}")
                            continue
        finally:
            await self.close_browser()

    async def sync_series_details(self, series_url, category_id, ext_id):
        self.log(f"Fetching Series details from: {series_url}")
        html = await self.fetch_page(series_url)
        if not html:
            self.log(f"Failed to fetch series page: {series_url}")
            return
            
        match = re.search(r"window\.bootstrapData\s*=\s*(.*?)\s*</script>", html, re.DOTALL)
        if not match:
            self.log(f"No bootstrapData found for series: {series_url}")
            return
            
        try:
            json_str = match.group(1).strip().rstrip(';')
            data = json.loads(json_str)
            title_page = data.get("loaders", {}).get("titlePage") or {}
            title_data = title_page.get("title") or {}
            if not title_data:
                return
                
            name = title_data.get("name") or ""
            plot = title_data.get("description") or ""
            cover = title_data.get("poster") or ""
            rating = title_data.get("rating")
            releaseDate = title_data.get("year") or title_data.get("release_date") or ""
            
            genres_list = [g.get("display_name") for g in title_data.get("genres", []) if g.get("display_name")]
            genre = ", ".join(genres_list) if genres_list else "Series"
            
            self.log(f"Ingesting Series: {name} (Rating: {rating}, Year: {releaseDate})")
            
            series_id = self.add_series(
                title=name,
                plot=plot,
                cover=cover,
                rating=rating,
                genre=genre,
                releaseDate=releaseDate,
                category_id=category_id,
                external_id=ext_id,
                stream_url=series_url
            )
            
            # Ingest episodes from all seasons
            title_id = title_data.get("id")
            episodes_obj = title_page.get("episodes") or {}
            episodes_data = episodes_obj.get("data", []) if isinstance(episodes_obj, dict) else []
            active_season_num = None
            if episodes_data:
                active_season_num = episodes_data[0].get("season_number")
                
            await self.ingest_episodes_list(episodes_data, series_id, cover)
            
            # Fetch other seasons
            seasons_obj = title_page.get("seasons") or {}
            seasons_list = seasons_obj.get("data", []) if isinstance(seasons_obj, dict) else []
            for s in seasons_list:
                s_num = s.get("number")
                if s_num == active_season_num:
                    continue
                
                self.log(f"Fetching Season {s_num} episodes dynamically via API...")
                api_url = f"/api/v1/titles/{title_id}/seasons/{s_num}"
                try:
                    res = await self.page.evaluate(f"""
                        async () => {{
                            try {{
                                const r = await fetch('{api_url}');
                                if (!r.ok) return {{}};
                                return await r.json();
                            }} catch(e) {{
                                return {{}};
                            }}
                        }}
                    """)
                    season_episodes = res.get("episodes", {}).get("data", []) if isinstance(res, dict) else []
                    self.log(f"Found {len(season_episodes)} episodes for Season {s_num}")
                    await self.ingest_episodes_list(season_episodes, series_id, cover)
                except Exception as ex:
                    self.log(f"Error fetching Season {s_num} episodes: {ex}")
        except Exception as e:
            self.log(f"Error parsing series bootstrapData: {e}")

    async def ingest_episodes_list(self, episodes_data, series_id, cover):
        for ep in episodes_data:
            if not isinstance(ep, dict):
                continue
            season_num = ep.get("season_number", 1)
            ep_num = ep.get("episode_number", 1)
            ep_title = ep.get("name") or f"Episode {ep_num}"
            ep_poster = ep.get("poster") or cover
            ep_plot = ep.get("description") or ""
            ep_rating = ep.get("rating")
            ep_duration = ep.get("runtime")
            
            video_id = ep.get("primary_video", {}).get("id")
            if not video_id:
                continue
                
            watch_url = f"{self.base_url}/watch/{video_id}"
            self.add_episode(
                series_id=series_id,
                title=ep_title,
                season_number=season_num,
                episode_number=ep_num,
                stream_url=watch_url,
                thumbnail=ep_poster,
                external_id=str(video_id),
                plot=ep_plot,
                rating=ep_rating,
                duration=ep_duration
            )

    async def sync_movie_details(self, detail_url, stream_url, default_img, default_title, category_id, ext_id):
        # Professional dynamic cache optimization
        from ..db.models import Movie, Category
        external_id = f"{self.source_name}_{ext_id}"
        existing = self.db.query(Movie).filter(Movie.external_id == external_id).first()
        
        # Get category name for fallback genre
        cat_name = ""
        try:
            cat = self.db.query(Category).filter(Category.id == category_id).first()
            if cat:
                cat_name = cat.name.split('(')[0].strip()
        except:
            pass
            
        if existing and existing.plot and existing.rating:
            self.add_movie(
                existing.title, 
                stream_url, 
                existing.thumbnail, 
                category_id, 
                ext_id,
                plot=existing.plot,
                rating=existing.rating,
                year=existing.year,
                genre=existing.genre or cat_name
            )
            return
            
        self.log(f"Fetching Movie details from: {detail_url}")
        html = await self.fetch_page(detail_url)
        
        # Fallbacks if HTML fetch fails or bootstrapData is missing
        fallback_year = None
        match_y = re.search(r'\b(19\d\d|20\d\d)\b', default_title)
        if match_y:
            fallback_year = match_y.group(1)
            
        fallback_plot = f"شاهد {default_title} اون لاين بجودة عالية."
        
        if not html:
            self.add_movie(
                default_title, 
                stream_url, 
                default_img, 
                category_id, 
                ext_id,
                plot=fallback_plot,
                rating="8.0",
                year=fallback_year,
                genre=cat_name
            )
            return
            
        match = re.search(r"window\.bootstrapData\s*=\s*(.*?)\s*</script>", html, re.DOTALL)
        if not match:
            # Try to scrape description from HTML directly
            soup = BeautifulSoup(html, 'html.parser')
            desc_el = soup.find('div', class_='story') or soup.find('p', class_='description') or soup.find('div', class_='description')
            scraped_plot = desc_el.text.strip() if desc_el else fallback_plot
            self.add_movie(
                default_title, 
                stream_url, 
                default_img, 
                category_id, 
                ext_id,
                plot=scraped_plot,
                rating="8.0",
                year=fallback_year,
                genre=cat_name
            )
            return
            
        try:
            json_str = match.group(1).strip().rstrip(';')
            data = json.loads(json_str)
            title_page = data.get("loaders", {}).get("titlePage", {})
            title_data = title_page.get("title", {})
            if not title_data:
                self.add_movie(
                    default_title, 
                    stream_url, 
                    default_img, 
                    category_id, 
                    ext_id,
                    plot=fallback_plot,
                    rating="8.0",
                    year=fallback_year,
                    genre=cat_name
                )
                return
                
            name = title_data.get("name") or default_title
            plot = title_data.get("description") or fallback_plot
            poster = title_data.get("poster") or default_img
            rating = str(title_data.get("rating")) if title_data.get("rating") is not None else "8.0"
            year = str(title_data.get("year")) if title_data.get("year") is not None else fallback_year
            
            genres_list = [g.get("display_name") for g in title_data.get("genres", []) if g.get("display_name")]
            genre = ", ".join(genres_list) if genres_list else cat_name
            
            self.add_movie(
                name, 
                stream_url, 
                poster, 
                category_id, 
                ext_id,
                plot=plot,
                rating=rating,
                year=year,
                genre=genre
            )
            self.log(f"Ingested Movie with rich details: {name} (Rating: {rating}, Year: {year}, Genre: {genre})")
        except Exception as e:
            self.log(f"Error parsing movie details: {e}")
            self.add_movie(
                default_title, 
                stream_url, 
                default_img, 
                category_id, 
                ext_id,
                plot=fallback_plot,
                rating="8.0",
                year=fallback_year,
                genre=cat_name
            )
