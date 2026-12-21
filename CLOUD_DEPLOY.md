# 100% Free ($0/month) Cloud Deployment Guide — Pro IPTV + Firestore

Your database (**Cloud Firestore**) and Admin Dashboard (**https://iptv-st.web.app**) are already running in the cloud for **$0/month** on Firebase Spark Free Tier.

Because Firebase Hosting (free tier) only serves static files and cannot run Python/Playwright/Xtream `/player_api.php`, deploy the included `Dockerfile` to a **$0/month cloud container host** so you **never need to run your computer or use a local IP (`192.168.x.x`)**.

---

## Recommended #1: Hugging Face Spaces (100% Free, 16 GB RAM, 2 vCPU, No Credit Card)

Unlike Render/Koyeb (512 MB RAM, which often runs out of memory with Playwright Chromium), **Hugging Face Spaces Docker** gives you **2 vCPU + 16 GB RAM + 50 GB disk for $0/month with no credit card required**.

### Steps (takes ~3 minutes):
1. Create a free account at **https://huggingface.co/join** (or sign in).
2. Create a new Space at **https://huggingface.co/new-space**:
   - **Space name:** e.g. `iptv-pro`
   - **SDK:** Choose **Docker** -> **Blank**
   - **Hardware:** **CPU basic — 2 vCPU, 16 GB RAM (Free)**
   - **Visibility:** Public *(required so IPTV Smarters can reach `/player_api.php` without a Hugging Face token; your Xtream API is still protected by your Firestore usernames/passwords!)*
3. In your new Space, upload (or `git push`) these files from this folder:
   - `Dockerfile`
   - `.dockerignore`
   - `requirements.txt`
   - `run.py`
   - `app/` folder
   - Edit the Space's `README.md` top YAML header to make sure it has:
     ```yaml
     ---
     title: IPTV Pro
     sdk: docker
     app_port: 7860
     ---
     ```
4. Wait ~2–3 minutes for the Docker build to finish. Your permanent public HTTPS Xtream URL will be:
   ```
   https://<your-hf-username>-iptv-pro.hf.space
   ```
   *(Direct Space URL — NOT the `huggingface.co/spaces/...` webpage URL!)*

5. **Connect IPTV Smarters (no computer needed!):**
   - **Server URL:** `https://<your-hf-username>-iptv-pro.hf.space`
   - **Username / Password:** `admin` / `admin` (or `test` / `test`, or any user you add on `https://iptv-st.web.app`)

6. **Connect Your Firebase Dashboard (`https://iptv-st.web.app`):**
   - Open **Server Settings** -> set **Python Backend Worker URL** to `https://<your-hf-username>-iptv-pro.hf.space` -> click **Save Server Settings**.
   - Now remote Playwright crawlers, stream previews, and Firestore sync all run 100% in the cloud!

7. **Optional — Keep Awake 24/7 for $0:**
   - Free Hugging Face Spaces sleep after 48 hours of inactivity. Create a free monitor at **https://uptimerobot.com** or **https://cron-job.org** to ping `https://<your-hf-username>-iptv-pro.hf.space/` once every 12 hours.

---

## Alternative Free Options (Same `Dockerfile`)

| Host | Free Spec | Credit Card? | Notes |
|---|---|---|---|
| **Hugging Face Spaces (Docker)** | **2 vCPU, 16 GB RAM** | **No** | Best for Playwright + streaming; sleeps after 48h idle (easy free ping) |
| **Render.com** (`render.yaml` included) | 0.1 vCPU, 512 MB RAM | No | 1-click GitHub deploy; 512 MB RAM is tight for Playwright, sleeps after 15m |
| **Oracle Cloud Always Free** | **4 ARM OCPU, 24 GB RAM, 10 TB/mo** | Card verify ($0 charged) | Never sleeps; full Linux VM (`docker build && docker run`) |
