from .base import BaseScraper
from bs4 import BeautifulSoup
import asyncio

class TukCamScraper(BaseScraper):
    def __init__(self, db, source_name="tukcam", log_callback=None):
        super().__init__(db, source_name, log_callback)
        self.base_url = "https://tukcima.com"

    async def run(self, category_urls=None, max_pages=50):
        if category_urls is None:
            category_urls = {"English Movies (TukCam)": f"{self.base_url}/category/movies/"}
            
        try:
            await self.init_browser()
            for cat_name, start_url in category_urls.items():
                cat = self.get_or_create_category(cat_name)
                self.log(f"Syncing TukCam category '{cat_name}' via Playwright...")
                for page in range(1, max_pages + 1):
                    clean_url = start_url.rstrip('/')
                    page_url = clean_url if page == 1 else f"{clean_url}/page/{page}/"
                    self.log(f"Fetching {page_url} ...")
                    
                    html = await self.fetch_page(page_url, wait_selector=".Block--Item")
                    if not html:
                        self.log(f"TukCam HTML fetch failed at page {page}.")
                        break
                        
                    soup = BeautifulSoup(html, 'html.parser')
                    items = soup.find_all('div', class_='Block--Item')
                    self.log(f"Found {len(items)} items on TukCam page {page}")
                    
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
                            self.add_movie(title, url, img, cat.id, ext_id)
                        except Exception as e:
                            self.log(f"TukCam item parse error: {e}")
                            continue
        finally:
            await self.close_browser()

