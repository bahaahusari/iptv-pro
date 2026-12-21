import asyncio
import sys
import os
import warnings

warnings.filterwarnings("ignore", message=".*urllib3.*")
warnings.filterwarnings("ignore", category=DeprecationWarning)

# Professional Windows Proactor Event Loop Fix
# This MUST be set before any other imports that might trigger loop creation
if sys.platform == 'win32':
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.WindowsProactorEventLoopPolicy().new_event_loop()
        asyncio.set_event_loop(loop)
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='backslashreplace')
        sys.stderr.reconfigure(encoding='utf-8', errors='backslashreplace')
    except (AttributeError, Exception):
        pass

import uvicorn
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from .api import xtream, dashboard
from .db.session import init_db, SessionLocal
from .db.firestore_sync import firestore_sync
from .services.sync_manager import sync_manager
from .services.scheduler import scheduler_service
from .core.config import settings

from contextlib import asynccontextmanager

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Silence spammy /api/dashboard/sync/status poll logs
    import logging
    class SyncStatusFilter(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            return "/api/dashboard/sync/status" not in record.getMessage()

    logging.getLogger("uvicorn.access").addFilter(SyncStatusFilter())

    # Initialize DB (bootstraps from Firestore when DB_BACKEND == 'firestore')
    init_db()
    if settings.DB_BACKEND.lower() == "firestore":
        firestore_sync.start_background_poller()
    
    # Start sync scheduler
    loop = asyncio.get_running_loop()
    scheduler_service.set_loop(loop)
    scheduler_service.start()
    
    print(f"IPTV Server started (backend={settings.DB_BACKEND}). Sync scheduler initialized.")
    
    yield
    # Cleanup task if running
    try:
        from .services.streaming import streaming_service
        await streaming_service.close()
    except Exception as e:
        print(f"Error closing streaming_service: {e}")
    sync_manager.stop_sync()
    scheduler_service.stop()
    if settings.DB_BACKEND.lower() == "firestore":
        firestore_sync.stop()

app = FastAPI(title=settings.APP_NAME, lifespan=lifespan)

# Allow Firebase Hosting Web Dashboard (iptv-st.web.app) & local dev origins to reach crawler/stream APIs
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://iptv-st.web.app",
        "https://iptv-st.firebaseapp.com",
        "http://localhost:5000",
        "http://127.0.0.1:5000",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "*",
    ],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)



@app.get("/")
async def root():
    loop = asyncio.get_running_loop()
    loop_type = type(loop).__name__
    return {
        "message": settings.APP_NAME + " is running",
        "loop": loop_type,
        "os": sys.platform,
        "dashboard": "/dashboard"
    }

# Include Routers
app.include_router(dashboard.router)
app.include_router(xtream.router)

if __name__ == "__main__":
    uvicorn.run("app.main:app", host=settings.HOST, port=settings.PORT, reload=True)

