import httpx
import os
import aiofiles
import gzip
from pathlib import Path
from urllib.parse import quote_plus
from io import BytesIO

# Try importing webvtt, but fallback to manual conversion if not available
try:
    import webvtt
    HAS_WEBVTT = True
except ImportError:
    HAS_WEBVTT = False

SUBTITLES_DIR = Path("app/static/subtitles")
SUBTITLES_DIR.mkdir(parents=True, exist_ok=True)

USER_AGENT = "TemporaryUserAgent"

def _convert_srt_to_vtt(srt_content: str) -> str:
    """Manual fallback conversion from SRT to WebVTT"""
    lines = srt_content.splitlines()
    vtt_lines = ["WEBVTT", ""]
    
    for line in lines:
        if "-->" in line:
            # Replace comma with dot for milliseconds
            line = line.replace(",", ".")
        vtt_lines.append(line)
        
    return "\n".join(vtt_lines)

def parse_ass_time(t_str: str) -> str:
    parts = t_str.split(":")
    if len(parts) < 3:
        return t_str
    h = parts[0].zfill(2)
    m = parts[1].zfill(2)
    s_parts = parts[2].split(".")
    s = s_parts[0].zfill(2)
    ms = "000"
    if len(s_parts) > 1:
        ms = s_parts[1][:3].ljust(3, '0')
    return f"{h}:{m}:{s}.{ms}"

def clean_ass_text(text: str) -> str:
    import re
    text = re.sub(r'\{[^}]*\}', '', text)
    text = text.replace('\\N', '\n').replace('\\n', '\n')
    return text.strip()

def clean_vtt_time(t_str: str) -> str:
    t_str = t_str.replace(",", ".")
    parts = t_str.split(":")
    if len(parts) == 2:
        return "00:" + t_str
    return t_str

def convert_subtitle(content: str, target_format: str = "vtt") -> str:
    import re
    content = content.replace("\ufeff", "").strip()
    target_format = target_format.lower()
    
    is_ass = "Dialogue:" in content
    is_vtt = content.startswith("WEBVTT")
    
    entries = []
    if is_ass:
        lines = content.splitlines()
        for line in lines:
            if line.startswith("Dialogue:"):
                parts = line.split(",", 9)
                if len(parts) >= 10:
                    start = parse_ass_time(parts[1].strip())
                    end = parse_ass_time(parts[2].strip())
                    text = clean_ass_text(parts[9])
                    if text:
                        entries.append({"start": start, "end": end, "text": text})
    elif is_vtt:
        lines = content.splitlines()
        current_entry = None
        for line in lines:
            line = line.strip()
            if "-->" in line:
                parts = line.split("-->")
                if len(parts) == 2:
                    current_entry = {
                        "start": clean_vtt_time(parts[0].strip()),
                        "end": clean_vtt_time(parts[1].strip()),
                        "text": ""
                    }
            elif current_entry is not None:
                if not line:
                    if current_entry["text"]:
                        entries.append(current_entry)
                    current_entry = None
                else:
                    if current_entry["text"]:
                        current_entry["text"] += "\n" + line
                    else:
                        current_entry["text"] = line
        if current_entry and current_entry["text"]:
            entries.append(current_entry)
    else:
        lines = content.splitlines()
        current_entry = None
        for line in lines:
            line = line.strip()
            if "-->" in line:
                parts = line.split("-->")
                if len(parts) == 2:
                    current_entry = {
                        "start": clean_vtt_time(parts[0].strip()),
                        "end": clean_vtt_time(parts[1].strip()),
                        "text": ""
                    }
            elif current_entry is not None:
                if not line:
                    if current_entry["text"]:
                        entries.append(current_entry)
                    current_entry = None
                else:
                    if current_entry["text"]:
                        current_entry["text"] += "\n" + line
                    else:
                        current_entry["text"] = line
        if current_entry and current_entry["text"]:
            entries.append(current_entry)
            
    if target_format == "srt":
        output_lines = []
        for idx, entry in enumerate(entries, 1):
            start = entry["start"].replace(".", ",")
            end = entry["end"].replace(".", ",")
            output_lines.append(str(idx))
            output_lines.append(f"{start} --> {end}")
            output_lines.append(entry["text"])
            output_lines.append("")
        return "\n".join(output_lines)
    else:
        output_lines = ["WEBVTT", ""]
        for entry in entries:
            output_lines.append(f"{entry['start']} --> {entry['end']}")
            output_lines.append(entry["text"])
            output_lines.append("")
        return "\n".join(output_lines)

from app.core.config import settings

async def download_subtitle_from_subdl(movie_id: int, title: str, year: str = None, api_key: str = None) -> str:
    if not api_key:
        return None
        
    import re
    import zipfile
    from io import BytesIO
    
    # Remove common Arabic keywords
    clean_title = title.replace("مترجم", "").replace("فيلم", "").replace("مدبلج", "").replace("فلم", "")
    
    # Extract English characters and numbers
    english_parts = re.findall(r'[A-Za-z0-9\s:.-]+', clean_title)
    if english_parts:
        eng_title = " ".join(english_parts).strip()
        if year and eng_title.endswith(str(year)):
            eng_title = eng_title[:-len(str(year))].strip()
        eng_title = re.sub(r'\s*(19|20)\d{2}\s*$', '', eng_title).strip()
        if len(eng_title) > 1:
            clean_title = eng_title
            
    clean_title = clean_title.strip().lower()
    
    # Query SubDL API
    params = {
        "api_key": api_key,
        "film_name": clean_title,
        "languages": "ar",
        "unpack": "1"
    }
    if year:
        params["year"] = str(year)
        
    search_url = "https://api.subdl.com/api/v1/subtitles"
    
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(search_url, params=params)
            if resp.status_code != 200:
                print(f"SubDL search failed for ID {movie_id} (Status {resp.status_code})")
                return None
                
            data = resp.json()
            if not data.get("status"):
                print(f"SubDL API returned status=False: {data.get('error')}")
                return None
                
            subtitles = data.get("subtitles", [])
            if not subtitles:
                print(f"No SubDL subtitles found for ID {movie_id}")
                return None
                
            # Pick the best subtitle match
            best_sub = subtitles[0]
            
            # Check for unpacked files first (since we requested unpack=1)
            unpack_files = best_sub.get("unpack_files", [])
            srt_content = None
            
            if unpack_files:
                # Find an Arabic srt/vtt file
                target_file = None
                for f in unpack_files:
                    if f.get("format") in ["srt", "vtt"]:
                        target_file = f
                        break
                if not target_file:
                    target_file = unpack_files[0]
                    
                dl_url = f"https://dl.subdl.com{target_file.get('url')}?api_key={api_key}"
                print(f"Downloading unpacked SubDL subtitle: {dl_url}")
                async with httpx.AsyncClient(timeout=15.0) as dl_client:
                    dl_resp = await dl_client.get(dl_url)
                    if dl_resp.status_code == 200:
                        srt_content = dl_resp.text
            
            # Fallback to downloading the main zip if unpacked download failed or wasn't available
            if not srt_content and best_sub.get("url"):
                zip_url = f"https://dl.subdl.com{best_sub.get('url')}?api_key={api_key}"
                print(f"Downloading SubDL subtitle ZIP: {zip_url}")
                async with httpx.AsyncClient(timeout=15.0) as dl_client:
                    dl_resp = await dl_client.get(zip_url)
                    if dl_resp.status_code == 200:
                        # Unzip in memory
                        with zipfile.ZipFile(BytesIO(dl_resp.content)) as z:
                            srt_filename = None
                            for name in z.namelist():
                                if name.lower().endswith(('.srt', '.vtt')):
                                    srt_filename = name
                                    break
                            if srt_filename:
                                srt_content = z.read(srt_filename).decode("utf-8", errors="ignore")
                                
            if not srt_content:
                return None
                
            vtt_content = convert_subtitle(srt_content, "vtt")
            
            file_name = f"movie_{movie_id}.vtt"
            file_path = SUBTITLES_DIR / file_name
            
            async with aiofiles.open(file_path, "w", encoding="utf-8") as f:
                await f.write(vtt_content)
                
            print(f"Successfully downloaded SubDL subtitle for ID {movie_id}: {file_name}")
            return f"/static/subtitles/{file_name}"
            
    except Exception as e:
        print(f"Error fetching SubDL subtitles for ID {movie_id}: {e}")
        return None

async def download_subtitle_from_subdl_scraper(movie_id: int, title: str, year: str = None) -> str:
    import re
    import zipfile
    from io import BytesIO
    from playwright.async_api import async_playwright
    
    # Remove common Arabic keywords
    clean_title = title.replace("مترجم", "").replace("فيلم", "").replace("مدبلج", "").replace("فلم", "")
    
    # Extract English characters and numbers
    english_parts = re.findall(r'[A-Za-z0-9\s:.-]+', clean_title)
    if english_parts:
        eng_title = " ".join(english_parts).strip()
        if year and eng_title.endswith(str(year)):
            eng_title = eng_title[:-len(str(year))].strip()
        eng_title = re.sub(r'\s*(19|20)\d{2}\s*$', '', eng_title).strip()
        if len(eng_title) > 1:
            clean_title = eng_title
            
    clean_title = clean_title.strip().lower()
    
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36"
            )
            page = await context.new_page()
            
            search_url = f"https://subdl.com/search/{clean_title}"
            print(f"DEBUG Scraper: Searching SubDL for: {clean_title} -> {search_url}")
            await page.goto(search_url)
            await page.wait_for_timeout(4000)
            
            links = await page.locator("a").all()
            subdl_links = []
            for link in links:
                href = await link.get_attribute("href")
                if href and "/subtitle/sd" in href:
                    text = await link.inner_text()
                    subdl_links.append((text.strip(), href))
                    
            if not subdl_links:
                print(f"DEBUG Scraper: No movie links found for '{clean_title}' on SubDL")
                await browser.close()
                return None
                
            # Filter by year if possible, otherwise use the first one
            best_match = subdl_links[0][1]
            if year:
                for text, href in subdl_links:
                    if str(year) in text or str(year) in href:
                        best_match = href
                        break
                        
            if not best_match.startswith("http"):
                best_match = "https://subdl.com" + best_match
                
            arabic_url = f"{best_match.rstrip('/')}/arabic"
            print(f"DEBUG Scraper: Navigating to Arabic page: {arabic_url}")
            await page.goto(arabic_url)
            await page.wait_for_timeout(4000)
            
            all_links = await page.locator("a").all()
            dl_links = []
            for link in all_links:
                href = await link.get_attribute("href")
                if href and "dl.subdl.com/subtitle" in href:
                    dl_links.append(href)
                    
            await browser.close()
            
            if not dl_links:
                print("DEBUG Scraper: No Arabic download links found on SubDL page")
                return None
                
            # Try downloading zip files one by one until we find one with an srt/vtt file
            srt_content = None
            for zip_url in dl_links[:5]:  # Limit to first 5 links
                print(f"DEBUG Scraper: Trying download zip: {zip_url}")
                try:
                    async with httpx.AsyncClient(timeout=15.0) as dl_client:
                        dl_resp = await dl_client.get(zip_url)
                        if dl_resp.status_code != 200:
                            continue
                            
                    with zipfile.ZipFile(BytesIO(dl_resp.content)) as z:
                        srt_filename = None
                        for name in z.namelist():
                            if name.lower().endswith(('.srt', '.vtt')):
                                srt_filename = name
                                break
                                
                        if srt_filename:
                            raw_content = z.read(srt_filename)
                            try:
                                srt_content = raw_content.decode("utf-8")
                            except UnicodeDecodeError:
                                srt_content = raw_content.decode("cp1256", errors="ignore")
                            print(f"DEBUG Scraper: Successfully extracted subtitle: {srt_filename}")
                            break
                except Exception as zip_err:
                    print(f"DEBUG Scraper: Error processing zip {zip_url}: {zip_err}")
                    continue
                    
            if not srt_content:
                print("DEBUG Scraper: No valid srt/vtt subtitles found in any of the downloaded ZIP files")
                return None
                
            vtt_content = convert_subtitle(srt_content, "vtt")
            
            file_name = f"movie_{movie_id}.vtt"
            file_path = SUBTITLES_DIR / file_name
            
            async with aiofiles.open(file_path, "w", encoding="utf-8") as f:
                await f.write(vtt_content)
                
            print(f"DEBUG Scraper: Successfully scraped and saved subtitle for ID {movie_id}: {file_name}")
            return f"/static/subtitles/{file_name}"
            
    except Exception as e:
        print(f"DEBUG Scraper: Playwright scraper error for ID {movie_id}: {e}")
        return None

async def download_arabic_subtitle(movie_id: int, title: str, year: str = None) -> str:
    """
    Searches SubDL first (via API key if present, otherwise via keyless scraper) 
    with fallback to OpenSubtitles to download and convert the Arabic subtitle file.
    """
    # 1. Try SubDL API if API key is configured
    if settings.SUBDL_API_KEY:
        print(f"Attempting SubDL API subtitle search for ID {movie_id} '{title}'")
        sub_url = await download_subtitle_from_subdl(movie_id, title, year, settings.SUBDL_API_KEY)
        if sub_url:
            return sub_url
    else:
        # 2. Try SubDL keyless scraper if no API key is configured
        print(f"Attempting keyless SubDL scraper subtitle search for ID {movie_id} '{title}'")
        sub_url = await download_subtitle_from_subdl_scraper(movie_id, title, year)
        if sub_url:
            return sub_url
            
    # 3. Fallback to OpenSubtitles
    print(f"Attempting OpenSubtitles subtitle search for ID {movie_id} '{title}'")
    import re
    
    # Remove common Arabic keywords
    clean_title = title.replace("مترجم", "").replace("فيلم", "").replace("مدبلج", "").replace("فلم", "")
    
    # Extract English characters and numbers
    english_parts = re.findall(r'[A-Za-z0-9\s:.-]+', clean_title)
    if english_parts:
        eng_title = " ".join(english_parts).strip()
        if year and eng_title.endswith(str(year)):
            eng_title = eng_title[:-len(str(year))].strip()
        # Also try to remove year if not provided but matches 4 digits
        eng_title = re.sub(r'\s*(19|20)\d{2}\s*$', '', eng_title).strip()
        if len(eng_title) > 1:
            clean_title = eng_title
            
    clean_title = clean_title.strip().lower()
    encoded_query = quote_plus(clean_title)
    
    search_url = f"https://rest.opensubtitles.org/search/query-{encoded_query}/sublanguageid-ara"
    
    try:
        async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=15.0, follow_redirects=False) as client:
            resp = await client.get(search_url)
            if resp.status_code in (301, 302, 307, 308):
                print(f"Subtitle search redirected (likely missing/blocked) for ID {movie_id}")
                return None
            if resp.status_code != 200:
                print(f"Subtitle search failed for ID {movie_id} (Status {resp.status_code})")
                return None
                
            results = resp.json()
            if not results:
                print(f"No Arabic subtitles found for ID {movie_id} on OpenSubtitles")
                return None
                
            # Filter by year if possible, otherwise pick the most downloaded
            best_match = None
            if year:
                for sub in results:
                    if str(sub.get("MovieYear")) == str(year):
                        best_match = sub
                        break
                        
            if not best_match:
                # Sort by downloads
                results.sort(key=lambda x: int(x.get("SubDownloadsCnt", 0)), reverse=True)
                best_match = results[0]
                
            sub_download_link = best_match.get("SubDownloadLink")
            if not sub_download_link:
                return None
                
            # Download the subtitle (usually gzipped)
            async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=15.0, follow_redirects=True) as dl_client:
                sub_resp = await dl_client.get(sub_download_link)
                
            if sub_resp.status_code != 200:
                return None
                
            try:
                # Decompress gzip
                decompressed = gzip.GzipFile(fileobj=BytesIO(sub_resp.content)).read()
                srt_content = decompressed.decode("utf-8", errors="ignore")
            except Exception as e:
                print(f"Failed to extract gzip subtitle for ID {movie_id}: {e}")
                # Sometimes it's not gzipped
                srt_content = sub_resp.text
                
            vtt_content = convert_subtitle(srt_content, "vtt")
            
            file_name = f"movie_{movie_id}.vtt"
            file_path = SUBTITLES_DIR / file_name
            
            async with aiofiles.open(file_path, "w", encoding="utf-8") as f:
                await f.write(vtt_content)
                
            print(f"Successfully downloaded and converted subtitle for ID {movie_id} from OpenSubtitles: {file_name}")
            return f"/static/subtitles/{file_name}"
            
    except Exception as e:
        print(f"Error fetching subtitles for ID {movie_id} from OpenSubtitles: {e}")
        return None
