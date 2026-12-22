import httpx
from sqlalchemy.orm import Session
from .base import BaseScraper
from ..db.models import Category, Channel
import re
import urllib.parse
import sys

class M3UScraper(BaseScraper):
    def __init__(self, db: Session, source_config=None, source_name="m3u_source", log_callback=None):
        super().__init__(db, source_name, log_callback)
        if source_config:
            self.url = source_config.url
            self.source_name = source_config.name
            self.display_name = source_config.display_name
        else:
            self.url = ""
            self.source_name = "m3u_source"
            self.display_name = "M3U Provider"

        if sys.platform == "win32":
            try:
                sys.stdout.reconfigure(encoding='utf-8')
            except:
                pass

    async def run(self, target_category_name: str = None):
        import asyncio
        if not self.url:
            self.log("M3U source URL is empty, skipping.")
            return

        self.check_cancelled()
        self.log(f"Starting sync from M3U Source: {self.url}")
        
        try:
            async with httpx.AsyncClient(timeout=45, verify=False) as client:
                resp = await client.get(self.url)
                if resp.status_code != 200:
                    self.log(f"Failed to fetch M3U content (status code {resp.status_code})")
                    return
                m3u_content = resp.text
        except Exception as e:
            self.log(f"Error fetching M3U from {self.url}: {e}")
            return

        self.log(f"M3U playlist loaded successfully, parsing...")
        channels = self.parse_m3u(m3u_content)
        self.log(f"Parsed {len(channels)} channels from M3U.")

        imported_count = 0
        categories_cache = {}

        # Fetch existing live categories
        live_cats = self.db.query(Category).filter(Category.type == 'live').all()
        existing_channels = self.db.query(Channel).filter(Channel.source == self.source_name).all()
        existing_map = {ch.external_id: ch for ch in existing_channels}
        for c in live_cats:
            categories_cache[c.name.lower()] = c

        try:
            for i, ch_data in enumerate(channels):
                self.check_cancelled()
                if i % 50 == 0:
                    await asyncio.sleep(0)
                group_name = ch_data.get("group", "Other Live Channels").strip()
                cat_name = f"{group_name} ({self.display_name})"
                if target_category_name and cat_name.strip().lower() != target_category_name.strip().lower():
                    continue
                
                cat_key = cat_name.lower()
                if cat_key not in categories_cache:
                    cat = self.db.query(Category).filter(Category.name == cat_name, Category.type == "live").first()
                    if not cat:
                        cat = Category(name=cat_name, source=self.source_name, type="live")
                        self.db.add(cat)
                        self.db.commit()
                        self.db.refresh(cat)
                    categories_cache[cat_key] = cat
                else:
                    cat = categories_cache[cat_key]

                import hashlib
                stream_url = ch_data.get("url")
                url_hash = hashlib.md5(stream_url.encode('utf-8')).hexdigest()
                external_id = f"{self.source_name}_{url_hash}"

                existing = existing_map.get(external_id)
                if existing:
                    existing.name = ch_data.get("name")
                    existing.stream_url = stream_url
                    existing.logo = ch_data.get("logo")
                    existing.category_id = cat.id
                    existing.channel_number = i + 1
                else:
                    new_ch = Channel(
                        name=ch_data.get("name"),
                        stream_url=stream_url,
                        logo=ch_data.get("logo"),
                        category_id=cat.id,
                        source=self.source_name,
                        external_id=external_id,
                        channel_number=i + 1
                    )
                    self.db.add(new_ch)
                    existing_map[external_id] = new_ch
                
                imported_count += 1
                if imported_count % 100 == 0:
                    self.db.commit()

            self.db.commit()
        except asyncio.CancelledError:
            self.db.rollback()
            raise
        except Exception as e:
            self.db.rollback()
            self.log(f"DB Error during M3U import: {e}")
            raise
        finally:
            await self.close_browser()
        self.log(f"Successfully synchronized {imported_count} channels into database.")

    def parse_m3u(self, content: str) -> list:
        channels = []
        lines = content.splitlines()
        
        current_metadata = {}
        attr_regex = re.compile(r'([a-zA-Z0-9_-]+)="([^"]*)"')

        for line in lines:
            line = line.strip()
            if not line:
                continue
                
            if line.startswith("#EXTINF:"):
                current_metadata = {}
                comma_parts = line.split(",", 1)
                if len(comma_parts) > 1:
                    current_metadata["name"] = comma_parts[1].strip()
                else:
                    current_metadata["name"] = "Unknown Channel"
                    
                attrs = attr_regex.findall(line)
                for key, val in attrs:
                    key_lower = key.lower()
                    if key_lower == "group-title":
                        current_metadata["group"] = val
                    elif key_lower == "tvg-logo":
                        current_metadata["logo"] = val
                    elif key_lower == "tvg-name" and not current_metadata.get("name"):
                        current_metadata["name"] = val
                        
            elif line.startswith("#"):
                continue
            else:
                if current_metadata:
                    current_metadata["url"] = line
                    if "group" not in current_metadata:
                        current_metadata["group"] = "Other Channels"
                    if "name" not in current_metadata:
                        current_metadata["name"] = "Channel " + line.split('/')[-1]
                    channels.append(current_metadata)
                    current_metadata = {}
                    
        return channels
