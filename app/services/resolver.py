import time
from playwright.sync_api import sync_playwright
import threading
from urllib.parse import urlparse
import sys
if sys.platform == 'win32':
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='backslashreplace')
        sys.stderr.reconfigure(encoding='utf-8', errors='backslashreplace')
    except (AttributeError, Exception):
        pass
import warnings

warnings.filterwarnings("ignore", message=".*urllib3.*")
warnings.filterwarnings("ignore", category=DeprecationWarning)
from ..core.config import settings
def safe_url(url_str: str) -> str:
    if not url_str:
        return url_str
    from urllib.parse import urlparse, urlunparse, quote
    try:
        if isinstance(url_str, bytes):
            url_str = url_str.decode('utf-8', errors='ignore')
        p = urlparse(url_str)
        quoted_path = quote(p.path, safe="/%")
        quoted_query = quote(p.query, safe="=&%")
        return urlunparse((p.scheme, p.netloc, quoted_path, p.params, quoted_query, p.fragment))
    except Exception:
        return url_str

class ResolverService:
    def __init__(self):
        self.lock = threading.Lock()
        self.cache = {} # url -> (resolved_url, timestamp)

    def invalidate_cache(self, url: str):
        with self.lock:
            if url in self.cache:
                del self.cache[url]
                print(f"DEBUG: Invalidated resolver cache for {url}")

    def _decode_tuktuk_link(self, link: str) -> str:
        if "0REL0Y&" in link:
            try:
                parts = link.split("0REL0Y&")
                rev = parts[0][::-1]
                import base64
                return base64.b64decode(rev).decode('utf-8')
            except Exception as e:
                print(f"DEBUG: decode_tuktuk_link error: {e}")
        return None

    def _decode_packer(self, packed_code: str) -> str:
        import re
        try:
            match = re.search(
                r"eval\(function\(p,a,c,k,e,d\)\{.*?return p\}\('(.*?)'\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*'(.*?)'\.split\('\|'\)",
                packed_code,
                re.DOTALL
            )
            if not match:
                match = re.search(
                    r"eval\(function\(p,a,c,k,e,d\)\{.*?return p\}\(\"(.*?)\"\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*\"(.*?)\"\.split\('\|'\)",
                    packed_code,
                    re.DOTALL
                )
            if not match:
                return ""
                
            p, a, c, k = match.groups()
            a = int(a)
            c = int(c)
            k = k.split('|')
            
            def base_convert(n):
                if n == 0:
                    return '0'
                chars = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
                result = []
                while n > 0:
                    result.append(chars[n % a])
                    n //= a
                return "".join(reversed(result))
                
            word_dict = {}
            for idx, word in enumerate(k):
                if word:
                    key = base_convert(idx)
                    word_dict[key] = word
                    
            def replace_word(match_obj):
                word = match_obj.group(0)
                return word_dict.get(word, word)
                
            unpacked = re.sub(r"\b[0-9a-zA-Z]+\b", replace_word, p)
            unpacked = unpacked.replace("\\'", "'").replace('\\"', '"')
            return unpacked
        except Exception as e:
            print(f"DEBUG: Packer unpack error: {e}")
            return ""

    def _extract_m3u8_from_html(self, html: str, base_url: str = None) -> str:
        import re
        from urllib.parse import urljoin, urlparse
        
        # We will search both unpacked packer and raw html
        texts_to_search = []
        
        packer_match = re.search(r"eval\(function\(p,a,c,k,e,d\).*?\.split\('\|'\)\)\)", html, re.DOTALL)
        if packer_match:
            unpacked = self._decode_packer(packer_match.group(0))
            if unpacked:
                texts_to_search.append(unpacked)
                
        texts_to_search.append(html)
        
        pattern = r'["\']((?:https?://[^"\'\s<>\(\)]+|/)?[^"\'\s<>\(\)]+\.(?:m3u8|mp4)[^"\'\s<>\(\)]*)["\']'
        
        base_domain = ""
        if base_url:
            base_domain = urlparse(base_url).netloc.lower()
            
        cdn_urls = []
        proxy_urls = []
        
        for text in texts_to_search:
            matches = re.findall(pattern, text, re.IGNORECASE)
            for m in matches:
                # Handle relative URLs
                if base_url:
                    abs_url = urljoin(base_url, m)
                else:
                    abs_url = m
                
                abs_url = abs_url.replace("&amp;", "&")
                
                if abs_url.startswith('http'):
                    parsed_abs = urlparse(abs_url)
                    abs_domain = parsed_abs.netloc.lower()
                    
                    # Check if this is a direct CDN URL or a proxy URL
                    is_videoland_domain = any(x in abs_domain for x in ["videoland", "earnvids", "rpmshare", "fastvid", "fastved"]) or (base_domain and base_domain in abs_domain)
                    
                    if not is_videoland_domain and ("cdn" in abs_domain or "acek" in abs_domain or not any(x in abs_domain for x in ["videoland", "earnvids", "rpmshare", "fastvid", "fastved"])):
                        cdn_urls.append(abs_url)
                    else:
                        proxy_urls.append(abs_url)
                else:
                    proxy_urls.append(abs_url)
                    
        if cdn_urls:
            return cdn_urls[0]
        if proxy_urls:
            return proxy_urls[0]
        return None

    def _normalize_provider_url(self, url: str) -> str:
        if not url:
            return url
        import re
        from urllib.parse import urlparse, urlunparse
        try:
            p = urlparse(url)
            host = p.netloc.lower()
            new_host = None
            if "tuktukarab.cfd" in host:
                new_host = "tuk.tuktukarab.store"
            elif host in ("tukhd.com", "www.tukhd.com", "tukhd.cam", "www.tukhd.cam", "tuk.cam", "www.tuk.cam"):
                new_host = "tukcima.com"
            elif any(x in host for x in ("asd.ink", "asd.homes", "arabseed")):
                new_host = "myseed.sbs"
            elif any(x in host for x in ("shahiied4u", "shahied4u", "shahid4u", "shaheed4u", "sh4u")):
                new_host = "shhed4u.net"
            if new_host:
                return urlunparse((p.scheme or "https", new_host, p.path, p.params, p.query, p.fragment))
        except Exception:
            pass
        return url

    def _resolve_embed_via_http(self, embed_url: str, referer: str = None) -> str:
        import requests
        import re
        from urllib.parse import urljoin
        try:
            headers = {
                "User-Agent": settings.USER_AGENT,
            }
            if referer:
                headers["Referer"] = safe_url(referer)
                
            res = requests.get(safe_url(embed_url), headers=headers, timeout=10)
            if res.status_code == 200:
                html = res.text
                extracted = self._extract_m3u8_from_html(html, base_url=res.url or embed_url)
                if extracted:
                    print(f"DEBUG: _resolve_embed_via_http extracted: {extracted}")
                    return extracted
                
                # Check packer
                packer_match = re.search(r"eval\(function\(p,a,c,k,e,d\).*?\.split\('\|'\)\)\)", html, re.DOTALL)
                if packer_match:
                    unpacked = self._decode_packer(packer_match.group(0))
                    if unpacked:
                        html += "\n" + unpacked
                
                # Match sources/file patterns for mp4 or m3u8
                patterns = [
                    r'sources?\s*:\s*\[?\s*\{\s*file\s*:\s*["\'](https?://[^\s"\'\?]+(?:\.mp4|\.m3u8)[^\s"\']*)["\']',
                    r'file\s*:\s*["\'](https?://[^\s"\'\?]+(?:\.mp4|\.m3u8)[^\s"\']*)["\']',
                    r'source\s*:\s*["\'](https?://[^\s"\'\?]+(?:\.mp4|\.m3u8)[^\s"\']*)["\']',
                    r'["\']((?:https?://[^\s"\'\?]+)\.(?:mp4|m3u8)[^\s"\']*)["\']',
                ]
                for pat in patterns:
                    match = re.search(pat, html, re.IGNORECASE)
                    if match:
                        resolved = match.group(1)
                        if resolved.startswith('/') or not resolved.startswith('http'):
                            resolved = urljoin(res.url or embed_url, resolved)
                        print(f"DEBUG: _resolve_embed_via_http resolved: {resolved}")
                        return resolved
        except Exception as e:
            print(f"DEBUG: _resolve_embed_via_http warning for {embed_url}: {e}")
        return None

    def _resolve_doodstream_via_http(self, embed_url: str, referer: str = None) -> tuple:
        import requests, re, random, string
        from urllib.parse import urlparse
        try:
            s = requests.Session()
            s.headers.update({"User-Agent": settings.USER_AGENT})
            req_headers = {"Referer": safe_url(referer)} if referer else {}
            res = s.get(safe_url(embed_url), headers=req_headers, timeout=12, allow_redirects=True)
            if res.status_code != 200:
                return None, {}, None
            final_embed = res.url
            m_md5 = re.search(r"(/pass_md5/[^'\"\s]+)", res.text)
            if not m_md5 and "/d/" in final_embed:
                e_url = final_embed.replace("/d/", "/e/", 1)
                res = s.get(safe_url(e_url), headers={"Referer": final_embed}, timeout=12, allow_redirects=True)
                if res.status_code == 200:
                    final_embed = res.url
                    m_md5 = re.search(r"(/pass_md5/[^'\"\s]+)", res.text)
            parsed = urlparse(final_embed)
            origin = f"{parsed.scheme}://{parsed.netloc}"
            if not m_md5:
                return None, {}, None
            pass_path = m_md5.group(1)
            token = pass_path.rstrip("/").split("/")[-1]
            r_md5 = s.get(origin + pass_path, headers={"Referer": final_embed}, timeout=10)
            if r_md5.status_code != 200 or not r_md5.text.strip().startswith("http"):
                return None, {}, None
            rand_str = "".join(random.choices(string.ascii_letters + string.digits, k=10))
            mp4_url = f"{r_md5.text.strip()}{rand_str}?token={token}&expiry={int(time.time() * 1000)}"
            cookies = {c.name: c.value for c in s.cookies}
            print(f"DEBUG: Doodstream HTTP resolved: {mp4_url}")
            return mp4_url, cookies, f"{origin}/"
        except Exception as e:
            print(f"DEBUG: _resolve_doodstream_via_http error for {embed_url}: {e}")
            return None, {}, None

    def _resolve_megatuktuk_via_http(self, mt_url: str, referer: str = None) -> tuple:
        import requests, re, json, html as html_mod
        from urllib.parse import urlparse, unquote
        try:
            s = requests.Session()
            s.headers.update({"User-Agent": settings.USER_AGENT})
            parsed_mt = urlparse(mt_url)
            mt_origin = f"{parsed_mt.scheme}://{parsed_mt.netloc}"
            r = s.get(safe_url(mt_url), headers={"Referer": safe_url(referer or mt_origin)}, timeout=12)
            if r.status_code != 200:
                return None, {}, None
            m_script = re.search(r'<script[^>]+data-page=[^>]+>([\s\S]*?)</script>', r.text, re.IGNORECASE)
            inertia_data = None
            if m_script:
                inertia_data = json.loads(m_script.group(1).strip())
            else:
                m_attr = re.search(r'data-page=["\'](\{[^"\']+\})["\']', r.text)
                if m_attr:
                    inertia_data = json.loads(html_mod.unescape(m_attr.group(1)))
            if not inertia_data:
                return None, {}, None
            xsrf = unquote(s.cookies.get("XSRF-TOKEN", ""))
            ri = s.get(
                r.url,
                headers={
                    "Referer": r.url,
                    "Origin": mt_origin,
                    "X-Inertia": "true",
                    "X-Inertia-Version": str(inertia_data.get("version") or ""),
                    "X-Inertia-Partial-Component": str(inertia_data.get("component") or "files/mirror/video"),
                    "X-Inertia-Partial-Data": "streams",
                    "X-XSRF-TOKEN": xsrf,
                    "X-Requested-With": "XMLHttpRequest",
                    "Accept": "text/html, application/xhtml+xml",
                },
                timeout=12,
            )
            if ri.status_code != 200:
                return None, {}, None
            streams_obj = (ri.json().get("props") or {}).get("streams") or {}
            if streams_obj.get("status") != "success":
                return None, {}, None
            mirrors = []
            for st in streams_obj.get("data") or []:
                res_str = str(st.get("resolution") or st.get("label") or "")
                res_nums = [int(x) for x in re.findall(r"\d+", res_str)]
                res_score = max(res_nums) if res_nums else 0
                for mir in st.get("mirrors") or []:
                    link = (mir.get("link") or "").strip()
                    if not link:
                        continue
                    if link.startswith("//"):
                        link = "https:" + link
                    elif not link.startswith("http"):
                        link = "https://" + link
                    mirrors.append((mir.get("driver", "").lower(), res_score, link))
            # Prefer fast, reliable mirrors (streamruby/lulustream/earnvids) with highest resolution first
            def _mt_prio(item):
                drv, res_score, _ = item
                if any(k in drv for k in ("streamruby", "lulustream")):
                    p = 0
                elif any(k in drv for k in ("earnvids", "videoland", "rpmshare")):
                    p = 1
                elif any(k in drv for k in ("dood", "d000", "dsvplay", "playmogo", "myvidplay")):
                    p = 2
                else:
                    p = 3
                return (p, -res_score)

            mirrors.sort(key=_mt_prio)
            seen_links = set()
            for driver, _, link in mirrors:
                if link in seen_links:
                    continue
                seen_links.add(link)
                p_link = urlparse(link)
                dom = p_link.netloc
                vid = link.rstrip("/").split("/")[-1].split("?")[0].split("#")[-1]
                cand_url, cand_ck, cand_ref = None, {}, None
                if any(k in driver for k in ("earnvids", "videoland", "rpmshare")) or any(k in dom for k in ("videoland", "earnvids", "rpmshare", "fastvid", "fastved")):
                    m3u8 = self.resolve_videoland(vid, referer=r.url, domain=dom)
                    if m3u8:
                        cand_url, cand_ck, cand_ref = m3u8, {}, f"https://{dom}/v/{vid}"
                elif any(k in driver or k in dom for k in ("dood", "d000", "dsvplay", "playmogo", "myvidplay")):
                    cand_url, cand_ck, cand_ref = self._resolve_doodstream_via_http(link, referer=r.url)
                else:
                    ext_url = self._resolve_embed_via_http(link, referer=r.url)
                    if ext_url:
                        cand_url, cand_ck, cand_ref = ext_url, {}, link

                if cand_url and self._is_stream_reachable(cand_url, referer=cand_ref, cookies=cand_ck):
                    return cand_url, cand_ck, cand_ref
                elif cand_url:
                    print(f"DEBUG: Megatuktuk mirror {driver} ({cand_url[:60]}) unreachable/timed out, trying next mirror...")
        except Exception as e:
            print(f"DEBUG: _resolve_megatuktuk_via_http error for {mt_url}: {e}")
        return None, {}, None

    def _is_stream_reachable(self, stream_url: str, referer: str = None, cookies: dict = None) -> bool:
        import requests
        from urllib.parse import urljoin
        try:
            hdrs = {"User-Agent": settings.USER_AGENT}
            if referer:
                hdrs["Referer"] = safe_url(referer)
            if ".m3u8" in stream_url.lower():
                r = requests.get(safe_url(stream_url), headers=hdrs, cookies=cookies or {}, timeout=5)
                if r.status_code != 200 or "#EXTM3U" not in r.text:
                    return False
                # For flaky CDNs like acek-cdn.com, verify the first segment is also reachable
                if "acek-cdn.com" in stream_url.lower():
                    variant_or_seg = [l.strip() for l in r.text.splitlines() if l.strip() and not l.startswith("#")]
                    if variant_or_seg:
                        next_url = urljoin(stream_url, variant_or_seg[-1])
                        if ".m3u8" in next_url.lower():
                            r2 = requests.get(safe_url(next_url), headers=hdrs, cookies=cookies or {}, timeout=5)
                            segs = [l.strip() for l in r2.text.splitlines() if l.strip() and not l.startswith("#")]
                            seg_url = urljoin(next_url, segs[0]) if segs else None
                        else:
                            seg_url = next_url
                        if seg_url:
                            rs = requests.get(safe_url(seg_url), headers={**hdrs, "Range": "bytes=0-1023"}, cookies=cookies or {}, timeout=6, stream=True)
                            return rs.status_code in (200, 206)
                return True
            else:
                hdrs["Range"] = "bytes=0-1023"
                r = requests.get(safe_url(stream_url), headers=hdrs, cookies=cookies or {}, timeout=5, stream=True)
                return r.status_code in (200, 206)
        except Exception:
            return False

    def _resolve_any_server_via_http(self, server_url: str, referer: str = None) -> tuple:
        if not server_url:
            return None, {}, None
        u_low = server_url.lower()
        if "megatuktuk." in u_low and "/iframe/" in u_low:
            return self._resolve_megatuktuk_via_http(server_url, referer=referer)
        if any(k in u_low for k in ("dood", "d000", "dsvplay", "playmogo", "myvidplay")):
            return self._resolve_doodstream_via_http(server_url, referer=referer)
        if any(k in u_low for k in ("videoland", "earnvids", "rpmshare", "fastvid", "fastved")):
            m3u8 = self._extract_m3u8_from_frame_url(server_url, referer=referer or "")
            if m3u8:
                return m3u8, {}, server_url
        ext_url = self._resolve_embed_via_http(server_url, referer=referer)
        if ext_url:
            return ext_url, {}, server_url
        return None, {}, None

    def _resolve_egydead_via_http(self, url: str) -> tuple:
        import requests, re, json
        try:
            s = requests.Session()
            s.headers.update({"User-Agent": settings.USER_AGENT})
            vid = None
            m_watch = re.search(r"/watch/(\d+)", url)
            if m_watch:
                vid = m_watch.group(1)
            else:
                m_title = re.search(r"/titles/(\d+)", url)
                if m_title:
                    rt = s.get(safe_url(url), timeout=10)
                    if rt.status_code == 200:
                        mt = re.search(r'window\.bootstrapData\s*=\s*(\{[\s\S]*?\});?\s*</script>', rt.text)
                        if mt:
                            bd = json.loads(mt.group(1))
                            pv = (((bd.get("loaders") or {}).get("titlePage") or {}).get("title") or {}).get("primary_video") or {}
                            if pv.get("id"):
                                vid = str(pv["id"])
            if not vid:
                return None, {}, None
            api_url = f"https://egydead.ca/api/v1/watch/{vid}"
            ra = s.get(api_url, headers={"Referer": safe_url(url), "Accept": "application/json"}, timeout=10)
            if ra.status_code >= 500 or ra.status_code == 404:
                print(f"DEBUG: EgyDead upstream API returned {ra.status_code} for {api_url}, failing fast.")
                return "UPSTREAM_ERROR", {}, None
            if ra.status_code == 200 and "json" in ra.headers.get("content-type", "").lower():
                data = ra.json()
                candidates = []
                v_main = (data.get("video") or {}).get("src")
                if v_main:
                    candidates.append(v_main)
                for alt in data.get("alternative_videos") or []:
                    if alt.get("src") and alt["src"] not in candidates:
                        candidates.append(alt["src"])
                for cand in candidates:
                    res_url, ck, ref = self._resolve_any_server_via_http(cand, referer="https://egydead.ca/")
                    if res_url:
                        print(f"DEBUG: EgyDead fast HTTP resolved: {res_url}")
                        return res_url, ck, ref
        except Exception as e:
            print(f"DEBUG: _resolve_egydead_via_http error: {e}")
        return None, {}, None

    def _resolve_tuk_via_http(self, url: str) -> tuple:
        import requests, re, base64
        try:
            s = requests.Session()
            s.headers.update({"User-Agent": settings.USER_AGENT})
            details_url = re.sub(r"/watch/?$", "/", url)
            r1 = s.get(safe_url(details_url), timeout=12, allow_redirects=True)
            if r1.status_code == 404 or r1.status_code >= 500:
                print(f"DEBUG: Tuk upstream returned {r1.status_code} for {details_url}, failing fast.")
                return "UPSTREAM_ERROR", {}, None
            if r1.status_code != 200:
                return None, {}, None
            pages_to_scan = [(r1.url, r1.text)]
            # Extract candidate servers from detail page, and if none, fetch /watch/ with Referer
            def collect_servers(html_text):
                found = []
                for dc in re.findall(r'data-crypt=["\']([^"\']+)["\']', html_text, re.IGNORECASE):
                    try:
                        dec = base64.b64decode(dc).decode("utf-8", "ignore").strip()
                        if dec.startswith("http"):
                            found.append(dec)
                    except Exception:
                        pass
                for dl in re.findall(r'data-(?:link|url)=["\']([^"\']+)["\']', html_text, re.IGNORECASE):
                    dl_clean = dl.replace("&amp;", "&").strip()
                    if "0REL0Y&" in dl_clean:
                        dec = self._decode_tuktuk_link(dl_clean)
                        if dec and dec.startswith("http"):
                            found.append(dec)
                    elif dl_clean.startswith("http") and "/wp-content/" not in dl_clean:
                        found.append(dl_clean)
                for ifr in re.findall(r'<iframe[^>]+src=["\'](https?://[^"\']+)["\']', html_text, re.IGNORECASE):
                    if not any(ad in ifr.lower() for ad in ("google", "facebook", "syndicate", "ad")):
                        found.append(ifr)
                return list(dict.fromkeys(found))

            candidates = collect_servers(r1.text)
            page_ref = r1.url
            if not candidates:
                m_watch = re.search(r'href=["\']([^"\']*/watch/?)["\']', r1.text, re.IGNORECASE)
                watch_url = m_watch.group(1) if m_watch else r1.url.rstrip("/") + "/watch/"
                rw = s.get(safe_url(watch_url), headers={"Referer": r1.url}, timeout=12, allow_redirects=True)
                if rw.status_code == 200:
                    page_ref = rw.url
                    candidates = collect_servers(rw.text)

            def srv_priority(u_str):
                u_l = u_str.lower()
                if "megatuktuk." in u_l:
                    return 0
                if any(k in u_l for k in ("videoland", "earnvids", "rpmshare", "fastvid", "fastved")):
                    return 1
                if any(k in u_l for k in ("dood", "d000", "dsvplay", "playmogo", "myvidplay")):
                    return 2
                if any(k in u_l for k in ("filemoon", "vidhide", "streamruby", "minochinos", "smoothpre")):
                    return 3
                return 4

            candidates.sort(key=srv_priority)
            for cand in candidates[:6]:
                res_url, ck, ref = self._resolve_any_server_via_http(cand, referer=page_ref)
                if res_url:
                    print(f"DEBUG: Tuk fast HTTP resolved via {cand}: {res_url}")
                    return res_url, ck, ref
        except Exception as e:
            print(f"DEBUG: _resolve_tuk_via_http error: {e}")
        return None, {}, None

    def _resolve_arabseed_via_http(self, url: str) -> tuple:
        """Fast pure-HTTP resolver for myseed.sbs / asd.ink / Arabseed (prefers 1080p/720p direct MP4 gateway)."""
        import requests, re, base64, html as html_mod
        from urllib.parse import urljoin, urlparse, parse_qs
        try:
            try:
                from curl_cffi import requests as creq
                s = creq.Session(impersonate="chrome120")
            except Exception:
                s = requests.Session()
            s.headers.update({"User-Agent": settings.USER_AGENT})

            target_watch = url if "/watch" in url else url.rstrip("/") + "/watch/"
            rw = s.get(safe_url(target_watch), timeout=12, allow_redirects=True)
            if rw.status_code == 404 and "/watch" not in url:
                rd = s.get(safe_url(url), timeout=12, allow_redirects=True)
                if rd.status_code == 200:
                    mw = re.search(r'href=["\']([^"\']*/watch/?)["\']', rd.text, re.IGNORECASE)
                    if mw:
                        rw = s.get(safe_url(urljoin(rd.url, mw.group(1))), headers={"Referer": rd.url}, timeout=12, allow_redirects=True)
            if rw.status_code == 404 or rw.status_code >= 500:
                return "UPSTREAM_ERROR", {}, None
            if rw.status_code != 200:
                return None, {}, None

            watch_url = rw.url
            wp = urlparse(watch_url)
            home_origin = f"{wp.scheme}://{wp.netloc}"
            home_url = f"{home_origin}/"

            m_csrf = re.search(r'csrf__token["\']\s*:\s*["\']([^"\']+)["\']', rw.text)
            m_pid = re.search(r'psot_id["\']\s*:\s*["\'](\d+)["\']', rw.text) or re.search(r'data-post=["\'](\d+)["\']', rw.text)
            csrf = m_csrf.group(1) if m_csrf else None
            post_id = m_pid.group(1) if m_pid else None

            quals = sorted({int(q) for q in re.findall(r'data-quality=["\'](\d+)["\']', rw.text) if q.isdigit()}, reverse=True)
            if not quals:
                quals = [1080, 720, 480]

            candidate_links = []

            # 1) Request highest-quality direct server (1080p -> 720p -> 480p, server=0) via AJAX
            if csrf and post_id:
                ajax_watch_ep = urljoin(home_url, "get__watch__server/")
                for q in quals:
                    try:
                        rj = s.post(
                            ajax_watch_ep,
                            data={"post_id": post_id, "quality": str(q), "server": "0", "csrf_token": csrf},
                            headers={
                                "Referer": watch_url,
                                "Origin": home_origin,
                                "X-Requested-With": "XMLHttpRequest",
                                "Accept": "application/json, text/javascript, */*; q=0.01",
                            },
                            timeout=8,
                        )
                        if rj.status_code == 200:
                            jd = rj.json() or {}
                            srv_link = (jd.get("server") or "").strip()
                            if jd.get("type") == "success" and srv_link and srv_link not in candidate_links:
                                candidate_links.append(srv_link)
                                break
                    except Exception:
                        pass

            # 2) Collect initial HTML server links (excluding poster/upload images)
            for dl in re.findall(r'data-link=["\']([^"\']+)["\']', rw.text, re.IGNORECASE):
                dl_clean = html_mod.unescape(dl).strip()
                if not dl_clean or "/wp-content/" in dl_clean or any(dl_clean.lower().endswith(ext) for ext in (".webp", ".jpg", ".jpeg", ".png")):
                    continue
                if dl_clean not in candidate_links:
                    candidate_links.append(dl_clean)

            # 3) Also fetch backup servers (1..3) via AJAX if needed later
            if csrf and post_id and len(candidate_links) < 2:
                ajax_watch_ep = urljoin(home_url, "get__watch__server/")
                best_q = str(quals[0])
                for srv_idx in ("1", "2", "3"):
                    try:
                        rj = s.post(
                            ajax_watch_ep,
                            data={"post_id": post_id, "quality": best_q, "server": srv_idx, "csrf_token": csrf},
                            headers={"Referer": watch_url, "Origin": home_origin, "X-Requested-With": "XMLHttpRequest"},
                            timeout=6,
                        )
                        if rj.status_code == 200:
                            srv_link = ((rj.json() or {}).get("server") or "").strip()
                            if srv_link and srv_link not in candidate_links:
                                candidate_links.append(srv_link)
                    except Exception:
                        pass

            def _extract_media_from_gateway_html(html_text: str, base_u: str) -> str:
                cleaned = html_mod.unescape(html_text)
                for m_u in re.findall(r'https?://[^\s"\'<>]+(?:\.mp4|\.m3u8)[^\s"\'<>]*', cleaned, re.IGNORECASE):
                    if "deleted.html" not in m_u.lower():
                        return m_u
                return self._extract_m3u8_from_html(cleaned, base_url=base_u)

            for raw_cand in candidate_links[:6]:
                cand_full = urljoin(watch_url, raw_cand)
                c_low = cand_full.lower()

                # A) Native Arabseed / MySeed direct MP4 player (vids.php -> player-gateway.php)
                if "vids.php" in c_low or "player-gateway.php" in c_low or "myseed.tv" in c_low:
                    try:
                        rv = s.get(safe_url(cand_full), headers={"Referer": watch_url}, timeout=10, allow_redirects=True)
                        if rv.status_code != 200:
                            continue
                        gw_url = rv.url
                        gw_html = rv.text
                        m_ifr = re.search(r'<iframe[^>]+src=["\']([^"\']+)["\']', gw_html, re.IGNORECASE)
                        if m_ifr:
                            gw_target = urljoin(gw_url, html_mod.unescape(m_ifr.group(1)))
                            rg = s.get(safe_url(gw_target), headers={"Referer": home_url}, timeout=10, allow_redirects=True)
                            if rg.status_code == 200:
                                gw_url = rg.url
                                gw_html = rg.text
                        media_url = _extract_media_from_gateway_html(gw_html, gw_url)
                        if media_url:
                            gp = urlparse(gw_url)
                            gw_ref = f"{gp.scheme}://{gp.netloc}/"
                            try:
                                ck = dict(s.cookies)
                            except Exception:
                                ck = {c.name: c.value for c in s.cookies}
                            if self._is_stream_reachable(media_url, referer=gw_ref, cookies=ck):
                                print(f"DEBUG: MySeed/Arabseed fast HTTP resolved: {media_url}")
                                return media_url, ck, gw_ref
                    except Exception as gw_err:
                        print(f"DEBUG: MySeed gateway resolution warning: {gw_err}")
                    continue

                # B) Base64 embed wrapper (e.g. https://m.myseed.pics/vid/?id=aHR0cHM6...)
                real_embed = cand_full
                embed_ref = watch_url
                if "/vid/" in c_low and "id=" in c_low:
                    try:
                        qs_id = (parse_qs(urlparse(cand_full).query).get("id") or [""])[0]
                        if qs_id:
                            pad = "=" * ((4 - len(qs_id) % 4) % 4)
                            dec = base64.urlsafe_b64decode(qs_id + pad).decode("utf-8", "ignore").strip()
                            if dec.startswith("http"):
                                real_embed = dec
                                ep = urlparse(cand_full)
                                embed_ref = f"{ep.scheme}://{ep.netloc}/"
                    except Exception:
                        pass

                res_url, ck, ref = self._resolve_any_server_via_http(real_embed, referer=embed_ref)
                if res_url and self._is_stream_reachable(res_url, referer=ref, cookies=ck):
                    print(f"DEBUG: MySeed/Arabseed mirror HTTP resolved via {real_embed}: {res_url}")
                    return res_url, ck, ref
        except Exception as e:
            print(f"DEBUG: _resolve_arabseed_via_http error: {e}")
        return None, {}, None

    def _resolve_shahied_via_http(self, url: str) -> tuple:
        """Tries the given URL and the currently-live Shahied4u mirrors (domains rotate often)."""
        from urllib.parse import urlparse, urlunparse
        self._shahied_no_servers = False
        p = urlparse(url)
        cands = [url]
        for host in ("shahid4u2.net", "shhed4u.net"):
            if p.netloc.lower() != host:
                cands.append(urlunparse((p.scheme or "https", host, p.path, p.params, p.query, p.fragment)))
        seen = set()
        for c in cands:
            if c in seen:
                continue
            seen.add(c)
            r = self._resolve_shahied_via_http_once(c)
            if r[0]:
                return r
            if self._shahied_no_servers:
                break
        return None, {}, None

    def _resolve_shahied_via_http_once(self, url: str) -> tuple:
        import requests, re, json
        from urllib.parse import urljoin
        try:
            try:
                from curl_cffi import requests as creq
                s = creq.Session(impersonate="chrome120")
            except Exception:
                s = requests.Session()
            s.headers.update({"User-Agent": settings.USER_AGENT})
            res = s.get(safe_url(url), timeout=12, allow_redirects=True)
            if res.status_code != 200:
                return None, {}, None
            if "/watch/" in res.url:
                res_watch = res
                watch_url = res.url
            else:
                match_watch = re.search(r'href=["\']([^"\']*/watch/[^"\']*)["\']', res.text)
                if match_watch:
                    watch_url = urljoin(res.url, match_watch.group(1))
                elif "/film/" in res.url:
                    watch_url = res.url.replace("/film/", "/watch/")
                elif "/episode/" in res.url:
                    watch_url = res.url.replace("/episode/", "/watch/")
                else:
                    return None, {}, None
                res_watch = s.get(safe_url(watch_url), headers={"Referer": res.url}, timeout=12, allow_redirects=True)
                watch_url = res_watch.url

            if res_watch.status_code != 200 or any(x in res_watch.text for x in ("Performing security verification", "Just a moment...")):
                return None, {}, None

            # 1) Modern shhed4u.net /watch/resolve flow
            ms = re.search(r"const\s+servers\s*=\s*(\[[\s\S]*?\]);", res_watch.text)
            if ms and ms.group(1).strip() == "[]":
                print(f"DEBUG: Shahied4u page has no servers published upstream: {watch_url}")
                self._shahied_no_servers = True
                return None, {}, None
            mk = re.search(r'const\s+watchResolveKey\s*=\s*"([^"]+)";', res_watch.text)
            mc = re.search(r'const\s+csrfToken\s*=\s*"([^"]+)";', res_watch.text)
            if ms and mk and mc:
                servers = json.loads(ms.group(1))
                resolve_key = mk.group(1)
                csrf = mc.group(1)
                mr = re.search(r'const\s+resolveUrl\s*=\s*"([^"]+)";', res_watch.text)
                resolve_endpoint = mr.group(1).replace("\\/", "/") if mr else urljoin(watch_url, "/watch/resolve")

                def sh_prio(srv):
                    nm = (srv.get("name") or "").lower()
                    if any(k in nm for k in ("earnvids", "fastved", "fastvid", "videoland", "rpmshare")):
                        return 0
                    if any(k in nm for k in ("dood", "savefiles", "vinovo", "vidaraa", "luluvdo")):
                        return 1
                    return 2

                servers.sort(key=sh_prio)
                from urllib.parse import urlparse
                w_parsed = urlparse(watch_url)
                w_origin = f"{w_parsed.scheme}://{w_parsed.netloc}"
                for srv in servers[:5]:
                    tok = srv.get("resolve_token")
                    if not tok:
                        continue
                    rr = s.post(
                        resolve_endpoint,
                        headers={
                            "Accept": "application/json",
                            "Content-Type": "application/json",
                            "X-CSRF-TOKEN": csrf,
                            "X-Requested-With": "XMLHttpRequest",
                            "Referer": watch_url,
                            "Origin": w_origin,
                        },
                        json={"key": resolve_key, "token": tok},
                        timeout=10,
                    )
                    if rr.status_code != 200:
                        continue
                    m_path = (rr.json() or {}).get("url")
                    if not m_path:
                        continue
                    m_full = urljoin(watch_url, m_path)
                    rm = s.get(safe_url(m_full), headers={"Referer": watch_url}, timeout=10, allow_redirects=True)
                    embed_url = rm.url if rm.url != m_full else None
                    if not embed_url:
                        m_ifr = re.search(r'<iframe[^>]+src=["\']([^"\']+)["\']', rm.text, re.IGNORECASE)
                        if m_ifr:
                            embed_url = urljoin(m_full, m_ifr.group(1))
                    if embed_url:
                        res_url, ck, ref = self._resolve_any_server_via_http(embed_url, referer=f"{w_origin}/")
                        if res_url:
                            print(f"DEBUG: Shahied4u /watch/resolve HTTP resolved ({srv.get('name')}): {res_url}")
                            return res_url, ck, ref

            # 2) Legacy JSON.parse servers flow
            match_servers = re.search(r"let\s+servers\s*=\s*JSON\.parse\('([^']+)'\)", res_watch.text)
            if match_servers:
                servers = json.loads(match_servers.group(1).replace("\\/", "/"))
                for s_item in servers:
                    embed_url = s_item.get("url", "")
                    if embed_url:
                        res_url, ck, ref = self._resolve_any_server_via_http(embed_url, referer=watch_url)
                        if res_url:
                            return res_url, ck, ref
        except Exception as e:
            print(f"DEBUG: _resolve_shahied_via_http error: {e}")
        return None, {}, None

    def _extract_m3u8_from_frame_url(self, frame_url: str, referer: str) -> str:
        import urllib.parse
        referer = urllib.parse.quote(referer, safe=":/%&=?#") if referer else ""
        if any(x in frame_url for x in ["videoland", "earnvids", "rpmshare", "fastvid", "fastved"]):
            try:
                from urllib.parse import urlparse
                parsed = urlparse(frame_url)
                domain = parsed.netloc
                video_id = None
                if "#" in frame_url:
                    video_id = frame_url.split("#")[-1]
                elif "/v/" in frame_url:
                    video_id = frame_url.split("/v/")[-1].split("?")[0].split("/")[0]
                elif "/embed/" in frame_url:
                    video_id = frame_url.split("/embed/")[-1].split("?")[0].split("/")[0]
                else:
                    video_id = frame_url.rstrip('/').split('/')[-1].split('?')[0].split('#')[-1]
                
                if video_id and len(video_id) >= 4:
                    print(f"DEBUG: Detected videoland frame URL: {frame_url}. Decrypting ID: {video_id} on domain: {domain}")
                    fast_url = self.resolve_videoland(video_id, referer=referer, domain=domain)
                    if fast_url:
                        return fast_url
            except Exception as videoland_err:
                print(f"DEBUG: Fast decryption of videoland frame failed: {videoland_err}")

        import requests
        try:
            headers = {
                "User-Agent": settings.USER_AGENT,
                "Referer": referer
            }
            res = requests.get(frame_url, headers=headers, timeout=10)
            if res.status_code == 200:
                return self._extract_m3u8_from_html(res.text, base_url=frame_url)
        except Exception as e:
            print(f"DEBUG: Error extracting M3U8 from frame url {frame_url}: {e}")
        return None

    def resolve_videoland(self, video_id: str, referer: str = "", domain: str = "videoland.cfd") -> str:
        import urllib.parse
        referer = urllib.parse.quote(referer, safe=":/%&=?#") if referer else ""
        # First: Try fetching the watch page HTML and extracting the M3U8 from packed scripts (highly reliable, returns freshest CDN IP)
        try:
            watch_url = f"https://{domain}/v/{video_id}"
            print(f"DEBUG: resolve_videoland fetching watch page HTML: {watch_url}")
            import requests
            watch_headers = {
                "User-Agent": settings.USER_AGENT,
                "Referer": referer or f"https://{domain}/"
            }
            res = requests.get(watch_url, headers=watch_headers, timeout=10)
            if res.status_code == 200:
                extracted = self._extract_m3u8_from_html(res.text, base_url=watch_url)
                if extracted:
                    print(f"DEBUG: Successfully extracted freshest M3U8 from watch page: {extracted}")
                    return extracted
        except Exception as watch_err:
            print(f"DEBUG: resolve_videoland watch page HTML fetch failed: {watch_err}")

        # Fallback: Try fast decryption REST API
        try:
            import requests
            import json
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
            from cryptography.hazmat.backends import default_backend

            url = f"https://{domain}/api/v1/video?id={video_id}&w=1920&h=1080&r={referer}"
            headers = {
                "User-Agent": settings.USER_AGENT,
                "Referer": f"https://{domain}/v/{video_id}",
                "Origin": f"https://{domain}"
            }
            res = requests.get(url, headers=headers, timeout=10)
            if res.status_code == 200:
                raw_hex = res.text.strip()
                key = b"kiemtienmua911ca"
                iv = b"1234567890oiuytr"
                
                cipher = Cipher(algorithms.AES(key), modes.CBC(iv), backend=default_backend())
                decryptor = cipher.decryptor()
                decrypted = decryptor.update(bytes.fromhex(raw_hex)) + decryptor.finalize()
                
                pad_len = decrypted[-1]
                if 0 < pad_len <= 16 and all(b == pad_len for b in decrypted[-pad_len:]):
                    decrypted = decrypted[:-pad_len]
                    
                data = json.loads(decrypted.decode('utf-8'))
                extracted = data.get("source")
                if extracted:
                    print(f"DEBUG: Successfully decrypted M3U8 from REST API: {extracted}")
                    return extracted
            else:
                print(f"DEBUG: videoland API failed: {res.status_code}")
        except Exception as e:
            print(f"DEBUG: resolve_videoland fast decryption error: {e}")
            
        return None

    def _resolve_shahied_via_drission(self, url: str) -> tuple:
        print(f"DEBUG: Attempting DrissionPage resolution for Shahied4u: {url.encode('ascii', 'backslashreplace').decode('ascii')}")
        try:
            from DrissionPage import ChromiumPage, ChromiumOptions
            import json
            import re
            
            co = ChromiumOptions()
            co.headless(False)
            co.set_argument('--window-position=-2000,-2000')
            co.set_argument('--window-size=1280,720')
            co.set_argument('--no-sandbox')
            co.set_argument('--disable-gpu')
            
            page = ChromiumPage(co)
            try:
                # 1. Navigate to target URL
                page.get(safe_url(url))
                page.wait(5)
                
                # Check if it is an episode page and extract watch URL
                watch_url = url
                if "/episode/" in page.url:
                    link_el = page.ele('css:a[href*="/watch/"]')
                    if link_el:
                        watch_url = link_el.link
                        print(f"DEBUG: DrissionPage found watch URL: {watch_url.encode('ascii', 'backslashreplace').decode('ascii')}")
                        page.get(safe_url(watch_url))
                        page.wait(5)
                    else:
                        print("DEBUG: DrissionPage watch link not found in DOM.")
                
                # 2. Extract servers from watch page
                html = page.html
                match = re.search(r"let\s+servers\s*=\s*JSON\.parse\('([^']+)'\)", html)
                if match:
                    json_str = match.group(1).replace("\\/", "/")
                    servers = json.loads(json_str)
                    print(f"DEBUG: DrissionPage successfully extracted {len(servers)} servers.")
                    
                    # Try to find a videoland server or fallback to the first
                    embed_url = None
                    for s in servers:
                        name = s.get("name", "").lower()
                        url_val = s.get("url", "")
                        if url_val and any(x in url_val for x in ["videoland", "earnvids", "rpmshare", "fastvid", "fastved"]):
                            embed_url = url_val
                            break
                    if not embed_url and servers:
                        embed_url = servers[0].get("url")
                        
                    if embed_url:
                        # Extract cookies
                        cookies_dict = {}
                        try:
                            for cookie in page.cookies():
                                cookies_dict[cookie.get('name', '')] = cookie.get('value', '')
                        except:
                            pass
                            
                        # Resolve stream
                        resolved_url = self._extract_m3u8_from_frame_url(embed_url, referer=watch_url)
                        if resolved_url:
                            print(f"DEBUG: DrissionPage resolved stream URL: {resolved_url}")
                            return resolved_url, cookies_dict, watch_url
                        else:
                            # Fallback: navigate page to embed_url and look for stream
                            try:
                                page.get(safe_url(embed_url))
                                page.wait(4)
                                match_m3u8 = re.search(r'https?://[^\s"\']+\.m3u8[^\s"\']*', page.html)
                                if match_m3u8:
                                    resolved_url = match_m3u8.group(0)
                                    print(f"DEBUG: DrissionPage fallback resolved stream URL: {resolved_url}")
                                    return resolved_url, cookies_dict, watch_url
                            except:
                                pass
                else:
                    print("DEBUG: DrissionPage servers JSON regex failed on watch page.")
            finally:
                page.quit()
        except Exception as drission_err:
            print(f"DEBUG: DrissionPage resolution failed: {drission_err}")
        return None


    def resolve_stream(self, url: str, bypass_cache: bool = False) -> str:
        """
        Synchronous resolution logic to bypass Windows asyncio subprocess issues.
        Should be called via run_in_executor. Includes aggressive caching to
        combat IPTV player timeouts.
        """
        import re
        import json
        import requests

        cache_key = url
        url = self._normalize_provider_url(url)

        # 1. Check Cache
        if not bypass_cache:
            cached = self.cache.get(cache_key) or self.cache.get(url)
            if cached:
                resolved_url, cookies, referer, timestamp = cached
                is_stale_proxy = any(x in resolved_url.lower() for x in ["videoland", "earnvids", "rpmshare", "fastvid", "fastved"]) and "/stream/" in resolved_url.lower()
                # 15 minutes cache TTL to ensure CDN tokens are fresh and don't expire/403
                if time.time() - timestamp < 15 * 60 and not is_stale_proxy:
                    print(f"DEBUG: Resolver CACHE HIT for {cache_key}")
                    return resolved_url, cookies, referer

        with self.lock:
            # Double-check lock
            if not bypass_cache:
                cached = self.cache.get(cache_key) or self.cache.get(url)
                if cached and time.time() - cached[3] < 15 * 60:
                    is_stale_proxy = any(x in cached[0].lower() for x in ["videoland", "earnvids", "rpmshare", "fastvid", "fastved"]) and "/stream/" in cached[0].lower()
                    if not is_stale_proxy:
                        return cached[0], cached[1], cached[2]

            u_lower = url.lower()

            # Fail-fast for sources currently gated behind Cloudflare Turnstile
            if any(x in u_lower for x in ("cimanow", "freex2line", "loadon")):
                print(f"DEBUG: CimaNow is gated behind Cloudflare Turnstile; failing fast for {url}")
                return None, {}, None

            if any(x in u_lower for x in ("fasel-hd", "faselhd", "fasselhd")):
                try:
                    r_fs = requests.get(safe_url(url), headers={"User-Agent": settings.USER_AGENT}, timeout=8, allow_redirects=True)
                    if r_fs.status_code in (403, 503) and ("Just a moment..." in r_fs.text or "_cf_chl_opt" in r_fs.text):
                        print(f"DEBUG: FaselHD is gated behind Cloudflare interactive challenge; failing fast for {url}")
                        return None, {}, None
                except Exception:
                    pass

            # Fast HTTP-only path for EgyDead
            if "egydead" in u_lower:
                res_url, ck, ref = self._resolve_egydead_via_http(url)
                if res_url == "UPSTREAM_ERROR":
                    return None, {}, None
                if res_url:
                    self.cache[cache_key] = (res_url, ck, ref, time.time())
                    self.cache[url] = (res_url, ck, ref, time.time())
                    return res_url, ck, ref

            # Fast HTTP-only path for TukTukArab & TukCam (tukcima.com / tuk.tuktukarab.store)
            if any(x in u_lower for x in ("tuktukarab", "tukcima", "tuk.cam", "tukhd")):
                res_url, ck, ref = self._resolve_tuk_via_http(url)
                if res_url == "UPSTREAM_ERROR":
                    return None, {}, None
                if res_url:
                    self.cache[cache_key] = (res_url, ck, ref, time.time())
                    self.cache[url] = (res_url, ck, ref, time.time())
                    return res_url, ck, ref

            # Fast HTTP-only path for Shahied4u / shhed4u.net
            is_shahied_url = any(x in u_lower for x in ("shahid", "shahied", "shahiied", "shaheed", "shaid", "sh4u", "shhed4u"))
            if is_shahied_url:
                res_url, ck, ref = self._resolve_shahied_via_http(url)
                if res_url:
                    self.cache[cache_key] = (res_url, ck, ref, time.time())
                    self.cache[url] = (res_url, ck, ref, time.time())
                    return res_url, ck, ref
                if getattr(self, "_shahied_no_servers", False):
                    return None, {}, None

            # Fast HTTP-only path for MySeed / Arabseed (myseed.sbs / asd.ink)
            if any(x in u_lower for x in ("myseed", "arabseed", "asd.ink", "asd.homes")):
                res_url, ck, ref = self._resolve_arabseed_via_http(url)
                if res_url == "UPSTREAM_ERROR":
                    return None, {}, None
                if res_url:
                    self.cache[cache_key] = (res_url, ck, ref, time.time())
                    self.cache[url] = (res_url, ck, ref, time.time())
                    return res_url, ck, ref
                
            print(f"DEBUG: Resolver CACHE MISS (bypass={bypass_cache}), starting Playwright for {url}")
            
            def select_best_source(sources):
                if not sources:
                    return None
                if isinstance(sources, str):
                    return sources
                
                def get_res(s):
                    label = str(s.get("label", "")).lower()
                    digits = re.findall(r'\d+', label)
                    if digits:
                        return int(digits[0])
                    return 0
                    
                try:
                    sorted_sources = sorted(sources, key=get_res, reverse=True)
                    return sorted_sources[0].get("file")
                except Exception as e:
                    print(f"DEBUG: Error sorting sources: {e}")
                    return sources[0].get("file")

            with sync_playwright() as p:
                browser = p.chromium.launch(
                    headless=True,
                    args=["--no-sandbox", "--disable-setuid-sandbox", "--disable-dev-shm-usage", "--disable-gpu", "--no-first-run", "--mute-audio"],
                )
                is_cimacity = "cimacity" in url
                if is_cimacity:
                    context = browser.new_context()
                else:
                    context = browser.new_context(user_agent=settings.USER_AGENT)
                page = context.new_page()
                
                # Hide webdriver property from anti-bot detectors
                page.add_init_script("""
                    Object.defineProperty(navigator, 'webdriver', {
                        get: () => undefined
                    });
                """)

                resolved_url = None
                iframe_referer = None

                # Setup ad-blocking route (blacklist-based to avoid triggering adblock detectors)
                def block_ads(route):
                    req_url = route.request.url.lower()
                    
                    # Never block media requests
                    if route.request.resource_type == "media":
                        route.continue_()
                        return
                    if any(x in req_url for x in [".m3u8", ".mp4", ".ts", "mpegurl", "video/"]):
                        route.continue_()
                        return
                        
                    if "freex2line" in page.url.lower() or "blog-post" in page.url.lower():
                        route.continue_()
                        return

                    # Block known heavy ad networks/popups
                    ad_keywords = [
                        "tsyndicate", "propeller", "adsco", "popads", "onclick", "a-ads", "pixels", 
                        "analytics", "realizationnewest", "bvtpk", "melbet", "1xbet", "linebet", 
                        "mostbet", "trailer", "promo", "commercial", "adexchangerapid", "adsterra",
                        "exoclick", "doubleclick", "videoplayerhub", "vdo.ai", "springserve",
                        "spotxchange", "tremorvideo", "rubiconproject", "pubmatic", "openx",
                        "adnxs", "taboola", "outbrain", "adcolony", "unityads", "vungle",
                        "applovin", "ironsrc", "anyclip", "brid.tv", "vast", "vpaid", 
                        "pre-roll", "preroll", "post-roll", "postroll", "mid-roll", "midroll",
                        "adsystem", "adserver", "ad-video", "video-ad", "video_ad", "videoads",
                        "sponsored", "tracker", "flushpersist", "youexpectation", "protrafficinspector", 
                        "kettledroopingcontinuation", 
                        "realizationnewest", "workdeadlinededicate",
                        "fhvfd", "viiukuhe", "viiqkzqv", "dc/?blockid", "dc/cimanow", "b7510.com"
                    ]
                    if any(kw in req_url for kw in ad_keywords):
                        route.abort()
                    else:
                        route.continue_()
                        
                page.route("**/*", block_ads)

                def on_response(response):
                    nonlocal resolved_url
                    orig_url = response.url
                    u = orig_url.lower()
                    ct = response.headers.get("content-type", "").lower()
                    
                    # IGNORE AD DOMAINS & BETTING PROMOS & TRAILERS
                    ad_domains = [
                        "tsyndicate", "propeller", "adsco", "popads", "onclick", "a-ads", "pixels", 
                        "analytics", "realizationnewest", "bvtpk", "melbet", "1xbet", "linebet", 
                        "mostbet", "trailer", "promo", "commercial", "adexchangerapid", "adsterra",
                        "exoclick", "doubleclick", "videoplayerhub", "vdo.ai", "springserve",
                        "spotxchange", "tremorvideo", "rubiconproject", "pubmatic", "openx",
                        "adnxs", "taboola", "outbrain", "adcolony", "unityads", "vungle",
                        "applovin", "ironsrc", "anyclip", "brid.tv", "vast", "vpaid", 
                        "pre-roll", "preroll", "post-roll", "postroll", "mid-roll", "midroll",
                        "adsystem", "adserver", "ad-video", "video-ad", "video_ad", "videoads",
                        "sponsored", "tracker"
                    ]
                    if any(ad in u for ad in ad_domains):
                        return

                    # Log EVERYTHING for debugging
                    if any(x in u for x in [".m3u8", ".mp4", ".ts", "mpegurl", "video/"]):
                        if not any(bad in u for bad in ['letsupload', 'uptobox', 'mega.nz', 'up-00', 'arabseed']):
                            print(f"DEBUG REQ: {orig_url} | CT: {ct}")
                            resolved_url = orig_url
                    elif "manifest" in u or "playlist" in u:
                        # Stricter check for manifests
                        if any(x in u for x in ["master", "urlset", "playlist", "m3u8", "index", "hls", "m3u"]):
                            print(f"DEBUG REQ (Manifest?): {orig_url} | CT: {ct}")
                            resolved_url = orig_url
                    
                    # Track the referer for the resolved URL
                    if resolved_url == orig_url:
                        nonlocal iframe_referer
                        iframe_referer = response.request.headers.get("referer")
                            
                page.on("response", on_response)

                def scan_frames_for_jwplayer(target_page=None):
                    p = target_page or page
                    for frame in p.frames:
                        try:
                            playlist = frame.evaluate("""() => {
                                if (typeof jwplayer === 'function') {
                                    try {
                                        const pl = jwplayer().getPlaylist();
                                        if (pl && pl.length > 0) return pl;
                                    } catch(e) {}
                                }
                                return null;
                            }""")
                            if playlist and isinstance(playlist, list) and len(playlist) > 0:
                                item = playlist[0]
                                file_url = select_best_source(item.get("sources", []))
                                if not file_url:
                                    file_url = item.get("file")
                                if file_url:
                                    nonlocal iframe_referer
                                    iframe_referer = frame.url
                                    return file_url
                                    
                            # Fallback: Scan frame content directly for packed M3U8
                            m3u8_url = self._extract_m3u8_from_html(frame.content(), base_url=frame.url)
                            if m3u8_url:
                                iframe_referer = frame.url
                                return m3u8_url
                        except Exception as e:
                            pass
                    return None

                def scan_html_for_sources(html_content):
                    # Try to match sources block
                    match = re.search(r'sources:\s*\[\s*\{\s*file:\s*["\'](http[s]?://[^"\']+)["\']', html_content)
                    if match:
                        return match.group(1)
                    # Try general file: key
                    file_match = re.search(r'file:\s*["\'](http[s]?://[^"\']+\.(?:mp4|m3u8)[^"\']*)["\']', html_content)
                    if file_match:
                        return file_match.group(1)
                    # Try fallback to extract any mp4/m3u8 URL in scripts
                    urls = re.findall(r'https?://[^\s"\']+\.(?:mp4|m3u8)[^\s"\']*', html_content)
                    if urls:
                        for u in urls:
                            if not any(bad in u.lower() for bad in ['letsupload', 'uptobox', 'mega.nz', 'up-00', 'arabseed']):
                                return u
                    return None

                # Add logic to click Play inside iframes
                def click_play_in_frames():
                    for frame in page.frames:
                        try:
                            frame.evaluate("""() => {
                                const playBtn = [...document.querySelectorAll('button, a, div')]
                                    .find(el => el.innerText.includes('Play') || el.className.toLowerCase().includes('play'));
                                if(playBtn) playBtn.click();
                             }""")
                        except:
                            pass

                # Help resolve megatuktuk iframe to underlying stream URL
                def resolve_megatuktuk_iframe(target_url: str) -> str:
                    print(f"DEBUG: Resolving megatuktuk iframe helper: {target_url}")
                    try:
                        captured_streams = []
                        def on_response(response):
                            if "iframe" in response.url:
                                ct = response.headers.get("content-type", "").lower()
                                if "json" in ct:
                                    try:
                                        data = response.json()
                                        if "props" in data and "streams" in data["props"]:
                                            streams_data = data["props"]["streams"]
                                            if streams_data.get("status") == "success":
                                                captured_streams.append(streams_data)
                                                print("DEBUG: Successfully captured megatuktuk streams data")
                                    except:
                                        pass
                        
                        page.on("response", on_response)
                        
                        # Navigate direct to iframe
                        page.goto(target_url, timeout=20000, wait_until="domcontentloaded")
                        page.wait_for_timeout(3000)
                        
                        # Bypass anti-debugging clearing
                        page.evaluate("""() => {
                            console.clear = function() {};
                        }""")
                        
                        # Click Vuetify button to trigger API request. Retry up to 5 times for 503 errors.
                        for attempt in range(1, 6):
                            if captured_streams:
                                break
                            print(f"DEBUG: Megatuktuk click attempt {attempt}...")
                            page.evaluate("""() => {
                                const btn = document.querySelector('button, a.v-btn');
                                if (btn) btn.click();
                            }""")
                            page.wait_for_timeout(3000)
                            
                        # Clean listener
                        try:
                            page.remove_listener("response", on_response)
                        except:
                            pass
                            
                        if captured_streams:
                            streams_json = captured_streams[0]
                            stream_list = streams_json.get("data", [])
                            best_mirror = None
                            for stream in stream_list:
                                mirrors = stream.get("mirrors", [])
                                for m in mirrors:
                                    driver = m.get("driver", "").lower()
                                    link = m.get("link", "")
                                    if link:
                                        if link.startswith("//"):
                                            link = "https:" + link
                                        elif not link.startswith("http"):
                                            link = "https://" + link
                                        
                                        # Prefer videoland/earnvids/rpmshare
                                        if any(x in driver for x in ["earnvids", "videoland", "rpmshare"]):
                                            print(f"DEBUG: Megatuktuk selected videoland mirror: {link}")
                                            nonlocal iframe_referer
                                            domain_match = urlparse(link).netloc
                                            id_match = link.split("/")[-1].split("#")[-1]
                                            iframe_referer = f"https://{domain_match}/v/{id_match}"
                                            return self._extract_m3u8_from_frame_url(link, referer=target_url)
                                        if not best_mirror:
                                            best_mirror = link
                            if best_mirror:
                                print(f"DEBUG: Megatuktuk selected fallback mirror: {best_mirror}")
                                domain_match = urlparse(best_mirror).netloc
                                id_match = best_mirror.split("/")[-1].split("#")[-1]
                                if "videoland" in domain_match:
                                    iframe_referer = f"https://{domain_match}/v/{id_match}"
                                else:
                                    iframe_referer = target_url
                                return self._extract_m3u8_from_frame_url(best_mirror, referer=target_url)
                                
                        # Fallback 1: Scan frame list
                        res_val = scan_frames_for_jwplayer()
                        if res_val:
                            return res_val
                            
                        # Fallback 2: Scan page content
                        res_val = scan_html_for_sources(page.content())
                        if res_val:
                            return res_val
                            
                    except Exception as mt_err:
                        print(f"DEBUG: Megatuktuk iframe helper error: {mt_err}")
                    return None

                try:
                    # Check provider
                    is_cimacity = "cimacity" in url
                    is_cima = "cimanow" in url or "freex2line" in url or "loadon" in url
                    is_tukhd = any(x in url.lower() for x in ("tuk.cam", "tukhd", "tuktukarab", "tukcima"))
                    is_fassel = "fasel-hd" in url or "faselhd" in url or "fasselhd" in url
                    is_arabseed = "arabseed" in url or "asd.ink" in url or "myseed" in url
                    is_shahied = any(x in url.lower() for x in ["shahid", "shahied", "shahiied", "shaheed", "shaid", "sh4u", "shhed4u"])
                    
                    if is_fassel:
                        print(f"DEBUG: FasselHD flow. Navigating to: {url}")
                        
                        allowed_fassel_domains = ["fasel-hd.cam", "faselhdcdn.com", "faselhd", "life", "jwpcdn.com", "cloudflare.com", "jquery"]
                        
                        def fassel_route_handler(route):
                            req_url = route.request.url.lower()
                            resource_type = route.request.resource_type
                            
                            # Allow media and direct streams
                            if resource_type == "media" or any(x in req_url for x in [".m3u8", ".mp4", ".ts"]):
                                route.continue_()
                                return
                                
                            domain_name = urlparse(req_url).netloc.lower()
                            if domain_name and not any(d in domain_name for d in allowed_fassel_domains):
                                if resource_type in ["document", "script", "xhr", "fetch"]:
                                    route.abort()
                                    return
                            route.continue_()
                            
                        page.route("**/*", fassel_route_handler)
                        
                        page.goto(url, timeout=25000, wait_until="domcontentloaded")
                        page.wait_for_timeout(3000)
                        
                        iframes = page.evaluate("""() => {
                            return [...document.querySelectorAll('iframe')].map(f => ({
                                src: f.src,
                                dataSrc: f.getAttribute('data-src'),
                                dataLazySrc: f.getAttribute('data-lazy-src')
                            }));
                        }""")
                        
                        iframe_src = None
                        for iframe in iframes:
                            for val in [iframe['src'], iframe['dataSrc'], iframe['dataLazySrc']]:
                                if val and "video_player" in val:
                                    iframe_src = val
                                    break
                            if iframe_src:
                                break
                                
                        if iframe_src:
                            print(f"DEBUG: FasselHD found video_player iframe: {iframe_src}")
                            page.goto(iframe_src, timeout=25000, referer=url, wait_until="domcontentloaded")
                            page.wait_for_timeout(4000)
                            
                            html_content = page.content()
                            m3u8_links = re.findall(r'https?://[^\s"\']+\.m3u8[^\s"\']*', html_content)
                            if m3u8_links:
                                resolved_url = m3u8_links[0]
                                iframe_referer = iframe_src
                                print(f"DEBUG: Successfully resolved FasselHD stream: {resolved_url}")
                        else:
                            print("DEBUG: Could not locate video_player iframe on FasselHD page.")
                            
                    elif is_cimacity:
                        import base64
                        import json
                        print(f"DEBUG: Cimacity flow. Navigating to: {url}")
                        
                        page.goto(url, timeout=25000, wait_until="domcontentloaded")
                        page.wait_for_timeout(3000)
                        
                        print("DEBUG: Clicking player button '#BiBplayer' with force=True...")
                        try:
                            page.click('#BiBplayer', force=True)
                        except Exception as click_err:
                            print(f"DEBUG: Click selector error: {click_err}, trying mouse click fallback...")
                            page.mouse.click(500, 400)
                            
                        # Wait for page navigation to reelvibe.site
                        reelvibe_url = None
                        for _ in range(12):
                            page.wait_for_timeout(500)
                            if "reelvibe.site/post" in page.url:
                                reelvibe_url = page.url
                                break
                                
                        if reelvibe_url:
                            print(f"DEBUG: Successfully captured reelvibe redirect: {reelvibe_url}")
                            try:
                                encoded_post = reelvibe_url.split("post=")[1]
                                # Add padding if needed
                                padding = len(encoded_post) % 4
                                if padding:
                                    encoded_post += "=" * (4 - padding)
                                decoded_bytes = base64.urlsafe_b64decode(encoded_post)
                                decoded_json = decoded_bytes.decode("utf-8")
                                servers_data = json.loads(decoded_json)
                                servers = servers_data.get("servers", {})
                                print(f"DEBUG: Extracted servers: {list(servers.keys())}")
                                
                                # Select the best embed server (prefer Vidhideplus, Filemoon, Uqload, Hlswish)
                                embed_url = None
                                preferred_list = ["Vidhideplus", "Filemoon", "Uqload", "Hlswish"]
                                for pref in preferred_list:
                                    if pref in servers:
                                        embed_url = servers[pref]
                                        # Domain fixes if needed
                                        if "uqload.bz" in embed_url:
                                            embed_url = embed_url.replace("uqload.bz", "uqload.is")
                                        if "filemoon.sx" in embed_url:
                                            embed_url = embed_url.replace("filemoon.sx", "filemoon.in")
                                        break
                                        
                                if not embed_url and servers:
                                    embed_url = list(servers.values())[0]
                                    
                                if embed_url:
                                    print(f"DEBUG: Navigating to extracted embed: {embed_url}")
                                    page.goto(embed_url, timeout=25000, referer="https://reelvibe.site/", wait_until="domcontentloaded")
                                    page.wait_for_timeout(5000)
                                    
                                    # Click play if needed to start stream
                                    try:
                                        page.mouse.click(400, 300)
                                        page.wait_for_timeout(3000)
                                    except Exception as click_err:
                                        pass
                                        
                                    # Scan frame for video stream
                                    resolved_url = scan_frames_for_jwplayer()
                                    if not resolved_url:
                                        resolved_url = scan_html_for_sources(page.content())
                                        
                                    if resolved_url:
                                        print(f"DEBUG: Successfully resolved Cimacity stream: {resolved_url}")
                            except Exception as parse_err:
                                print(f"DEBUG: Error parsing Cimacity redirect payload: {parse_err}")
                        else:
                            print("DEBUG: Failed to capture reelvibe redirect URL from player click.")
                            
                    elif is_shahied:
                        print(f"DEBUG: Shahied4u flow. Navigating to: {url}")
                        page.goto(url, timeout=25000, wait_until="domcontentloaded")
                        page.wait_for_timeout(3000)
                        
                        # 1. Handle Navigation from episode page to watch page
                        if "/watch/" not in page.url:
                            watch_url = page.evaluate("""() => {
                                const link = document.querySelector('a[href*="/watch/"]');
                                return link ? link.href : null;
                            }""")
                            if not watch_url and "/film/" in page.url:
                                watch_url = page.url.replace("/film/", "/watch/")
                            if watch_url:
                                print(f"DEBUG: Shahied4u Playwright found watch URL: {watch_url.encode('ascii', 'backslashreplace').decode('ascii')}. Navigating directly...")
                                page.goto(watch_url, timeout=25000, wait_until="domcontentloaded")
                                page.wait_for_timeout(3000)
                            else:
                                print("DEBUG: Shahied4u Playwright could not find watch URL link in DOM on episode page. Trying fallback click watch button...")
                                has_iframe = page.evaluate("""() => {
                                    return [...document.querySelectorAll('iframe')].some(f => f.src && !f.src.includes('javascript:'));
                                }""")
                                if not has_iframe:
                                    page.evaluate("""() => {
                                        document.querySelectorAll('.watchBtn, .play, .btn, a').forEach(b => {
                                            const text = b.innerText ? b.innerText.trim() : "";
                                            if (text && (text.includes('مشاهدة') || text.includes('شاهد')) && !text.includes('شاهد فور يو') && !text.includes('Shahid')) {
                                                b.click();
                                            }
                                        });
                                    }""")
                                    page.wait_for_timeout(3000)

                        # 2. Try regex extraction of servers first on watch page
                        servers = []
                        try:
                            content = page.content()
                            match = re.search(r"let\s+servers\s*=\s*JSON\.parse\('([^']+)'\)", content)
                            if match:
                                json_str = match.group(1).replace("\\/", "/")
                                servers = json.loads(json_str)
                                print(f"DEBUG: Shahied4u Playwright extracted {len(servers)} servers from watch page content.")
                        except Exception as parse_err:
                            print(f"DEBUG: Shahied4u Playwright regex parsing failed: {parse_err}")

                        if servers:
                            for idx, s in enumerate(servers):
                                name = s.get("name", "").lower()
                                embed_url = s.get("url", "")
                                if not embed_url:
                                    continue
                                
                                print(f"DEBUG: Shahied4u Playwright trying server {idx}: {name.encode('ascii', 'backslashreplace').decode('ascii')} ({embed_url.encode('ascii', 'backslashreplace').decode('ascii')})")
                                try:
                                    if any(x in embed_url for x in ["videoland", "earnvids", "rpmshare", "fastvid", "fastved"]):
                                        resolved_url = self._extract_m3u8_from_frame_url(embed_url, referer=page.url)
                                    else:
                                        # Use a new page to not disrupt the main page's state
                                        iframe_page = context.new_page()
                                        try:
                                            iframe_page.on("response", on_response)
                                            iframe_page.goto(embed_url, timeout=25000, referer=page.url, wait_until="domcontentloaded")
                                            iframe_page.wait_for_timeout(4000)
                                            
                                            resolved_url = scan_frames_for_jwplayer(iframe_page)
                                            if not resolved_url:
                                                resolved_url = scan_html_for_sources(iframe_page.content())
                                        finally:
                                            iframe_page.close()
                                except Exception as e:
                                    print(f"DEBUG: Shahied4u Playwright extraction failed on server {idx} ({name}): {e}")
                                    
                                if resolved_url:
                                    iframe_referer = page.url
                                    print(f"DEBUG: Shahied4u Playwright successfully resolved on server {idx} ({name}): {resolved_url}")
                                    break

                        # 3. Fallback to button click server loop if regex extraction failed
                        if not resolved_url:
                            print("DEBUG: Shahied4u Playwright servers regex failed. Trying default button click fallback...")
                            server_count = page.evaluate("""() => document.querySelectorAll('#servers button, button.btn-server').length""")
                            for attempt_idx in range((server_count or 0) + 1):
                                if attempt_idx > 0:
                                    btn_idx = attempt_idx - 1
                                    print(f"DEBUG: Shahied4u default failed. Trying server button index {btn_idx}...")
                                    clicked = page.evaluate(f"""(idx) => {{
                                        const btns = document.querySelectorAll('#servers button, button.btn-server');
                                        if (btns[idx]) {{
                                            btns[idx].click();
                                            return true;
                                        }}
                                        return false;
                                    }}""", btn_idx)
                                    if not clicked:
                                        continue
                                    page.wait_for_timeout(3000)
                                    
                                # Find the video iframe
                                iframe_src = page.evaluate("""() => {
                                    const frames = [...document.querySelectorAll('iframe')].map(f => f.src).filter(src => src && !src.includes('javascript:'));
                                    return frames.length > 0 ? frames[frames.length - 1] : null;
                                }""")
                                
                                if iframe_src:
                                    print(f"DEBUG: Shahied4u found iframe: {iframe_src}")
                                    iframe_referer = iframe_src
                                    
                                    try:
                                        if any(x in iframe_src for x in ["videoland", "earnvids", "rpmshare", "fastvid", "fastved"]):
                                            resolved_url = self._extract_m3u8_from_frame_url(iframe_src, referer=page.url)
                                        else:
                                            # Use a new page to not disrupt the main page's state
                                            iframe_page = context.new_page()
                                            try:
                                                iframe_page.on("response", on_response)
                                                iframe_page.goto(iframe_src, timeout=25000, referer=page.url, wait_until="domcontentloaded")
                                                iframe_page.wait_for_timeout(4000)
                                                
                                                resolved_url = scan_frames_for_jwplayer(iframe_page)
                                                if not resolved_url:
                                                    resolved_url = scan_html_for_sources(iframe_page.content())
                                            finally:
                                                iframe_page.close()
                                    except Exception as e:
                                        print(f"DEBUG: Shahied4u extraction failed on server {attempt_idx}: {e}")
                                        
                                    if resolved_url:
                                        print(f"DEBUG: Shahied4u successfully resolved on server {attempt_idx}: {resolved_url}")
                                        break
                                else:
                                    print(f"DEBUG: Could not locate video iframe on Shahied4u page for server {attempt_idx}.")
                                    
                        if not resolved_url:
                            print("DEBUG: Exhausted all Shahied4u servers, resolution failed.")
                            
                    elif is_cima:
                        # CimaNow Dynamic Resolver Flow
                        print(f"DEBUG: CimaNow flow. Navigating to URL: {url}")
                        watch_link = url if "watching" in url else None
                        blog_url = None
                        
                        # 1. Detail page navigation to click "شاهد وحمل الان" or "شاهد الحلقة"
                        if "watching" not in url and "loadon" not in url:
                            page.goto(url, timeout=25000, wait_until="domcontentloaded")
                            page.wait_for_timeout(3000)
                            
                            target_href = page.evaluate("""() => {
                                const btnLoadon = [...document.querySelectorAll('a')].find(a => a.href && a.href.includes('loadon'));
                                if (btnLoadon) return btnLoadon.href;
                                const btn = [...document.querySelectorAll('a')].find(a => a.className && a.className.includes('shine') && a.innerText && (a.innerText.includes('شاهد') || a.innerText.includes('تحميل')));
                                return btn ? btn.href : null;
                            }""")
                            
                            if target_href:
                                print(f"DEBUG: Redirecting to CimaNow loadon: {target_href}")
                                page.goto(target_href, referer=url, wait_until="domcontentloaded")
                            else:
                                print("DEBUG: Could not locate shine play link on detail page.")
                                
                        # 2. Wait for redirector / Blogger post redirection
                        if "watching" not in page.url:
                            print("DEBUG: Waiting for challenge and blog-post redirection...")
                            blog_url = None
                            for _ in range(25):
                                page.wait_for_timeout(1000)
                                if "blog-post" in page.url:
                                    blog_url = page.url
                                    break
                                    
                            if blog_url:
                                print(f"DEBUG: Blog post page reached: {blog_url}, waiting dynamically for watch link...")
                                watch_link = None
                                for _ in range(35):
                                    watch_link = page.evaluate("""() => {
                                        const links = [...document.querySelectorAll('a')].map(a => a.href).filter(h => h && h.includes('watching/') && !h.includes('/pig/'));
                                        if (links.length > 0) {
                                            const withToken = links.find(h => h.includes('token='));
                                            return withToken || links[0];
                                        }
                                        return null;
                                    }""")
                                    if watch_link:
                                        break
                                    page.wait_for_timeout(1000)
                                
                                if watch_link:
                                    print(f"DEBUG: Clicking selected CimaNow watch link: {watch_link}")
                                    try:
                                        page.evaluate("""(href) => {
                                            const links = [...document.querySelectorAll('a')].filter(a => a.href === href);
                                            if (links.length > 0) {
                                                links[0].click();
                                            } else {
                                                window.location.href = href;
                                            }
                                        }""", watch_link)
                                        page.wait_for_timeout(5000)
                                        watch_link = page.url
                                    except Exception as e:
                                        print(f"DEBUG: CimaNow watch page navigation warning: {e}")
                                else:
                                    print("DEBUG: Watch link containing watching/ not found on blog page.")
                            else:
                                print(f"DEBUG: Failed to reach blog post page. Current URL: {page.url}")
                                
                        # 3. Watch page click server flow
                        print("DEBUG: Loading watch page resources...")
                        try:
                            page.wait_for_selector('ul#watch li, .server-item, .serversList li', timeout=6000)
                        except Exception as watch_selector_err:
                            print(f"DEBUG: Watch page server elements timeout/not found: {watch_selector_err}")
                        
                        # Clean overlays
                        page.evaluate("""() => {
                            document.querySelectorAll('#xqeqjp, #xqeqjp3, .ad, [href*="viiukuhe"], [id*="xqeqjp"]').forEach(el => el.remove());
                        }""")
                        
                        # Extract all available servers
                        servers = page.evaluate("""() => {
                            const items = [...document.querySelectorAll('ul#watch li[data-index]')];
                            return items.map(li => ({
                                index: li.getAttribute('data-index'),
                                name: li.innerText || ""
                            }));
                        }""")
                        
                        if servers:
                            def get_server_priority(name: str) -> int:
                                name = name.lower()
                                if "cima now" in name or "cimanow" in name:
                                    return 1
                                if "uqload" in name:
                                    return 2
                                if "ok" in name or "ok.ru" in name:
                                    return 3
                                if "prostream" in name:
                                    return 4
                                if "filemoon" in name:
                                    return 5
                                return 10
                                
                            servers = sorted(servers, key=lambda s: get_server_priority(s['name']))
                            print(f"DEBUG: Found {len(servers)} servers. Sorted order: {[s['name'] for s in servers]}")
                            
                            for s in servers:
                                print(f"DEBUG: Triggering programmatic click on CimaNow server: {s['name']} (Index: {s['index']})")
                                page.evaluate(f"""(idx) => {{
                                    const item = document.querySelector(`ul#watch li[data-index="${{idx}}"]`);
                                    if (item) item.click();
                                }}""", s['index'])
                                
                                try:
                                    page.wait_for_selector('li[aria-label="embed"] iframe, iframe', timeout=3000)
                                except:
                                    page.wait_for_timeout(1000)
                                    
                                iframe_src = page.evaluate("""() => {
                                    const iframe = document.querySelector('li[aria-label="embed"] iframe') || document.querySelector('iframe');
                                    return iframe ? (iframe.src || iframe.dataset.src) : null;
                                }""")
                                
                                if iframe_src:
                                    print(f"DEBUG: Extracted iframe src: {iframe_src} for server {s['name']}")
                                    
                                    # Fast HTTP resolution attempt first
                                    print("DEBUG: Attempting fast HTTP resolution for embed...")
                                    fast_resolved = self._resolve_embed_via_http(iframe_src, referer=page.url)
                                    if fast_resolved:
                                        resolved_url = fast_resolved
                                        iframe_referer = iframe_src
                                        break
                                    else:
                                        print(f"DEBUG: Fast HTTP resolution failed, falling back to Playwright navigation: {iframe_src}")
                                        embed_page = context.new_page()
                                        embed_page.route("**/*", block_ads)
                                        embed_page.on("response", on_response)
                                        try:
                                            embed_page.goto(iframe_src, referer=page.url, timeout=8000, wait_until="domcontentloaded")
                                            embed_page.wait_for_timeout(2000)
                                            
                                            if resolved_url:
                                                print(f"DEBUG: CimaNow stream resolved via intercepted network request: {resolved_url}")
                                                break
                                                
                                            page_content = embed_page.content().lower()
                                            if any(x in page_content for x in ["no longer available", "expired", "deleted", "file is deleted"]):
                                                print(f"DEBUG: Server {s['name']} file is deleted/expired, skipping.")
                                                continue
                                                
                                            # Scan frames on embed_page
                                            for frame in embed_page.frames:
                                                try:
                                                    playlist = frame.evaluate("""() => {
                                                        if (typeof jwplayer === 'function') {
                                                            try {
                                                                const pl = jwplayer().getPlaylist();
                                                                if (pl && pl.length > 0) return pl;
                                                            } catch(e) {}
                                                        }
                                                        return null;
                                                    }""")
                                                    if playlist and isinstance(playlist, list) and len(playlist) > 0:
                                                        item = playlist[0]
                                                        file_url = select_best_source(item.get("sources", []))
                                                        if not file_url:
                                                            file_url = item.get("file")
                                                        if file_url:
                                                            resolved_url = file_url
                                                            iframe_referer = frame.url
                                                            break
                                                except:
                                                    pass
                                                    
                                            if resolved_url:
                                                break
                                                
                                            real_stream = scan_html_for_sources(embed_page.content())
                                            if real_stream:
                                                resolved_url = real_stream
                                                iframe_referer = iframe_src
                                                break
                                            else:
                                                # Fallback click play inside embed_page
                                                for frame in embed_page.frames:
                                                    try:
                                                        frame.evaluate("""() => {
                                                            const playBtn = [...document.querySelectorAll('button, a, div')]
                                                                .find(el => el.innerText.includes('Play') || el.className.toLowerCase().includes('play'));
                                                            if(playBtn) playBtn.click();
                                                         }""")
                                                    except:
                                                        pass
                                                embed_page.wait_for_timeout(2000)
                                                
                                                if resolved_url:
                                                    print(f"DEBUG: CimaNow stream resolved via intercepted network request after click: {resolved_url}")
                                                    break
                                                    
                                                real_stream = scan_html_for_sources(embed_page.content())
                                                if real_stream:
                                                    resolved_url = real_stream
                                                    iframe_referer = iframe_src
                                                    break
                                        except Exception as embed_nav_err:
                                            print(f"DEBUG: Embed navigation error for server {s['name']}: {embed_nav_err}")
                                        finally:
                                            try:
                                                embed_page.close()
                                            except:
                                                pass
                        else:
                            # Fallback if no server list items found
                            print("DEBUG: No servers list items found, trying default iframe extraction...")
                            iframe_src = page.evaluate("""() => {
                                const iframe = document.querySelector('li[aria-label="embed"] iframe') || document.querySelector('iframe');
                                return iframe ? (iframe.src || iframe.dataset.src) : null;
                            }""")
                            if iframe_src:
                                print(f"DEBUG: Fallback iframe extracted src: {iframe_src}")
                                fast_resolved = self._resolve_embed_via_http(iframe_src, referer=page.url)
                                if fast_resolved:
                                    resolved_url = fast_resolved
                                    iframe_referer = iframe_src
                                else:
                                    try:
                                        page.goto(iframe_src, referer=page.url, timeout=15000, wait_until="domcontentloaded")
                                        page.wait_for_timeout(2000)
                                    except Exception as embed_nav_err:
                                        print(f"DEBUG: Embed navigation error: {embed_nav_err}")
                                        
                                    real_stream = scan_frames_for_jwplayer()
                                    if not real_stream:
                                        real_stream = scan_html_for_sources(page.content())
                                    if real_stream:
                                        resolved_url = real_stream
                                    else:
                                        click_play_in_frames()
                                        page.wait_for_timeout(1500)
                                        real_stream = scan_frames_for_jwplayer()
                                        if not real_stream:
                                            real_stream = scan_html_for_sources(page.content())
                                        if real_stream:
                                            resolved_url = real_stream
                                
                    elif is_tukhd:
                        # Direct details-to-watch routing
                        details_url = url
                        if "/watch" in url:
                            details_url = re.sub(r'/watch/?$', '', url)
                        
                        print(f"DEBUG: TukHD flow. Navigating to details: {details_url}")
                        page.goto(details_url, timeout=25000, wait_until="domcontentloaded")
                        page.wait_for_timeout(3000)
                        
                        # Clean overlays
                        page.evaluate("""() => {
                            document.querySelectorAll('#xqeqjp, #xqeqjp3, .ad, [href*="viiukuhe"], [id*="xqeqjp"]').forEach(el => el.remove());
                        }""")
                        
                        # Extract data-crypt if present on details page
                        crypt_data = page.evaluate("""() => {
                            const iframe = document.querySelector('#main-video-frame');
                            return iframe ? iframe.getAttribute('data-crypt') : null;
                        }""")
                        
                        # If crypt_data or server items are not present on details page, check watch subpage
                        has_servers = page.evaluate("""() => {
                            return document.querySelectorAll('li.server--item, .serversList li, .server-item').length > 0;
                        }""")
                        
                        if not crypt_data and not has_servers:
                            print("DEBUG: Crypt data and servers not on details page. Transitioning to watch subpage...")
                            
                            # Clean overlays first so there is absolutely no blockage
                            page.evaluate("""() => {
                                document.querySelectorAll('#xqeqjp, #xqeqjp3, .ad, [href*="viiukuhe"], [id*="xqeqjp"], [id*="p979r"], [class*="Overlay"], div[id^="p"], a[href*="workdeadline"]').forEach(el => el.remove());
                            }""")
                            
                            # Trigger JS programmatic click on watch button
                            watch_url = page.evaluate("""() => {
                                const btn = document.querySelector('a.watchAndDownlaod') || [...document.querySelectorAll('a')].find(a => a.href.includes('/watch/'));
                                if (btn) {
                                     btn.click();
                                     return btn.href;
                                }
                                return null;
                            }""")
                            
                            page.wait_for_timeout(6000)
                            
                            # Fallback if programmatic click didn't navigate
                            if "/watch" not in page.url:
                                if not watch_url:
                                    watch_url = details_url.rstrip('/') + '/watch/'
                                print(f"DEBUG: JS click did not transition URL. Trying direct goto watch subpage: {watch_url}")
                                try:
                                    page.goto(watch_url, timeout=25000, wait_until="domcontentloaded")
                                    page.wait_for_timeout(4000)
                                except Exception as e:
                                    print(f"DEBUG: Direct watch page goto warning: {e}")
                                    
                            # Clean watch page overlays
                            page.evaluate("""() => {
                                document.querySelectorAll('#xqeqjp, #xqeqjp3, .ad, [href*="viiukuhe"], [id*="xqeqjp"]').forEach(el => el.remove());
                            }""")
                            
                            # Try extracting crypt data or server items on the watch page!
                            crypt_data = page.evaluate("""() => {
                                const iframe = document.querySelector('#main-video-frame') || document.querySelector('iframe');
                                return iframe ? iframe.getAttribute('data-crypt') : null;
                            }""")
                                
                        target_server_url = None
                        if crypt_data:
                            print(f"DEBUG: Found data-crypt: {crypt_data}")
                            try:
                                import base64
                                clean_url = base64.b64decode(crypt_data).decode('utf-8')
                                print(f"DEBUG: Decoded data-crypt: {clean_url}")
                                if "megatuktuk." in clean_url and "/iframe/" in clean_url:
                                    target_server_url = clean_url
                            except Exception as crypt_err:
                                print(f"DEBUG: Error decoding data-crypt: {crypt_err}")

                        if target_server_url:
                            resolved_url = resolve_megatuktuk_iframe(target_server_url)

                        if not resolved_url:
                            # Click the best server programmatically to start stream
                            print("DEBUG: Triggering programmatic click on TukHD/TuktukArab server...")
                            page.evaluate("""() => {
                                const items = [...document.querySelectorAll('.server--item, .server-item, .serversList li')];
                                if (items.length > 0) {
                                    items[0].click();
                                }
                            }""")
                            page.wait_for_timeout(4000)
                            
                            # Scan frames for playlist
                            resolved_url = scan_frames_for_jwplayer()
                            
                        if not resolved_url:
                            click_play_in_frames()
                            page.wait_for_timeout(2000)
                            resolved_url = scan_frames_for_jwplayer()
                        
                            if not resolved_url:
                                print("DEBUG: JWPlayer not found in frames. Checking server list...")
                                server_links = page.evaluate("""() => {
                                    const items = [...document.querySelectorAll('li.server--item, .serversList li, ul.server-list li')];
                                    return items.map(el => el.getAttribute('data-link') || el.getAttribute('data-url') || el.dataset.link).filter(Boolean);
                                }""")
                                print(f"DEBUG: Found server_links: {server_links}")
                                
                                if not server_links:
                                    print("DEBUG: Dumping page HTML because no servers found...")
                                    with open("debug_tukhd_watch.html", "w", encoding="utf-8") as f:
                                        f.write(page.content())
                                        
                                if server_links:
                                    def get_priority(u_url):
                                        u = u_url.lower()
                                        if any(x in u for x in ['minochinos', 'dsvplay', 'smoothpre', 'streamruby']):
                                            return 1
                                        if any(x in u for x in ['filemoon', 'cybervynx', 'mixdrop']):
                                            return 2
                                        return 3
                                    
                                    sorted_links = sorted(server_links, key=get_priority)
                                
                                    for target_server_url in sorted_links:
                                        # Decode encoded Tuktuk links
                                        if "0REL0Y&" in target_server_url:
                                            decoded_url = self._decode_tuktuk_link(target_server_url)
                                            if decoded_url:
                                                print(f"DEBUG: Decoded encoded server URL: {decoded_url}")
                                                target_server_url = decoded_url

                                        if not (target_server_url.startswith("http://") or target_server_url.startswith("https://")):
                                            print(f"DEBUG: Skipping invalid/encoded server URL: {target_server_url}")
                                            continue
                                            
                                        print(f"DEBUG: Trying TukHD server URL: {target_server_url}")
                                        is_embed_iframe = any(x in target_server_url for x in ['minochinos', 'dsvplay', 'smoothpre', 'streamruby'])
                                        if (".m3u8" in target_server_url or ".mp4" in target_server_url) and not is_embed_iframe:
                                            resolved_url = target_server_url
                                            iframe_referer = target_server_url
                                            break
                                            
                                        if "megatuktuk." in target_server_url and "/iframe/" in target_server_url:
                                            resolved_url = resolve_megatuktuk_iframe(target_server_url)
                                            if resolved_url:
                                                break
                                                
                                        if "videoland.cfd/#" in target_server_url:
                                            video_id = target_server_url.split("#")[-1]
                                            print(f"DEBUG: Intercepted videoland link: {video_id}, running fast Python decryption...")
                                            fast_url = self.resolve_videoland(video_id, referer=page.url, domain="videoland.cfd")
                                            if fast_url:
                                                resolved_url = fast_url
                                                iframe_referer = f"https://videoland.cfd/v/{video_id}"
                                                print(f"DEBUG: Fast decrypted videoland URL: {resolved_url}")
                                                break
                                                
                                        if "videoland.sbs/v/" in target_server_url or "videoland.sbs/#" in target_server_url:
                                            video_id = target_server_url.split("/")[-1].split("#")[-1]
                                            print(f"DEBUG: Intercepted videoland.sbs link: {video_id}, running fast Python decryption...")
                                            fast_url = self.resolve_videoland(video_id, referer=page.url, domain="videoland.sbs")
                                            if fast_url:
                                                resolved_url = fast_url
                                                iframe_referer = f"https://videoland.sbs/v/{video_id}"
                                                print(f"DEBUG: Fast decrypted videoland.sbs URL: {resolved_url}")
                                                break

                                        try:
                                            page.goto(target_server_url, timeout=20000, wait_until="domcontentloaded")
                                            page.wait_for_timeout(4000)
                                            
                                            # Check if file is deleted/broken
                                            html_content = page.content().lower()
                                            is_broken = any(x in html_content for x in [
                                                "file is no longer available", 
                                                "expired or has been deleted", 
                                                "file was deleted",
                                                "file not found",
                                                "404 not found",
                                                "we are sorry"
                                            ])
                                            if is_broken:
                                                print(f"DEBUG: Skipping broken server URL: {target_server_url}")
                                                continue
                                                
                                            resolved_url = scan_frames_for_jwplayer()
                                            if not resolved_url:
                                                resolved_url = scan_html_for_sources(page.content())
                                                
                                            if resolved_url:
                                                print(f"DEBUG: Successfully resolved via TukHD server: {target_server_url}")
                                                break
                                        except Exception as s_err:
                                            print(f"DEBUG: Error trying TukHD server {target_server_url}: {s_err}")
                    
                    elif is_arabseed:
                        watch_url = url if "/watch" in url else url.rstrip('/') + '/watch/'
                        print(f"DEBUG: Arabseed/MySeed Playwright flow. Navigating to watch page: {watch_url}")
                        try:
                            page.goto(watch_url, timeout=25000, wait_until="domcontentloaded")
                            page.wait_for_timeout(2500)

                            # Extract direct vids.php or embed iframe from DOM first
                            dom_server = page.evaluate("""() => {
                                const li = document.querySelector('.servers__list li[data-link*="vids.php"], .servers__list li[data-link]');
                                if (li) return li.getAttribute('data-link');
                                const ifr = document.querySelector('#asPlayerFrame iframe, .player__iframe iframe');
                                return ifr ? (ifr.getAttribute('src') || ifr.src) : null;
                            }""")
                            if dom_server:
                                from urllib.parse import urljoin
                                full_srv = urljoin(page.url, dom_server)
                                page.goto(full_srv, referer=watch_url, timeout=20000, wait_until="domcontentloaded")
                                page.wait_for_timeout(2000)
                                gw_src = page.evaluate("""() => {
                                    const ifr = document.querySelector('iframe[src*="player-gateway"], iframe[src]');
                                    return ifr ? ifr.src : null;
                                }""")
                                if gw_src:
                                    wp_p = urlparse(watch_url)
                                    page.goto(gw_src, referer=f"{wp_p.scheme}://{wp_p.netloc}/", timeout=20000, wait_until="domcontentloaded")
                                    page.wait_for_timeout(2000)
                                if not resolved_url:
                                    resolved_url = scan_html_for_sources(page.content())
                                if resolved_url:
                                    gp_p = urlparse(page.url)
                                    iframe_referer = f"{gp_p.scheme}://{gp_p.netloc}/"
                        except Exception as ar_err:
                            print(f"DEBUG: Arabseed resolution error: {ar_err}")
                            
                    else:
                        # EgyDead or other providers
                        print(f"DEBUG: EgyDead/other flow. Navigating to: {url}")
                        page.goto(url, timeout=25000, wait_until="domcontentloaded")
                        page.wait_for_timeout(5000)
                        
                        # Try frame scanning first
                        resolved_url = scan_frames_for_jwplayer()
                        
                        # If not resolved, extract bootstrapData
                        if not resolved_url:
                            print("DEBUG: Checking bootstrapData on EgyDead page...")
                            bootstrap = page.evaluate("() => window.bootstrapData")
                            video_src = None
                            if bootstrap:
                                try:
                                    video_src = bootstrap["loaders"]["watchPage"]["video"]["src"]
                                except:
                                    pass
                                if not video_src:
                                    try:
                                        alt_videos = bootstrap["loaders"]["watchPage"]["alternative_videos"]
                                        if alt_videos:
                                            video_src = alt_videos[0]["src"]
                                    except:
                                        pass
                            
                            if video_src:
                                print(f"DEBUG: Navigating to bootstrap video src: {video_src}")
                                page.goto(video_src, timeout=25000, wait_until="domcontentloaded")
                                page.wait_for_timeout(5000)
                                
                                resolved_url = scan_frames_for_jwplayer()
                                if not resolved_url:
                                    resolved_url = scan_html_for_sources(page.content())
                        
                        # Fallback click play in frames
                        if not resolved_url:
                            print("DEBUG: Fallback to simulated click on embed...")
                            click_play_in_frames()
                            for _ in range(3):
                                if resolved_url:
                                    break
                                page.mouse.click(640, 360)
                                page.wait_for_timeout(1500)
                                resolved_url = scan_frames_for_jwplayer()
                except Exception as e:
                    print(f"Sync resolver error during navigation/scraping: {e}")

                # Capture cookies
                try:
                    cookies = {c['name']: c['value'] for c in page.context.cookies()}
                except:
                    cookies = {}

                browser.close()
                
                if resolved_url:
                    resolved_url = resolved_url.replace("&amp;", "&")
                    self.cache[cache_key] = (resolved_url, cookies, iframe_referer, time.time())
                    self.cache[url] = (resolved_url, cookies, iframe_referer, time.time())
                
                return resolved_url, cookies, iframe_referer

resolver_service = ResolverService()
