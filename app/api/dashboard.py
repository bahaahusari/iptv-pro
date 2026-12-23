from fastapi import APIRouter, Depends, HTTPException, Query, Request, Cookie, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.orm import Session
from sqlalchemy import func
from app.db.session import get_db
from app.db.models import Category, Movie, Series, Episode, CustomSource, User, Channel
from app.services.sync_manager import sync_manager
from app.core.config import settings
from pydantic import BaseModel
from typing import Optional, List
import os
import uuid

router = APIRouter()

# Global memory-based session registry for active administrator sessions
ACTIVE_SESSIONS = {}

def get_current_admin(admin_session: Optional[str] = Cookie(None), db: Session = Depends(get_db)):
    if not admin_session or admin_session not in ACTIVE_SESSIONS:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated"
        )
    username = ACTIVE_SESSIONS[admin_session]
    user = db.query(User).filter(User.username == username, User.role == "admin").first()
    if not user or user.status != "Active":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated"
        )
    return user

# --- Pydantic Schemas ---

class MovieSchema(BaseModel):
    title: str
    stream_url: str
    thumbnail: Optional[str] = ""
    category_id: int
    source: Optional[str] = "custom"
    year: Optional[str] = ""
    rating: Optional[str] = ""
    plot: Optional[str] = ""
    genre: Optional[str] = ""
    container_extension: Optional[str] = "mp4"
    subtitle_url: Optional[str] = None

class CategorySchema(BaseModel):
    name: str
    source: Optional[str] = "custom"
    type: Optional[str] = "movie"
    target_url: Optional[str] = None
    sync_subtitles: Optional[int] = 0

class SeriesSchema(BaseModel):
    title: str
    plot: Optional[str] = ""
    cover: Optional[str] = ""
    rating: Optional[str] = ""
    genre: Optional[str] = ""
    releaseDate: Optional[str] = ""
    category_id: int
    source: Optional[str] = "custom"
    stream_url: Optional[str] = ""

class ChannelSchema(BaseModel):
    name: str
    stream_url: str
    logo: Optional[str] = ""
    category_id: int
    source: Optional[str] = "custom"

class SyncRequestSchema(BaseModel):
    max_pages: Optional[int] = 5
    sources: Optional[List[str]] = ["egydead", "tukcam", "tuktukarab"]
    sync_movies: Optional[bool] = True
    sync_series: Optional[bool] = True

class CategorySyncRequestSchema(BaseModel):
    max_pages: Optional[int] = 5

class BulkDeleteSchema(BaseModel):
    ids: List[int]

class CleanupDuplicatesSchema(BaseModel):
    category_id: Optional[int] = None
    source: Optional[str] = None

class BulkSyncSchema(BaseModel):
    ids: List[int]

class SettingsSchema(BaseModel):
    app_name: str
    port: int
    user_agent: str
    default_referer: str
    backend_url: Optional[str] = None
    timezone: Optional[str] = None
    allowed_admin_emails: Optional[object] = None

class CustomSourceSchema(BaseModel):
    name: str
    display_name: str
    type: str  # 'html', 'xtream', 'm3u'
    url: str
    username: Optional[str] = None
    password: Optional[str] = None
    item_selector: Optional[str] = None
    title_selector: Optional[str] = None
    link_selector: Optional[str] = None
    image_selector: Optional[str] = None
    next_selector: Optional[str] = None
    ruleset_yaml: Optional[str] = None
    requires_resolver: Optional[bool] = True
    enabled: Optional[bool] = True

class ClearRequestSchema(BaseModel):
    target: Optional[str] = "all"  # 'movies', 'series', or 'all'
    source: Optional[str] = None   # 'egydead', 'tukcam', 'cimanow', or None

class ReorderSchema(BaseModel):
    order: List[int]

class ScheduleSchema(BaseModel):
    time: str
    sources: List[str]
    sync_movies: Optional[bool] = True
    sync_series: Optional[bool] = True
    max_pages: Optional[int] = 5
    enabled: Optional[bool] = True
    series_ids: Optional[List[int]] = None

class UserSchema(BaseModel):
    username: str
    password: str
    role: Optional[str] = "stream_user" # 'admin' or 'stream_user'
    status: Optional[str] = "Active" # 'Active' or 'Disabled'
    exp_date: Optional[str] = None # Expiry Unix timestamp
    max_connections: Optional[int] = 1

class AdminLoginSchema(BaseModel):
    username: str
    password: str

# --- Auth Portal Routes ---

@router.get("/login", response_class=HTMLResponse)
async def get_login(request: Request, admin_session: Optional[str] = Cookie(None), db: Session = Depends(get_db)):
    # Redirect to dashboard if already authenticated
    if admin_session and admin_session in ACTIVE_SESSIONS:
        username = ACTIVE_SESSIONS[admin_session]
        user = db.query(User).filter(User.username == username, User.role == "admin").first()
        if user and user.status == "Active":
            return RedirectResponse(url="/dashboard", status_code=303)

    template_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "templates", "login.html")
    if not os.path.exists(template_path):
        return HTMLResponse("<h1>Login HTML template missing!</h1>")
    with open(template_path, "r", encoding="utf-8") as f:
        html_content = f.read()
    return HTMLResponse(content=html_content)

@router.post("/api/admin/login")
async def admin_login(data: AdminLoginSchema, db: Session = Depends(get_db)):
    user = db.query(User).filter(
        User.username == data.username,
        User.password == data.password,
        User.role == "admin"
    ).first()
    if not user or user.status != "Active":
        raise HTTPException(status_code=401, detail="Invalid administrator credentials")
        
    # Create secure session
    session_token = uuid.uuid4().hex
    ACTIVE_SESSIONS[session_token] = user.username
    
    response = JSONResponse(content={"message": "Logged in successfully", "redirect": "/dashboard"})
    response.set_cookie(
        key="admin_session",
        value=session_token,
        httponly=True,
        path="/",
        samesite="lax",
        max_age=86400  # 1 day expiration
    )
    return response

@router.post("/api/admin/logout")
async def admin_logout(admin_session: Optional[str] = Cookie(None)):
    if admin_session and admin_session in ACTIVE_SESSIONS:
        del ACTIVE_SESSIONS[admin_session]
        
    response = JSONResponse(content={"message": "Logged out successfully", "redirect": "/login"})
    response.delete_cookie(key="admin_session", path="/")
    return response

# --- User Management CRUD Routes ---

@router.get("/api/dashboard/me")
async def get_me(admin: User = Depends(get_current_admin)):
    return {
        "username": admin.username,
        "password": admin.password,
        "role": admin.role
    }

@router.get("/api/dashboard/users")
async def get_users(db: Session = Depends(get_db), admin: User = Depends(get_current_admin)):
    users = db.query(User).order_by(User.id.desc()).all()
    return [
        {
            "id": u.id,
            "username": u.username,
            "password": u.password,
            "role": u.role,
            "status": u.status,
            "exp_date": u.exp_date or "",
            "max_connections": u.max_connections,
            "created_at": u.created_at.isoformat() if u.created_at else ""
        }
        for u in users
    ]

@router.post("/api/dashboard/users")
async def create_user(data: UserSchema, db: Session = Depends(get_db), admin: User = Depends(get_current_admin)):
    existing = db.query(User).filter(User.username == data.username).first()
    if existing:
        raise HTTPException(status_code=400, detail="Username already exists")
        
    user = User(
        username=data.username,
        password=data.password,
        role=data.role or "stream_user",
        status=data.status or "Active",
        exp_date=data.exp_date,
        max_connections=data.max_connections or 1
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return {"message": "User created successfully", "user_id": user.id}

@router.put("/api/dashboard/users/{user_id}")
async def update_user(user_id: int, data: UserSchema, db: Session = Depends(get_db), admin: User = Depends(get_current_admin)):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
        
    # Prevent self-disabling or role-changing
    if user.id == admin.id and (data.role != "admin" or data.status != "Active"):
        raise HTTPException(status_code=400, detail="You cannot change your own role or disable your own admin account.")
        
    # Prevent username conflicts
    existing = db.query(User).filter(User.username == data.username, User.id != user_id).first()
    if existing:
        raise HTTPException(status_code=400, detail="Username already exists")
        
    user.username = data.username
    user.password = data.password
    user.role = data.role
    user.status = data.status
    user.exp_date = data.exp_date
    user.max_connections = data.max_connections or 1
    
    db.commit()
    return {"message": "User updated successfully"}

@router.delete("/api/dashboard/users/{user_id}")
async def delete_user(user_id: int, db: Session = Depends(get_db), admin: User = Depends(get_current_admin)):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
        
    # Prevent self-deletion
    if user.id == admin.id:
        raise HTTPException(status_code=400, detail="You cannot delete your own admin account.")
        
    db.delete(user)
    db.commit()
    return {"message": "User deleted successfully"}

# --- Routes ---

@router.get("/dashboard", response_class=HTMLResponse)
async def get_dashboard(request: Request, admin_session: Optional[str] = Cookie(None), db: Session = Depends(get_db)):
    if not admin_session or admin_session not in ACTIVE_SESSIONS:
        return RedirectResponse(url="/login", status_code=303)
    # Also check database
    username = ACTIVE_SESSIONS[admin_session]
    user = db.query(User).filter(User.username == username, User.role == "admin").first()
    if not user or user.status != "Active":
        return RedirectResponse(url="/login", status_code=303)
        
    template_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "templates", "dashboard.html")
    if not os.path.exists(template_path):
        return HTMLResponse("<h1>Dashboard HTML template missing! Please upload dashboard.html</h1>")
    with open(template_path, "r", encoding="utf-8") as f:
        html_content = f.read()
    return HTMLResponse(content=html_content)

@router.get("/api/dashboard/stats")
async def get_stats(db: Session = Depends(get_db)):
    total_movies = db.query(Movie).count()
    
    # Query source counts dynamically
    source_counts = db.query(Movie.source, func.count(Movie.id)).group_by(Movie.source).all()
    movies_by_source = {src or "unknown": count for src, count in source_counts}
    
    total_series = db.query(Series).count()
    total_episodes = db.query(Episode).count()
    
    total_categories = db.query(Category).count()
    
    total_channels = db.query(Channel).count()
    
    # Pre-count category items inside single grouped queries to eliminate the N+1 problem entirely
    movie_counts = db.query(Movie.category_id, func.count(Movie.id)).group_by(Movie.category_id).all()
    movie_counts_dict = {cat_id: count for cat_id, count in movie_counts if cat_id is not None}
    
    series_counts = db.query(Series.category_id, func.count(Series.id)).group_by(Series.category_id).all()
    series_counts_dict = {cat_id: count for cat_id, count in series_counts if cat_id is not None}
    
    channel_counts = db.query(Channel.category_id, func.count(Channel.id)).group_by(Channel.category_id).all()
    channel_counts_dict = {cat_id: count for cat_id, count in channel_counts if cat_id is not None}
    
    # Category list breakdown (counting movies, series, or live channels depending on type)
    categories = db.query(Category).order_by(Category.order.asc(), Category.id.asc()).all()
    categories_list = []
    for cat in categories:
        if cat.type == "series":
            count = series_counts_dict.get(cat.id, 0)
        elif cat.type == "live":
            count = channel_counts_dict.get(cat.id, 0)
        else:
            count = movie_counts_dict.get(cat.id, 0)
            
        categories_list.append({
            "id": cat.id,
            "name": cat.name,
            "source": cat.source or "unknown",
            "type": cat.type or "movie",
            "order": cat.order or 0,
            "item_count": count
        })
    
    return {
        "movies": {
            "total": total_movies,
            **movies_by_source
        },
        "series": {
            "total": total_series,
            "episodes": total_episodes
        },
        "channels": {
            "total": total_channels
        },
        "categories_total": total_categories,
        "categories": categories_list,
        "sync_status": sync_manager.get_status()
    }

@router.get("/api/dashboard/movies")
async def get_movies(
    request: Request,
    search: Optional[str] = Query(None),
    category_id: Optional[int] = Query(None),
    source: Optional[str] = Query(None),
    year: Optional[str] = Query(None),
    rating: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db)
):
    query = db.query(Movie)
    if search:
        query = query.filter(Movie.title.like(f"%{search}%"))
    if category_id:
        query = query.filter(Movie.category_id == category_id)
    if source:
        query = query.filter(Movie.source == source)
    if year:
        query = query.filter(Movie.year == year)
    if rating:
        query = query.filter(Movie.rating == rating)
        
    total = query.count()
    movies = query.order_by(Movie.id.desc()).offset((page - 1) * page_size).limit(page_size).all()
    
    # Resolve category names for response
    categories = {c.id: c.name for c in db.query(Category).all()}
    
    movie_list = []
    base_url = str(request.base_url).rstrip('/')
    import urllib.parse
    
    for m in movies:
        thumb_url = m.thumbnail or ""
        if thumb_url and ("http" in thumb_url):
            thumb_url = f"{base_url}/proxy_icon?url={urllib.parse.quote(thumb_url)}"
            
        movie_list.append({
            "id": m.id,
            "title": m.title,
            "stream_url": m.stream_url,
            "thumbnail": thumb_url,
            "category_id": m.category_id,
            "category_name": categories.get(m.category_id, "Unknown"),
            "source": m.source or "unknown",
            "external_id": m.external_id or "",
            "year": m.year or "",
            "rating": m.rating or "",
            "plot": m.plot or "",
            "genre": m.genre or "",
            "container_extension": m.container_extension or "mp4",
            "subtitle_url": m.subtitle_url or "",
            "added_at": m.added_at.isoformat() if m.added_at else ""
        })
        
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "movies": movie_list
    }

@router.post("/api/dashboard/movies")
async def create_movie(data: MovieSchema, db: Session = Depends(get_db)):
    # Generate unique external ID for custom movies
    import uuid
    ext_id = f"custom_{uuid.uuid4().hex[:8]}"
    
    movie = Movie(
        title=data.title,
        stream_url=data.stream_url,
        thumbnail=data.thumbnail,
        category_id=data.category_id,
        source="custom",
        external_id=ext_id,
        year=data.year,
        rating=data.rating,
        plot=data.plot,
        genre=data.genre,
        container_extension=data.container_extension or "mp4",
        subtitle_url=data.subtitle_url
    )
    db.add(movie)
    db.commit()
    db.refresh(movie)
    return {"message": "Movie created successfully", "movie_id": movie.id}

@router.put("/api/dashboard/movies/{movie_id}")
async def update_movie(movie_id: int, data: MovieSchema, db: Session = Depends(get_db)):
    movie = db.query(Movie).filter(Movie.id == movie_id).first()
    if not movie:
        raise HTTPException(status_code=404, detail="Movie not found")
        
    movie.title = data.title
    movie.stream_url = data.stream_url
    movie.thumbnail = data.thumbnail
    movie.category_id = data.category_id
    movie.source = data.source or movie.source
    movie.year = data.year
    movie.rating = data.rating
    movie.plot = data.plot
    movie.genre = data.genre
    movie.container_extension = data.container_extension or "mp4"
    movie.subtitle_url = data.subtitle_url
    
    db.commit()
    return {"message": "Movie updated successfully"}

@router.delete("/api/dashboard/movies/{movie_id}")
async def delete_movie(movie_id: int, db: Session = Depends(get_db)):
    movie = db.query(Movie).filter(Movie.id == movie_id).first()
    if not movie:
        raise HTTPException(status_code=404, detail="Movie not found")
    db.delete(movie)
    db.commit()
    return {"message": "Movie deleted successfully"}

@router.post("/api/dashboard/movies/bulk-delete")
async def bulk_delete_movies(data: BulkDeleteSchema, db: Session = Depends(get_db)):
    if not data.ids:
        return {"message": "No movies selected"}
    db.query(Movie).filter(Movie.id.in_(data.ids)).delete(synchronize_session=False)
    db.commit()
    return {"message": f"Successfully deleted {len(data.ids)} movies"}

@router.post("/api/dashboard/movies/cleanup-duplicates")
async def cleanup_duplicate_movies(data: CleanupDuplicatesSchema, db: Session = Depends(get_db)):
    query = db.query(Movie)
    if data.category_id is not None:
        query = query.filter(Movie.category_id == data.category_id)
    if data.source:
        query = query.filter(Movie.source == data.source)
        
    movies = query.all()
    
    seen = {}
    to_delete = []
    
    # Sort by ID ascending so older movies are processed first
    sorted_movies = sorted(movies, key=lambda m: m.id)
    
    for m in sorted_movies:
        title_key = (
            (m.title or "").strip().lower(),
            m.category_id,
            (m.source or "").strip().lower()
        )
        if title_key in seen:
            old_movie = seen[title_key]
            to_delete.append(old_movie.id)
            seen[title_key] = m
        else:
            seen[title_key] = m
            
    if to_delete:
        db.query(Movie).filter(Movie.id.in_(to_delete)).delete(synchronize_session=False)
        db.commit()
        
    return {"message": f"Successfully deleted {len(to_delete)} duplicate movies.", "deleted_count": len(to_delete)}


# --- TV Channels CRUD ---

@router.get("/api/dashboard/channels")
async def get_channels(
    page: int = Query(1, ge=1),
    page_size: int = Query(15, ge=1),
    search: Optional[str] = Query(None),
    category_id: Optional[int] = Query(None),
    source: Optional[str] = Query(None),
    db: Session = Depends(get_db)
):
    query = db.query(Channel)
    if search:
        query = query.filter(Channel.name.ilike(f"%{search}%"))
    if category_id:
        query = query.filter(Channel.category_id == category_id)
    if source:
        query = query.filter(Channel.source == source)
        
    total = query.count()
    channels = query.order_by(Channel.id.desc()).offset((page - 1) * page_size).limit(page_size).all()
    
    channel_list = []
    for ch in channels:
        cat_name = "Uncategorized"
        if ch.category_id:
            cat = db.query(Category).filter(Category.id == ch.category_id).first()
            if cat:
                cat_name = cat.name
        channel_list.append({
            "id": ch.id,
            "name": ch.name,
            "stream_url": ch.stream_url,
            "logo": ch.logo or "",
            "category_id": ch.category_id,
            "category_name": cat_name,
            "source": ch.source or "custom",
            "added_at": ch.added_at.isoformat() if ch.added_at else ""
        })
        
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "channels": channel_list
    }

@router.post("/api/dashboard/channels")
async def create_channel(data: ChannelSchema, db: Session = Depends(get_db)):
    channel = Channel(
        name=data.name,
        stream_url=data.stream_url,
        logo=data.logo,
        category_id=data.category_id,
        source="custom"
    )
    db.add(channel)
    db.commit()
    db.refresh(channel)
    return {"message": "Channel created successfully", "channel_id": channel.id}

@router.put("/api/dashboard/channels/{channel_id}")
async def update_channel(channel_id: int, data: ChannelSchema, db: Session = Depends(get_db)):
    channel = db.query(Channel).filter(Channel.id == channel_id).first()
    if not channel:
        raise HTTPException(status_code=404, detail="Channel not found")
        
    channel.name = data.name
    channel.stream_url = data.stream_url
    channel.logo = data.logo
    channel.category_id = data.category_id
    channel.source = data.source or channel.source
    
    db.commit()
    return {"message": "Channel updated successfully"}

@router.delete("/api/dashboard/channels/{channel_id}")
async def delete_channel(channel_id: int, db: Session = Depends(get_db)):
    channel = db.query(Channel).filter(Channel.id == channel_id).first()
    if not channel:
        raise HTTPException(status_code=404, detail="Channel not found")
    db.delete(channel)
    db.commit()
    return {"message": "Channel deleted successfully"}

@router.post("/api/dashboard/channels/bulk-delete")
async def bulk_delete_channels(data: BulkDeleteSchema, db: Session = Depends(get_db)):
    if not data.ids:
        return {"message": "No channels selected"}
    db.query(Channel).filter(Channel.id.in_(data.ids)).delete(synchronize_session=False)
    db.commit()
    return {"message": f"Successfully deleted {len(data.ids)} channels"}

@router.get("/api/dashboard/categories")
async def get_categories(db: Session = Depends(get_db)):
    cats = db.query(Category).order_by(Category.order.asc(), Category.id.asc()).all()
    return [
        {
            "id": c.id, 
            "name": c.name, 
            "source": c.source or "unknown", 
            "type": c.type or "movie", 
            "order": c.order or 0,
            "target_url": c.target_url or "",
            "sync_subtitles": c.sync_subtitles or 0
        }
        for c in cats
    ]

@router.get("/api/dashboard/sources")
async def get_dashboard_sources(db: Session = Depends(get_db)):
    core_sources = {
        "egydead": {"name": "egydead", "display_name": "EgyDead", "type": "html"},
        "tukcam": {"name": "tukcam", "display_name": "TukCam", "type": "html"},
        "cimanow": {"name": "cimanow", "display_name": "CimaNow", "type": "html"},
        "tuktukarab": {"name": "tuktukarab", "display_name": "TuktukArab", "type": "html"},
        "fasselhd": {"name": "fasselhd", "display_name": "FasselHD", "type": "html"},
    }
    
    custom_srcs = db.query(CustomSource).all()
    for cs in custom_srcs:
        core_sources[cs.name] = {
            "name": cs.name,
            "display_name": cs.display_name,
            "type": cs.type
        }
        
    movie_sources = db.query(Movie.source).distinct().all()
    for (src,) in movie_sources:
        if src and src not in core_sources:
            core_sources[src] = {
                "name": src,
                "display_name": src.capitalize(),
                "type": "database"
            }
            
    series_sources = db.query(Series.source).distinct().all()
    for (src,) in series_sources:
        if src and src not in core_sources:
            core_sources[src] = {
                "name": src,
                "display_name": src.capitalize(),
                "type": "database"
            }
            
    return list(core_sources.values())

@router.put("/api/dashboard/categories/reorder")
async def reorder_categories(data: ReorderSchema, db: Session = Depends(get_db)):
    for index, cat_id in enumerate(data.order):
        db.query(Category).filter(Category.id == cat_id).update({Category.order: index})
    db.commit()
    return {"message": "Category order updated successfully"}

@router.post("/api/dashboard/categories")
async def create_category(data: CategorySchema, db: Session = Depends(get_db)):
    existing = db.query(Category).filter(Category.name == data.name, Category.type == (data.type or "movie")).first()
    if existing:
        raise HTTPException(status_code=400, detail="Category name with same type already exists")
    cat = Category(
        name=data.name, 
        source=data.source or "custom", 
        type=data.type or "movie",
        target_url=data.target_url,
        sync_subtitles=data.sync_subtitles
    )
    db.add(cat)
    db.commit()
    db.refresh(cat)
    return {"message": "Category created successfully", "category_id": cat.id}

@router.put("/api/dashboard/categories/{category_id}")
async def update_category(category_id: int, data: CategorySchema, db: Session = Depends(get_db)):
    cat = db.query(Category).filter(Category.id == category_id).first()
    if not cat:
        raise HTTPException(status_code=404, detail="Category not found")
        
    old_sync_subs = cat.sync_subtitles
    cat.name = data.name
    cat.source = data.source or cat.source
    cat.type = data.type or cat.type
    cat.target_url = data.target_url
    cat.sync_subtitles = data.sync_subtitles
    db.commit()
    return {"message": "Category updated successfully"}

def _delete_categories_and_children(db: Session, category_ids: list[int]) -> dict:
    """Deletes categories and bulk-deletes all associated movies, series, episodes, and channels (plus any orphaned items)."""
    cat_ids = [int(cid) for cid in category_ids if cid is not None]
    if not cat_ids:
        return {"categories": 0, "movies": 0, "series": 0, "episodes": 0, "channels": 0}

    series_ids = [
        sid for (sid,) in db.query(Series.id).filter(Series.category_id.in_(cat_ids)).all()
    ]
    deleted_episodes = 0
    if series_ids:
        deleted_episodes += db.query(Episode).filter(Episode.series_id.in_(series_ids)).delete(synchronize_session=False)

    deleted_series = db.query(Series).filter(Series.category_id.in_(cat_ids)).delete(synchronize_session=False)
    deleted_movies = db.query(Movie).filter(Movie.category_id.in_(cat_ids)).delete(synchronize_session=False)
    deleted_channels = db.query(Channel).filter(Channel.category_id.in_(cat_ids)).delete(synchronize_session=False)
    deleted_cats = db.query(Category).filter(Category.id.in_(cat_ids)).delete(synchronize_session=False)

    # Also sweep any orphaned items whose category_id or series_id no longer exists
    valid_cat_subq = db.query(Category.id)
    deleted_movies += db.query(Movie).filter(
        Movie.category_id.isnot(None), ~Movie.category_id.in_(valid_cat_subq)
    ).delete(synchronize_session=False)
    orphan_series_ids = [
        sid for (sid,) in db.query(Series.id).filter(
            Series.category_id.isnot(None), ~Series.category_id.in_(valid_cat_subq)
        ).all()
    ]
    if orphan_series_ids:
        deleted_episodes += db.query(Episode).filter(Episode.series_id.in_(orphan_series_ids)).delete(synchronize_session=False)
        deleted_series += db.query(Series).filter(Series.id.in_(orphan_series_ids)).delete(synchronize_session=False)
    deleted_episodes += db.query(Episode).filter(
        ~Episode.series_id.in_(db.query(Series.id))
    ).delete(synchronize_session=False)
    deleted_channels += db.query(Channel).filter(
        Channel.category_id.isnot(None), ~Channel.category_id.in_(valid_cat_subq)
    ).delete(synchronize_session=False)

    dirty_tables = {"categories"}
    if deleted_movies:
        dirty_tables.add("movies")
    if deleted_series:
        dirty_tables.add("series")
    if deleted_episodes:
        dirty_tables.add("episodes")
    if deleted_channels:
        dirty_tables.add("channels")
    db.info.setdefault("dirty_tables", set()).update(dirty_tables)

    db.commit()

    if settings.DB_BACKEND.lower() == "firestore":
        from ..db.firestore_sync import firestore_sync
        firestore_sync.mark_dirty(dirty_tables, immediate=True)

    return {
        "categories": deleted_cats,
        "movies": deleted_movies,
        "series": deleted_series,
        "episodes": deleted_episodes,
        "channels": deleted_channels,
    }


@router.delete("/api/dashboard/categories/{category_id}")
async def delete_category(category_id: int, db: Session = Depends(get_db)):
    cat = db.query(Category).filter(Category.id == category_id).first()
    if not cat:
        raise HTTPException(status_code=404, detail="Category not found")

    cat_name = cat.name
    counts = _delete_categories_and_children(db, [category_id])
    return {
        "message": (
            f"Deleted category '{cat_name}' along with {counts['movies']} movies, "
            f"{counts['series']} series ({counts['episodes']} episodes), and {counts['channels']} channels."
        ),
        "deleted": counts,
    }

@router.post("/api/dashboard/categories/bulk-delete")
async def bulk_delete_categories(data: BulkDeleteSchema, db: Session = Depends(get_db)):
    if not data.ids:
        return {"message": "No categories selected"}

    counts = _delete_categories_and_children(db, data.ids)
    return {
        "message": (
            f"Deleted {counts['categories']} categories along with {counts['movies']} movies, "
            f"{counts['series']} series ({counts['episodes']} episodes), and {counts['channels']} channels."
        ),
        "deleted": counts,
    }

@router.get("/api/dashboard/series/list")
async def get_all_series_list(db: Session = Depends(get_db)):
    from app.db.models import Series
    series = db.query(Series.id, Series.title, Series.source).order_by(Series.title.asc()).all()
    return [{"id": s.id, "title": s.title, "source": s.source} for s in series]

@router.get("/api/dashboard/series")
async def get_series_list(
    request: Request,
    search: Optional[str] = Query(None),
    category_id: Optional[int] = Query(None),
    source: Optional[str] = Query(None),
    year: Optional[str] = Query(None),
    rating: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db)
):
    query = db.query(Series)
    if search:
        query = query.filter(Series.title.like(f"%{search}%"))
    if category_id:
        query = query.filter(Series.category_id == category_id)
    if source:
        query = query.filter(Series.source == source)
    if year:
        query = query.filter(Series.releaseDate == year)
    if rating:
        query = query.filter(Series.rating == rating)
        
    total = query.count()
    all_series = query.order_by(Series.id.desc()).offset((page - 1) * page_size).limit(page_size).all()
    
    categories = {c.id: c.name for c in db.query(Category).all()}
    
    series_list = []
    base_url = str(request.base_url).rstrip('/')
    import urllib.parse
    
    for s in all_series:
        ep_count = db.query(Episode).filter(Episode.series_id == s.id).count()
        season_count = db.query(Episode.season_number).filter(Episode.series_id == s.id).distinct().count()
        
        cover_url = s.cover or ""
        if cover_url and ("http" in cover_url):
            cover_url = f"{base_url}/proxy_icon?url={urllib.parse.quote(cover_url)}"
            
        series_list.append({
            "id": s.id,
            "title": s.title,
            "plot": s.plot or "",
            "cover": cover_url,
            "rating": s.rating or "",
            "genre": s.genre or "",
            "releaseDate": s.releaseDate or "",
            "category_id": s.category_id,
            "category_name": categories.get(s.category_id, "Unknown"),
            "stream_url": s.stream_url or "",
            "source": s.source or "unknown",
            "external_id": s.external_id or "",
            "episode_count": ep_count,
            "season_count": season_count
        })
        
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "series": series_list
    }

async def sync_single_series_task(series_id: int, stream_url: str):
    from app.db.session import SessionLocal
    from app.db.models import Series
    import asyncio
    
    db = SessionLocal()
    try:
        series = db.query(Series).filter(Series.id == series_id).first()
        if not series or not stream_url:
            return
            
        ext_id = series.external_id
        if ext_id.startswith("custom_"):
            # Strip custom_ prefix so scrapers can prepend their own properly
            ext_id = ext_id.replace("custom_", "")
            
        if "cimanow.cc" in stream_url:
            from app.scrapers.cimanow import CimaNowScraper
            series.source = "cimanow"
            series.external_id = f"cimanow_{ext_id}"
            db.commit()
            
            scraper = CimaNowScraper(db)
            await scraper.init_browser()
            try:
                await scraper.sync_series_details(
                    series_url=stream_url,
                    title=series.title,
                    cover=series.cover or "",
                    genre=series.genre or "",
                    release_date=series.releaseDate or "",
                    category_id=series.category_id,
                    ext_id=ext_id,
                    initial_season_num=1
                )
            finally:
                await scraper.close_browser()
                
        elif "egydead" in stream_url:
            from app.scrapers.egydead import EgyDeadScraper
            series.source = "egydead"
            series.external_id = f"egydead_{ext_id}"
            db.commit()
            
            scraper = EgyDeadScraper(db)
            await scraper.init_browser()
            try:
                await scraper.sync_series_details(
                    series_url=stream_url,
                    category_id=series.category_id,
                    ext_id=ext_id
                )
            finally:
                await scraper.close_browser()

        elif "fasel" in stream_url or "fassel" in stream_url:
            from app.scrapers.fassel_hd import FasselHDScraper
            series.source = "fasselhd"
            series.external_id = f"fasselhd_{ext_id}"
            db.commit()
            
            scraper = FasselHDScraper(db)
            await scraper.init_browser()
            try:
                await scraper.sync_series_details(
                    detail_url=stream_url,
                    title=series.title,
                    poster=series.cover or "",
                    category_id=series.category_id,
                    ext_id=ext_id,
                    page=1
                )
            finally:
                await scraper.close_browser()

        elif "tuktuk" in stream_url or "tuk." in stream_url:
            from app.scrapers.tuktuk_arab import TuktukArabScraper
            series.source = "tuktukarab"
            series.external_id = f"tuktukarab_{ext_id}"
            db.commit()
            
            scraper = TuktukArabScraper(db)
            await scraper.init_browser()
            try:
                await scraper.sync_series_details(
                    series_url=stream_url,
                    title=series.title,
                    cover=series.cover or "",
                    category_id=series.category_id,
                    ext_id=ext_id
                )
            finally:
                await scraper.close_browser()
                
    except Exception as e:
        print(f"Error in sync_single_series_task for {stream_url}: {e}")
    finally:
        db.close()

@router.post("/api/dashboard/series")
async def create_series(data: SeriesSchema, db: Session = Depends(get_db)):
    import uuid
    import time
    import asyncio
    ext_id = f"custom_{uuid.uuid4().hex[:8]}"
    
    series = Series(
        title=data.title,
        plot=data.plot,
        cover=data.cover,
        rating=data.rating,
        genre=data.genre,
        releaseDate=data.releaseDate,
        category_id=data.category_id,
        source="custom",
        stream_url=data.stream_url,
        external_id=ext_id,
        last_modified=int(time.time())
    )
    db.add(series)
    db.commit()
    db.refresh(series)
    
    if data.stream_url and any(domain in data.stream_url for domain in ["cimanow", "egydead", "fasel", "fassel", "tuktuk", "tuk."]):
        asyncio.create_task(sync_single_series_task(series.id, data.stream_url))
        
    return {"message": "Series created successfully, sync started if applicable", "series_id": series.id}

@router.put("/api/dashboard/series/{series_id}")
async def update_series(series_id: int, data: SeriesSchema, db: Session = Depends(get_db)):
    import asyncio
    series = db.query(Series).filter(Series.id == series_id).first()
    if not series:
        raise HTTPException(status_code=404, detail="Series not found")
        
    old_url = series.stream_url
    
    series.title = data.title
    series.plot = data.plot
    series.cover = data.cover
    series.rating = data.rating
    series.genre = data.genre
    series.releaseDate = data.releaseDate
    series.category_id = data.category_id
    series.stream_url = data.stream_url
    series.source = data.source or series.source
    
    db.commit()
    
    # Sync if a new URL is provided or URL changed
    if data.stream_url and data.stream_url != old_url and any(domain in data.stream_url for domain in ["cimanow", "egydead", "fasel", "fassel", "tuktuk", "tuk."]):
        asyncio.create_task(sync_single_series_task(series.id, data.stream_url))
        
    return {"message": "Series updated successfully, sync started if applicable"}

@router.delete("/api/dashboard/series/{series_id}")
async def delete_series(series_id: int, db: Session = Depends(get_db)):
    series_item = db.query(Series).filter(Series.id == series_id).first()
    if not series_item:
        raise HTTPException(status_code=404, detail="Series not found")
    ep_del = db.query(Episode).filter(Episode.series_id == series_id).delete(synchronize_session=False)
    db.query(Series).filter(Series.id == series_id).delete(synchronize_session=False)
    dirty = {"series"} | ({"episodes"} if ep_del else set())
    db.info.setdefault("dirty_tables", set()).update(dirty)
    db.commit()
    if settings.DB_BACKEND.lower() == "firestore":
        from ..db.firestore_sync import firestore_sync
        firestore_sync.mark_dirty(dirty, immediate=True)
    return {"message": "Series and all its episodes deleted successfully"}

@router.post("/api/dashboard/series/bulk-delete")
async def bulk_delete_series(data: BulkDeleteSchema, db: Session = Depends(get_db)):
    if not data.ids:
        return {"message": "No series selected"}
    ep_del = db.query(Episode).filter(Episode.series_id.in_(data.ids)).delete(synchronize_session=False)
    s_del = db.query(Series).filter(Series.id.in_(data.ids)).delete(synchronize_session=False)
    dirty = {"series"} | ({"episodes"} if ep_del else set())
    db.info.setdefault("dirty_tables", set()).update(dirty)
    db.commit()
    if settings.DB_BACKEND.lower() == "firestore":
        from ..db.firestore_sync import firestore_sync
        firestore_sync.mark_dirty(dirty, immediate=True)
    return {"message": f"Successfully deleted {s_del} TV series and all their episodes"}

@router.post("/api/dashboard/series/{series_id}/sync")
async def sync_single_series_endpoint(series_id: int, db: Session = Depends(get_db)):
    from app.services.sync_manager import sync_manager
    success = sync_manager.start_series_sync([series_id])
    if not success:
        return JSONResponse(status_code=400, content={"error": "Another sync task is already running"})
    return {"message": "TV Series synchronization started in background"}

@router.post("/api/dashboard/series/bulk-sync")
async def bulk_sync_series_endpoint(data: BulkSyncSchema, db: Session = Depends(get_db)):
    from app.services.sync_manager import sync_manager
    if not data.ids:
        return {"message": "No series selected"}
    success = sync_manager.start_series_sync(data.ids)
    if not success:
        return JSONResponse(status_code=400, content={"error": "Another sync task is already running"})
    return {"message": f"Bulk TV Series synchronization for {len(data.ids)} series started in background"}

@router.get("/api/dashboard/series/{series_id}/episodes")
async def get_series_episodes(series_id: int, db: Session = Depends(get_db)):
    episodes = db.query(Episode).filter(Episode.series_id == series_id).order_by(Episode.season_number, Episode.episode_number).all()
    return [
        {
            "id": ep.id,
            "title": ep.title,
            "season_number": ep.season_number,
            "episode_number": ep.episode_number,
            "stream_url": ep.stream_url,
            "thumbnail": ep.thumbnail or "",
            "plot": ep.plot or "",
            "rating": ep.rating or "",
            "duration": ep.duration or ""
        }
        for ep in episodes
    ]

@router.delete("/api/dashboard/episodes/{episode_id}")
async def delete_episode(episode_id: int, db: Session = Depends(get_db)):
    ep = db.query(Episode).filter(Episode.id == episode_id).first()
    if not ep:
        raise HTTPException(status_code=404, detail="Episode not found")
    db.delete(ep)
    db.commit()
    return {"message": "Episode deleted successfully"}


@router.post("/api/dashboard/sync")
async def trigger_sync(data: SyncRequestSchema):
    success = sync_manager.start_sync(
        max_pages=data.max_pages, 
        sources=data.sources,
        sync_movies=data.sync_movies,
        sync_series=data.sync_series
    )
    if not success:
        return JSONResponse(status_code=400, content={"error": "Sync already running"})
    return {"message": "Synchronization started in background"}

@router.post("/api/dashboard/categories/{category_id}/sync")
async def trigger_category_sync(category_id: int, data: CategorySyncRequestSchema):
    success = sync_manager.start_category_sync(
        category_id=category_id,
        max_pages=data.max_pages
    )
    if not success:
        return JSONResponse(status_code=400, content={"error": "Another sync task is already running"})
    return {"message": "Category synchronization started in background"}

@router.get("/api/dashboard/sync/status")
async def get_sync_status():
    return sync_manager.get_status()

@router.get("/api/dashboard/sync/logs")
async def get_sync_logs(since_line: int = 0):
    return {
        "logs": sync_manager.get_logs(since_line),
        "status": sync_manager.status,
        "progress": sync_manager.progress
    }

@router.post("/api/dashboard/sync/stop")
async def stop_sync():
    stopped = sync_manager.stop_sync()
    if not stopped:
        return JSONResponse(status_code=400, content={"error": "No sync is running"})
    return {"message": "Synchronization cancelled"}

@router.post("/api/dashboard/clear")
async def clear_database(data: Optional[ClearRequestSchema] = None, db: Session = Depends(get_db)):
    try:
        target = data.target if data else "all"
        source = data.source if (data and data.source and data.source != "all") else None
        
        source_display = f" for source '{source}'" if source else ""

        if target == "movies":
            movie_q = db.query(Movie)
            cat_q = db.query(Category).filter(Category.type == "movie")
            if source:
                movie_q = movie_q.filter(Movie.source == source)
                cat_q = cat_q.filter(Category.source == source)
            
            movie_q.delete(synchronize_session=False)
            cat_q.delete(synchronize_session=False)
            message = f"All movies and movie categories{source_display} deleted successfully."
            
        elif target == "series":
            series_q = db.query(Series)
            cat_q = db.query(Category).filter(Category.type == "series")
            if source:
                series_q = series_q.filter(Series.source == source)
                cat_q = cat_q.filter(Category.source == source)
                
            series_list = series_q.all()
            series_ids = [s.id for s in series_list]
            
            if series_ids:
                db.query(Episode).filter(Episode.series_id.in_(series_ids)).delete(synchronize_session=False)
                
            series_q.delete(synchronize_session=False)
            cat_q.delete(synchronize_session=False)
            message = f"All TV series, seasons, episodes, and series categories{source_display} deleted successfully."
            
        else: # "all"
            movie_q = db.query(Movie)
            series_q = db.query(Series)
            cat_q = db.query(Category)
            
            if source:
                movie_q = movie_q.filter(Movie.source == source)
                series_q = series_q.filter(Series.source == source)
                cat_q = cat_q.filter(Category.source == source)
                
            series_list = series_q.all()
            series_ids = [s.id for s in series_list]
            
            if series_ids:
                db.query(Episode).filter(Episode.series_id.in_(series_ids)).delete(synchronize_session=False)
                
            series_q.delete(synchronize_session=False)
            movie_q.delete(synchronize_session=False)
            cat_q.delete(synchronize_session=False)
            message = f"All movies, series, episodes, and categories{source_display} deleted successfully."
            
        db.commit()
        return {"message": message}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Database clear failed: {e}")

@router.get("/api/dashboard/settings")
async def get_app_settings():
    allowed_emails = [
        e.strip().lower()
        for e in str(settings.ALLOWED_ADMIN_EMAILS or "").split(",")
        if e.strip()
    ]
    return {
        "app_name": settings.APP_NAME,
        "port": settings.PORT,
        "user_agent": settings.USER_AGENT,
        "default_referer": settings.DEFAULT_REFERER,
        "backend_url": settings.BACKEND_URL,
        "timezone": settings.TIMEZONE,
        "allowed_admin_emails": allowed_emails,
    }

@router.post("/api/dashboard/settings")
async def save_app_settings(data: SettingsSchema):
    # Save settings globally in config object and persist to Firestore
    settings.APP_NAME = data.app_name
    settings.PORT = data.port
    settings.USER_AGENT = data.user_agent
    settings.DEFAULT_REFERER = data.default_referer
    if data.backend_url is not None:
        settings.BACKEND_URL = data.backend_url
    if data.timezone:
        settings.TIMEZONE = data.timezone
    if data.allowed_admin_emails is not None:
        if isinstance(data.allowed_admin_emails, list):
            settings.ALLOWED_ADMIN_EMAILS = ",".join(str(x).strip().lower() for x in data.allowed_admin_emails if str(x).strip())
        else:
            settings.ALLOWED_ADMIN_EMAILS = str(data.allowed_admin_emails)
    if settings.DB_BACKEND.lower() == "firestore":
        from app.db.firestore_sync import firestore_sync
        firestore_sync.mark_dirty({"settings"}, immediate=True)
    return {"message": "Settings saved successfully"}

@router.get("/api/dashboard/scheduler/info")
async def get_scheduler_info():
    from app.services.scheduler import scheduler_service
    return scheduler_service.get_clock_info()

@router.post("/api/dashboard/schedules/{schedule_id}/run")
async def run_schedule_now(schedule_id: int, db: Session = Depends(get_db)):
    from app.db.models import SyncSchedule
    from app.services.scheduler import scheduler_service
    if settings.DB_BACKEND.lower() == "firestore":
        from app.db.firestore_sync import firestore_sync
        firestore_sync.poll_remote_changes()
        db.expire_all()
    sched = db.query(SyncSchedule).filter(SyncSchedule.id == schedule_id).first()
    if not sched:
        raise HTTPException(status_code=404, detail="Schedule not found")
    ok = scheduler_service.trigger_schedule_obj(sched)
    if not ok:
        raise HTTPException(status_code=500, detail="Scheduler event loop is not initialized")
    return {"message": f"Schedule #{schedule_id} ({sched.time} - {sched.sources}) started in background"}

@router.post("/api/dashboard/firestore/sync-now")
async def firestore_sync_now():
    if settings.DB_BACKEND.lower() != "firestore":
        return {"message": "Firestore backend is not active", "backend": settings.DB_BACKEND}
    from app.db.firestore_sync import firestore_sync
    flushed = firestore_sync.flush_dirty()
    pulled = firestore_sync.poll_remote_changes()
    return {"message": "Firestore sync completed", "flushed_ops": flushed, "pulled_remote": pulled}

@router.get("/api/dashboard/schedules")
async def get_schedules(db: Session = Depends(get_db)):
    from app.db.models import SyncSchedule, Series
    schedules = db.query(SyncSchedule).order_by(SyncSchedule.time.asc()).all()
    
    results = []
    for s in schedules:
        sids = [int(sid) for sid in s.series_ids.split(",") if sid.strip().isdigit()] if s.series_ids else []
        series_details = []
        if sids:
            series_objs = db.query(Series.id, Series.title).filter(Series.id.in_(sids)).all()
            series_details = [{"id": sobj.id, "title": sobj.title} for sobj in series_objs]
        
        results.append({
            "id": s.id,
            "time": s.time,
            "sources": [src.strip() for src in s.sources.split(",") if src.strip()],
            "sync_movies": bool(s.sync_movies),
            "sync_series": bool(s.sync_series),
            "max_pages": s.max_pages,
            "enabled": bool(s.enabled),
            "series_ids": sids,
            "series_details": series_details
        })
    return results

@router.post("/api/dashboard/schedules")
async def create_schedule(data: ScheduleSchema, db: Session = Depends(get_db)):
    from app.db.models import SyncSchedule
    import re
    if not re.match(r"^\d{2}:\d{2}$", data.time):
        raise HTTPException(status_code=400, detail="Invalid time format. Use HH:MM.")
    
    sources_str = ",".join(data.sources)
    series_ids_str = ",".join(str(sid) for sid in data.series_ids) if data.series_ids else None
    
    sched = SyncSchedule(
        time=data.time,
        sources=sources_str,
        sync_movies=1 if data.sync_movies else 0,
        sync_series=1 if data.sync_series else 0,
        max_pages=data.max_pages,
        enabled=1 if data.enabled else 0,
        series_ids=series_ids_str
    )
    db.add(sched)
    db.commit()
    db.refresh(sched)
    return {"message": "Sync schedule created successfully", "schedule_id": sched.id}

@router.delete("/api/dashboard/schedules/{schedule_id}")
async def delete_schedule(schedule_id: int, db: Session = Depends(get_db)):
    from app.db.models import SyncSchedule
    sched = db.query(SyncSchedule).filter(SyncSchedule.id == schedule_id).first()
    if not sched:
        raise HTTPException(status_code=404, detail="Schedule not found")
    db.delete(sched)
    db.commit()
    return {"message": "Sync schedule deleted successfully"}

@router.put("/api/dashboard/schedules/{schedule_id}")
async def update_schedule(schedule_id: int, data: ScheduleSchema, db: Session = Depends(get_db)):
    from app.db.models import SyncSchedule
    import re
    if not re.match(r"^\d{2}:\d{2}$", data.time):
        raise HTTPException(status_code=400, detail="Invalid time format. Use HH:MM.")
    
    sched = db.query(SyncSchedule).filter(SyncSchedule.id == schedule_id).first()
    if not sched:
        raise HTTPException(status_code=404, detail="Schedule not found")
        
    sources_str = ",".join(data.sources)
    series_ids_str = ",".join(str(sid) for sid in data.series_ids) if data.series_ids else None
    
    sched.time = data.time
    sched.sources = sources_str
    sched.sync_movies = 1 if data.sync_movies else 0
    sched.sync_series = 1 if data.sync_series else 0
    sched.max_pages = data.max_pages
    sched.enabled = 1 if data.enabled else 0
    sched.series_ids = series_ids_str
    
    db.commit()
    return {"message": "Sync schedule updated successfully"}


@router.put("/api/dashboard/schedules/{schedule_id}/toggle")
async def toggle_schedule(schedule_id: int, db: Session = Depends(get_db)):
    from app.db.models import SyncSchedule
    sched = db.query(SyncSchedule).filter(SyncSchedule.id == schedule_id).first()
    if not sched:
        raise HTTPException(status_code=404, detail="Schedule not found")
    sched.enabled = 0 if sched.enabled else 1
    db.commit()
    return {"message": "Sync schedule status updated successfully", "enabled": bool(sched.enabled)}


# --- Custom Sources CRUD ---

@router.get("/api/dashboard/custom_sources")
async def get_custom_sources(db: Session = Depends(get_db)):
    sources = db.query(CustomSource).order_by(CustomSource.id.asc()).all()
    return [
        {
            "id": s.id,
            "name": s.name,
            "display_name": s.display_name,
            "type": s.type,
            "url": s.url,
            "username": s.username or "",
            "password": s.password or "",
            "item_selector": s.item_selector or "",
            "title_selector": s.title_selector or "",
            "link_selector": s.link_selector or "",
            "image_selector": s.image_selector or "",
            "next_selector": s.next_selector or "",
            "ruleset_yaml": s.ruleset_yaml or "",
            "requires_resolver": bool(s.requires_resolver),
            "enabled": bool(s.enabled)
        } for s in sources
    ]

def _sync_categories_with_custom_source(db: Session, source: CustomSource, old_url: str = None, old_name: str = None):
    """Keeps Category.source and Category.target_url synchronized when a CustomSource is created or edited."""
    from urllib.parse import urlparse, urlunparse

    if old_name and old_name != source.name:
        db.query(Category).filter(Category.source == old_name).update({Category.source: source.name})
        db.query(Movie).filter(Movie.source == old_name).update({Movie.source: source.name})
        db.query(Series).filter(Series.source == old_name).update({Series.source: source.name})
        db.query(Channel).filter(Channel.source == old_name).update({Channel.source: source.name})

    cats = db.query(Category).filter(Category.source == source.name).all()
    new_url = (source.url or "").strip()

    # Auto-create a default category for brand-new HTML custom sources so syncing works immediately
    if not cats and source.type == "html" and new_url:
        inferred_type = "series" if ("series" in new_url.lower() or "مسلسل" in (source.display_name or "")) else "movie"
        existing_same_name = db.query(Category).filter(Category.name == source.display_name).first()
        cat_name = source.display_name if not existing_same_name else f"{source.display_name} ({source.name})"
        db.add(Category(
            name=cat_name,
            source=source.name,
            type=inferred_type,
            target_url=new_url,
            sync_subtitles=0,
        ))
        return

    if not new_url or not cats:
        return

    old_clean = (old_url or "").strip().rstrip("/")
    new_p = urlparse(new_url)
    new_is_root = (new_p.path.rstrip("/") == "") and not new_p.query

    for cat in cats:
        c_url = (cat.target_url or "").strip()
        if not c_url or (old_clean and c_url.rstrip("/") == old_clean):
            cat.target_url = new_url
        elif len(cats) == 1 and not new_is_root:
            cat.target_url = new_url
        elif new_p.scheme and new_p.netloc and old_url and old_clean != new_url.rstrip("/"):
            cp = urlparse(c_url)
            if cp.netloc and cp.netloc.lower() != new_p.netloc.lower():
                cat.target_url = urlunparse((new_p.scheme, new_p.netloc, cp.path, cp.params, cp.query, cp.fragment))


@router.post("/api/dashboard/custom_sources")
async def create_custom_source(data: CustomSourceSchema, db: Session = Depends(get_db)):
    existing = db.query(CustomSource).filter(CustomSource.name == data.name).first()
    if existing:
        raise HTTPException(status_code=400, detail="Custom source identifier name already exists")
    
    source = CustomSource(
        name=data.name,
        display_name=data.display_name,
        type=data.type,
        url=data.url,
        username=data.username,
        password=data.password,
        item_selector=data.item_selector,
        title_selector=data.title_selector,
        link_selector=data.link_selector,
        image_selector=data.image_selector,
        next_selector=data.next_selector,
        ruleset_yaml=data.ruleset_yaml,
        requires_resolver=1 if data.requires_resolver else 0,
        enabled=1 if data.enabled else 0
    )
    db.add(source)
    db.flush()
    _sync_categories_with_custom_source(db, source)
    db.commit()
    db.refresh(source)
    return {"message": "Custom source created successfully", "source_id": source.id}

@router.put("/api/dashboard/custom_sources/{source_id}")
async def update_custom_source(source_id: int, data: CustomSourceSchema, db: Session = Depends(get_db)):
    source = db.query(CustomSource).filter(CustomSource.id == source_id).first()
    if not source:
        raise HTTPException(status_code=404, detail="Custom source not found")
        
    old_url = source.url
    old_name = source.name

    source.name = data.name
    source.display_name = data.display_name
    source.type = data.type
    source.url = data.url
    source.username = data.username
    source.password = data.password
    if data.item_selector is not None or data.ruleset_yaml:
        source.item_selector = data.item_selector
        source.title_selector = data.title_selector
        source.link_selector = data.link_selector
        source.image_selector = data.image_selector
        source.next_selector = data.next_selector
    source.ruleset_yaml = data.ruleset_yaml
    source.requires_resolver = 1 if data.requires_resolver else 0
    source.enabled = 1 if data.enabled else 0
    
    _sync_categories_with_custom_source(db, source, old_url=old_url, old_name=old_name)
    db.commit()
    return {"message": "Custom source and linked categories updated successfully"}

@router.delete("/api/dashboard/custom_sources/{source_id}")
async def delete_custom_source(source_id: int, db: Session = Depends(get_db)):
    source = db.query(CustomSource).filter(CustomSource.id == source_id).first()
    if not source:
        raise HTTPException(status_code=404, detail="Custom source not found")
        
    db.delete(source)
    db.commit()
    return {"message": "Custom source deleted successfully"}

