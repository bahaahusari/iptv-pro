import hashlib
import yaml
import re
from urllib.parse import urljoin
from bs4 import BeautifulSoup
from sqlalchemy.orm import Session
from .base import BaseScraper
from ..db.models import Category, Movie, Series, Episode

def auto_detect_items(soup, current_url):
    detected = []
    seen_links = set()
    
    # Common social media/ads/navigation/external domains to ignore
    ignore_domains = [
        'facebook.com', 'twitter.com', 'instagram.com', 'youtube.com', 
        'google.com', 'telegram.me', 'telegram.org', 't.me', 'pinterest.com', 
        'mailto:', 'whatsapp.com', 'tiktok.com', 'snapchat.com', 'doubleclick.net', 
        'googleadservices.com', 'ampproject.org', 'cloudflare.com', 'github.com'
    ]
    
    ignore_text_keywords = [
        'contact', 'about', 'privacy', 'terms', 'dmca', 'policy', 'home', 
        'login', 'register', 'sign up', 'sign in', 'logout', 'help', 
        'faq', 'advertise', 'rss', 'sitemap', 'اتصل بنا', 'سياسة الخصوصية',
        'من نحن', 'الرئيسية', 'شروط الاستخدام', 'تسجيل الدخول',
        'الأفلام', 'المسلسلات', 'المضاف حديثًا', 'رمضان', 'انمي'
    ]
    ignore_url_parts = [
        '/category/', '/tag/', '/genre/', '/actor/', '/author/', '/release-year/',
        '/page/', '?page=', '&page=', 'pagenum=', '/login', '/register',
        '/recently/', '/movies/', '/series/'
    ]

    # Heuristic 0: Check common movie/series card containers first (Arabseed, MyCima, Shahid4u, etc.)
    card_selectors = [
        'div.item__contents', 'div.Block--Item', 'div.Small--Box',
        'div.MovieItem', 'div.PostItem', 'article.post', 'div.box-item', 'div.thumbnail'
    ]
    for sel in card_selectors:
        cards = soup.select(sel)
        if len(cards) >= 4:
            for card in cards:
                a = card.find('a', href=True)
                if not a:
                    continue
                full_link = urljoin(current_url, a['href'].strip())
                if full_link in seen_links or any(d in full_link.lower() for d in ignore_domains):
                    continue
                img = card.find('img')
                img_src = ""
                if img:
                    img_src = img.get('data-src') or img.get('data-lazy-src') or img.get('data-original') or img.get('src') or ""
                    if img_src and any(x in img_src.lower() for x in ["blank.gif", "placeholder", "data:image/"]):
                        img_src = img.get('data-src') or img.get('data-lazy-src') or img.get('data-original') or ""
                    if img_src:
                        img_src = urljoin(current_url, img_src.strip())
                title = (a.get('title') or (img.get('alt') if img else '') or a.text or '').strip()
                if len(title) > 3 and not any(kw == title.lower() for kw in ignore_text_keywords):
                    seen_links.add(full_link)
                    detected.append({'title': title, 'link': full_link, 'image': img_src})
            if len(detected) >= 4:
                return detected

    # Heuristic 1: Look for <a> tags with an <img> inside or nearby
    for a in soup.find_all('a', href=True):
        link = a['href'].strip()
        if not link or link == '#' or link.startswith('javascript:'):
            continue
            
        full_link = urljoin(current_url, link)
        
        # Skip external/social links
        if any(domain in full_link.lower() for domain in ignore_domains):
            continue
            
        # Check if there is an image inside or near this <a>
        img = a.find('img')
        if not img and a.parent:
            img = a.parent.find('img')
            
        if img:
            img_src = (
                img.get('data-src') or 
                img.get('data-lazy-src') or 
                img.get('data-original') or 
                img.get('data-src-xx') or 
                img.get('src') or 
                ""
            )
            # If the resolved img_src is a lazy placeholder, fallback to other data attributes
            if img_src and any(x in img_src.lower() for x in ["blank.gif", "placeholder", "data:image/"]):
                alt_src = img.get('data-src') or img.get('data-lazy-src') or img.get('data-original')
                if alt_src:
                    img_src = alt_src
            
            if img_src:
                img_src = urljoin(current_url, img_src.strip())
            else:
                img_src = ""
                
            title = img.get('alt') or img.get('title') or a.text.strip()
            if title:
                title = title.strip()
            
            # Filter titles that are just empty or too short (e.g. single-letter alphabet nav), and skip nav/category URLs
            from urllib.parse import urlparse as _up
            path_low = _up(full_link).path.lower().rstrip('/')
            is_nav_url = any(p in full_link.lower() for p in ignore_url_parts) or path_low in ('', '/index.php', '/index.asp')
            if title and len(title) > 3 and not is_nav_url and full_link not in seen_links:
                # Extra check to ensure it doesn't match ignored text
                if not any(keyword in title.lower() for keyword in ignore_text_keywords):
                    seen_links.add(full_link)
                    detected.append({
                        'title': title,
                        'link': full_link,
                        'image': img_src
                    })
                    
    # Heuristic 2: If Heuristic 1 yielded nothing or very few items (e.g. < 3),
    # fallback to all text links that are not navigation and have length > 3
    if len(detected) < 3:
        for a in soup.find_all('a', href=True):
            link = a['href'].strip()
            if not link or link == '#' or link.startswith('javascript:'):
                continue
            full_link = urljoin(current_url, link)
            
            if any(domain in full_link.lower() for domain in ignore_domains):
                continue
                
            title = a.text.strip()
            if len(title) > 3 and full_link not in seen_links:
                if not any(keyword in title.lower() for keyword in ignore_text_keywords):
                    seen_links.add(full_link)
                    detected.append({
                        'title': title,
                        'link': full_link,
                        'image': ''
                    })
                    
    return detected

def auto_detect_next_page(soup, current_url, pages_scraped):
    target_page = pages_scraped + 2 # next page is page 2, 3, etc. (since pages_scraped is 0-indexed)
    
    # 1. Try exact page pattern matching first: looks for links containing e.g. page=2 or /page/2
    for a in soup.find_all('a', href=True):
        href = a['href'].strip()
        if not href or href == '#' or href.lower().startswith('javascript:'):
            continue
            
        href_lower = href.lower()
        patterns = [
            f'page={target_page}',
            f'/page/{target_page}',
            f'page/{target_page}',
            f'_{target_page}.html',
            f'chosen_id={target_page}',
            f'p={target_page}',
            f'pg={target_page}',
            f'page_id={target_page}'
        ]
        if any(pat in href_lower for pat in patterns):
            return urljoin(current_url, href)
            
    # 2. Try text-based matching
    for a in soup.find_all('a', href=True):
        href = a['href'].strip()
        if not href or href == '#' or href.lower().startswith('javascript:'):
            continue
            
        text = a.text.strip().lower()
        # Removed '»' as it often means 'Last Page', not 'Next Page'
        if text in ['next', 'next page', 'التالي', '>', '›', 'next ›', 'صفحة تالية']:
            return urljoin(current_url, href)
        
        # 3. Check class or id containing next
        classes = a.get('class', [])
        classes_str = " ".join(classes).lower()
        if 'next' in classes_str or 'next' in a.get('id', '').lower():
            return urljoin(current_url, href)
            
    # 4. Check for js onclick pagination e.g. onclick="updateQuery('page', 2)"
    import re
    for btn in soup.find_all(['button', 'a']):
        onclick = btn.get('onclick', '')
        if onclick:
            match = re.search(r"updateQuery\(['\"]page['\"],\s*(\d+)\)", onclick)
            if match and int(match.group(1)) == target_page:
                from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
                parsed = urlparse(current_url)
                query = parse_qs(parsed.query)
                query['page'] = [str(target_page)]
                new_query = urlencode(query, doseq=True)
                return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, new_query, parsed.fragment))
                
    # 5. Fallback: If URL already contains page parameter, just increment it
    parsed = urlparse(current_url) if 'urlparse' in locals() else __import__('urllib.parse').parse.urlparse(current_url)
    query = __import__('urllib.parse').parse.parse_qs(parsed.query)
    if 'page' in query:
        query['page'] = [str(target_page)]
        new_query = __import__('urllib.parse').parse.urlencode(query, doseq=True)
        return __import__('urllib.parse').parse.urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, new_query, parsed.fragment))
        
def is_link_related_to_series(link: str, title: str, base_title: str) -> bool:
    import urllib.parse
    import re
    # Normalize inputs
    link_dec = urllib.parse.unquote(link).lower()
    title_dec = title.lower()
    base_dec = base_title.lower()
    
    # Common stop words in titles to ignore
    stop_words = {
        'مسلسل', 'فيلم', 'برنامج', 'انمي', 'كارتون', 'كامل', 'مترجم', 
        'مدبلج', 'موسم', 'الموسم', 'حلقة', 'الحلقة', 'الحلقه', 'الموسم', 
        'الاول', 'الاولى', 'الأول', 'الأولى', 'الثاني', 'الثانية', 'الثالث', 
        'الرابع', 'الخامس', 'السادس', 'السابع', 'الثامن', 'التاسع', 'العاشر',
        'والاخيرة', 'والأخيرة', 'الاخيرة', 'الأخيرة', 'series', 'movie', 'show', 
        'season', 'episode', 'ep', 'hd', '1080p', '720p', '4k',
        'كوميدى', 'درامى', 'تشويق', 'اكشن', 'رعب', 'رومانسية', 'اجتماعي', 
        'دراما', 'كوميديا', 'أكشن', 'إثارة', 'درامي', 'كوميدي', 'عربية', 
        'عربي', 'تركية', 'تركي', 'مترجمة', 'مدبلجة', 'مسلسلات', 'افلام'
    }
    
    # Get keywords from base_title
    # Clean non-alphanumeric (keep Arabic letters, English letters, and numbers)
    words = re.findall(r'[\u0600-\u06FFa-zA-Z0-9]+', base_dec)
    keywords = []
    for w in words:
        if w in stop_words or len(w) <= 1:
            continue
        # Exclude 4-digit years
        if re.match(r'^\d{4}$', w):
            continue
        # Exclude composite quality/season strings like 1080pالموسم
        if '1080p' in w or '720p' in w or '4k' in w or 'hd' in w or 'الموسم' in w:
            continue
        keywords.append(w)
    
    if not keywords:
        # Fallback to simple substring match on stripped versions
        clean_base = re.sub(r'[\s_\-]+', '', base_dec)
        clean_link = re.sub(r'[\s_\-]+', '', link_dec)
        clean_title = re.sub(r'[\s_\-]+', '', title_dec)
        return clean_base in clean_link or clean_base in clean_title

    # Tokenize link and title into whole words for exact matching
    link_words = set(re.findall(r'[\u0600-\u06FFa-zA-Z0-9]+', link_dec))
    title_words = set(re.findall(r'[\u0600-\u06FFa-zA-Z0-9]+', title_dec))

    # We want at least 1 keyword to match (required = 1)
    matched_count = 0
    for kw in keywords:
        if kw in link_words or kw in title_words:
            matched_count += 1
            
    return matched_count >= 1

class GenericHTMLScraper(BaseScraper):
    def __init__(self, db: Session, source_config, log_callback=None):
        super().__init__(db, source_config.name, log_callback)
        self.config = source_config

    async def run(self, category_urls: dict, max_pages: int = 5):
        """
        category_urls: dict where key is category name and value is category listing URL.
        Uses fast async HTTP by default (no upfront Playwright launch) and checks cancellation at every step.
        """
        import asyncio
        self.log(f"Starting Generic Scraper '{self.config.display_name}' ({self.config.name})")
        
        # Check if ruleset_yaml is provided
        rules = {}
        if hasattr(self.config, 'ruleset_yaml') and self.config.ruleset_yaml:
            try:
                rules = yaml.safe_load(self.config.ruleset_yaml) or {}
                if not isinstance(rules, dict):
                    rules = {}
                    self.log("YAML Ruleset loaded but it is not a valid key-value dictionary.")
            except Exception as e:
                self.log(f"Error parsing ruleset YAML: {e}")

        # Resolve selectors: YAML takes precedence, falls back to db columns
        item_sel = rules.get('item') or rules.get('item_selector') or self.config.item_selector
        title_sel = rules.get('title') or rules.get('title_selector') or self.config.title_selector
        link_sel = rules.get('link') or rules.get('link_selector') or self.config.link_selector
        image_sel = rules.get('image') or rules.get('image_selector') or self.config.image_selector
        next_sel = rules.get('next') or rules.get('next_selector') or self.config.next_selector
        
        processed_series_hashes = set()
        
        try:
            for cat_name, cat_url in category_urls.items():
                self.log(f"Syncing Category '{cat_name}' from: {cat_url}")
                
                # Check category type (series vs movie)
                is_series = False
                cat = self.db.query(Category).filter(Category.name == cat_name).first()
                if cat and cat.type == "series":
                    is_series = True
                    cat = self.get_or_create_series_category(cat_name)
                else:
                    cat = self.get_or_create_category(cat_name)
                
                current_url = cat_url
                pages_scraped = 0
                
                while current_url and pages_scraped < max_pages:
                    self.check_cancelled()
                    self.log(f"Fetching page {pages_scraped + 1}: {current_url}")
                    
                    html_content = await self.fetch_page(current_url, wait_selector=item_sel)
                    if not html_content:
                        self.log("Empty page content returned. Stopping pagination.")
                        break
                        
                    soup = BeautifulSoup(html_content, 'html.parser')
                    
                    # Check if selectors are defined
                    use_heuristics = not any([item_sel, title_sel, link_sel, image_sel])
                    
                    items_to_process = []
                    if use_heuristics:
                        self.log("No selectors provided. Utilizing Dynamic Heuristic Auto-Detection...")
                        detected_items = auto_detect_items(soup, current_url)
                        self.log(f"Heuristics found {len(detected_items)} items on page {pages_scraped + 1}")
                        for det in detected_items:
                            items_to_process.append((det['title'], det['link'], det['image']))
                    else:
                        items = soup.select(item_sel) if item_sel else []
                        self.log(f"Found {len(items)} items using selector '{item_sel}' on page {pages_scraped + 1}")
                        for item in items:
                            try:
                                # 1. Title
                                title = ""
                                if title_sel:
                                    title_elem = item.select_one(title_sel)
                                    if title_elem:
                                        title = title_elem.text.strip()
                                
                                if not title:
                                    img = item.find('img')
                                    if img and img.get('alt'):
                                        title = img.get('alt').strip()
                                    elif item.name == 'a':
                                        title = item.text.strip()
                                    else:
                                        a_elem = item.find('a')
                                        title = a_elem.text.strip() if a_elem else item.text.strip()
                                        
                                if not title:
                                    continue
                                    
                                # 2. Link
                                link = None
                                if link_sel:
                                    link_elem = item.select_one(link_sel)
                                    if link_elem:
                                        link = link_elem.get('href')
                                
                                if not link:
                                    if item.name == 'a':
                                        link = item.get('href')
                                    else:
                                        a_elem = item.find('a')
                                        link = a_elem.get('href') if a_elem else None
                                        
                                if not link:
                                    continue
                                    
                                link = urljoin(current_url, link)
                                
                                # 3. Image (supports img attributes, data-bg, CSS background-image, or nested img)
                                img_src = None
                                if image_sel:
                                    img_elem = item.select_one(image_sel)
                                    if img_elem:
                                        img_src = (
                                            img_elem.get('data-src') or 
                                            img_elem.get('data-lazy-src') or 
                                            img_elem.get('data-original') or 
                                            img_elem.get('data-bg') or
                                            img_elem.get('data-background') or
                                            img_elem.get('data-image') or
                                            img_elem.get('src')
                                        )
                                        if not img_src and img_elem.get('style'):
                                            bg_match = re.search(r'url\([\'"]?([^\'"\)]+)[\'"]?\)', img_elem.get('style', ''))
                                            if bg_match:
                                                img_src = bg_match.group(1)
                                        if not img_src:
                                            nested_img = img_elem.find('img')
                                            if nested_img:
                                                img_src = nested_img.get('data-src') or nested_img.get('data-lazy-src') or nested_img.get('src')

                                        if img_src and any(x in img_src.lower() for x in ["blank.gif", "placeholder", "data:image/"]):
                                            alt_src = img_elem.get('data-src') or img_elem.get('data-lazy-src') or img_elem.get('data-original') or img_elem.get('data-bg')
                                            if alt_src:
                                                img_src = alt_src
                                
                                if not img_src:
                                    img_elem = item.find('img')
                                    if img_elem:
                                        img_src = (
                                            img_elem.get('data-src') or 
                                            img_elem.get('data-lazy-src') or 
                                            img_elem.get('data-original') or 
                                            img_elem.get('src')
                                        )
                                        if not img_src and img_elem.get('style'):
                                            bg_match = re.search(r'url\([\'"]?([^\'"\)]+)[\'"]?\)', img_elem.get('style', ''))
                                            if bg_match:
                                                img_src = bg_match.group(1)
                                                
                                        if img_src and any(x in img_src.lower() for x in ["blank.gif", "placeholder", "data:image/"]):
                                            alt_src = img_elem.get('data-src') or img_elem.get('data-lazy-src') or img_elem.get('data-original')
                                            if alt_src:
                                                img_src = alt_src
                                        
                                if img_src:
                                    img_src = urljoin(current_url, img_src)
                                
                                items_to_process.append((title, link, img_src))
                            except Exception as item_err:
                                self.log(f"Error parsing listing item: {item_err}")
                                
                    if not items_to_process:
                        self.log("No items found. Stopping category sync.")
                        break
                        
                    for idx_item, (title, link, img_src) in enumerate(items_to_process):
                        self.check_cancelled()
                        if idx_item % 10 == 0:
                            await asyncio.sleep(0)
                        try:
                            # 4. Unique ID based on the landing URL
                            url_hash = hashlib.md5(link.encode('utf-8')).hexdigest()[:10]
                            
                            # 5. Ingest Movie or Series
                            if is_series:
                                base_title = title
                                season_number = 1
                                episode_number = 1
                                
                                ep_match = re.search(r'(?:الحلقة|الحلقه|ep|episode)\s*(\d+)', title, re.IGNORECASE)
                                if ep_match:
                                    episode_number = int(ep_match.group(1))
                                    
                                season_match = re.search(r'(?:الموسم|season|\bs)\s*(\d+)', title, re.IGNORECASE)
                                if season_match:
                                    season_number = int(season_match.group(1))
                                    
                                is_direct_episode = any(kw in title.lower() for kw in ['الحلقة', 'الحلقه', 'ep', 'episode', 'الحلقات']) or ep_match
                                
                                if is_direct_episode:
                                    # Strip noise to get base title
                                    clean_title = re.sub(r'(?:كامل|جميع الحلقات|مترجم|مدبلج|بجودة|جودة|HD|1080p|720p|الحلقة|الحلقه|الموسم|ep|episode|season|\bs\d+).*$', '', title, flags=re.IGNORECASE)
                                    base_title = clean_title.strip(' -+')
                                    
                                    if not base_title:
                                        base_title = title
                                        
                                    series_hash = hashlib.md5(base_title.encode('utf-8')).hexdigest()[:10]
                                    
                                    # Look up year and IMDb rating for series
                                    year_val = ""
                                    rating_val = ""
                                    year_match = re.search(r'\b(19\d\d|20\d\d)\b', base_title)
                                    if year_match:
                                        year_val = year_match.group(1)
                                    
                                    try:
                                        imdb_rating = self.get_imdb_rating(base_title, year_val)
                                        if imdb_rating:
                                            rating_val = imdb_rating
                                    except Exception as imdb_err:
                                        self.log(f"IMDb rating fetch error: {imdb_err}")
                                    
                                    series_id = self.add_series(
                                        title=base_title,
                                        plot=f"Show: {base_title}",
                                        cover=img_src or "",
                                        rating=rating_val or "8.0",
                                        genre="Series",
                                        releaseDate=year_val,
                                        category_id=cat.id,
                                        external_id=series_hash,
                                        stream_url=link
                                    )
                                    # Create Episode
                                    self.add_episode(
                                        series_id=series_id,
                                        title=title,
                                        season_number=season_number,
                                        episode_number=episode_number,
                                        stream_url=link,
                                        thumbnail=img_src or "",
                                        external_id=url_hash,
                                        plot=f"Play: {title}"
                                    )
                                    
                                    if series_hash not in processed_series_hashes:
                                        processed_series_hashes.add(series_hash)
                                        ep_count = self.db.query(Episode).filter(Episode.series_id == series_id).count()
                                        if ep_count <= 1:
                                            await self.scrape_series_detail_episodes(link, series_id, base_title)
                                        
                                else:
                                    # Series page listing (no episode info in title)
                                    series_hash = hashlib.md5(title.encode('utf-8')).hexdigest()[:10]
                                    
                                    year_val = ""
                                    rating_val = ""
                                    year_match = re.search(r'\b(19\d\d|20\d\d)\b', title)
                                    if year_match:
                                        year_val = year_match.group(1)
                                    
                                    try:
                                        imdb_rating = self.get_imdb_rating(title, year_val)
                                        if imdb_rating:
                                            rating_val = imdb_rating
                                    except Exception as imdb_err:
                                        self.log(f"IMDb rating fetch error: {imdb_err}")
                                        
                                    series_id = self.add_series(
                                        title=title,
                                        plot=f"Show: {title}",
                                        cover=img_src or "",
                                        rating=rating_val or "8.0",
                                        genre="Series",
                                        releaseDate=year_val,
                                        category_id=cat.id,
                                        external_id=series_hash,
                                        stream_url=link
                                    )
                                    # Fetch episodes from details page only if series doesn't already have episodes
                                    ep_count = self.db.query(Episode).filter(Episode.series_id == series_id).count()
                                    if ep_count == 0:
                                        await self.scrape_series_detail_episodes(link, series_id, title)
                            else:
                                # Look up year and IMDb rating for movies
                                year_val = ""
                                rating_val = ""
                                year_match = re.search(r'\b(19\d\d|20\d\d)\b', title)
                                if year_match:
                                    year_val = year_match.group(1)
                                
                                try:
                                    imdb_rating = self.get_imdb_rating(title, year_val)
                                    if imdb_rating:
                                        rating_val = imdb_rating
                                except Exception as imdb_err:
                                    self.log(f"IMDb rating fetch error: {imdb_err}")

                                self.add_movie(
                                    title=title,
                                    stream_url=link,
                                    thumbnail=img_src or "",
                                    category_id=cat.id,
                                    external_id=url_hash,
                                    plot=f"Watch {title} online.",
                                    rating=rating_val or "8.0",
                                    year=year_val,
                                    genre=cat_name.replace(" (EgyDead)", "").replace(" (CimaNow)", "").replace(" (TukCam)", "").replace(" (FasselHD)", "").replace(" (TuktukArab)", "")
                                )
                                
                        except asyncio.CancelledError:
                            raise
                        except Exception as item_err:
                            self.log(f"Error parsing listing item: {item_err}")
                    
                    # 6. Pagination / Next Page Link
                    next_url = None
                    if next_sel:
                        next_elem = soup.select_one(next_sel)
                        if next_elem:
                            next_url = next_elem.get('href')
                            
                    # Fallback to auto-detect pagination heuristics
                    if not next_url:
                        next_url = auto_detect_next_page(soup, current_url, pages_scraped)
                                
                    if next_url:
                        current_url = urljoin(current_url, next_url)
                        pages_scraped += 1
                    else:
                        current_url = None
                        
        except asyncio.CancelledError:
            self.log(f"Generic HTML scraper '{self.config.display_name}' cancelled.")
            raise
        except Exception as err:
            self.log(f"Generic HTML scraper encountered an error: {err}")
        finally:
            await self.close_browser()
            
        self.log(
            f"Generic HTML scraper '{self.config.display_name}' sync complete "
            f"(+{self.added_count} new added, {self.updated_count} updated)."
        )

    async def scrape_series_detail_episodes(self, series_url: str, series_id: int, base_title: str, visited_urls: set = None):
        if visited_urls is None:
            visited_urls = set()
            
        if series_url in visited_urls:
            return
        visited_urls.add(series_url)
        
        self.log(f"Scraping episodes for series '{base_title}' from details URL: {series_url}")
        html = await self.fetch_page(series_url)
        if not html:
            self.log(f"Failed to fetch series details page: {series_url}")
            return
        
        soup = BeautifulSoup(html, 'html.parser')
        
        # Look for series cover if the DB entry is missing one or we want to update it
        try:
            from app.db.models import Series
            series_obj = self.db.query(Series).filter(Series.id == series_id).first()
            if series_obj and (not series_obj.cover or "blank" in series_obj.cover or "placeholder" in series_obj.cover or "episode" in series_url):
                cover_src = None
                
                # Check for background image var
                style_divs = soup.find_all(lambda tag: tag.has_attr('style') and 'background-image-url' in tag['style'])
                for div in style_divs:
                    bg_match = re.search(r'url\([\'"]?([^\'"\)]+)[\'"]?\)', div['style'])
                    if bg_match:
                        cover_src = bg_match.group(1)
                        break
                        
                if not cover_src:
                    cover_img = soup.select_one('.thumb img, .poster img, .image img, .media-block img, .Cover img, .imghref img, .PostItem img, .episodeBlock img, .img-box img, .box-img img')
                    if cover_img:
                        cover_src = cover_img.get('data-src') or cover_img.get('data-lazy-src') or cover_img.get('src')
                        
                if cover_src:
                    cover_src = urljoin(series_url, cover_src)
                    series_obj.cover = cover_src
                    try:
                        self.db.commit()
                        self.log(f"Updated Series cover to: {cover_src}")
                    except Exception as commit_err:
                        self.db.rollback()
                        self.log(f"DB Error updating series cover: {commit_err}")
        except Exception as e:
            self.log(f"Error updating series cover: {e}")
        
        # Look for links that might be episodes of this series
        episode_items = []
        for a in soup.find_all('a', href=True):
            href = a['href'].strip()
            if not href or href == '#' or href.lower().startswith('javascript:'):
                continue
                
            if '/tag/' in href.lower() or '/category/' in href.lower() or '?page=' in href.lower():
                continue
                
            # Get title/text
            title = ""
            img = a.find('img')
            if img:
                title = img.get('alt') or img.get('title') or ""
            if not title:
                title = a.text.strip()
                
            if not title:
                title = a.get('title') or ""
                
            title = title.strip()
            if not title:
                continue
                
            # Check if this title is an episode of this series
            # It should contain the series name or be related to episodes
            # e.g. "اب ولكن الحلقة 15 والاخيرة" or "الحلقة 15"
            is_ep = False
            if any(kw in title.lower() for kw in ['الحلقة', 'الحلقه', 'ep', 'episode', 'الحلقات']):
                is_ep = True
            
            if is_ep:
                full_link = urljoin(series_url, href)
                if is_link_related_to_series(full_link, title, base_title):
                    episode_items.append((title, full_link))
                
        # Remove duplicates
        seen_links = set()
        unique_episodes = []
        for t, l in episode_items:
            if l not in seen_links:
                seen_links.add(l)
                unique_episodes.append((t, l))
                
        self.log(f"Found {len(unique_episodes)} episodes for series '{base_title}'")
        
        for ep_title, ep_link in unique_episodes:
            # Parse episode and season number
            season_number = 1
            episode_number = 1
            
            ep_match = re.search(r'(?:الحلقة|الحلقه|ep|episode)\s*(\d+)', ep_title, re.IGNORECASE)
            if ep_match:
                episode_number = int(ep_match.group(1))
                
            season_match = re.search(r'(?:الموسم|season|\bs)\s*(\d+)', ep_title, re.IGNORECASE)
            if season_match:
                season_number = int(season_match.group(1))
                
            url_hash = hashlib.md5(ep_link.encode('utf-8')).hexdigest()[:10]
            
            self.add_episode(
                series_id=series_id,
                title=ep_title,
                season_number=season_number,
                episode_number=episode_number,
                stream_url=ep_link,
                thumbnail="", # We can leave it empty or use series cover
                external_id=url_hash,
                plot=f"Play: {ep_title}"
            )
            
        if not unique_episodes:
            self.log(f"No episodes found on {series_url}. Checking for Season/Series links to recurse...")
            season_items = []
            for a in soup.find_all('a', href=True):
                href = a['href'].strip()
                if not href or href == '#' or href.lower().startswith('javascript:'):
                    continue
                title = (a.text.strip() or a.get('title', '')).lower()
                
                if '/season/' in href.lower() or '/series/' in href.lower() or 'موسم' in title or 'season' in title:
                    full_link = urljoin(series_url, href)
                    if full_link not in visited_urls:
                        season_items.append(full_link)
            
            for season_link in set(season_items):
                await self.scrape_series_detail_episodes(season_link, series_id, base_title, visited_urls)
