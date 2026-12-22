import asyncio
import re
from bs4 import BeautifulSoup
from .base import BaseScraper


class TukCamScraper(BaseScraper):
    def __init__(self, db, source_name="tukcam", log_callback=None):
        super().__init__(db, source_name, log_callback)
        self.base_url = "https://tukcima.com"

    async def run(self, category_urls=None, max_pages=10):
        if category_urls is None:
            category_urls = {"Movies (TukCam)": f"{self.base_url}/category/movies/"}

        try:
            for cat_name, start_url in category_urls.items():
                self.check_cancelled()
                cat = self.get_or_create_category(cat_name)
                self.log(f"Syncing TukCam category '{cat_name}' via fast HTTP...")

                for page in range(1, max_pages + 1):
                    self.check_cancelled()
                    clean_url = start_url.rstrip("/")
                    page_url = f"{clean_url}/" if page == 1 else f"{clean_url}/page/{page}/"
                    self.log(f"Fetching {page_url} ...")

                    html = await self.fetch_page(page_url)
                    if not html:
                        self.log(f"TukCam fetch stopped at page {page}.")
                        break

                    soup = BeautifulSoup(html, "html.parser")
                    items = soup.find_all("div", class_="Block--Item")
                    self.log(f"Found {len(items)} items on TukCam page {page}")

                    if not items:
                        break

                    for idx, item in enumerate(items):
                        self.check_cancelled()
                        if idx % 10 == 0:
                            await asyncio.sleep(0)
                        try:
                            a_el = item.find("a", href=True)
                            if not a_el:
                                continue
                            title = (a_el.get("title") or a_el.text or "").strip()
                            if not title:
                                continue
                            url = a_el["href"].strip()
                            if url.startswith("/"):
                                url = self.base_url + url

                            img_el = a_el.find("img") or item.find("img")
                            img = ""
                            if img_el:
                                img = img_el.get("data-src") or img_el.get("data-lazy-src") or img_el.get("src") or ""

                            year_m = re.search(r"\b(19\d\d|20\d\d)\b", title)
                            year = year_m.group(1) if year_m else None
                            ext_id = url.rstrip("/").split("/")[-1]
                            self.add_movie(title, url, img, cat.id, ext_id, rating="8.0", year=year, genre="Movies")
                        except asyncio.CancelledError:
                            raise
                        except Exception as e:
                            self.log(f"TukCam item parse error: {e}")
                            continue
        finally:
            await self.close_browser()
