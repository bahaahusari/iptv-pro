import httpx
import asyncio
from typing import Dict, Any, List
from sqlalchemy.orm import Session
from .base import BaseScraper
from ..db.models import Category, Movie

import sys

class XtreamProviderScraper(BaseScraper):
    def __init__(self, db: Session, source_config=None, source_name="xui24", log_callback=None):
        super().__init__(db, source_name, log_callback)
        if source_config:
            self.base_url = source_config.url
            self.username = source_config.username
            self.password = source_config.password
            self.source_name = source_config.name
        else:
            self.base_url = "http://xui24.org:8080"
            self.username = "lio00634"
            self.password = "00123550"
        
        # Windows encoding fix for Arabic text
        if sys.platform == "win32":
            try:
                sys.stdout.reconfigure(encoding='utf-8')
            except:
                pass

    async def run(self):
        self.log(f"Starting sync from Xtream Provider: {self.base_url}")
        async with httpx.AsyncClient(timeout=30) as client:
            # 1. Fetch Categories
            cat_url = f"{self.base_url}/player_api.php?username={self.username}&password={self.password}&action=get_vod_categories"
            try:
                resp = await client.get(cat_url)
                if resp.status_code != 200:
                    self.log(f"Failed to fetch categories: {resp.status_code}")
                    return
                categories = resp.json()
            except Exception as e:
                self.log(f"Error fetching categories: {e}")
                return

            self.log(f"Found {len(categories)} VOD categories from provider.")

            for cat_data in categories:
                cat_name = f"{cat_data['category_name']} (XUI)"
                cat = self.get_or_create_category(cat_name)
                
                # 2. Fetch Movies for each category
                vod_url = f"{self.base_url}/player_api.php?username={self.username}&password={self.password}&action=get_vod_streams&category_id={cat_data['category_id']}"
                try:
                    v_resp = await client.get(vod_url)
                    if v_resp.status_code != 200:
                        continue
                    movies = v_resp.json()
                except:
                    continue

                self.log(f"Processing {len(movies)} movies in category '{cat_name}'")
                for m in movies:
                    try:
                        title = m.get('name')
                        # For Xtream providers, we use the provider's streaming URL format
                        # Format: http://xui.example.com:8080/movie/user/pass/id.ext
                        stream_id = m.get('stream_id')
                        ext = m.get('container_extension', 'mp4')
                        # We store the target provider's URL in our DB
                        provider_stream_url = f"{self.base_url}/movie/{self.username}/{self.password}/{stream_id}.{ext}"
                        
                        thumbnail = m.get('stream_icon')
                        external_id = str(stream_id)
                        
                        # Extract extra metadata
                        year = m.get('year') or ""
                        rating = str(m.get('rating') or "")
                        added = m.get('added')
                        
                        self.add_xtream_movie(
                            title=title,
                            stream_url=provider_stream_url,
                            thumbnail=thumbnail,
                            category_id=cat.id,
                            external_id=external_id,
                            year=year,
                            rating=rating,
                            ext=ext
                        )
                    except Exception as e:
                        self.log(f"Error processing movie: {e}")

    def add_xtream_movie(self, title, stream_url, thumbnail, category_id, external_id, year, rating, ext):
        from datetime import datetime
        uid = f"{self.source_name}_{external_id}"
        try:
            existing = self.db.query(Movie).filter(Movie.external_id == uid).first()
            
            if existing:
                existing.title = title
                existing.stream_url = stream_url
                existing.thumbnail = thumbnail
                existing.year = year
                existing.rating = rating
                existing.container_extension = ext
            else:
                movie = Movie(
                    title=title,
                    stream_url=stream_url,
                    thumbnail=thumbnail,
                    category_id=category_id,
                    source=self.source_name,
                    external_id=uid,
                    year=year,
                    rating=rating,
                    container_extension=ext
                )
                self.db.add(movie)
            self.db.commit()
        except Exception as e:
            self.db.rollback()
            self.log(f"DB Error in add_xtream_movie: {e}")
            raise
