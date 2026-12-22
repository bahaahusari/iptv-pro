import asyncio
import json
import re
import urllib.parse
from bs4 import BeautifulSoup
from .base import BaseScraper
from ..db.models import Episode, Series


class EgyDeadScraper(BaseScraper):
    """
    Ultra-fast HTTP/JSON EgyDead scraper (0 MB Chromium overhead).
    Reads `window.bootstrapData` on page 1 and queries EgyDead's internal
    `/api/v1/channel/{id}?returnContentOnly=true&page=N` JSON endpoint using
    the session `XSRF-TOKEN` cookie (~0.25s per 50-item page).
    """

    def __init__(self, db, source_name="egydead", log_callback=None):
        super().__init__(db, source_name, log_callback)
        self.base_url = "https://egydead.ca"

    def _extract_bootstrap_data(self, html: str) -> dict:
        if not html:
            return {}
        m = re.search(r"window\.bootstrapData\s*=\s*(.*?)\s*</script>", html, re.DOTALL)
        if not m:
            return {}
        try:
            raw = m.group(1).strip().rstrip(";")
            return json.loads(raw)
        except Exception as e:
            self.log(f"EgyDead bootstrapData JSON parse warning: {e}")
            return {}

    async def _get_xsrf_headers(self, referer_url: str) -> dict:
        client = await self.get_http_client()
        xsrf = urllib.parse.unquote(client.cookies.get("XSRF-TOKEN") or "")
        headers = {
            "Accept": "application/json",
            "Referer": referer_url,
            "X-Requested-With": "XMLHttpRequest",
        }
        if xsrf:
            headers["X-XSRF-TOKEN"] = xsrf
        return headers

    async def run(self, category_urls=None, max_pages=10):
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
            }

        try:
            client = await self.get_http_client()
            for cat_name, start_url in category_urls.items():
                self.check_cancelled()
                is_series = (
                    ("Series" in cat_name or "مسلسلات" in cat_name or "series" in start_url.lower())
                    and "Movie Series" not in cat_name
                    and "movie_series" not in start_url.lower()
                )
                if is_series:
                    cat = self.get_or_create_series_category(cat_name)
                    self.log(f"Syncing EgyDead Series category '{cat_name}' via fast HTTP JSON...")
                else:
                    cat = self.get_or_create_category(cat_name)
                    self.log(f"Syncing EgyDead Movie category '{cat_name}' via fast HTTP JSON...")

                genre_fallback = cat_name.split("(")[0].strip()

                # Page 1: Fetch HTML & parse embedded bootstrapData
                html = await self.fetch_page(start_url)
                if not html:
                    self.log(f"EgyDead page 1 fetch returned empty for {start_url}.")
                    continue

                boot = self._extract_bootstrap_data(html)
                channel = (boot.get("loaders", {}).get("channelPage") or {}).get("channel") or {}
                channel_id = channel.get("id")
                content = channel.get("content") or {}
                first_items = content.get("data") or []

                if not first_items:
                    self.log(f"No items found in bootstrapData for '{cat_name}'.")
                    continue

                for page in range(1, max_pages + 1):
                    self.check_cancelled()
                    if page == 1:
                        items = first_items
                    else:
                        if not channel_id:
                            break
                        api_url = (
                            f"{self.base_url}/api/v1/channel/{channel_id}"
                            f"?returnContentOnly=true&page={page}&order=created_at:desc"
                        )
                        headers = await self._get_xsrf_headers(start_url)
                        resp = await client.get(api_url, headers=headers)
                        self.check_cancelled()
                        if resp.status_code != 200:
                            self.log(f"EgyDead channel API page {page} returned HTTP {resp.status_code}, stopping pagination.")
                            break
                        try:
                            api_json = resp.json()
                            pag = api_json.get("pagination") or api_json.get("content") or {}
                            items = pag.get("data") or []
                        except Exception as parse_err:
                            self.log(f"EgyDead API JSON error on page {page}: {parse_err}")
                            break

                    self.log(f"Found {len(items)} items on EgyDead '{cat_name}' page {page}")
                    if not items:
                        break

                    ingested_on_page = 0
                    for idx, item in enumerate(items):
                        self.check_cancelled()
                        if idx % 10 == 0:
                            await asyncio.sleep(0)

                        if not isinstance(item, dict):
                            continue
                        title_id = item.get("id")
                        name = (item.get("name") or "").strip()
                        if not title_id or not name:
                            continue

                        poster = item.get("poster") or item.get("backdrop") or ""
                        plot = item.get("description") or f"شاهد {name} اون لاين بجودة عالية."
                        rating_raw = item.get("rating")
                        rating = str(rating_raw) if rating_raw is not None else "8.0"
                        rel = str(item.get("release_date") or item.get("year") or "")
                        year = rel[:4] if len(rel) >= 4 and rel[:4].isdigit() else None

                        item_is_series = bool(item.get("is_series")) or is_series
                        if item_is_series and is_series:
                            series_url = f"{self.base_url}/titles/{title_id}"
                            ext_full = f"{self.source_name}_{title_id}"
                            existing_s = self.db.query(Series).filter(Series.external_id == ext_full).first()
                            if existing_s:
                                ep_cnt = self.db.query(Episode).filter(Episode.series_id == existing_s.id).count()
                                if ep_cnt > 0:
                                    continue
                            await self.sync_series_details(series_url, cat.id, str(title_id))
                            ingested_on_page += 1
                        elif not item_is_series:
                            pv = item.get("primary_video") or {}
                            vid = pv.get("id")
                            stream_url = f"{self.base_url}/watch/{vid}" if vid else f"{self.base_url}/titles/{title_id}"
                            ext_id = str(vid or title_id)
                            self.add_movie(
                                title=name,
                                stream_url=stream_url,
                                thumbnail=poster,
                                category_id=cat.id,
                                external_id=ext_id,
                                plot=plot,
                                rating=rating,
                                year=year,
                                genre=genre_fallback,
                            )
                            ingested_on_page += 1

                    self.log(f"Processed {ingested_on_page} items from '{cat_name}' page {page}.")
        finally:
            await self.close_browser()

    async def sync_series_details(self, series_url, category_id, ext_id):
        self.check_cancelled()
        self.log(f"Fetching EgyDead Series details: {series_url}")
        html = await self.fetch_page(series_url)
        if not html:
            self.log(f"Failed to fetch series page: {series_url}")
            return

        data = self._extract_bootstrap_data(html)
        title_page = (data.get("loaders") or {}).get("titlePage") or {}
        title_data = title_page.get("title") or {}
        if not title_data:
            self.log(f"No titlePage bootstrapData found for series: {series_url}")
            return

        name = title_data.get("name") or ""
        plot = title_data.get("description") or ""
        cover = title_data.get("poster") or ""
        rating = title_data.get("rating")
        rel = str(title_data.get("year") or title_data.get("release_date") or "")
        release_date = rel[:4] if len(rel) >= 4 and rel[:4].isdigit() else rel
        genres_list = [g.get("display_name") for g in title_data.get("genres", []) if isinstance(g, dict) and g.get("display_name")]
        genre = ", ".join(genres_list) if genres_list else "Series"

        series_id = self.add_series(
            title=name,
            plot=plot,
            cover=cover,
            rating=rating,
            genre=genre,
            releaseDate=release_date,
            category_id=category_id,
            external_id=str(ext_id),
            stream_url=series_url,
        )
        if not series_id:
            return

        title_id = title_data.get("id")
        episodes_obj = title_page.get("episodes") or {}
        episodes_data = episodes_obj.get("data", []) if isinstance(episodes_obj, dict) else []
        active_season_num = episodes_data[0].get("season_number") if episodes_data else None
        await self.ingest_episodes_list(episodes_data, series_id, cover)

        seasons_obj = title_page.get("seasons") or {}
        seasons_list = seasons_obj.get("data", []) if isinstance(seasons_obj, dict) else []
        client = await self.get_http_client()
        headers = await self._get_xsrf_headers(series_url)

        for s in seasons_list:
            self.check_cancelled()
            s_num = s.get("number")
            if not s_num or s_num == active_season_num:
                continue
            api_url = f"{self.base_url}/api/v1/titles/{title_id}/seasons/{s_num}"
            try:
                resp = await client.get(api_url, headers=headers)
                if resp.status_code == 200:
                    res_json = resp.json()
                    season_eps = (res_json.get("episodes") or {}).get("data") or []
                    await self.ingest_episodes_list(season_eps, series_id, cover)
            except asyncio.CancelledError:
                raise
            except Exception as ex:
                self.log(f"Error fetching Season {s_num} episodes: {ex}")

    async def ingest_episodes_list(self, episodes_data, series_id, cover):
        for idx, ep in enumerate(episodes_data):
            self.check_cancelled()
            if idx % 15 == 0:
                await asyncio.sleep(0)
            if not isinstance(ep, dict):
                continue
            video_id = (ep.get("primary_video") or {}).get("id")
            if not video_id:
                continue
            season_num = ep.get("season_number", 1)
            ep_num = ep.get("episode_number", 1)
            ep_title = ep.get("name") or f"Episode {ep_num}"
            watch_url = f"{self.base_url}/watch/{video_id}"
            self.add_episode(
                series_id=series_id,
                title=ep_title,
                season_number=season_num,
                episode_number=ep_num,
                stream_url=watch_url,
                thumbnail=ep.get("poster") or cover,
                external_id=str(video_id),
                plot=ep.get("description") or "",
                rating=ep.get("rating"),
                duration=ep.get("runtime"),
            )
