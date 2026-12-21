from sqlalchemy import Column, Integer, String, DateTime, ForeignKey, Text
from sqlalchemy.orm import relationship, DeclarativeBase
from datetime import datetime

class Base(DeclarativeBase):
    pass

class Category(Base):
    __tablename__ = "categories"
    
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, unique=True, index=True)
    source = Column(String) # 'egydead', 'tukcam', etc.
    type = Column(String, default="movie") # 'movie', 'series', or 'live'
    order = Column(Integer, default=0)
    target_url = Column(String, nullable=True)
    sync_subtitles = Column(Integer, default=0) # 0 or 1
    
    movies = relationship("Movie", back_populates="category")
    channels = relationship("Channel", back_populates="category", cascade="all, delete-orphan")

class CustomSource(Base):
    __tablename__ = "custom_sources"
    
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, unique=True, index=True)
    display_name = Column(String)
    type = Column(String)  # 'html', 'xtream', 'm3u'
    url = Column(String)
    username = Column(String, nullable=True)
    password = Column(String, nullable=True)
    
    # CSS Selectors for HTML scraper
    item_selector = Column(String, nullable=True)
    title_selector = Column(String, nullable=True)
    link_selector = Column(String, nullable=True)
    image_selector = Column(String, nullable=True)
    next_selector = Column(String, nullable=True)
    ruleset_yaml = Column(Text, nullable=True)
    
    requires_resolver = Column(Integer, default=1) # 0 or 1
    enabled = Column(Integer, default=1) # 0 or 1

class Movie(Base):
    __tablename__ = "movies"
    
    id = Column(Integer, primary_key=True, index=True)
    title = Column(String, index=True)
    stream_url = Column(String) # The source landing page or direct URL
    thumbnail = Column(String)
    category_id = Column(Integer, ForeignKey("categories.id"))
    source = Column(String)     # 'egydead', 'tukcam'
    external_id = Column(String) # The ID on the original site
    added_at = Column(DateTime, default=datetime.utcnow)
    year = Column(String, nullable=True)
    rating = Column(String, nullable=True)
    plot = Column(Text, nullable=True)
    genre = Column(String, nullable=True)
    container_extension = Column(String, nullable=True, default="mp4")
    subtitle_url = Column(String, nullable=True) # URL or local path to subtitle file
    
    category = relationship("Category", back_populates="movies")


class Series(Base):
    __tablename__ = "series"
    
    id = Column(Integer, primary_key=True, index=True)
    title = Column(String, index=True)
    plot = Column(Text, nullable=True)
    cover = Column(String, nullable=True)
    rating = Column(String, nullable=True)
    genre = Column(String, nullable=True)
    releaseDate = Column(String, nullable=True)
    category_id = Column(Integer, ForeignKey("categories.id"))
    stream_url = Column(String, nullable=True)
    source = Column(String)     # 'egydead', 'tukcam'
    external_id = Column(String, unique=True, index=True)
    last_modified = Column(Integer, nullable=True)
    
    category = relationship("Category")
    episodes = relationship("Episode", back_populates="series", cascade="all, delete-orphan")


class Episode(Base):
    __tablename__ = "episodes"
    
    id = Column(Integer, primary_key=True, index=True)
    series_id = Column(Integer, ForeignKey("series.id"), index=True)
    title = Column(String)
    season_number = Column(Integer)
    episode_number = Column(Integer)
    stream_url = Column(String) # Watch landing page or direct resolved URL
    thumbnail = Column(String, nullable=True) # Episode card thumbnail
    external_id = Column(String, unique=True, index=True)
    added_at = Column(DateTime, default=datetime.utcnow)
    container_extension = Column(String, default="mp4")
    plot = Column(Text, nullable=True)
    rating = Column(String, nullable=True)
    duration = Column(String, nullable=True)
    
    series = relationship("Series", back_populates="episodes")


class Channel(Base):
    __tablename__ = "channels"
    
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, index=True)
    stream_url = Column(String)
    logo = Column(String, nullable=True)
    category_id = Column(Integer, ForeignKey("categories.id"))
    source = Column(String, nullable=True)      # e.g., 'm3u_ara' or 'manual'
    external_id = Column(String, nullable=True)  # unique identifier if any
    channel_number = Column(Integer, nullable=True)
    added_at = Column(DateTime, default=datetime.utcnow)
    
    category = relationship("Category", back_populates="channels")


class SyncSchedule(Base):
    __tablename__ = "sync_schedules"
    
    id = Column(Integer, primary_key=True, index=True)
    time = Column(String, nullable=False)           # "HH:MM" e.g., "04:30"
    sources = Column(String, nullable=False)        # "cimanow,egydead,tukcam"
    sync_movies = Column(Integer, default=1)        # 0 or 1
    sync_series = Column(Integer, default=1)        # 0 or 1
    max_pages = Column(Integer, default=5)
    enabled = Column(Integer, default=1)            # 0 or 1
    series_ids = Column(String, nullable=True)      # comma-separated string of series IDs e.g. "12,34,56"


class User(Base):
    __tablename__ = "users"
    
    id = Column(Integer, primary_key=True, index=True)
    username = Column(String, unique=True, index=True, nullable=False)
    password = Column(String, nullable=False) # Plaintext is fine/required for player_api, since players pass password in plaintext
    role = Column(String, default="stream_user") # "admin" or "stream_user"
    status = Column(String, default="Active") # "Active", "Disabled"
    exp_date = Column(String, nullable=True) # Expiry Unix timestamp (as string/int) for stream_user
    max_connections = Column(Integer, default=1)
    created_at = Column(DateTime, default=datetime.utcnow)

