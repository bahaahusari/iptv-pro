# Pro IPTV — Firebase Firestore & Hosting Setup (Spark Free Tier)

This project is configured for **Hybrid Firebase Firestore Free Tier** operation on project `iptv-st`:

- **Web Admin Dashboard (Firebase Hosting)**: `https://iptv-st.web.app` (`web/`) talks directly to Cloud Firestore via the Firebase Web SDK — all CRUD works without running a Python server.
- **Python Backend (`run.py`)**: Uses Cloud Firestore as its database (bootstrapping into an in-memory SQLite engine at startup, flushing only dirty chunks on changes, and polling `iptv_meta/state` every 30s for edits made from the Web Dashboard) while keeping **Xtream `/player_api.php`**, **Playwright scrapers**, **subtitle sync**, and **stream proxying** working.

## Free-Tier Quota Design

All **~94,097 rows** from `iptv_pro.db` are packed into **~140 compact Firestore documents** (max ~410 KB per document, well under Firestore's 1 MiB limit, with `payload` exempted from indexing in `firestore.indexes.json`):

| Collection | Docs | Purpose |
|---|---|---|
| `iptv_meta` | 9 | `state` (stats, versions, next IDs), `categories`, `channels`, `custom_sources`, `sync_schedules`, `users`, `settings`, `episode_index`, `sync_status` |
| `iptv_movie_chunks` | ~63 | Movies packed at <=420 KB JSON per doc |
| `iptv_series_chunks` | ~3 | TV series packed at <=420 KB JSON per doc |
| `iptv_episode_chunks` | ~65 | Episodes grouped by `series_id`, <=420 KB JSON per doc |

**Spark Free Tier Usage:**
- Full migration: **~140 writes** (0.7% of 20,000 daily writes)
- Total storage: **~55 MB** (5.4% of 1 GiB free storage)
- Opening Dashboard Overview: **~3 reads** (out of 50,000 daily reads)
- Viewing Episodes of a Series: **1–2 reads** (targeted via `iptv_meta/episode_index`)
- Python backend remote-change check: **1 read every 30s** (~2,880 reads/day max)

## One-Time Activation & Data Migration

1. **Enable Cloud Firestore & Google Sign-In in Firebase Console**:
   - **Firestore**: Open https://console.firebase.google.com/project/iptv-st/firestore -> click **Create database** -> **Standard edition** -> select your region (e.g. `eur3` or `nam5`) -> click **Create**.
   - **Google Sign-In**: Open https://console.firebase.google.com/project/iptv-st/authentication/providers -> click **Get started** (if first time) -> select **Google** -> toggle **Enable** -> pick your support email (`bahaa.hosary@gmail.com`) -> click **Save**.
   - `iptv-st.web.app` and `localhost` are authorized automatically by Firebase Auth. Authorized admin emails default to `bahaa.hosary@gmail.com` (editable in **Dashboard -> Server Settings**).

2. **Deploy Firestore rules, indexes, and Hosting**:
   ```powershell
   firebase deploy --project iptv-st
   ```

3. **Migrate your existing `iptv_pro.db` data to Firestore**:
   ```powershell
   .\venv\Scripts\python.exe migrate_to_firestore.py
   ```
   *(You can preview counts first with `--dry-run`.)*

4. **Start the Python backend (now backed by Firestore)**:
   ```powershell
   .\venv\Scripts\python.exe run.py
   ```
   - To fall back to local SQLite at any time, set `DB_BACKEND=sqlite` in `.env`.

5. **Open the Hosted Firebase Web Dashboard**:
   - Visit `https://iptv-st.web.app` and sign in with your admin username/password from `users`.
   - *(Optional)* To trigger Playwright crawlers or play proxied streams from the hosted dashboard, open **Server Settings** and set **Python Backend Worker URL** (e.g. `http://localhost:8000` or your tunnel/VPS URL).

## Security Hardening (Recommended for Production)

`firestore.rules` is initially open to your project's Web SDK and Python REST client so migration works immediately. Once verified:
1. Enable **Email/Password** sign-in in Firebase Console -> Authentication and create an admin auth account.
2. Add `FIREBASE_AUTH_EMAIL` and `FIREBASE_AUTH_PASSWORD` to `.env` (see `.env.example`).
3. Update `firestore.rules` to `allow read, write: if request.auth != null;` and run `firebase deploy --only firestore:rules --project iptv-st`.
