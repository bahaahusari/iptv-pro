import os
from pydantic_settings import BaseSettings

class Settings(BaseSettings):
    APP_NAME: str = "Pro IPTV Server"
    DEBUG: bool = True
    PORT: int = 8000
    HOST: str = "0.0.0.0"
    
    # Database backend: "firestore" (default) or "sqlite"
    DB_BACKEND: str = "firestore"
    DATABASE_URL: str = "sqlite:///./iptv_pro.db"
    
    # Firebase / Firestore Web SDK configuration (Spark Free Tier)
    FIREBASE_API_KEY: str = "AIzaSyDm5NYx8B6GjMKECP4BrYmgODp7IPX_usE"
    FIREBASE_AUTH_DOMAIN: str = "iptv-st.firebaseapp.com"
    FIREBASE_PROJECT_ID: str = "iptv-st"
    FIREBASE_STORAGE_BUCKET: str = "iptv-st.firebasestorage.app"
    FIREBASE_MESSAGING_SENDER_ID: str = "626711999619"
    FIREBASE_APP_ID: str = "1:626711999619:web:1a38a014ac885dca0457b6"
    FIREBASE_DATABASE_ID: str = "(default)"
    
    # Optional Firebase Auth / Service Account credentials for locked-down Firestore rules
    FIREBASE_SERVICE_ACCOUNT: str = ""
    FIREBASE_AUTH_EMAIL: str = ""
    FIREBASE_AUTH_PASSWORD: str = ""
    
    # Firestore free-tier sync tuning
    FIRESTORE_POLL_INTERVAL_SECONDS: int = 30
    FIRESTORE_FLUSH_DEBOUNCE_SECONDS: float = 2.0
    FIRESTORE_MAX_CHUNK_BYTES: int = 420000
    
    # Cloud Worker & Scheduler settings (persisted in iptv_meta/settings)
    BACKEND_URL: str = "https://iptv-pro-0ek3.onrender.com"
    TIMEZONE: str = "Asia/Jerusalem"
    ALLOWED_ADMIN_EMAILS: str = "bahaa.hosary@gmail.com"
    
    # Scraper Settings
    USER_AGENT: str = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36"
    DEFAULT_REFERER: str = "https://streamruby.com/"
    
    # Xtream Auth
    XTREAM_USER: str = ""
    XTREAM_PASS: str = ""
    
    # Scaling
    MAX_WORKERS: int = 10
    
    # Subtitles
    SUBDL_API_KEY: str = ""

    class Config:
        env_file = ".env"
        extra = "ignore"


settings = Settings()
