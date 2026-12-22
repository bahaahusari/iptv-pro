import asyncio
import json
import re
import urllib.parse
from bs4 import BeautifulSoup
from .base import BaseScraper, is_cloudflare_challenge
from ..db.models import Episode, Series


class EgyDeadScraper(BaseScraper):
    """
    Hybrid Chrome-TLS HTTP + Playwright fallback EgyDead scraper:
      1) Tries Chrome BoringSSL HTTP (`curl_cffi`) to read `window.bootstrapData` on page 1
         and `/api/v1/channel/{id}` JSON on pages 2..N (~0.3s per 50 movies).
      2) Automatically falls back to Playwright Chromium (`?page=1..N`) if HTTP gets 403,
         extracting all 50 movies per page directly from `bootstrapData` or `.aspect-poster`
         without visiting 50 individual movie pages.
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

    async def _ingest_json_items(self, items: list, cat, is_series: bool, genre_fallback: str) -> int:
        count = 0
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
                count += 1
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
                count += 1
        return count

    async def _ingest_dom_cards(self, html: str, cat, is_series: bool, genre_fallback: str) -> int:
        soup = BeautifulSoup(html, "html.parser")
        cards = [d for d in soup.find_all("div") if "aspect-poster" in (d.get("class") or [])]
        count = 0
        for idx, item in enumerate(cards):
            self.check_cancelled()
            if idx % 10 == 0:
                await asyncio.sleep(0)
            a_title = item.find("a", href=lambda h: h and "/titles/" in h)
            a_watch = item.find("a", href=lambda h: h and "/watch/" in h)
            url = (a_title["href"] if is_series and a_title else ((a_watch or a_title)["href"] if (a_watch or a_title) else ""))
            if not url:
                continue
            if url.startswith("/"):
                url = self.base_url + url
            img_el = item.find("img")
            img = (img_el.get("src") or img_el.get("data-src") or "") if img_el else ""
            title = ((img_el.get("alt") or "") if img_el else "").replace("Poster for ", "").strip()
            if not title and a_title:
                title = a_title.text.strip()
            if not title:
                continue
            ext_id = url.rstrip("/").split("/")[-1]
            if is_series:
                await self.sync_series_details(url, cat.id, ext_id)
            else:
                year_m = re.search(r"\b(19\d\d|20\d\d)\b", title)
                year = year_m.group(1) if year_m else None
                self.add_movie(
                    title=title,
                    stream_url=url,
                    thumbnail=img,
                    category_id=cat.id,
                    external_id=ext_id,
                    plot=f"شاهد {title} اون لاين بجودة عالية.",
                    rating="8.0",
                    year=year,
                    genre=genre_fallback,
                )
            count += 1
        return count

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
            for cat_name, start_url in category_urls.items():
                self.check_cancelled()
                before_added = self.added_count
                before_updated = self.updated_count

                is_series = (
                    ("Series" in cat_name or "مسلسلات" in cat_name or "series" in start_url.lower())
                    and "Movie Series" not in cat_name
                    and "movie_series" not in start_url.lower()
                )
                if is_series:
                    cat = self.get_or_create_series_category(cat_name)
                else:
                    cat = self.get_or_create_category(cat_name)

                self.log(f"Syncing EgyDead category '{cat_name}' ({start_url})...")
                genre_fallback = cat_name.split("(")[0].strip()

                # Try fast Chrome-TLS HTTP first
                http_ok = False
                channel_id = None
                first_items = []
                xsrf_token = ""
                try:
                    status_code, html, cookies = await self.http_get(start_url)
                    if status_code == 200 and html and not is_cloudflare_challenge(status_code, html):
                        boot = self._extract_bootstrap_data(html)
                        channel = (boot.get("loaders", {}).get("channelPage") or {}).get("channel") or {}
                        channel_id = channel.get("id")
                        first_items = (channel.get("content") or {}).get("data") or []
                        xsrf_token = urllib.parse.unquote(cookies.get("XSRF-TOKEN") or "")
                        if first_items:
                            http_ok = True
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    self.log(f"EgyDead HTTP probe note: {e}")

                if http_ok:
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
                            headers = {
                                "Accept": "application/json",
                                "Referer": start_url,
                                "X-Requested-With": "XMLHttpRequest",
                            }
                            if xsrf_token:
                                headers["X-XSRF-TOKEN"] = xsrf_token
                            st_code, api_text, _ = await self.http_get(api_url, headers=headers)
                            if st_code != 200:
                                self.log(f"EgyDead channel API page {page} returned HTTP {st_code}, stopping pagination.")
                                break
                            try:
                                api_json = json.loads(api_text)
                                pag = api_json.get("pagination") or api_json.get("content") or {}
                                items = pag.get("data") or []
                            except Exception:
                                break

                        if not items:
                            break
                        cnt = await self._ingest_json_items(items, cat, is_series, genre_fallback)
                        self.log(f"EgyDead '{cat_name}' page {page}: processed {cnt} items.")
                else:
                    # Fallback to Playwright Chromium (works identically to local Playwright scraper!)
                    for page in range(1, max_pages + 1):
                        self.check_cancelled()
                        page_url = start_url if page == 1 else f"{start_url}?page={page}"
                        html = await self.fetch_page(page_url, wait_selector=".aspect-poster", use_browser=True)
                        if not html:
                            break
                        boot = self._extract_bootstrap_data(html)
                        items = (((boot.get("loaders") or {}).get("channelPage") or {}).get("channel") or {}).get("content", {}).get("data") or []
                        if items:
                            cnt = await self._ingest_json_items(items, cat, is_series, genre_fallback)
                        else:
                            cnt = await self._ingest_dom_cards(html, cat, is_series, genre_fallback)
                        self.log(f"EgyDead '{cat_name}' page {page} (browser): processed {cnt} items.")
                        if cnt == 0:
                            break

                self.log(
                    f"Category '{cat_name}' finished: +{self.added_count - before_added} new added, "
                    f"{self.updated_count - before_updated} updated."
                )
        finally:
            await self.close_browser()

    async def sync_series_details(self, series_url, category_id, ext_id):
        self.check_cancelled()
        html = await self.fetch_page(series_url)
        if not html:
            return

        data = self._extract_bootstrap_data(html)
        title_page = (data.get("loaders") or {}).get("titlePage") or {}
        title_data = title_page.get("title") or {}
        if not title_data:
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
        for s in seasons_list:
            self.check_cancelled()
            s_num = s.get("number")
            if not s_num or s_num == active_season_num:
                continue
            api_url = f"{self.base_url}/api/v1/titles/{title_id}/seasons/{s_num}"
            try:
                st_code, api_text, _ = await self.http_get(
                    api_url,
                    headers={"Accept": "application/json", "Referer": series_url, "X-Requested-With": "XMLHttpRequest"},
                )
                if st_code == 200:
                    res_json = json.loads(api_text)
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
