from fastapi import APIRouter, Depends, Query, Request, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse, Response
import httpx
import time
import urllib.parse
import uuid
import hashlib
from sqlalchemy.orm import Session
from ..db.session import get_db, SessionLocal
from ..db.models import Category, Movie, Series, Episode, User, Channel
from ..services.streaming import streaming_service
from ..services.resolver import resolver_service
from ..core.config import settings

router = APIRouter()

# Sources disabled from player catalog due to upstream anti-bot protection (e.g. Cloudflare Turnstile)
DISABLED_SOURCES = {"cimanow", "fasselhd", "fasel_hd"}

RESOLVER_URL_KEYWORDS = (
    "egydead", "tuk.cam", "tukhd", "tukcima", "tuktukarab",
    "cimanow", "freex2line", "loadon", "fasel-hd", "faselhd", "fasselhd",
    "cimacity", "shahid", "shahied", "shahiied", "shaheed", "sh4u", "shhed4u",
    "arabseed", "asd.ink", "myseed"
)
MP4_RESOLVER_SOURCES = {"tukcam", "Arabseed", "arabseed"}
MP4_RESOLVER_DOMAINS = ("tukcima", "tukhd", "tuk.cam", "asd.ink", "arabseed", "myseed")

def _determine_movie_ext(url: str, source: str, default_ext: str, custom_resolver_sources: set = None) -> tuple[bool, str]:
    u_low = (url or "").lower()
    use_res = any(x in u_low for x in RESOLVER_URL_KEYWORDS)
    if not use_res and source:
        if source in ("cimanow", "egydead", "fasselhd", "fasel_hd", "tuktukarab", "tukcam", "shahied4u", "Arabseed", "cimacitybest") or (
            custom_resolver_sources and source in custom_resolver_sources
        ):
            use_res = True
    if not use_res:
        return False, (default_ext or "mp4")
    if (source and source in MP4_RESOLVER_SOURCES) or any(d in u_low for d in MP4_RESOLVER_DOMAINS):
        return True, "mp4"
    return True, "m3u8"

def _find_fallback_movies(db: Session, movie: Movie, limit: int = 3) -> list[Movie]:
    import re
    raw_title = movie.title or ""
    is_dubbed = "مدبلج" in raw_title
    year_match = re.search(r"\b((?:19|20)\d{2})\b", raw_title)
    year_str = movie.year or (year_match.group(1) if year_match else None)
    cleaned = re.sub(
        r"(?:CAMRip|HDCAM|BluRay|WEB-DL|WEBRip|HDRip|1080p|720p|480p|\bHD\b)",
        " ",
        raw_title,
        flags=re.IGNORECASE,
    )
    for w in ("نسخة", "فيلم", "افلام", "أفلام", "انيميشن", "مترجم", "مدبلج", "مصري", "اون لاين", "اونلاين"):
        cleaned = cleaned.replace(w, " ")
    if year_str:
        cleaned = cleaned.replace(year_str, " ")
    latin_tokens = [t for t in re.findall(r"[A-Za-z0-9]+", cleaned) if len(t) >= 3 or t.isdigit()]
    if latin_tokens:
        tokens = [t for t in latin_tokens if len(t) >= 3][:3] or latin_tokens[:2]
    else:
        tokens = [t for t in re.split(r"[\s\-:|/،,.()\[\]]+", cleaned) if len(t) >= 3][:3]
    if not tokens:
        return []
    q = db.query(Movie).filter(
        Movie.id != movie.id,
        (Movie.source.is_(None)) | (~Movie.source.in_(DISABLED_SOURCES)),
    )
    for tok in tokens:
        q = q.filter(Movie.title.ilike(f"%{tok}%"))
    candidates = q.limit(15).all()
    if year_str:
        year_filtered = [c for c in candidates if (c.year == year_str or year_str in (c.title or ""))]
        if year_filtered:
            candidates = year_filtered
    candidates.sort(key=lambda c: 0 if (("مدبلج" in (c.title or "")) == is_dubbed) else 1)
    return candidates[:limit]

import asyncio
from functools import wraps
import sqlalchemy.exc

def db_retry(retries=5, delay=0.1):
    def decorator(func):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            db = kwargs.get("db")
            for attempt in range(retries):
                try:
                    return await func(*args, **kwargs)
                except sqlalchemy.exc.OperationalError as e:
                    err_msg = str(e).lower()
                    if "locked" in err_msg or "busy" in err_msg:
                        if attempt < retries - 1:
                            print(f"DEBUG: SQLite busy/locked error in {func.__name__} (attempt {attempt + 1}/{retries}). Retrying...")
                            if db:
                                try:
                                    db.rollback()
                                except:
                                    pass
                            await asyncio.sleep(delay * (2 ** attempt))
                            continue
                    raise
        return wrapper
    return decorator

# Global registry for active resolving tasks to collapse concurrent range-requests for the same URL
RESOLVING_TASKS = {}

# Structure: username -> { stream_key: (timestamp, client_ip) }
ACTIVE_STREAMS = {}

def register_stream_activity(username: str, stream_key: str, client_ip: str):
    now = time.time()
    user_streams = ACTIVE_STREAMS.setdefault(username, {})
    # Prune inactive streams (older than 35 seconds)
    inactive = [k for k, (t, ip) in list(user_streams.items()) if now - t > 35]
    for k in inactive:
        user_streams.pop(k, None)
        
    # Evict any other streams from the same IP (channel switch)
    same_ip_keys = [k for k, (t, ip) in list(user_streams.items()) if ip == client_ip and k != stream_key]
    for k in same_ip_keys:
        user_streams.pop(k, None)
        
    user_streams[stream_key] = (now, client_ip)

def get_active_streams_count(username: str) -> int:
    now = time.time()
    user_streams = ACTIVE_STREAMS.get(username, {})
    return sum(1 for (t, ip) in user_streams.values() if now - t <= 35)

def _lookup_user(username: str, password: str, db: Session):
    u_clean = (username or "").strip()
    p_clean = (password or "").strip()
    user = db.query(User).filter(User.username == u_clean, User.password == p_clean).first()
    if (not user or user.status != "Active") and settings.DB_BACKEND.lower() == "firestore":
        try:
            from ..db.firestore_sync import firestore_sync
            if firestore_sync.poll_remote_changes():
                db.expire_all()
                user = db.query(User).filter(User.username == u_clean, User.password == p_clean).first()
        except Exception as e:
            print(f"WARNING: On-demand Firestore user refresh failed: {e}")
    return user

def authenticate_and_check_limit(username: str, password: str, stream_key: str, client_ip: str, db: Session):
    user = _lookup_user(username, password, db)
    if not user:
        raise HTTPException(status_code=403, detail="Forbidden")
    if user.status != "Active":
        raise HTTPException(status_code=403, detail="Account Disabled")
    if user.exp_date:
        try:
            exp_ts = int(user.exp_date)
        except (ValueError, TypeError):
            exp_ts = None
        if exp_ts and time.time() > exp_ts:
            raise HTTPException(status_code=403, detail="Account Expired")
            
    # Track connection count
    register_stream_activity(username, stream_key, client_ip)
    
    # Enforce limit
    active_count = get_active_streams_count(username)
    if active_count > user.max_connections:
        raise HTTPException(status_code=403, detail="Max connections limit reached")
    
    return user


def get_public_base_url(request: Request) -> str:
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "http").split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or request.base_url.netloc or "localhost").split(",")[0].strip()
    if "ngrok" in host.lower():
        proto = "http"
    return f"{proto}://{host}".rstrip("/")

def get_server_info(request: Request) -> dict:
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "http").split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or request.base_url.hostname or "localhost").split(",")[0].strip()
    
    # If host contains a port (e.g. host:port), split it
    if ":" in host:
        host, port_str = host.split(":", 1)
    else:
        port_str = (request.headers.get("x-forwarded-port") or "").split(",")[0].strip()
        if not port_str:
            port_str = "443" if proto == "https" else (str(request.url.port) if request.url.port else "80")
            
    # Force HTTP and port 80 ONLY for ngrok to bypass Android TV ExoPlayer SSL/443 bugs
    if "ngrok" in host.lower():
        port_str = "80"
        proto = "http"
            
    return {
        "xui": True,
        "version": "1.5.13",
        "revision": None,
        "url": host,
        "port": str(port_str),
        "https_port": "443",
        "server_protocol": proto,
        "rtmp_port": "8880",
        "timestamp_now": int(time.time()),
        "time_now": time.strftime("%Y-%m-%d %H:%M:%S"),
        "timezone": "Europe/London"
    }


@router.get("/player_api.php")
@router.post("/player_api.php")
@router.get("//player_api.php")
@router.post("//player_api.php")
@router.get("///player_api.php")
@router.post("///player_api.php")
@db_retry()
async def player_api(
    request: Request,
    username: str = Query(None),
    password: str = Query(None),
    action: str = Query(None),
    category_id: str = Query(None), # Smarters often sends IDs as strings
    stream_id: str = Query(None),
    series_id: str = Query(None),
    vod_id: str = Query(None),
    db: Session = Depends(get_db)
):
    # Extract POST form parameters if query parameters are missing
    if request.method == "POST":
        try:
            form = await request.form()
            username = username or form.get("username")
            password = password or form.get("password")
            action = action or form.get("action")
            category_id = category_id or form.get("category_id")
            stream_id = stream_id or form.get("stream_id") or form.get("vod_id")
            series_id = series_id or form.get("series_id")
            vod_id = vod_id or form.get("vod_id")
        except Exception as form_err:
            print(f"DEBUG: Form data parsing failed: {form_err}")

    # Normalize stream_id from vod_id if missing
    if not stream_id and vod_id:
        stream_id = vod_id

    log_line = f"DEBUG: player_api called with method={request.method}, action={action}, username={username}, stream_id={stream_id}, series_id={series_id}, category_id={category_id}, vod_id={vod_id}"
    print(log_line)
    try:
        with open("player_requests.log", "a", encoding="utf-8") as f:
            f.write(log_line + "\n")
    except:
        pass
    try:

        # 1. Probing & Core Auth Logic
        # Smarters and other players "probe" the server with various requests.
        # Returning a fake "Active" account for any probe is standard "Xtream UI" fix.
        is_probing = not username or not password
        
        # Standard user info template
        user_info = {
            "username": username or "guest",
            "password": password or "",
            "message": "Welcome to IPTV Pro",
            "auth": 1,
            "status": "Active",
            # "exp_date": "1850990469",
            "exp_date": "2051222400",
            "is_trial": "0",
            "active_cons": "0",
            "created_at": "1712534400",
            "max_connections": "5",
            "allowed_output_formats": ["ts"]
        }

        # Standard server info template
        server_info = get_server_info(request)

        # Validation (Skip if probing)
        if not is_probing:
            user = _lookup_user(username, password, db)
            if not user or user.status != "Active":
                return JSONResponse(content={"user_info": {"auth": 0}})
            
            if user.exp_date:
                try:
                    if time.time() > int(user.exp_date):
                        return JSONResponse(content={"user_info": {"auth": 0, "message": "Account Expired"}})
                except:
                    pass

            user_info["username"] = user.username
            user_info["password"] = user.password
            user_info["status"] = user.status
            user_info["exp_date"] = user.exp_date or "2051222400"
            user_info["max_connections"] = str(user.max_connections)


        if not action:
            return JSONResponse(content={"user_info": user_info, "server_info": server_info})

        if action == "get_live_categories":
            cats = db.query(Category).filter(Category.type == "live").order_by(Category.order.asc(), Category.id.asc()).all()
            if not cats:
                return JSONResponse(content=[{"category_id": "0", "category_name": "All Channels", "parent_id": 0}])
            return JSONResponse(content=[{"category_id": str(c.id), "category_name": c.name, "parent_id": 0} for c in cats])

        if action == "get_vod_categories":
            cats = db.query(Category).filter(
                Category.type == "movie",
                (Category.source.is_(None)) | (~Category.source.in_(DISABLED_SOURCES))
            ).order_by(Category.order.asc(), Category.id.asc()).all()
            return JSONResponse(content=[{"category_id": str(c.id), "category_name": c.name, "parent_id": 0} for c in cats])

        if action == "get_vod_streams":
            # Optimization: Query only the specific columns needed to bypass full ORM instantiation overhead
            query = db.query(
                Movie.id,
                Movie.title,
                Movie.year,
                Movie.thumbnail,
                Movie.rating,
                Movie.added_at,
                Movie.category_id,
                Movie.container_extension,
                Movie.stream_url,
                Movie.source
            ).filter((Movie.source.is_(None)) | (~Movie.source.in_(DISABLED_SOURCES)))
            if category_id:
                try:
                    cat_id_int = int(category_id)
                    query = query.filter(Movie.category_id == cat_id_int)
                except: pass
            movies = query.all()
            
            # Pre-fetch custom sources requiring resolver
            from ..db.models import CustomSource
            custom_resolver_sources = {s.name for s in db.query(CustomSource).filter(CustomSource.requires_resolver == 1).all()}
            
            base_url = get_public_base_url(request)
            streams = []
            for i, m in enumerate(movies):
                added_ts = int(m.added_at.timestamp()) if m.added_at else 1712534400
                try:
                    rating_float = float(m.rating) if m.rating else 8.5
                except:
                    rating_float = 8.5
                
                poster_url = m.thumbnail
                if poster_url:
                    poster_url = f"{base_url}/proxy_icon?url={urllib.parse.quote(poster_url)}"
                
                # Dynamically determine correct container extension
                url = m.stream_url or ""
                _, resolved_ext = _determine_movie_ext(url, m.source, m.container_extension, custom_resolver_sources)
                    
                streams.append({
                    "num": i + 1,
                    "name": m.title,
                    "title": m.title,
                    "year": m.year or "",
                    "stream_type": "movie",
                    "stream_id": m.id,
                    "stream_icon": poster_url or "",
                    "rating": m.rating,
                    "rating_5based": round(rating_float / 2, 1),
                    "added": str(added_ts),
                    "category_id": str(m.category_id),
                    "container_extension": resolved_ext,
                    "custom_sid": "",
                    "direct_source": ""
                })
            return JSONResponse(content=streams)

        if action == "get_vod_info":
            try:
                sid = int(stream_id)
                movie = db.query(Movie).filter(Movie.id == sid).first()
                if not movie:
                    return JSONResponse(content={"info": [], "movie_data": {}})
                
                added_ts = int(movie.added_at.timestamp()) if movie.added_at else 1712534400
                try:
                    rating_float = float(movie.rating) if movie.rating else 8.5
                except:
                    rating_float = 8.5
                
                poster_url = movie.thumbnail
                if poster_url:
                    poster_url = f"{get_public_base_url(request)}/proxy_icon?url={urllib.parse.quote(poster_url)}"
                
                # Dynamically determine correct container extension
                url = movie.stream_url or ""
                from ..db.models import CustomSource
                custom_resolver_set = set()
                if movie.source:
                    custom_src = db.query(CustomSource).filter(CustomSource.name == movie.source).first()
                    if custom_src and custom_src.requires_resolver == 1:
                        custom_resolver_set.add(movie.source)
                _, resolved_ext = _determine_movie_ext(url, movie.source, movie.container_extension, custom_resolver_set)
                    
                return JSONResponse(content={
                    "info": {
                        "name": movie.title,
                        "o_name": movie.title,
                        "cover_big": poster_url or "",
                        "movie_image": poster_url or "",
                        "genre": movie.genre or "VOD",
                        "plot": movie.plot or "",
                        "description": movie.plot or "",
                        "cast": "N/A",
                        "actors": "N/A",
                        "director": "N/A",
                        "releasedate": movie.year or "",
                        "rating": movie.rating or "8.5",
                        "rating_5based": round(rating_float / 2, 1),
                        "episode_run_time": "0",
                        "youtube_trailer": "",
                        "age": "",
                        "mpaa_rating": "",
                        "rating_count_kinopoisk": 0,
                        "country": "",
                        "backdrop_path": [poster_url or ""],
                        "duration_secs": 0,
                        "duration": "00:00:00",
                        "subtitles": [
                            {
                                "language": "Arabic",
                                "url": f"{get_public_base_url(request)}/movie/{username}/{password}/subtitles/{movie.id}.srt"
                            }
                        ] if movie.subtitle_url else []
                    },
                    "movie_data": {
                        "stream_id": movie.id,
                        "name": movie.title,
                        "title": movie.title,
                        "year": movie.year or "",
                        "added": str(added_ts),
                        "category_id": str(movie.category_id),
                        "category_ids": [movie.category_id],
                        "container_extension": resolved_ext,
                        "custom_sid": "",
                        "direct_source": ""
                    }
                })
            except:
                return JSONResponse(content={"info": [], "movie_data": {}})

        if action == "get_series_categories":
            cats = db.query(Category).filter(
                Category.type == "series",
                (Category.source.is_(None)) | (~Category.source.in_(DISABLED_SOURCES))
            ).order_by(Category.order.asc(), Category.id.asc()).all()
            return JSONResponse(content=[{"category_id": str(c.id), "category_name": c.name, "parent_id": 0} for c in cats])

        if action == "get_series":
            # Optimization: Query only the specific columns needed to bypass full ORM instantiation overhead
            query = db.query(
                Series.id,
                Series.title,
                Series.cover,
                Series.plot,
                Series.rating,
                Series.category_id,
                Series.releaseDate,
                Series.last_modified
            ).filter((Series.source.is_(None)) | (~Series.source.in_(DISABLED_SOURCES)))
            if category_id:
                try:
                    cat_id_int = int(category_id)
                    query = query.filter(Series.category_id == cat_id_int)
                except: pass
            all_series = query.all()
            
            base_url = get_public_base_url(request)
            streams = []
            for i, s in enumerate(all_series):
                cover_url = s.cover
                if cover_url:
                    cover_url = f"{base_url}/proxy_icon?url={urllib.parse.quote(cover_url)}"
                
                streams.append({
                    "num": i + 1,
                    "name": s.title,
                    "series_id": s.id,
                    "cover": cover_url or "",
                    "plot": s.plot or "",
                    "cast": "",
                    "audience_average": s.rating or "8.0",
                    "rating": s.rating or "8.0",
                    "category_id": str(s.category_id),
                    "releaseDate": s.releaseDate or "",
                    "last_modified": str(s.last_modified or int(time.time()))
                })
            return JSONResponse(content=streams)

        if action == "get_series_info":
            try:
                sid = int(series_id or stream_id)
                series = db.query(Series).filter(Series.id == sid).first()
                if not series:
                    return JSONResponse(content={"seasons": [], "episodes": {}, "info": {}})
                
                episodes = db.query(Episode).filter(Episode.series_id == sid).order_by(Episode.season_number, Episode.episode_number).all()
                
                seasons_map = {}
                episodes_by_season = {}
                
                for ep in episodes:
                    s_num = ep.season_number
                    if s_num not in seasons_map:
                        seasons_map[s_num] = {
                            "air_date": series.releaseDate or "",
                            "episode_count": 0,
                            "name": f"Season {s_num}",
                            "season_number": s_num,
                            "id": s_num
                        }
                        episodes_by_season[str(s_num)] = []
                    
                    seasons_map[s_num]["episode_count"] += 1
                    
                    ep_poster = ep.thumbnail or series.cover
                    if ep_poster:
                        ep_poster = f"{get_public_base_url(request)}/proxy_icon?url={urllib.parse.quote(ep_poster)}"
                    
                    episodes_by_season[str(s_num)].append({
                        "id": str(ep.id),
                        "episode_num": ep.episode_number,
                        "title": ep.title,
                        "container_extension": ep.container_extension or "mp4",
                        "info": {
                            "movie_image": ep_poster or "",
                            "plot": ep.plot or "",
                            "rating": ep.rating or "8.0",
                            "duration": ep.duration or "0",
                            "releasedate": series.releaseDate or ""
                        },
                        "custom_sid": "",
                        "direct_source": "",
                        "added": str(int(time.time())),
                        "season": int(s_num)
                    })
                
                base_url = get_public_base_url(request)
                cover_url = series.cover
                if cover_url:
                    cover_url = f"{base_url}/proxy_icon?url={urllib.parse.quote(cover_url)}"
                
                return JSONResponse(content={
                    "seasons": list(seasons_map.values()),
                    "episodes": episodes_by_season,
                    "info": {
                        "name": series.title,
                        "title": series.title,
                        "cover": cover_url or "",
                        "plot": series.plot or "",
                        "description": series.plot or "",
                        "cast": "N/A",
                        "actors": "N/A",
                        "director": "N/A",
                        "genre": series.genre or "Series",
                        "releaseDate": series.releaseDate or "",
                        "rating": series.rating or "8.0",
                        "youtube_trailer": "",
                        "backdrop_path": [cover_url or ""]
                    }
                })
            except Exception as e:
                print(f"Error in get_series_info: {e}")
                return JSONResponse(content={"seasons": [], "episodes": {}, "info": {}})

        if action in ["get_live_streams"]:
            query = db.query(Channel)
            if category_id:
                try:
                    cat_id_int = int(category_id)
                    if cat_id_int > 0:
                        query = query.filter(Channel.category_id == cat_id_int)
                except: pass
            channels = query.order_by(Channel.id.asc()).all()
            
            base_url = get_public_base_url(request)
            streams = []
            for i, ch in enumerate(channels):
                logo_url = ch.logo
                if logo_url:
                    logo_url = f"{base_url}/proxy_icon?url={urllib.parse.quote(logo_url)}"
                streams.append({
                    "num": i + 1,
                    "name": ch.name,
                    "stream_type": "live",
                    "stream_id": ch.id,
                    "stream_icon": logo_url or "",
                    "epg_channel_id": "",
                    "added": str(int(ch.added_at.timestamp())) if ch.added_at else "1712534400",
                    "category_id": str(ch.category_id),
                    "custom_sid": "",
                    "tv_archive": 0,
                    "direct_source": "",
                    "tv_archive_duration": 0
                })
            return JSONResponse(content=streams)

    except Exception as e:
        print(f"CRITICAL: player_api error: {e}")
        return JSONResponse(status_code=500, content={"error": "Internal Server Error"})

    return JSONResponse(content={"user_info": user_info, "server_info": server_info})



@router.get("/get.php")
@router.post("/get.php")
@router.get("//get.php")
@router.post("//get.php")
@router.get("///get.php")
@router.post("///get.php")
@db_retry()
async def get_m3u(request: Request, username: str = Query(None), password: str = Query(None), db: Session = Depends(get_db)):
    from fastapi.responses import PlainTextResponse
    # Authenticate user
    user = db.query(User).filter(User.username == username, User.password == password).first()
    if not user or user.status != "Active":
        return PlainTextResponse("Forbidden", status_code=403)
    if user.exp_date:
        try:
            if time.time() > int(user.exp_date):
                return PlainTextResponse("Account Expired", status_code=403)
        except:
            pass

    # Legacy M3U support
    lines = ["#EXTM3U"]
    movies = db.query(Movie).filter((Movie.source.is_(None)) | (~Movie.source.in_(DISABLED_SOURCES))).all()
    base_url = get_public_base_url(request)
    for m in movies:
        cat = db.query(Category).filter(Category.id == m.category_id).first()
        cat_name = cat.name if cat else "Uncategorized"
        thumb_url = m.thumbnail
        if thumb_url:
            thumb_url = f"{base_url}/proxy_icon?url={urllib.parse.quote(thumb_url)}"
        
        sub_attr = ""
        if m.subtitle_url:
            sub_url = f"{base_url}/movie/{username}/{password}/subtitles/{m.id}.srt"
            sub_attr = f' sub-src="{sub_url}" sub-url="{sub_url}" sub-langs="ara"'
            
        lines.append(f'#EXTINF:-1 tvg-logo="{thumb_url or ""}" group-title="{cat_name}"{sub_attr},{m.title}')
        lines.append(f"{base_url}/movie/{username}/{password}/{m.id}.m3u8")
    
    return PlainTextResponse("\n".join(lines))

def _convert_vtt_to_srt(vtt_content: str) -> str:
    from app.services.subtitles import convert_subtitle
    return convert_subtitle(vtt_content, "srt")

@router.get("/movie/{username}/{password}/subtitles/{movie_id}.{ext}")
@router.get("//movie/{username}/{password}/subtitles/{movie_id}.{ext}")
@router.get("///movie/{username}/{password}/subtitles/{movie_id}.{ext}")
@db_retry()
async def get_movie_subtitle(
    username: str,
    password: str,
    movie_id: int,
    request: Request,
    ext: str = "vtt",
    db: Session = Depends(get_db)
):
    import os
    user = db.query(User).filter(User.username == username, User.password == password).first()
    if not user or user.status != "Active":
        raise HTTPException(status_code=403, detail="Forbidden")
        
    movie = db.query(Movie).filter(Movie.id == movie_id).first()
    if not movie or not movie.subtitle_url:
        raise HTTPException(status_code=404, detail="Subtitle not found")

    requested_ext = ext.lower()
    if requested_ext == "m3u8":
        base_url = get_public_base_url(request)
        subtitle_manifest = (
            "#EXTM3U\n"
            "#EXT-X-TARGETDURATION:36000\n"
            "#EXT-X-VERSION:3\n"
            "#EXT-X-MEDIA-SEQUENCE:0\n"
            "#EXTINF:36000.0,\n"
            f"{base_url}/movie/{username}/{password}/subtitles/{movie_id}.vtt\n"
            "#EXT-X-ENDLIST\n"
        )
        return Response(content=subtitle_manifest, media_type="application/vnd.apple.mpegurl")
        
    content = ""
    
    if movie.subtitle_url.startswith("http"):
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(movie.subtitle_url)
                if resp.status_code == 200:
                    content = resp.text
        except Exception as e:
            print(f"Error fetching external subtitle: {e}")
    else:
        local_path = os.path.join("app", movie.subtitle_url.lstrip("/"))
        if os.path.exists(local_path):
            with open(local_path, "r", encoding="utf-8") as f:
                content = f.read()
                    
    if not content:
        raise HTTPException(status_code=404, detail="Subtitle file not found or empty")
        
    from app.services.subtitles import convert_subtitle
    try:
        converted_content = convert_subtitle(content, target_format=requested_ext)
    except Exception as e:
        print(f"Error converting subtitle for movie {movie_id}: {e}")
        converted_content = content
        
    media_type = "application/x-subrip" if requested_ext == "srt" else "text/vtt"
    
    headers = {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, OPTIONS",
        "Access-Control-Allow-Headers": "*",
        "Content-Disposition": f"inline; filename=\"subtitle_{movie_id}.{requested_ext}\""
    }
    return Response(content=converted_content, media_type=media_type, headers=headers)

@router.get("/movie/{username}/{password}/{movie_id}.{ext}")
@router.get("/movie/{username}/{password}/{movie_id}")
@router.get("//movie/{username}/{password}/{movie_id}.{ext}")
@router.get("//movie/{username}/{password}/{movie_id}")
@router.get("///movie/{username}/{password}/{movie_id}.{ext}")
@router.get("///movie/{username}/{password}/{movie_id}")
@db_retry()
async def stream_movie(
    username: str, 
    password: str, 
    movie_id: str, 
    request: Request, 
    ext: str = "mp4", 
    db: Session = Depends(get_db)
):
    # Parse extension directly from movie_id if present
    if isinstance(movie_id, str):
        movie_id = movie_id.rstrip('.')
        if "." in movie_id:
            parts = movie_id.split(".")
            movie_id = parts[0]
            ext = parts[-1]
            
    print(f"DEBUG: stream_movie requested: {movie_id} with ext {ext}")
    
    client_ip = request.client.host if request.client else "unknown"
    stream_key = f"movie_{movie_id}"
    try:
        user = authenticate_and_check_limit(username, password, stream_key, client_ip, db)
    except HTTPException as e:
        return JSONResponse(status_code=e.status_code, content={"error": e.detail})
    
    try:
        movie_id_int = int(movie_id)
    except ValueError:
        return JSONResponse(status_code=400, content={"error": "Invalid movie ID format"})

    movie = db.query(Movie).filter(Movie.id == movie_id_int).first()

    if not movie:
        return JSONResponse(status_code=404, content={"error": "Movie not found"})

    # HLS Subtitle Injection
    if movie.subtitle_url and ext == "m3u8" and request.query_params.get("video_only") != "1":
        base_url = get_public_base_url(request)
        sub_url = f"{base_url}/movie/{username}/{password}/subtitles/{movie_id}.m3u8"
        video_url = f"{base_url}/movie/{username}/{password}/{movie_id}.m3u8?video_only=1"
        
        master_playlist = (
            "#EXTM3U\n"
            "#EXT-X-VERSION:3\n"
            f'#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="Arabic",DEFAULT=NO,AUTOSELECT=NO,FORCED=NO,LANGUAGE="ara",URI="{sub_url}"\n'
            f'#EXT-X-STREAM-INF:BANDWIDTH=2000000,SUBTITLES="subs"\n'
            f"{video_url}\n"
        )
        print(f"DEBUG: Returning custom HLS master playlist with subtitle for movie {movie_id}")
        return Response(content=master_playlist, media_type="application/vnd.apple.mpegurl")

    # 1. Resolve true URL with automatic bypass-cache retry on failure
    url = movie.stream_url
    resolved_url = None
    cookies = {}
    iframe_referer = None
    
    use_resolver = any(x in url.lower() for x in RESOLVER_URL_KEYWORDS)
    if not use_resolver:
        # If the URL is not a direct media file, we must use the resolver
        is_direct_media = any(url.lower().endswith(ext_chk) or f"{ext_chk}?" in url.lower() for ext_chk in [".mp4", ".m3u8", ".ts", ".mkv"])
        if not is_direct_media:
            use_resolver = True
            
    if not use_resolver and movie.source:
        if movie.source in ["cimanow", "egydead", "fasselhd", "tuktukarab", "cimacitybest"]:
            use_resolver = True
        else:
            from ..db.models import CustomSource
            custom_src = db.query(CustomSource).filter(CustomSource.name == movie.source).first()
            if custom_src and custom_src.requires_resolver == 1:
                use_resolver = True
            
    max_attempts = 2
    for attempt in range(max_attempts):
        if await request.is_disconnected():
            print("DEBUG: Client disconnected, aborting movie stream request.")
            return Response(status_code=499)
            
        resolved_url = url
        cookies = {}
        iframe_referer = None
        
        if use_resolver:
            import asyncio
            bypass_cache = (attempt > 0)
            if not bypass_cache:
                task_key = url
                if task_key not in RESOLVING_TASKS or RESOLVING_TASKS[task_key].done():
                    async def resolve_task_fn():
                        res, cook, ref = await asyncio.to_thread(
                            resolver_service.resolve_stream, url, bypass_cache=False
                        )
                        return res, cook, ref
                    RESOLVING_TASKS[task_key] = asyncio.create_task(resolve_task_fn())
                try:
                    resolved_url, cookies, iframe_referer = await RESOLVING_TASKS[task_key]
                except Exception as task_err:
                    print(f"DEBUG: Shared movie resolution task error: {task_err}")
                    resolved_url, cookies, iframe_referer = await asyncio.to_thread(
                        resolver_service.resolve_stream, url, bypass_cache=False
                    )
            else:
                resolved_url, cookies, iframe_referer = await asyncio.to_thread(
                    resolver_service.resolve_stream, url, bypass_cache=True
                )
            
        if not resolved_url:
            if attempt < max_attempts - 1:
                print(f"DEBUG: Resolver failed to find URL. Retrying with cache bypass...")
                resolver_service.invalidate_cache(url)
                continue
            # Automatic cross-source fallback if primary source failed
            for alt_movie in _find_fallback_movies(db, movie):
                if not alt_movie.stream_url:
                    continue
                print(f"DEBUG: Attempting cross-source fallback movie id={alt_movie.id} ({alt_movie.source}): {alt_movie.stream_url}")
                alt_res, alt_ck, alt_ref = await asyncio.to_thread(
                    resolver_service.resolve_stream, alt_movie.stream_url, bypass_cache=False
                )
                if alt_res:
                    resolved_url, cookies, iframe_referer = alt_res, alt_ck, alt_ref
                    url = alt_movie.stream_url
                    print(f"DEBUG: Cross-source fallback succeeded via movie id={alt_movie.id} ({alt_movie.source})")
                    break
            if not resolved_url:
                return JSONResponse(status_code=404, content={"error": "Could not resolve stream"})

        is_m3u8 = any(x in resolved_url.lower() for x in [".m3u8", "manifest", "playlist", "master.txt", "index.txt", "/hls"])
        
        if is_m3u8 and ext != "m3u8":
            from fastapi.responses import RedirectResponse
            path = request.url.path
            if f".{ext}" in path:
                redirect_path = path.replace(f".{ext}", ".m3u8")
            else:
                redirect_path = f"{path.rstrip('/')}.m3u8"
            print(f"DEBUG: Redirecting client to HLS stream path: {redirect_path}")
            return RedirectResponse(url=redirect_path)

        if not is_m3u8 and ext == "m3u8":
            from fastapi.responses import RedirectResponse
            path = request.url.path
            redirect_path = path.replace(".m3u8", ".mp4") if ".m3u8" in path else f"{path.rstrip('/')}.mp4"
            print(f"DEBUG: Redirecting client from .m3u8 to direct MP4 stream path: {redirect_path}")
            return RedirectResponse(url=redirect_path)
            
        if not is_m3u8:
            import httpx
            from fastapi.responses import RedirectResponse
            
            # # Smart Redirection Check
            # can_redirect = False
            # avoid_redirect_domains = ["arabseed", "asd.ink", "cimanow", "egydead", "fasselhd", "fasel-hd", "faselhd", "tuktukarab", "freex2line", "loadon", "fvideo"]
            # is_protected_domain = any(domain in resolved_url.lower() for domain in avoid_redirect_domains)
            
            # if not use_resolver and not is_protected_domain:
            #     try:
            #         async with httpx.AsyncClient(verify=False, follow_redirects=False) as bare_client:
            #             head_resp = await bare_client.head(resolved_url, timeout=4)
            #             if head_resp.status_code in (200, 206):
            #                 ctype = head_resp.headers.get("content-type", "").lower()
            #                 if "text/html" not in ctype:
            #                     can_redirect = True
                                
            #             if can_redirect:
            #                 print(f"DEBUG: Smart Redirection triggered for {resolved_url} (Status: {head_resp.status_code})")
            #     except Exception as e:
            #         print(f"DEBUG: Smart Redirection check failed: {e}")
                
            # if can_redirect:
            #     return RedirectResponse(url=resolved_url)

            # Fallback Proxy with Range Request support
            print(f"DEBUG: Streaming direct file via range-supporting proxy: {resolved_url}")
            headers = streaming_service._get_headers_for_url(resolved_url, origin_referer=iframe_referer or url)
            client_range = request.headers.get("range")
            if client_range:
                headers["Range"] = client_range
            cookies_dict = cookies or {}
            
            client = httpx.AsyncClient(verify=False, follow_redirects=True, timeout=60)
            try:
                resp = await client.send(
                    client.build_request("GET", resolved_url, headers=headers, cookies=cookies_dict),
                    stream=True
                )
            except Exception as e:
                await client.aclose()
                print(f"DEBUG: Failed to connect to proxy stream: {e}")
                if attempt < max_attempts - 1:
                    resolver_service.invalidate_cache(url)
                    continue
                return JSONResponse(status_code=500, content={"error": f"Failed to connect to stream: {e}"})
                
            if resp.status_code not in (200, 206):
                await resp.aclose()
                await client.aclose()
                print(f"DEBUG: Stream returned status {resp.status_code}. Retrying or failing...")
                if attempt < max_attempts - 1:
                    resolver_service.invalidate_cache(url)
                    continue
                return JSONResponse(status_code=resp.status_code, content={"error": f"Stream returned status {resp.status_code}"})
                
            # Copy essential headers to forward to client
            resp_headers = {}
            for h in ["content-range", "accept-ranges", "content-length", "content-type"]:
                if h in resp.headers:
                    resp_headers[h] = resp.headers[h]
            if "accept-ranges" not in resp_headers:
                resp_headers["Accept-Ranges"] = "bytes"
                
            async def custom_stream_generator():
                import time
                last_update = 0.0
                try:
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        now = time.time()
                        if now - last_update > 15:
                            db_session = SessionLocal()
                            try:
                                user = db_session.query(User).filter(User.username == username, User.password == password).first()
                                if not user or user.status != "Active":
                                    print(f"DEBUG: User status changed to disabled. Aborting stream.")
                                    break
                                if user.exp_date and now > int(user.exp_date):
                                    print(f"DEBUG: User account expired during stream. Aborting stream.")
                                    break
                                register_stream_activity(username, stream_key, client_ip)
                            except Exception as db_err:
                                print(f"DEBUG: DB error during stream check: {db_err}")
                                register_stream_activity(username, stream_key, client_ip)
                            finally:
                                db_session.close()
                            last_update = now
                        yield chunk
                finally:
                    await resp.aclose()
                    await client.aclose()
                    
            media_type = resp_headers.get("content-type", "video/mp4")
            return StreamingResponse(
                custom_stream_generator(),
                status_code=resp.status_code,
                headers=resp_headers,
                media_type=media_type
            )

        else:
            # 3. Stream Native M3U8 Proxy
            try:
                m3u8_content = await streaming_service.get_proxied_playlist(
                    resolved_url, 
                    get_public_base_url(request),
                    username,
                    password,
                    cookies=cookies,
                    origin_referer=iframe_referer or url # Use iframe referer if found, else watch page
                )
                
                # Check for errors in generated playlist
                if "Manifest Fetch Failed" in m3u8_content or "EXT-X-ERROR" in m3u8_content:
                    print(f"DEBUG: M3U8 proxy fetch failed. Retrying with cache bypass...")
                    if attempt < max_attempts - 1:
                        resolver_service.invalidate_cache(url)
                        continue
                
                # Remove playlist request from ACTIVE_STREAMS to prevent double-counting when proxy_ts starts
                user_streams = ACTIVE_STREAMS.get(username, {})
                user_streams.pop(stream_key, None)
                
                return Response(content=m3u8_content, media_type="application/vnd.apple.mpegurl")
            except Exception as e:
                print(f"Error handling playlist: {e}")
                if attempt < max_attempts - 1:
                    resolver_service.invalidate_cache(url)
                    continue
                return JSONResponse(status_code=500, content={"error": "Playlist generation failed"})

@router.get("/proxy_ts/{username}/{password}")
@router.get("/proxy_ts/{username}/{password}/{segment_name}")
@router.get("//proxy_ts/{username}/{password}")
@router.get("//proxy_ts/{username}/{password}/{segment_name}")
@router.get("///proxy_ts/{username}/{password}")
@router.get("///proxy_ts/{username}/{password}/{segment_name}")
@db_retry()
async def proxy_ts(
    username: str, 
    password: str, 
    url: str, 
    request: Request,
    segment_name: str = None,
    referer: str = None, 
    db: Session = Depends(get_db)
):
    # Authenticate user
    user = db.query(User).filter(User.username == username, User.password == password).first()
    if not user or user.status != "Active":
        raise HTTPException(status_code=403, detail="Forbidden")
    if user.exp_date:
        try:
            exp_ts = int(user.exp_date)
        except (ValueError, TypeError):
            exp_ts = None
        if exp_ts and time.time() > exp_ts:
            raise HTTPException(status_code=403, detail="Account Expired")
            
    # Track stream activity using referer (identifies the embed session) or base path
    if referer:
        stream_key = f"proxy_{hashlib.md5(referer.encode('utf-8')).hexdigest()}"
    else:
        parsed_url = urllib.parse.urlparse(url)
        base_path = parsed_url.path.rsplit('/', 1)[0] if '/' in parsed_url.path else parsed_url.path
        stream_key = f"proxy_{hashlib.md5(base_path.encode('utf-8')).hexdigest()}"
        
    client_ip = request.client.host if request.client else "unknown"
    register_stream_activity(username, stream_key, client_ip)
    
    # Enforce connections limit
    if get_active_streams_count(username) > user.max_connections:
        raise HTTPException(status_code=403, detail="Max connection limit reached")
        
    return await streaming_service.proxy_segment(url, referer=referer)


def _find_fallback_poster(db: Session, broken_url: str) -> str | None:
    import re
    try:
        fname = urllib.parse.unquote(broken_url).rsplit("/", 1)[-1]
        fname = re.sub(r"-\d+\.(?:jpg|jpeg|png|webp)$", "", fname, flags=re.IGNORECASE)
        for w in ("مشاهدة", "فيلم", "مترجم", "مدبلج", "اون-لاين", "اونلاين"):
            fname = fname.replace(w, " ")
        yr = re.search(r"\b((?:19|20)\d{2})\b", fname)
        year = yr.group(1) if yr else None
        if year:
            fname = fname.replace(year, " ")
        toks = [t for t in re.split(r"[\s\-_]+", fname) if len(t) >= 3][:3]
        if not toks:
            return None
        q = db.query(Movie.thumbnail).filter(
            Movie.thumbnail.isnot(None),
            Movie.thumbnail != "",
            ~Movie.thumbnail.like("%tukhd.cam%"),
            ~Movie.thumbnail.like("%cimanow%"),
            ~Movie.thumbnail.like("%faselhdcdn%"),
        )
        for t in toks:
            q = q.filter(Movie.title.ilike(f"%{t}%"))
        if year:
            q = q.filter((Movie.year == year) | (Movie.title.ilike(f"%{year}%")))
        rows = q.limit(10).all()
        for (thumb,) in rows:
            if "image.tmdb.org" in thumb:
                return thumb
        return rows[0][0] if rows else None
    except Exception:
        return None


@router.api_route("/proxy_icon", methods=["GET", "HEAD"])
@router.api_route("//proxy_icon", methods=["GET", "HEAD"])
@router.api_route("///proxy_icon", methods=["GET", "HEAD"])
async def proxy_icon(url: str, request: Request, db: Session = Depends(get_db)):
    if url.startswith("//"):
        url = "https:" + url
    elif url.startswith("storage/"):
        url = "https://egydead.ca/" + url
    elif url.startswith("/"):
        url = "https://egydead.ca" + url
    url = resolver_service._normalize_provider_url(url)

    if request.method == "HEAD":
        return Response(
            content=b"",
            media_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    # Known dead poster host: resolve fallback poster from DB immediately
    if "tukhd.cam" in url.lower():
        fb = _find_fallback_poster(db, url)
        if fb:
            url = resolver_service._normalize_provider_url(fb)

    if "image.tmdb.org/t/p/original/" in url:
        url = url.replace("image.tmdb.org/t/p/original/", "image.tmdb.org/t/p/w500/")

    parsed = urllib.parse.urlparse(url)
    referer = f"{parsed.scheme}://{parsed.netloc}/" if parsed.netloc else "https://egydead.ca/"

    headers = {
        "User-Agent": settings.USER_AGENT,
        "Referer": referer,
    }
    async with httpx.AsyncClient(verify=False, follow_redirects=True) as client:
        try:
            resp = await client.get(url, headers=headers, timeout=10)
            if resp.status_code != 200 or "image" not in resp.headers.get("Content-Type", "").lower():
                # Retry without Referer for hosts (e.g. shhed4u.net) that 403 when Referer is present
                resp = await client.get(url, headers={"User-Agent": settings.USER_AGENT}, timeout=10)
            if resp.status_code != 200 or "image" not in resp.headers.get("Content-Type", "").lower():
                fb = _find_fallback_poster(db, url)
                if fb and fb != url:
                    fb_url = resolver_service._normalize_provider_url(fb)
                    if "image.tmdb.org/t/p/original/" in fb_url:
                        fb_url = fb_url.replace("image.tmdb.org/t/p/original/", "image.tmdb.org/t/p/w500/")
                    resp = await client.get(fb_url, headers={"User-Agent": settings.USER_AGENT}, timeout=10)
                    url = fb_url
            ctype = resp.headers.get("Content-Type", "image/jpeg").lower()
            if resp.status_code == 200 and "image" in ctype:
                img_bytes = resp.content
                # Convert WebP/AVIF to JPEG for universal IPTV player compatibility
                if "webp" in ctype or "avif" in ctype or url.lower().split("?")[0].endswith(".webp"):
                    try:
                        import io
                        from PIL import Image
                        im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
                        buf = io.BytesIO()
                        im.save(buf, format="JPEG", quality=85)
                        img_bytes = buf.getvalue()
                        ctype = "image/jpeg"
                    except Exception:
                        pass
                return Response(
                    content=img_bytes,
                    media_type=ctype,
                    headers={"Cache-Control": "public, max-age=86400"},
                )
            return Response(status_code=404, content=b"")
        except Exception:
            return Response(status_code=404, content=b"")


@router.get("/play/b2c/v1/auth")
@router.post("/play/b2c/v1/auth")
@router.get("/play/b2c/v1/auth/{username}/{password}")
@router.post("/play/b2c/v1/auth/{username}/{password}")
@router.get("//play/b2c/v1/auth")
@router.post("//play/b2c/v1/auth")
@router.get("//play/b2c/v1/auth/{username}/{password}")
@router.post("//play/b2c/v1/auth/{username}/{password}")
@router.get("///play/b2c/v1/auth")
@router.post("///play/b2c/v1/auth")
@router.get("///play/b2c/v1/auth/{username}/{password}")
@router.post("///play/b2c/v1/auth/{username}/{password}")
@db_retry()
async def b2c_auth(
    request: Request,
    username: str = None,
    password: str = None,
    db: Session = Depends(get_db)
):
    # Log incoming request details for debugging
    print(f"DEBUG: B2C Auth Request: {request.method} {request.url}")
    print(f"DEBUG: B2C Auth Headers: {dict(request.headers)}")
    print(f"DEBUG: B2C Auth Query Params: {dict(request.query_params)}")

    # Extract credentials from path variables if present
    path_params = request.path_params
    u = path_params.get("username") or username
    p = path_params.get("password") or password

    # Fallback to query parameters
    u = u or request.query_params.get("username")
    p = p or request.query_params.get("password")

    # Fallback to POST form parameters
    if request.method == "POST":
        try:
            form = await request.form()
            u = u or form.get("username")
            p = p or form.get("password")
        except Exception:
            pass

    # Fallback to Basic Auth Header
    auth_header = request.headers.get("authorization")
    is_basic_auth = False
    if auth_header and auth_header.lower().startswith("basic "):
        is_basic_auth = True
        try:
            import base64
            encoded = auth_header.split(" ", 1)[1]
            decoded = base64.b64decode(encoded).decode("utf-8")
            parts = decoded.split(":", 1)
            if len(parts) == 2:
                u = u or parts[0]
                p = p or parts[1]
                print(f"DEBUG: Parsed Basic Auth credentials - username: {u}")
        except Exception as e:
            print(f"DEBUG: Failed to parse Basic Auth header: {e}")

    # Probe/Empty credentials fallback: return the first active user from DB so player can play streams
    if not u or not p:
        print("DEBUG: B2C Auth - No credentials provided, falling back to first active user in DB")
        first_active = db.query(User).filter(User.status == "Active").first()
        if first_active:
            u = first_active.username
            p = first_active.password
        else:
            u = "admin"
            p = "admin"

    # Authenticate credentials
    user = db.query(User).filter(User.username == u, User.password == p).first()
    if user and user.status == "Active":
        expired = False
        if user.exp_date:
            try:
                if time.time() > int(user.exp_date):
                    expired = True
            except:
                pass
        if not expired:
            user_info = {
                "username": user.username,
                "password": user.password,
                "message": "Welcome to IPTV Pro",
                "auth": 1,
                "status": user.status,
                "exp_date": user.exp_date or "3850996969",
                "is_trial": "0",
                "active_cons": "0",
                "created_at": "1712534400",
                "max_connections": str(user.max_connections),
                "allowed_output_formats": ["ts"]
            }
            server_info = get_server_info(request)
            return JSONResponse(content={"user_info": user_info, "server_info": server_info})

    # Authentication failed
    print(f"DEBUG: Authentication failed for username: {u}")
    if is_basic_auth:
        return Response(
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="IPTV"'},
            content="Unauthorized"
        )
    else:
        server_info = get_server_info(request)
        return JSONResponse(content={"user_info": {"auth": 0}, "server_info": server_info})


@router.get("/play/b2c/v1/categories/vod")
@router.get("//play/b2c/v1/categories/vod")
@router.get("///play/b2c/v1/categories/vod")
@db_retry()
async def b2c_vod_categories(db: Session = Depends(get_db)):
    categories = db.query(Category).filter(
        (Category.source.is_(None)) | (~Category.source.in_(DISABLED_SOURCES))
    ).all()
    result = []
    for c in categories:
        result.append({
            "category_id": str(c.id),
            "category_name": c.name,
            "parent_id": 0
        })
    return JSONResponse(content=result)


@router.get("/play/b2c/v1/content/vod")
@router.get("//play/b2c/v1/content/vod")
@router.get("///play/b2c/v1/content/vod")
@db_retry()
async def b2c_vod_content(request: Request, category_id: str = Query(None), db: Session = Depends(get_db)):
    query = db.query(Movie).filter((Movie.source.is_(None)) | (~Movie.source.in_(DISABLED_SOURCES)))
    if category_id:
        try:
            cat_id = int(category_id)
            query = query.filter(Movie.category_id == cat_id)
        except ValueError:
            pass
    
    movies = query.all()
    result = []
    base_url = get_public_base_url(request)
    for idx, m in enumerate(movies, 1):
        added_ts = int(m.added_at.timestamp()) if m.added_at else 1712534400
        try:
            rating_float = float(m.rating) if m.rating else 8.5
        except:
            rating_float = 8.5
            
        poster_url = m.thumbnail
        if poster_url:
            poster_url = f"{base_url}/proxy_icon?url={urllib.parse.quote(poster_url)}"
            
        result.append({
            "num": idx,
            "name": m.title,
            "title": m.title,
            "year": m.year or "",
            "stream_type": "movie",
            "stream_id": m.id,
            "stream_icon": poster_url or "",
            "rating": m.rating,
            "rating_5based": round(rating_float / 2, 1),
            "added": str(added_ts),
            "category_id": str(m.category_id),
            "container_extension": m.container_extension or "mp4",
            "custom_sid": "",
            "direct_source": ""
        })
    return JSONResponse(content=result)


@router.get("/play/b2c/v1/categories/live")
@router.get("//play/b2c/v1/categories/live")
@router.get("///play/b2c/v1/categories/live")
@db_retry()
async def b2c_live_categories(db: Session = Depends(get_db)):
    cats = db.query(Category).filter(Category.type == "live").order_by(Category.order.asc(), Category.id.asc()).all()
    if not cats:
        return JSONResponse(content=[{"category_id": "0", "category_name": "All Channels", "parent_id": 0}])
    return JSONResponse(content=[{"category_id": str(c.id), "category_name": c.name, "parent_id": 0} for c in cats])


@router.get("/play/b2c/v1/content/live")
@router.get("//play/b2c/v1/content/live")
@router.get("///play/b2c/v1/content/live")
@db_retry()
async def b2c_live_content(request: Request, category_id: str = Query(None), db: Session = Depends(get_db)):
    query = db.query(Channel)
    if category_id:
        try:
            cat_id_int = int(category_id)
            if cat_id_int > 0:
                query = query.filter(Channel.category_id == cat_id_int)
        except: pass
    channels = query.order_by(Channel.id.asc()).all()
    
    base_url = get_public_base_url(request)
    streams = []
    for i, ch in enumerate(channels):
        logo_url = ch.logo
        if logo_url:
            logo_url = f"{base_url}/proxy_icon?url={urllib.parse.quote(logo_url)}"
        streams.append({
            "num": i + 1,
            "name": ch.name,
            "stream_type": "live",
            "stream_id": ch.id,
            "stream_icon": logo_url or "",
            "epg_channel_id": "",
            "added": str(int(ch.added_at.timestamp())) if ch.added_at else "1712534400",
            "category_id": str(ch.category_id),
            "custom_sid": "",
            "tv_archive": 0,
            "direct_source": "",
            "tv_archive_duration": 0
        })
    return JSONResponse(content=streams)


@router.get("/series/{username}/{password}/{episode_id}.{ext}")
@router.get("/series/{username}/{password}/{episode_id}")
@router.get("//series/{username}/{password}/{episode_id}.{ext}")
@router.get("//series/{username}/{password}/{episode_id}")
@router.get("///series/{username}/{password}/{episode_id}.{ext}")
@router.get("///series/{username}/{password}/{episode_id}")
@db_retry()
async def stream_series(
    username: str, 
    password: str, 
    episode_id: str, 
    request: Request, 
    ext: str = "mp4", 
    db: Session = Depends(get_db)
):
    # Parse extension directly from episode_id if present
    if isinstance(episode_id, str):
        episode_id = episode_id.rstrip('.')
        if "." in episode_id:
            parts = episode_id.split(".")
            episode_id = parts[0]
            ext = parts[-1]
            
    print(f"DEBUG: stream_series requested: {episode_id} with ext {ext}")
    
    client_ip = request.client.host if request.client else "unknown"
    stream_key = f"series_{episode_id}"
    try:
        user = authenticate_and_check_limit(username, password, stream_key, client_ip, db)
    except HTTPException as e:
        return JSONResponse(status_code=e.status_code, content={"error": e.detail})
        
    try:
        ep_id = int(episode_id)
    except ValueError:
        return JSONResponse(status_code=400, content={"error": "Invalid episode ID format"})
        
    episode = db.query(Episode).filter(Episode.id == ep_id).first()
    if not episode:
        return JSONResponse(status_code=404, content={"error": "Episode not found"})
        
    url = episode.stream_url
    resolved_url = None
    cookies = {}
    iframe_referer = None
    
    use_resolver = any(x in url.lower() for x in RESOLVER_URL_KEYWORDS)
    if not use_resolver:
        # If the URL is not a direct media file, we must use the resolver
        is_direct_media = any(url.lower().endswith(ext_chk) or f"{ext_chk}?" in url.lower() for ext_chk in [".mp4", ".m3u8", ".ts", ".mkv"])
        if not is_direct_media:
            use_resolver = True
            
    if not use_resolver:
        # Check series source
        series = db.query(Series).filter(Series.id == episode.series_id).first()
        if series and series.source:
            if series.source in ["cimanow", "egydead", "fasselhd", "tuktukarab", "cimacitybest"]:
                use_resolver = True
            else:
                from ..db.models import CustomSource
                custom_src = db.query(CustomSource).filter(CustomSource.name == series.source).first()
                if custom_src and custom_src.requires_resolver == 1:
                    use_resolver = True
                
    max_attempts = 2
    for attempt in range(max_attempts):
        if await request.is_disconnected():
            print("DEBUG: Client disconnected, aborting series stream request.")
            return Response(status_code=499)
            
        resolved_url = url
        cookies = {}
        iframe_referer = None
        
        if use_resolver:
            import asyncio
            bypass_cache = (attempt > 0)
            if not bypass_cache:
                task_key = url
                if task_key not in RESOLVING_TASKS or RESOLVING_TASKS[task_key].done():
                    async def resolve_task_fn():
                        res, cook, ref = await asyncio.to_thread(
                            resolver_service.resolve_stream, url, bypass_cache=False
                        )
                        return res, cook, ref
                    RESOLVING_TASKS[task_key] = asyncio.create_task(resolve_task_fn())
                try:
                    resolved_url, cookies, iframe_referer = await RESOLVING_TASKS[task_key]
                except Exception as task_err:
                    print(f"DEBUG: Shared series resolution task error: {task_err}")
                    resolved_url, cookies, iframe_referer = await asyncio.to_thread(
                        resolver_service.resolve_stream, url, bypass_cache=False
                    )
            else:
                resolved_url, cookies, iframe_referer = await asyncio.to_thread(
                    resolver_service.resolve_stream, url, bypass_cache=True
                )
            
        if not resolved_url:
            if attempt < max_attempts - 1:
                resolver_service.invalidate_cache(url)
                continue
            return JSONResponse(status_code=404, content={"error": "Could not resolve stream"})
            
        is_m3u8 = any(x in resolved_url.lower() for x in [".m3u8", "manifest", "playlist", "master.txt", "index.txt", "/hls"])
        
        if is_m3u8 and ext != "m3u8":
            from fastapi.responses import RedirectResponse
            path = request.url.path
            if f".{ext}" in path:
                redirect_path = path.replace(f".{ext}", ".m3u8")
            else:
                redirect_path = f"{path.rstrip('/')}.m3u8"
            print(f"DEBUG: Redirecting client to HLS stream path: {redirect_path}")
            return RedirectResponse(url=redirect_path)

        if not is_m3u8 and ext == "m3u8":
            from fastapi.responses import RedirectResponse
            path = request.url.path
            redirect_path = path.replace(".m3u8", ".mp4") if ".m3u8" in path else f"{path.rstrip('/')}.mp4"
            print(f"DEBUG: Redirecting client from .m3u8 to direct MP4 stream path: {redirect_path}")
            return RedirectResponse(url=redirect_path)
            
        if not is_m3u8:
            import httpx
            from fastapi.responses import RedirectResponse
            
            # Smart Redirection has been disabled to support Android TV players.
            # All streams will be proxied to inject correct Referer and User-Agent.

            # Fallback Proxy with Range Request support
            print(f"DEBUG: Streaming direct file via range-supporting proxy: {resolved_url}")
            headers = streaming_service._get_headers_for_url(resolved_url, origin_referer=iframe_referer or url)
            client_range = request.headers.get("range")
            if client_range:
                headers["Range"] = client_range
            cookies_dict = cookies or {}
            
            client = httpx.AsyncClient(verify=False, follow_redirects=True, timeout=60)
            try:
                resp = await client.send(
                    client.build_request("GET", resolved_url, headers=headers, cookies=cookies_dict),
                    stream=True
                )
            except Exception as e:
                await client.aclose()
                print(f"DEBUG: Failed to connect to proxy stream: {e}")
                if attempt < max_attempts - 1:
                    resolver_service.invalidate_cache(url)
                    continue
                return JSONResponse(status_code=500, content={"error": f"Failed to connect to stream: {e}"})
                
            if resp.status_code not in (200, 206):
                await resp.aclose()
                await client.aclose()
                print(f"DEBUG: Stream returned status {resp.status_code}. Retrying or failing...")
                if attempt < max_attempts - 1:
                    resolver_service.invalidate_cache(url)
                    continue
                return JSONResponse(status_code=resp.status_code, content={"error": f"Stream returned status {resp.status_code}"})
                
            # Copy essential headers to forward to client
            resp_headers = {}
            for h in ["content-range", "accept-ranges", "content-length", "content-type"]:
                if h in resp.headers:
                    resp_headers[h] = resp.headers[h]
            if "accept-ranges" not in resp_headers:
                resp_headers["Accept-Ranges"] = "bytes"
                
            async def custom_stream_generator():
                import time
                last_update = 0.0
                try:
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        now = time.time()
                        if now - last_update > 15:
                            db_session = SessionLocal()
                            try:
                                user = db_session.query(User).filter(User.username == username, User.password == password).first()
                                if not user or user.status != "Active":
                                    print(f"DEBUG: User status changed to disabled. Aborting stream.")
                                    break
                                if user.exp_date and now > int(user.exp_date):
                                    print(f"DEBUG: User account expired during stream. Aborting stream.")
                                    break
                                register_stream_activity(username, stream_key, client_ip)
                            except Exception as db_err:
                                print(f"DEBUG: DB error during stream check: {db_err}")
                                register_stream_activity(username, stream_key, client_ip)
                            finally:
                                db_session.close()
                            last_update = now
                        yield chunk
                finally:
                    await resp.aclose()
                    await client.aclose()
                    
            media_type = resp_headers.get("content-type", "video/mp4")
            return StreamingResponse(
                custom_stream_generator(),
                status_code=resp.status_code,
                headers=resp_headers,
                media_type=media_type
            )
            
        else:
            try:
                m3u8_content = await streaming_service.get_proxied_playlist(
                    resolved_url, 
                    get_public_base_url(request),
                    username,
                    password,
                    cookies=cookies,
                    origin_referer=iframe_referer or url
                )
                
                if "Manifest Fetch Failed" in m3u8_content or "EXT-X-ERROR" in m3u8_content:
                    if attempt < max_attempts - 1:
                        resolver_service.invalidate_cache(url)
                        continue
                        
                # Remove playlist request from ACTIVE_STREAMS to prevent double-counting when proxy_ts starts
                user_streams = ACTIVE_STREAMS.get(username, {})
                user_streams.pop(stream_key, None)
                
                return Response(content=m3u8_content, media_type="application/vnd.apple.mpegurl")
            except Exception as e:
                print(f"Error handling playlist: {e}")
                if attempt < max_attempts - 1:
                    resolver_service.invalidate_cache(url)
                    continue
                return JSONResponse(status_code=500, content={"error": "Playlist generation failed"})


@router.get("/play/b2c/v1/categories/series")
@router.get("//play/b2c/v1/categories/series")
@router.get("///play/b2c/v1/categories/series")
@db_retry()
async def b2c_series_categories(db: Session = Depends(get_db)):
    categories = db.query(Category).filter(Category.type == "series").all()
    result = []
    for c in categories:
        result.append({
            "category_id": str(c.id),
            "category_name": c.name,
            "parent_id": 0
        })
    return JSONResponse(content=result)


@router.get("/play/b2c/v1/content/series")
@router.get("//play/b2c/v1/content/series")
@router.get("///play/b2c/v1/content/series")
@db_retry()
async def b2c_series_content(request: Request, category_id: str = Query(None), db: Session = Depends(get_db)):
    query = db.query(Series)
    if category_id:
        try:
            cat_id = int(category_id)
            query = query.filter(Series.category_id == cat_id)
        except ValueError:
            pass
    
    all_series = query.all()
    result = []
    base_url = get_public_base_url(request)
    for idx, s in enumerate(all_series, 1):
        cover_url = s.cover
        if cover_url:
            cover_url = f"{base_url}/proxy_icon?url={urllib.parse.quote(cover_url)}"
            
        result.append({
            "num": idx,
            "name": s.title,
            "title": s.title,
            "year": s.releaseDate or "",
            "stream_type": "series",
            "series_id": s.id,
            "cover": cover_url or "",
            "plot": s.plot or "",
            "audience_average": s.rating or "8.0",
            "rating": s.rating or "8.0",
            "category_id": str(s.category_id),
            "last_modified": str(s.last_modified or int(time.time()))
        })
    return JSONResponse(content=result)


@router.get("/live/{username}/{password}/{stream_id}.{ext}")
@router.get("/live/{username}/{password}/{stream_id}")
@router.get("//live/{username}/{password}/{stream_id}.{ext}")
@router.get("//live/{username}/{password}/{stream_id}")
@router.get("///live/{username}/{password}/{stream_id}.{ext}")
@router.get("///live/{username}/{password}/{stream_id}")
@router.get("/{username}/{password}/{stream_id}.{ext}")
@router.get("/{username}/{password}/{stream_id}")
@router.get("//{username}/{password}/{stream_id}.{ext}")
@router.get("//{username}/{password}/{stream_id}")
@router.get("///{username}/{password}/{stream_id}.{ext}")
@router.get("///{username}/{password}/{stream_id}")
@db_retry()
async def stream_live(
    username: str, 
    password: str, 
    stream_id: str, 
    request: Request, 
    ext: str = "ts", 
    db: Session = Depends(get_db)
):
    # Parse extension directly from stream_id if present
    if isinstance(stream_id, str):
        stream_id = stream_id.rstrip('.')
        if "." in stream_id:
            parts = stream_id.split(".")
            stream_id = parts[0]
            ext = parts[-1]
            
    print(f"DEBUG: stream_live requested: {stream_id} with ext {ext}")
    
    client_ip = request.client.host if request.client else "unknown"
    stream_key = f"live_{stream_id}"
    try:
        user = authenticate_and_check_limit(username, password, stream_key, client_ip, db)
    except HTTPException as e:
        return JSONResponse(status_code=e.status_code, content={"error": e.detail})
    
    try:
        stream_id_int = int(stream_id)
    except ValueError:
        return JSONResponse(status_code=400, content={"error": "Invalid channel ID format"})

    channel = db.query(Channel).filter(Channel.id == stream_id_int).first()
    if not channel:
        return JSONResponse(status_code=404, content={"error": "Channel not found"})

    url = channel.stream_url
    is_m3u8 = any(x in url.lower() for x in [".m3u8", "manifest", "playlist", "master.txt", "index.txt", "/hls"])
    
    if is_m3u8:
        try:
            m3u8_content = await streaming_service.get_proxied_playlist(
                url, 
                get_public_base_url(request),
                username,
                password,
                cookies={},
                origin_referer=url
            )
            
            if "Manifest Fetch Failed" in m3u8_content or "EXT-X-ERROR" in m3u8_content:
                print(f"DEBUG: Live playlist proxy failed, falling back to redirect for {url}")
                from fastapi.responses import RedirectResponse
                return RedirectResponse(url=url)
                
            return Response(content=m3u8_content, media_type="application/vnd.apple.mpegurl")
        except Exception as e:
            print(f"Error handling live playlist: {e}")
            from fastapi.responses import RedirectResponse
            return RedirectResponse(url=url)
    else:
        import httpx
        from fastapi.responses import StreamingResponse
        
        headers = streaming_service._get_headers_for_url(url, origin_referer=url)
        
        async def live_stream_generator():
            import time
            last_update = 0.0
            async with httpx.AsyncClient(verify=False, follow_redirects=True) as client:
                try:
                    async with client.stream("GET", url, headers=headers, timeout=60) as resp:
                        if resp.status_code in (200, 206):
                            async for chunk in resp.aiter_bytes(chunk_size=65536):
                                now = time.time()
                                if now - last_update > 15:
                                    db_session = SessionLocal()
                                    try:
                                        user = db_session.query(User).filter(User.username == username, User.password == password).first()
                                        if not user or user.status != "Active":
                                            print(f"DEBUG: User status changed to disabled. Aborting stream.")
                                            break
                                        if user.exp_date and now > int(user.exp_date):
                                            print(f"DEBUG: User account expired during stream. Aborting stream.")
                                            break
                                        register_stream_activity(username, stream_key, client_ip)
                                    except Exception as db_err:
                                        print(f"DEBUG: DB error during stream check: {db_err}")
                                        register_stream_activity(username, stream_key, client_ip)
                                    finally:
                                        db_session.close()
                                    last_update = now
                                yield chunk
                        else:
                            print(f"ERROR: Live stream proxy failed with status {resp.status_code}")
                except Exception as stream_err:
                    print(f"ERROR: Live stream proxy exception: {stream_err}")
                    
        media_type = "video/mp2t" if ".ts" in url.lower() else "video/octet-stream"
        return StreamingResponse(live_stream_generator(), media_type=media_type)

