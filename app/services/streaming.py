import aiohttp
import asyncio
from typing import List, Optional
import os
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

class StreamingService:
    def __init__(self):
        self.headers = {
            "User-Agent": settings.USER_AGENT
        }
        self._client = None

    def get_client(self):
        import httpx
        if self._client is None or self._client.is_closed:
            limits = httpx.Limits(max_keepalive_connections=50, max_connections=100, keepalive_expiry=30.0)
            self._client = httpx.AsyncClient(verify=False, follow_redirects=True, limits=limits, timeout=20.0)
        return self._client

    async def close(self):
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    def _get_headers_for_url(self, url: str, origin_referer: str = None) -> dict:
        from urllib.parse import urlparse
        import re
        parsed_uri = urlparse(url)
        domain = f"{parsed_uri.scheme}://{parsed_uri.netloc}/"
        
        if origin_referer:
            safe_ref = safe_url(origin_referer)
            parsed_ref = urlparse(safe_ref)
            origin = f"{parsed_ref.scheme}://{parsed_ref.netloc}"
            referer = safe_ref
        else:
            origin = f"{parsed_uri.scheme}://{parsed_uri.netloc}"
            referer = domain
            parsed_ref = None
            
        headers = {
            "User-Agent": settings.USER_AGENT,
            "Referer": referer,
            "Origin": origin,
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "cross-site",
        }
        
        # Rewrite videoland domain referers/origins to primary videoland.cfd
        is_videoland_ref = parsed_ref and "videoland" in parsed_ref.netloc
        is_videoland_url = "videoland" in parsed_uri.netloc
        
        if is_videoland_ref or is_videoland_url:
            headers["Referer"] = "https://videoland.cfd/"
            headers["Origin"] = "https://videoland.cfd"

        is_ip = re.match(r'^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$', parsed_uri.netloc.split(':')[0])
        if is_ip and parsed_ref:
            ref_host = parsed_ref.netloc
            if "videoland" in ref_host:
                headers["Host"] = "videoland.cfd"
                headers["Referer"] = "https://videoland.cfd/"
                headers["Origin"] = "https://videoland.cfd"
            else:
                headers["Host"] = ref_host
                
        # Bypass hotlink protection for known video-hosting mirrors
        stream_hosts = ['smoothpre', 'dsvplay', 'minochinos', 'streamruby', 'filemoon', 'vidhide', 'uqload', 'mixdrop', 'cybervynx', 'hlswish', 'swish']
        if any(sh in parsed_uri.netloc for sh in stream_hosts):
            headers["Referer"] = domain
            headers["Origin"] = domain.rstrip('/')
                
        return headers

    async def get_proxied_playlist(self, url: str, base_host: str, username: str, password: str, cookies=None, origin_referer: str = None):
        """Fetches the actual M3U8, rewrites TS segments to go through our proxy to inject referer."""
        from urllib.parse import urljoin, quote
        import httpx

        headers = self._get_headers_for_url(url, origin_referer=origin_referer)

        async def _fetch_text(target_url: str) -> tuple[int, str]:
            last_err = None
            for attempt in range(3):
                try:
                    async with httpx.AsyncClient(
                        verify=False,
                        follow_redirects=True,
                        cookies=cookies or {},
                        timeout=httpx.Timeout(20.0, connect=10.0),
                    ) as client:
                        resp = await client.get(safe_url(target_url), headers=headers)
                        return resp.status_code, resp.text
                except Exception as exc:
                    last_err = exc
                    if attempt < 2:
                        await asyncio.sleep(0.3)
            raise last_err

        try:
            # 1. Fetch Manifest
            print(f"DEBUG: Fetching manifest from: {url}")
            status, text = await _fetch_text(url)
            if status != 200:
                print(f"ERROR: Manifest fetch failed with status {status}")
                return "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-ERROR: Manifest Fetch Failed\n"

            # 2. Handle Master Playlist (Variant selection - pick highest quality)
            if "#EXT-X-STREAM-INF" in text:
                import re
                lines = [l.strip() for l in text.splitlines() if l.strip()]
                variants = []
                for idx, ln in enumerate(lines):
                    if ln.startswith("#EXT-X-STREAM-INF"):
                        bw_m = re.search(r"BANDWIDTH=(\d+)", ln)
                        res_m = re.search(r"RESOLUTION=\d+x(\d+)", ln)
                        bw = int(bw_m.group(1)) if bw_m else 0
                        res_h = int(res_m.group(1)) if res_m else 0
                        # Find the next non-comment URI line
                        for j in range(idx + 1, len(lines)):
                            if not lines[j].startswith("#"):
                                variants.append((res_h, bw, lines[j]))
                                break
                if not variants:
                    variants = [(0, 0, l) for l in lines if not l.startswith("#")]
                if variants:
                    variants.sort(key=lambda v: (v[0], v[1]), reverse=True)
                    best_res, best_bw, best_uri = variants[0]
                    url = urljoin(url, best_uri)
                    print(f"DEBUG: Following highest-quality variant ({best_res}p, bw={best_bw}): {url}")
                    v_status, text = await _fetch_text(url)
                    if v_status != 200:
                        print(f"ERROR: Variant fetch failed with status {v_status}")
                        return "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-ERROR: Manifest Fetch Failed\n"

            # 3. Rewrite Media Segments to point to our proxy
            import re
            out_lines = []
            extinf_buffer = None

            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue

                if line.startswith('#'):
                    if line.startswith('#EXTINF:'):
                        extinf_buffer = line
                        continue

                    if line.startswith('#EXT-X-MAP:') or line.startswith('#EXT-X-KEY:'):
                        map_match = re.search(r'URI=["\']([^"\']+)["\']', line)
                        if map_match:
                            map_uri = map_match.group(1)
                            absolute_map_uri = urljoin(url, map_uri)
                            ref_param = f"&referer={quote(origin_referer)}" if origin_referer else ""
                            proxy_map_url = f"{base_host}/proxy_ts/{username}/{password}/segment.ts?url={quote(absolute_map_uri)}{ref_param}"
                            rewritten_line = line.replace(f'"{map_uri}"', f'"{proxy_map_url}"').replace(f"'{map_uri}'", f"'{proxy_map_url}'")
                            out_lines.append(rewritten_line)
                            continue

                    out_lines.append(line)
                else:
                    chunk_url = urljoin(url, line)

                    # Anti-Adblock / Fake segment filter
                    if ".image" in chunk_url or "tiktokcdn.com" in chunk_url or ".jpg" in chunk_url or ".png" in chunk_url or "ad-site" in chunk_url:
                        extinf_buffer = None
                        print(f"DEBUG: Dropped fake/ad segment from M3U8: {chunk_url}")
                        continue

                    if extinf_buffer:
                        out_lines.append(extinf_buffer)
                        extinf_buffer = None

                    ref_param = f"&referer={quote(origin_referer)}" if origin_referer else ""
                    proxy_url = f"{base_host}/proxy_ts/{username}/{password}/segment.ts?url={quote(chunk_url)}{ref_param}"
                    out_lines.append(proxy_url)

            print(f"DEBUG: Playlist rewritten successfully ({len(out_lines)} lines).")
            return "\n".join(out_lines) + "\n"

        except Exception as e:
            print(f"Playlist rewrite failed: {type(e).__name__}: {e}")
            return "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-ERROR: Internal Error during rewrite\n"
                
    async def proxy_segment(self, url: str, referer: str = None):
        """Proxies a single TS/AAC segment with correct headers and Range-resume on mid-stream drops."""
        from fastapi.responses import Response
        import httpx

        headers = self._get_headers_for_url(url, origin_referer=referer)
        client = self.get_client()

        buf = bytearray()
        expected_len = None
        max_attempts = 8

        for attempt in range(max_attempts):
            current_client = client
            current_headers = headers.copy()

            if attempt > 0:
                current_client = httpx.AsyncClient(
                    verify=False,
                    follow_redirects=True,
                    timeout=httpx.Timeout(12.0, connect=5.0),
                )
                current_headers.pop("Host", None)

            if buf:
                current_headers["Range"] = f"bytes={len(buf)}-"

            try:
                async with current_client.stream(
                    "GET",
                    safe_url(url),
                    headers=current_headers,
                    timeout=httpx.Timeout(12.0, connect=5.0),
                ) as resp:
                    if resp.status_code == 200:
                        # Server ignored Range or this is the initial request
                        buf.clear()
                        cl = resp.headers.get("content-length")
                        if cl and cl.isdigit():
                            expected_len = int(cl)
                    elif resp.status_code == 206:
                        cr = resp.headers.get("content-range", "")
                        if "/" in cr:
                            tot = cr.rsplit("/", 1)[-1].strip()
                            if tot.isdigit():
                                expected_len = int(tot)
                    else:
                        print(f"DEBUG: Segment proxy attempt {attempt + 1} returned status {resp.status_code} for {url}")
                        if attempt < max_attempts - 1:
                            await asyncio.sleep(0.3 * (attempt + 1))
                        continue

                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        buf.extend(chunk)

                # Completed without exception
                if expected_len is None or len(buf) >= expected_len:
                    return Response(content=bytes(buf), media_type="video/MP2T")
            except Exception as e:
                print(f"DEBUG: Proxy Stream attempt {attempt + 1} error (got {len(buf)}/{expected_len}): {type(e).__name__}: {e}")
                if expected_len is not None and len(buf) >= expected_len:
                    return Response(content=bytes(buf), media_type="video/MP2T")
            finally:
                if attempt > 0 and current_client is not client:
                    try:
                        await current_client.aclose()
                    except Exception:
                        pass

            if attempt < max_attempts - 1:
                await asyncio.sleep(0.25)

        if buf and expected_len is None:
            return Response(content=bytes(buf), media_type="video/MP2T")
        return Response(status_code=502, content="Failed to fetch segment")


streaming_service = StreamingService()
