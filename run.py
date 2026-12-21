import warnings
warnings.filterwarnings("ignore", message=".*urllib3.*")
warnings.filterwarnings("ignore", category=DeprecationWarning)

import uvicorn
import sys
import asyncio
import os

# Ensure working directory is always the project root
os.chdir(os.path.dirname(os.path.abspath(__file__)))

# Set Windows Policy and Output Encoding before ANY loop creation
if sys.platform == 'win32':
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='backslashreplace')
        sys.stderr.reconfigure(encoding='utf-8', errors='backslashreplace')
    except (AttributeError, Exception):
        pass

from app.main import app
from app.core.config import settings

if __name__ == "__main__":
    port = int(os.environ.get("PORT", settings.PORT))
    print(f"Starting {settings.APP_NAME} on {settings.HOST}:{port} (backend={settings.DB_BACKEND})")
    # Professional Logging to file
    uvicorn.run(
        "app.main:app",
        host=settings.HOST,
        port=port,
        reload=False, # Disable reload for stability on Windows with Playwright
        loop="asyncio",
        log_level="info",
        access_log=True,
        proxy_headers=True,
        forwarded_allow_ips="*",
    )
