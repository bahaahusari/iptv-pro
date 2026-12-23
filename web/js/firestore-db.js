/**
 * Free-Tier-Optimized Firestore Data Engine & Hybrid API Router for Pro IPTV Web App.
 *
 * - Reads & writes directly to Cloud Firestore via Firebase Web SDK (v11).
 * - Uses the chunked schema (<=420 KB JSON per doc) so 94k+ records live in ~140 docs.
 * - Caches loaded chunks in memory keyed by state.chunk_versions to minimize daily reads.
 * - Bridges crawler/sync & stream proxy calls to an optional Python Backend Worker URL
 *   (configured in Server Settings -> Backend Worker URL) while keeping 100% of CRUD
 *   working purely on Firebase Hosting + Firestore Spark Free Tier.
 */
import {
  doc,
  getDoc,
  setDoc,
  deleteDoc,
  writeBatch,
} from "https://www.gstatic.com/firebasejs/11.6.1/firebase-firestore.js";
import {
  signInWithPopup,
  signInWithRedirect,
  getRedirectResult,
  signOut,
} from "https://www.gstatic.com/firebasejs/11.6.1/firebase-auth.js";
import { db, auth, googleProvider } from "./firebase-config.js";

const DEFAULT_ADMIN_EMAILS = ["bahaa.hosary@gmail.com"];
const DEFAULT_BACKEND_URL = "https://iptv-pro-0ek3.onrender.com";

const META = "iptv_meta";
const MOVIE_CHUNKS = "iptv_movie_chunks";
const SERIES_CHUNKS = "iptv_series_chunks";
const EPISODE_CHUNKS = "iptv_episode_chunks";
const MAX_CHUNK_BYTES = 420000;
const SESSION_KEY = "iptv_firebase_admin_session";
const BACKEND_URL_KEY = "iptv_python_backend_url";

const originalFetch = window.fetch.bind(window);

function nowIso() {
  return new Date().toISOString();
}

function utf8ByteLength(str) {
  return new TextEncoder().encode(str).length;
}

function quickHash(str) {
  let h1 = 0xdeadbeef ^ str.length;
  let h2 = 0x41c6ce57 ^ str.length;
  for (let i = 0; i < str.length; i++) {
    const ch = str.charCodeAt(i);
    h1 = Math.imul(h1 ^ ch, 2654435761);
    h2 = Math.imul(h2 ^ ch, 1597334677);
  }
  h1 = Math.imul(h1 ^ (h1 >>> 16), 2246822507) ^ Math.imul(h2 ^ (h2 >>> 13), 3266489909);
  h2 = Math.imul(h2 ^ (h2 >>> 16), 2246822507) ^ Math.imul(h1 ^ (h1 >>> 13), 3266489909);
  return (4294967296 * (2097151 & h2) + (h1 >>> 0)).toString(16);
}

function makeJsonResponse(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

// --- In-memory Cache (prevents redundant Firestore reads during a session) ---
const cache = {
  state: null,
  stateFetchedAt: 0,
  loadedVersions: {},
  categories: null,
  channels: null,
  custom_sources: null,
  sync_schedules: null,
  users: null,
  settings: null,
  episode_index: null,
  // Chunked stores: chunkId -> array of items
  movieChunks: null, // Map<chunkId, Array>
  movieIndex: null,  // Map<movieId, chunkId>
  seriesChunks: null, // Map<chunkId, Array>
  seriesIndex: null,  // Map<seriesId, chunkId>
  episodeChunks: new Map(), // Lazy per-chunk cache: chunkId -> Array
  syncStatus: null,
  syncStatusFetchedAt: 0,
  backendOnline: false,
  firestoreReads: 0,
  firestoreWrites: 0,
};

function trackRead(n = 1) {
  cache.firestoreReads += n;
  window.dispatchEvent(new CustomEvent("iptv-firestore-metrics", {
    detail: { reads: cache.firestoreReads, writes: cache.firestoreWrites, backendOnline: cache.backendOnline },
  }));
}

function trackWrite(n = 1) {
  cache.firestoreWrites += n;
  window.dispatchEvent(new CustomEvent("iptv-firestore-metrics", {
    detail: { reads: cache.firestoreReads, writes: cache.firestoreWrites, backendOnline: cache.backendOnline },
  }));
}

export function getBackendUrl() {
  const local = (localStorage.getItem(BACKEND_URL_KEY) || "").trim().replace(/\/+$/, "");
  const remote = (cache.settings && cache.settings.backend_url ? String(cache.settings.backend_url) : "").trim().replace(/\/+$/, "");
  // If localStorage still holds a stale localhost URL while Firestore has a cloud HTTPS URL, prefer the cloud URL
  if (local && (!local.includes("localhost") && !local.includes("127.0.0.1"))) return local;
  if (remote) return remote;
  if (local) return local;
  return DEFAULT_BACKEND_URL;
}

export function setBackendUrl(url) {
  const clean = (url || "").trim().replace(/\/+$/, "");
  if (clean) localStorage.setItem(BACKEND_URL_KEY, clean);
  else localStorage.removeItem(BACKEND_URL_KEY);
}

export function getSessionUser() {
  try {
    const raw = sessionStorage.getItem(SESSION_KEY) || localStorage.getItem(SESSION_KEY);
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}

export function setSessionUser(user) {
  const raw = JSON.stringify({
    id: user.id || 1,
    username: user.username,
    password: user.password || "",
    role: user.role || "admin",
    email: user.email || "",
    displayName: user.displayName || user.username || "",
    photoURL: user.photoURL || "",
    authProvider: user.authProvider || "password",
  });
  sessionStorage.setItem(SESSION_KEY, raw);
  localStorage.setItem(SESSION_KEY, raw);
}

export function clearSessionUser() {
  sessionStorage.removeItem(SESSION_KEY);
  localStorage.removeItem(SESSION_KEY);
}

function normalizeEmailList(val) {
  if (Array.isArray(val)) {
    return val.map((e) => String(e || "").trim().toLowerCase()).filter(Boolean);
  }
  if (typeof val === "string") {
    return val.split(",").map((e) => e.trim().toLowerCase()).filter(Boolean);
  }
  return [...DEFAULT_ADMIN_EMAILS];
}

async function getAllowedAdminEmails() {
  try {
    const s = cache.settings || (await fsGetDoc(META, "settings"));
    if (s) cache.settings = s;
    if (s && s.allowed_admin_emails && s.allowed_admin_emails.length) {
      return normalizeEmailList(s.allowed_admin_emails);
    }
  } catch (err) {
    console.warn("Could not load allowed_admin_emails from Firestore, using default:", err);
  }
  return [...DEFAULT_ADMIN_EMAILS];
}

async function finalizeGoogleUser(firebaseUser) {
  const email = (firebaseUser.email || "").trim().toLowerCase();
  if (!email) {
    await signOut(auth).catch(() => {});
    throw new Error("Google account did not return an email address.");
  }

  const allowedEmails = await getAllowedAdminEmails();
  let users = [];
  try {
    await ensureState();
    users = await loadMetaList("users", true);
  } catch (err) {
    // Allow Google admin login even if Firestore isn't initialized yet so error can be shown cleanly
    console.warn("Firestore users check skipped during Google login:", err);
  }

  const matchedAdmin = users.find(
    (u) => (u.username || "").trim().toLowerCase() === email && u.role === "admin" && u.status === "Active"
  );
  const isAllowed = allowedEmails.includes(email) || Boolean(matchedAdmin);

  if (!isAllowed) {
    await signOut(auth).catch(() => {});
    throw new Error(`Access denied: ${email} is not in the authorized admin emails list.`);
  }

  // Use matching admin user or first active admin's Xtream credentials so stream preview works
  const streamAdmin =
    matchedAdmin ||
    users.find((u) => u.role === "admin" && u.status === "Active") || {
      id: 1,
      username: email,
      password: "",
      role: "admin",
    };

  setSessionUser({
    id: streamAdmin.id,
    username: streamAdmin.username,
    password: streamAdmin.password || "",
    role: "admin",
    email,
    displayName: firebaseUser.displayName || email,
    photoURL: firebaseUser.photoURL || "",
    authProvider: "google",
  });

  return { message: "Signed in with Google", redirect: "/dashboard.html", email };
}

export async function loginWithGoogle() {
  try {
    const result = await signInWithPopup(auth, googleProvider);
    return await finalizeGoogleUser(result.user);
  } catch (err) {
    if (err && (err.code === "auth/popup-blocked" || err.code === "auth/operation-not-supported-in-this-environment")) {
      await signInWithRedirect(auth, googleProvider);
      return null;
    }
    throw err;
  }
}

export async function checkGoogleRedirectLogin() {
  try {
    const result = await getRedirectResult(auth);
    if (result && result.user) {
      return await finalizeGoogleUser(result.user);
    }
  } catch (err) {
    throw err;
  }
  return null;
}

export function clearMemoryCache() {
  cache.state = null;
  cache.stateFetchedAt = 0;
  cache.categories = null;
  cache.channels = null;
  cache.custom_sources = null;
  cache.sync_schedules = null;
  cache.users = null;
  cache.settings = null;
  cache.episode_index = null;
  cache.movieChunks = null;
  cache.movieIndex = null;
  cache.seriesChunks = null;
  cache.seriesIndex = null;
  cache.episodeChunks.clear();
}

// --- Low-level Firestore Helpers ---

async function fsGetDoc(collectionName, docId) {
  const snap = await getDoc(doc(db, collectionName, docId));
  trackRead(1);
  return snap.exists() ? snap.data() : null;
}

async function fsSetDoc(collectionName, docId, data) {
  await setDoc(doc(db, collectionName, docId), data);
  trackWrite(1);
}

async function fsBatchWrite(ops) {
  if (!ops.length) return;
  // Keep batches <= 12 ops so each request stays well below Firestore's 10 MiB payload limit
  const BATCH_SIZE = 12;
  for (let i = 0; i < ops.length; i += BATCH_SIZE) {
    const slice = ops.slice(i, i + BATCH_SIZE);
    const batch = writeBatch(db);
    for (const op of slice) {
      const ref = doc(db, op.collection, op.docId);
      if (op.type === "delete") batch.delete(ref);
      else batch.set(ref, op.data);
    }
    await batch.commit();
    trackWrite(slice.length);
  }
}

async function ensureState(force = false) {
  if (!force && cache.state && Date.now() - cache.stateFetchedAt < 15000) {
    return cache.state;
  }
  let st = await fsGetDoc(META, "state");
  if (!st) {
    // Initialize empty state for brand-new Firestore database
    st = {
      schema_version: 1,
      catalog_version: 1,
      updated_at: nowIso(),
      updated_by: "web",
      next_ids: {
        categories: 1,
        movies: 1,
        series: 1,
        episodes: 1,
        channels: 1,
        custom_sources: 1,
        sync_schedules: 1,
        users: 2,
      },
      stats: {
        movies_total: 0,
        movies_by_source: {},
        series_total: 0,
        episodes_total: 0,
        channels_total: 0,
        categories_total: 0,
        category_counts: {},
      },
      chunk_versions: {
        categories: 1,
        channels: 1,
        custom_sources: 1,
        sync_schedules: 1,
        users: 1,
        settings: 1,
        movies: 1,
        series: 1,
        episodes: 1,
      },
      movie_chunks: [],
      series_chunks: [],
      episode_chunks: [],
    };
    const defaultAdmin = [{
      id: 1,
      username: "admin",
      password: "admin",
      role: "admin",
      status: "Active",
      exp_date: null,
      max_connections: 1,
      created_at: nowIso(),
    }];
    const usersPayload = JSON.stringify(defaultAdmin);
    await fsBatchWrite([
      {
        type: "set",
        collection: META,
        docId: "users",
        data: { version: 1, count: 1, hash: quickHash(usersPayload), updated_at: nowIso(), payload: usersPayload },
      },
      { type: "set", collection: META, docId: "state", data: st },
    ]);
    cache.users = defaultAdmin;
  }
  cache.state = st;
  cache.stateFetchedAt = Date.now();
  // Auto-invalidate any cached collection whose version increased remotely (e.g., after cloud scraper ran)
  const cv = st.chunk_versions || {};
  for (const key of ["categories", "channels", "custom_sources", "sync_schedules", "users"]) {
    if (cache[key] !== null && cache.loadedVersions[key] !== undefined && Number(cv[key] || 0) > Number(cache.loadedVersions[key] || 0)) {
      cache[key] = null;
    }
  }
  if (cache.movieChunks !== null && cache.loadedVersions.movies !== undefined && Number(cv.movies || 0) > Number(cache.loadedVersions.movies || 0)) {
    cache.movieChunks = null;
    cache.movieIndex = null;
  }
  if (cache.seriesChunks !== null && cache.loadedVersions.series !== undefined && Number(cv.series || 0) > Number(cache.loadedVersions.series || 0)) {
    cache.seriesChunks = null;
    cache.seriesIndex = null;
  }
  if (cache.episode_index !== null && cache.loadedVersions.episodes !== undefined && Number(cv.episodes || 0) > Number(cache.loadedVersions.episodes || 0)) {
    cache.episode_index = null;
    cache.episodeChunks.clear();
  }
  return st;
}

async function loadMetaList(docId, force = false) {
  if (!force && cache[docId] !== null) return cache[docId];
  const d = await fsGetDoc(META, docId);
  let list = [];
  if (d && d.payload) {
    try {
      list = JSON.parse(d.payload);
    } catch {
      list = [];
    }
  }
  cache[docId] = list;
  if (cache.state && cache.state.chunk_versions) {
    cache.loadedVersions[docId] = Number(cache.state.chunk_versions[docId] || 0);
  }
  return list;
}

async function saveMetaList(docId, list, extraOps = []) {
  const st = await ensureState();
  const payload = JSON.stringify(list);
  const nextVer = ((st.chunk_versions && st.chunk_versions[docId]) || 0) + 1;
  st.chunk_versions = { ...(st.chunk_versions || {}), [docId]: nextVer };
  st.catalog_version = (st.catalog_version || 0) + 1;
  st.updated_at = nowIso();
  st.updated_by = "web";

  // Keep stats accurate for categories & channels
  if (docId === "categories") {
    const validIds = new Set(list.map((c) => String(c.id)));
    const prevCounts = { ...((st.stats && st.stats.category_counts) || {}) };
    for (const k of Object.keys(prevCounts)) {
      if (!validIds.has(k)) delete prevCounts[k];
    }
    st.stats = { ...(st.stats || {}), categories_total: list.length, category_counts: prevCounts };
  }
  if (docId === "channels") {
    st.stats = { ...(st.stats || {}), channels_total: list.length };
    const cats = await loadMetaList("categories");
    const counts = { ...((st.stats && st.stats.category_counts) || {}) };
    for (const c of cats) {
      if (c.type === "live") {
        counts[String(c.id)] = list.filter((ch) => Number(ch.category_id) === Number(c.id)).length;
      }
    }
    st.stats.category_counts = counts;
  }

  cache[docId] = list;
  cache.loadedVersions[docId] = nextVer;
  cache.state = st;
  cache.stateFetchedAt = Date.now();

  await fsBatchWrite([
    ...extraOps,
    {
      type: "set",
      collection: META,
      docId,
      data: {
        version: nextVer,
        count: list.length,
        hash: quickHash(payload),
        updated_at: st.updated_at,
        payload,
      },
    },
    { type: "set", collection: META, docId: "state", data: st },
  ]);

  // Notify cloud Python worker to pull updated categories/schedules/sources/users immediately
  if (["categories", "sync_schedules", "custom_sources", "users"].includes(docId)) {
    tryBackendFetch("/api/dashboard/firestore/sync-now", { method: "POST" }, 5000).catch(() => {});
  }
}

async function loadEpisodeIndex(force = false) {
  if (!force && cache.episode_index !== null) return cache.episode_index;
  const d = await fsGetDoc(META, "episode_index");
  let idx = {};
  if (d && d.payload) {
    try {
      idx = JSON.parse(d.payload);
    } catch {
      idx = {};
    }
  }
  cache.episode_index = idx;
  if (cache.state && cache.state.chunk_versions) {
    cache.loadedVersions.episodes = Number(cache.state.chunk_versions.episodes || 0);
  }
  return idx;
}

async function loadAllChunks(collectionName, chunkIds) {
  const map = new Map();
  const idIndex = new Map();
  if (!chunkIds || !chunkIds.length) return { map, idIndex };

  // Parallel fetch with concurrency limit of 10
  const CONCURRENCY = 10;
  for (let i = 0; i < chunkIds.length; i += CONCURRENCY) {
    const batchIds = chunkIds.slice(i, i + CONCURRENCY);
    const docs = await Promise.all(batchIds.map((cid) => fsGetDoc(collectionName, cid)));
    batchIds.forEach((cid, idx) => {
      const d = docs[idx];
      let arr = [];
      if (d && d.payload) {
        try {
          arr = JSON.parse(d.payload);
        } catch {
          arr = [];
        }
      }
      map.set(cid, arr);
      for (const item of arr) {
        if (item && item.id != null) idIndex.set(Number(item.id), cid);
      }
    });
  }
  return { map, idIndex };
}

async function ensureMoviesLoaded(force = false) {
  const st = await ensureState();
  if (!force && cache.movieChunks !== null) return cache.movieChunks;
  const { map, idIndex } = await loadAllChunks(MOVIE_CHUNKS, st.movie_chunks || []);
  cache.movieChunks = map;
  cache.movieIndex = idIndex;
  cache.loadedVersions.movies = Number((st.chunk_versions && st.chunk_versions.movies) || 0);
  return map;
}

async function ensureSeriesLoaded(force = false) {
  const st = await ensureState();
  if (!force && cache.seriesChunks !== null) return cache.seriesChunks;
  const { map, idIndex } = await loadAllChunks(SERIES_CHUNKS, st.series_chunks || []);
  cache.seriesChunks = map;
  cache.seriesIndex = idIndex;
  cache.loadedVersions.series = Number((st.chunk_versions && st.chunk_versions.series) || 0);
  return map;
}

function getAllCachedMovies() {
  const out = [];
  if (!cache.movieChunks) return out;
  for (const arr of cache.movieChunks.values()) {
    for (let i = 0; i < arr.length; i++) out.push(arr[i]);
  }
  return out;
}

function getAllCachedSeries() {
  const out = [];
  if (!cache.seriesChunks) return out;
  for (const arr of cache.seriesChunks.values()) {
    for (let i = 0; i < arr.length; i++) out.push(arr[i]);
  }
  return out;
}

function buildChunkDoc(chunkId, items, extraFields = {}) {
  const payload = JSON.stringify(items);
  let minId = 0;
  let maxId = 0;
  for (const it of items) {
    const id = Number(it.id || 0);
    if (!minId || id < minId) minId = id;
    if (id > maxId) maxId = id;
  }
  return {
    chunk_id: chunkId,
    count: items.length,
    min_id: minId,
    max_id: maxId,
    hash: quickHash(payload),
    updated_at: nowIso(),
    payload,
    ...extraFields,
  };
}

function nextChunkId(existingIds) {
  let maxNum = -1;
  for (const cid of existingIds) {
    const m = /^chunk_(\d+)$/.exec(cid);
    if (m) maxNum = Math.max(maxNum, parseInt(m[1], 10));
  }
  return `chunk_${String(maxNum + 1).padStart(4, "0")}`;
}

function recomputeMovieStats(st) {
  const all = getAllCachedMovies();
  const bySource = {};
  const catCounts = { ...((st.stats && st.stats.category_counts) || {}) };
  // Reset movie category counts
  if (cache.categories) {
    for (const c of cache.categories) {
      if ((c.type || "movie") === "movie") catCounts[String(c.id)] = 0;
    }
  }
  for (const m of all) {
    const src = m.source || "unknown";
    bySource[src] = (bySource[src] || 0) + 1;
    if (m.category_id != null) {
      const k = String(m.category_id);
      catCounts[k] = (catCounts[k] || 0) + 1;
    }
  }
  st.stats = {
    ...(st.stats || {}),
    movies_total: all.length,
    movies_by_source: bySource,
    category_counts: catCounts,
  };
}

function recomputeSeriesStats(st) {
  const all = getAllCachedSeries();
  const catCounts = { ...((st.stats && st.stats.category_counts) || {}) };
  if (cache.categories) {
    for (const c of cache.categories) {
      if (c.type === "series") catCounts[String(c.id)] = 0;
    }
  }
  for (const s of all) {
    if (s.category_id != null) {
      const k = String(s.category_id);
      catCounts[k] = (catCounts[k] || 0) + 1;
    }
  }
  let epTotal = st.stats ? Number(st.stats.episodes_total || 0) : 0;
  if (cache.episode_index) {
    epTotal = Object.values(cache.episode_index).reduce((acc, v) => acc + Number(v.e || 0), 0);
  }
  st.stats = {
    ...(st.stats || {}),
    series_total: all.length,
    episodes_total: epTotal,
    category_counts: catCounts,
  };
}

function nextAutoId(st, table) {
  st.next_ids = st.next_ids || {};
  const id = Number(st.next_ids[table] || 1);
  st.next_ids[table] = id + 1;
  return id;
}

function maybeProxyImage(url) {
  if (!url) return "";
  const backend = getBackendUrl();
  if (backend && cache.backendOnline && url.includes("http")) {
    return `${backend}/proxy_icon?url=${encodeURIComponent(url)}`;
  }
  return url;
}

// --- Hybrid Backend Proxy Helper ---
async function tryBackendFetch(path, options = {}, timeoutMs = 4000) {
  const backend = getBackendUrl();
  if (!backend) {
    cache.backendOnline = false;
    return null;
  }
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const res = await originalFetch(`${backend}${path}`, {
      ...options,
      signal: ctrl.signal,
    });
    clearTimeout(timer);
    cache.backendOnline = true;
    trackRead(0);
    return res;
  } catch {
    clearTimeout(timer);
    cache.backendOnline = false;
    trackRead(0);
    return null;
  }
}

// --- High-Level API Implementations ---

async function handleLogin(body) {
  await ensureState();
  const users = await loadMetaList("users", true);
  const user = users.find(
    (u) => u.username === body.username && u.password === body.password && u.role === "admin"
  );
  if (!user || user.status !== "Active") {
    return makeJsonResponse({ detail: "Invalid administrator credentials" }, 401);
  }
  setSessionUser(user);
  return makeJsonResponse({ message: "Logged in successfully", redirect: "/dashboard.html" });
}

async function handleStats() {
  const st = await ensureState(true);
  const categories = await loadMetaList("categories");
  const catCounts = (st.stats && st.stats.category_counts) || {};
  const categoriesList = [...categories]
    .sort((a, b) => (a.order || 0) - (b.order || 0) || a.id - b.id)
    .map((c) => ({
      id: c.id,
      name: c.name,
      source: c.source || "unknown",
      type: c.type || "movie",
      order: c.order || 0,
      item_count: Number(catCounts[String(c.id)] || 0),
    }));

  // Lightweight sync status from backend or Firestore
  let syncStatus = { status: "idle", progress: 0, started_at: null, ended_at: null, log_count: 0 };
  const backendRes = await tryBackendFetch("/api/dashboard/sync/status", {}, 2500);
  if (backendRes && backendRes.ok) {
    syncStatus = await backendRes.json();
  } else {
    const fsSync = await fsGetDoc(META, "sync_status");
    if (fsSync) syncStatus = fsSync;
  }

  const s = st.stats || {};
  return makeJsonResponse({
    movies: {
      total: Number(s.movies_total || 0),
      ...(s.movies_by_source || {}),
    },
    series: {
      total: Number(s.series_total || 0),
      episodes: Number(s.episodes_total || 0),
    },
    channels: {
      total: Number(s.channels_total || 0),
    },
    categories_total: categories.length,
    categories: categoriesList,
    sync_status: syncStatus,
  });
}

async function handleGetMovies(params) {
  await ensureMoviesLoaded();
  const categories = await loadMetaList("categories");
  const catMap = Object.fromEntries(categories.map((c) => [Number(c.id), c.name]));

  const search = (params.get("search") || "").trim().toLowerCase();
  const categoryId = params.get("category_id") ? Number(params.get("category_id")) : null;
  const source = params.get("source") || "";
  const year = params.get("year") || "";
  const rating = params.get("rating") || "";
  const page = Math.max(1, parseInt(params.get("page") || "1", 10));
  const pageSize = Math.min(100, Math.max(1, parseInt(params.get("page_size") || "20", 10)));

  let list = getAllCachedMovies();
  if (search) list = list.filter((m) => (m.title || "").toLowerCase().includes(search));
  if (categoryId) list = list.filter((m) => Number(m.category_id) === categoryId);
  if (source) list = list.filter((m) => m.source === source);
  if (year) list = list.filter((m) => String(m.year || "") === year);
  if (rating) list = list.filter((m) => String(m.rating || "") === rating);

  list.sort((a, b) => Number(b.id) - Number(a.id));
  const total = list.length;
  const slice = list.slice((page - 1) * pageSize, page * pageSize);

  return makeJsonResponse({
    total,
    page,
    page_size: pageSize,
    movies: slice.map((m) => ({
      id: m.id,
      title: m.title,
      stream_url: m.stream_url,
      thumbnail: maybeProxyImage(m.thumbnail || ""),
      raw_thumbnail: m.thumbnail || "",
      category_id: m.category_id,
      category_name: catMap[Number(m.category_id)] || "Unknown",
      source: m.source || "unknown",
      external_id: m.external_id || "",
      year: m.year || "",
      rating: m.rating || "",
      plot: m.plot || "",
      genre: m.genre || "",
      container_extension: m.container_extension || "mp4",
      subtitle_url: m.subtitle_url || "",
      added_at: m.added_at || "",
    })),
  });
}

async function handleCreateMovie(body) {
  await ensureMoviesLoaded();
  await loadMetaList("categories");
  const st = await ensureState();
  const id = nextAutoId(st, "movies");
  const extId = `custom_${Math.random().toString(16).slice(2, 10)}`;

  const movie = {
    id,
    title: body.title,
    stream_url: body.stream_url,
    thumbnail: body.thumbnail || "",
    category_id: Number(body.category_id),
    source: "custom",
    external_id: extId,
    added_at: nowIso(),
    year: body.year || "",
    rating: body.rating || "",
    plot: body.plot || "",
    genre: body.genre || "",
    container_extension: body.container_extension || "mp4",
    subtitle_url: body.subtitle_url || null,
  };

  // Append to last chunk if it fits, else create a new chunk
  const chunkIds = [...(st.movie_chunks || [])];
  let targetCid = chunkIds.length ? chunkIds[chunkIds.length - 1] : null;
  let targetArr = targetCid ? [...(cache.movieChunks.get(targetCid) || [])] : null;

  if (!targetCid || utf8ByteLength(JSON.stringify([...targetArr, movie])) > MAX_CHUNK_BYTES) {
    targetCid = nextChunkId(chunkIds);
    chunkIds.push(targetCid);
    targetArr = [movie];
  } else {
    targetArr.push(movie);
  }

  cache.movieChunks.set(targetCid, targetArr);
  cache.movieIndex.set(id, targetCid);
  st.movie_chunks = chunkIds;
  st.chunk_versions = { ...(st.chunk_versions || {}), movies: ((st.chunk_versions && st.chunk_versions.movies) || 0) + 1 };
  st.catalog_version = (st.catalog_version || 0) + 1;
  st.updated_at = nowIso();
  st.updated_by = "web";
  recomputeMovieStats(st);

  await fsBatchWrite([
    { type: "set", collection: MOVIE_CHUNKS, docId: targetCid, data: buildChunkDoc(targetCid, targetArr) },
    { type: "set", collection: META, docId: "state", data: st },
  ]);
  return makeJsonResponse({ message: "Movie created successfully", movie_id: id });
}

async function handleUpdateMovie(movieId, body) {
  await ensureMoviesLoaded();
  await loadMetaList("categories");
  const cid = cache.movieIndex.get(movieId);
  if (!cid) return makeJsonResponse({ detail: "Movie not found" }, 404);

  const arr = [...(cache.movieChunks.get(cid) || [])];
  const idx = arr.findIndex((m) => Number(m.id) === movieId);
  if (idx === -1) return makeJsonResponse({ detail: "Movie not found" }, 404);

  const old = arr[idx];
  arr[idx] = {
    ...old,
    title: body.title,
    stream_url: body.stream_url,
    thumbnail: body.thumbnail,
    category_id: Number(body.category_id),
    source: body.source || old.source,
    year: body.year,
    rating: body.rating,
    plot: body.plot,
    genre: body.genre,
    container_extension: body.container_extension || "mp4",
    subtitle_url: body.subtitle_url,
  };
  cache.movieChunks.set(cid, arr);

  const st = await ensureState();
  st.chunk_versions = { ...(st.chunk_versions || {}), movies: ((st.chunk_versions && st.chunk_versions.movies) || 0) + 1 };
  st.catalog_version = (st.catalog_version || 0) + 1;
  st.updated_at = nowIso();
  st.updated_by = "web";
  recomputeMovieStats(st);

  await fsBatchWrite([
    { type: "set", collection: MOVIE_CHUNKS, docId: cid, data: buildChunkDoc(cid, arr) },
    { type: "set", collection: META, docId: "state", data: st },
  ]);
  return makeJsonResponse({ message: "Movie updated successfully" });
}

async function handleDeleteMoviesByIds(ids) {
  await ensureMoviesLoaded();
  await loadMetaList("categories");
  const idSet = new Set(ids.map(Number));
  const dirtyChunks = new Set();
  for (const id of idSet) {
    const cid = cache.movieIndex.get(id);
    if (cid) dirtyChunks.add(cid);
  }
  if (!dirtyChunks.size) return makeJsonResponse({ message: "No movies deleted" });

  const st = await ensureState();
  const ops = [];
  const remainingChunkIds = new Set(st.movie_chunks || []);

  for (const cid of dirtyChunks) {
    const arr = (cache.movieChunks.get(cid) || []).filter((m) => !idSet.has(Number(m.id)));
    if (arr.length === 0) {
      cache.movieChunks.delete(cid);
      remainingChunkIds.delete(cid);
      ops.push({ type: "delete", collection: MOVIE_CHUNKS, docId: cid });
    } else {
      cache.movieChunks.set(cid, arr);
      ops.push({ type: "set", collection: MOVIE_CHUNKS, docId: cid, data: buildChunkDoc(cid, arr) });
    }
  }
  for (const id of idSet) cache.movieIndex.delete(id);

  st.movie_chunks = [...remainingChunkIds].sort();
  st.chunk_versions = { ...(st.chunk_versions || {}), movies: ((st.chunk_versions && st.chunk_versions.movies) || 0) + 1 };
  st.catalog_version = (st.catalog_version || 0) + 1;
  st.updated_at = nowIso();
  st.updated_by = "web";
  recomputeMovieStats(st);
  ops.push({ type: "set", collection: META, docId: "state", data: st });

  await fsBatchWrite(ops);
  return makeJsonResponse({ message: `Successfully deleted ${idSet.size} movies` });
}

async function handleCleanupDuplicateMovies(body) {
  await ensureMoviesLoaded();
  let list = getAllCachedMovies();
  if (body.category_id != null) list = list.filter((m) => Number(m.category_id) === Number(body.category_id));
  if (body.source) list = list.filter((m) => m.source === body.source);
  list.sort((a, b) => Number(a.id) - Number(b.id));

  const seen = new Map();
  const toDelete = [];
  for (const m of list) {
    const key = `${(m.title || "").trim().toLowerCase()}|${m.category_id}|${(m.source || "").trim().toLowerCase()}`;
    if (seen.has(key)) {
      toDelete.push(seen.get(key).id);
      seen.set(key, m);
    } else {
      seen.set(key, m);
    }
  }
  if (toDelete.length) {
    await handleDeleteMoviesByIds(toDelete);
  }
  return makeJsonResponse({
    message: `Successfully deleted ${toDelete.length} duplicate movies.`,
    deleted_count: toDelete.length,
  });
}

// --- Series & Episodes ---

async function handleGetSeries(params) {
  await ensureSeriesLoaded();
  const [categories, epIndex] = await Promise.all([loadMetaList("categories"), loadEpisodeIndex()]);
  const catMap = Object.fromEntries(categories.map((c) => [Number(c.id), c.name]));

  const search = (params.get("search") || "").trim().toLowerCase();
  const categoryId = params.get("category_id") ? Number(params.get("category_id")) : null;
  const source = params.get("source") || "";
  const year = params.get("year") || "";
  const rating = params.get("rating") || "";
  const page = Math.max(1, parseInt(params.get("page") || "1", 10));
  const pageSize = Math.min(100, Math.max(1, parseInt(params.get("page_size") || "20", 10)));

  let list = getAllCachedSeries();
  if (search) list = list.filter((s) => (s.title || "").toLowerCase().includes(search));
  if (categoryId) list = list.filter((s) => Number(s.category_id) === categoryId);
  if (source) list = list.filter((s) => s.source === source);
  if (year) list = list.filter((s) => String(s.releaseDate || "") === year);
  if (rating) list = list.filter((s) => String(s.rating || "") === rating);

  list.sort((a, b) => Number(b.id) - Number(a.id));
  const total = list.length;
  const slice = list.slice((page - 1) * pageSize, page * pageSize);

  return makeJsonResponse({
    total,
    page,
    page_size: pageSize,
    series: slice.map((s) => {
      const epMeta = epIndex[String(s.id)] || { e: 0, s: 0 };
      return {
        id: s.id,
        title: s.title,
        plot: s.plot || "",
        cover: maybeProxyImage(s.cover || ""),
        rating: s.rating || "",
        genre: s.genre || "",
        releaseDate: s.releaseDate || "",
        category_id: s.category_id,
        category_name: catMap[Number(s.category_id)] || "Unknown",
        stream_url: s.stream_url || "",
        source: s.source || "unknown",
        external_id: s.external_id || "",
        episode_count: epMeta.e || 0,
        season_count: epMeta.s || 0,
      };
    }),
  });
}

async function handleCreateSeries(body) {
  await ensureSeriesLoaded();
  await loadMetaList("categories");
  const st = await ensureState();
  const id = nextAutoId(st, "series");
  const series = {
    id,
    title: body.title,
    plot: body.plot || "",
    cover: body.cover || "",
    rating: body.rating || "",
    genre: body.genre || "",
    releaseDate: body.releaseDate || "",
    category_id: Number(body.category_id),
    source: "custom",
    stream_url: body.stream_url || "",
    external_id: `custom_${Math.random().toString(16).slice(2, 10)}`,
    last_modified: Math.floor(Date.now() / 1000),
  };

  const chunkIds = [...(st.series_chunks || [])];
  let targetCid = chunkIds.length ? chunkIds[chunkIds.length - 1] : null;
  let targetArr = targetCid ? [...(cache.seriesChunks.get(targetCid) || [])] : null;
  if (!targetCid || utf8ByteLength(JSON.stringify([...targetArr, series])) > MAX_CHUNK_BYTES) {
    targetCid = nextChunkId(chunkIds);
    chunkIds.push(targetCid);
    targetArr = [series];
  } else {
    targetArr.push(series);
  }

  cache.seriesChunks.set(targetCid, targetArr);
  cache.seriesIndex.set(id, targetCid);
  st.series_chunks = chunkIds;
  st.chunk_versions = { ...(st.chunk_versions || {}), series: ((st.chunk_versions && st.chunk_versions.series) || 0) + 1 };
  st.catalog_version = (st.catalog_version || 0) + 1;
  st.updated_at = nowIso();
  st.updated_by = "web";
  recomputeSeriesStats(st);

  await fsBatchWrite([
    { type: "set", collection: SERIES_CHUNKS, docId: targetCid, data: buildChunkDoc(targetCid, targetArr) },
    { type: "set", collection: META, docId: "state", data: st },
  ]);
  return makeJsonResponse({ message: "Series created successfully", series_id: id });
}

async function handleUpdateSeries(seriesId, body) {
  await ensureSeriesLoaded();
  await loadMetaList("categories");
  const cid = cache.seriesIndex.get(seriesId);
  if (!cid) return makeJsonResponse({ detail: "Series not found" }, 404);

  const arr = [...(cache.seriesChunks.get(cid) || [])];
  const idx = arr.findIndex((s) => Number(s.id) === seriesId);
  if (idx === -1) return makeJsonResponse({ detail: "Series not found" }, 404);

  arr[idx] = {
    ...arr[idx],
    title: body.title,
    plot: body.plot,
    cover: body.cover,
    rating: body.rating,
    genre: body.genre,
    releaseDate: body.releaseDate,
    category_id: Number(body.category_id),
    stream_url: body.stream_url,
    source: body.source || arr[idx].source,
  };
  cache.seriesChunks.set(cid, arr);

  const st = await ensureState();
  st.chunk_versions = { ...(st.chunk_versions || {}), series: ((st.chunk_versions && st.chunk_versions.series) || 0) + 1 };
  st.catalog_version = (st.catalog_version || 0) + 1;
  st.updated_at = nowIso();
  st.updated_by = "web";
  recomputeSeriesStats(st);

  await fsBatchWrite([
    { type: "set", collection: SERIES_CHUNKS, docId: cid, data: buildChunkDoc(cid, arr) },
    { type: "set", collection: META, docId: "state", data: st },
  ]);
  return makeJsonResponse({ message: "Series updated successfully" });
}

async function handleDeleteSeriesByIds(ids) {
  await ensureSeriesLoaded();
  await loadMetaList("categories");
  const epIndex = await loadEpisodeIndex();
  const idSet = new Set(ids.map(Number));
  const st = await ensureState();
  const ops = [];

  // Delete series from series chunks
  const dirtySeriesChunks = new Set();
  for (const id of idSet) {
    const cid = cache.seriesIndex.get(id);
    if (cid) dirtySeriesChunks.add(cid);
  }
  const remSeriesChunks = new Set(st.series_chunks || []);
  for (const cid of dirtySeriesChunks) {
    const arr = (cache.seriesChunks.get(cid) || []).filter((s) => !idSet.has(Number(s.id)));
    if (!arr.length) {
      cache.seriesChunks.delete(cid);
      remSeriesChunks.delete(cid);
      ops.push({ type: "delete", collection: SERIES_CHUNKS, docId: cid });
    } else {
      cache.seriesChunks.set(cid, arr);
      ops.push({ type: "set", collection: SERIES_CHUNKS, docId: cid, data: buildChunkDoc(cid, arr) });
    }
  }
  for (const id of idSet) cache.seriesIndex.delete(id);

  // Cascade delete episodes in affected episode chunks ONLY (targeted reads!)
  const affectedEpChunks = new Set();
  for (const id of idSet) {
    const meta = epIndex[String(id)];
    if (meta && meta.c) meta.c.forEach((c) => affectedEpChunks.add(c));
    delete epIndex[String(id)];
  }
  const remEpChunks = new Set(st.episode_chunks || []);
  if (affectedEpChunks.size) {
    for (const ecid of affectedEpChunks) {
      let arr = cache.episodeChunks.get(ecid);
      if (!arr) {
        const d = await fsGetDoc(EPISODE_CHUNKS, ecid);
        arr = d && d.payload ? JSON.parse(d.payload) : [];
      }
      const filtered = arr.filter((ep) => !idSet.has(Number(ep.series_id)));
      if (!filtered.length) {
        cache.episodeChunks.delete(ecid);
        remEpChunks.delete(ecid);
        ops.push({ type: "delete", collection: EPISODE_CHUNKS, docId: ecid });
      } else {
        cache.episodeChunks.set(ecid, filtered);
        const sids = [...new Set(filtered.map((e) => Number(e.series_id)))].sort((a, b) => a - b);
        ops.push({
          type: "set",
          collection: EPISODE_CHUNKS,
          docId: ecid,
          data: buildChunkDoc(ecid, filtered, { series_ids: sids }),
        });
      }
    }
    const epIdxPayload = JSON.stringify(epIndex);
    ops.push({
      type: "set",
      collection: META,
      docId: "episode_index",
      data: {
        version: ((st.chunk_versions && st.chunk_versions.episodes) || 0) + 1,
        hash: quickHash(epIdxPayload),
        updated_at: nowIso(),
        payload: epIdxPayload,
      },
    });
    st.episode_chunks = [...remEpChunks].sort();
    st.chunk_versions = { ...(st.chunk_versions || {}), episodes: ((st.chunk_versions && st.chunk_versions.episodes) || 0) + 1 };
  }

  st.series_chunks = [...remSeriesChunks].sort();
  st.chunk_versions = { ...(st.chunk_versions || {}), series: ((st.chunk_versions && st.chunk_versions.series) || 0) + 1 };
  st.catalog_version = (st.catalog_version || 0) + 1;
  st.updated_at = nowIso();
  st.updated_by = "web";
  recomputeSeriesStats(st);
  ops.push({ type: "set", collection: META, docId: "state", data: st });

  await fsBatchWrite(ops);
  return makeJsonResponse({ message: `Successfully deleted ${idSet.size} TV series and all their episodes` });
}

async function handleGetSeriesEpisodes(seriesId) {
  const epIndex = await loadEpisodeIndex();
  const meta = epIndex[String(seriesId)];
  if (!meta || !meta.c || !meta.c.length) return makeJsonResponse([]);

  const episodes = [];
  for (const cid of meta.c) {
    let arr = cache.episodeChunks.get(cid);
    if (!arr) {
      const d = await fsGetDoc(EPISODE_CHUNKS, cid);
      arr = d && d.payload ? JSON.parse(d.payload) : [];
      cache.episodeChunks.set(cid, arr);
    }
    for (const ep of arr) {
      if (Number(ep.series_id) === seriesId) {
        episodes.push({
          id: ep.id,
          title: ep.title,
          season_number: ep.season_number,
          episode_number: ep.episode_number,
          stream_url: ep.stream_url,
          thumbnail: ep.thumbnail || "",
          plot: ep.plot || "",
          rating: ep.rating || "",
          duration: ep.duration || "",
        });
      }
    }
  }
  episodes.sort((a, b) => (a.season_number - b.season_number) || (a.episode_number - b.episode_number));
  return makeJsonResponse(episodes);
}

async function handleDeleteEpisode(episodeId) {
  // Find which cached episode chunk holds this episode
  let targetCid = null;
  let targetSeriesId = null;
  for (const [cid, arr] of cache.episodeChunks.entries()) {
    const found = arr.find((ep) => Number(ep.id) === episodeId);
    if (found) {
      targetCid = cid;
      targetSeriesId = Number(found.series_id);
      break;
    }
  }
  if (!targetCid) return makeJsonResponse({ detail: "Episode not found in active chunk cache" }, 404);

  const st = await ensureState();
  const epIndex = await loadEpisodeIndex();
  const ops = [];
  const filtered = (cache.episodeChunks.get(targetCid) || []).filter((ep) => Number(ep.id) !== episodeId);
  const remEpChunks = new Set(st.episode_chunks || []);

  if (!filtered.length) {
    cache.episodeChunks.delete(targetCid);
    remEpChunks.delete(targetCid);
    ops.push({ type: "delete", collection: EPISODE_CHUNKS, docId: targetCid });
  } else {
    cache.episodeChunks.set(targetCid, filtered);
    const sids = [...new Set(filtered.map((e) => Number(e.series_id)))].sort((a, b) => a - b);
    ops.push({
      type: "set",
      collection: EPISODE_CHUNKS,
      docId: targetCid,
      data: buildChunkDoc(targetCid, filtered, { series_ids: sids }),
    });
  }

  // Update episode_index for targetSeriesId
  if (targetSeriesId != null && epIndex[String(targetSeriesId)]) {
    const cur = epIndex[String(targetSeriesId)];
    const newCount = Math.max(0, Number(cur.e || 1) - 1);
    if (newCount === 0) {
      delete epIndex[String(targetSeriesId)];
    } else {
      cur.e = newCount;
      if (!filtered.some((e) => Number(e.series_id) === targetSeriesId)) {
        cur.c = (cur.c || []).filter((c) => c !== targetCid);
      }
    }
  }

  const epIdxPayload = JSON.stringify(epIndex);
  st.episode_chunks = [...remEpChunks].sort();
  st.chunk_versions = { ...(st.chunk_versions || {}), episodes: ((st.chunk_versions && st.chunk_versions.episodes) || 0) + 1 };
  st.catalog_version = (st.catalog_version || 0) + 1;
  st.updated_at = nowIso();
  st.updated_by = "web";
  st.stats = {
    ...(st.stats || {}),
    episodes_total: Math.max(0, Number((st.stats && st.stats.episodes_total) || 1) - 1),
  };

  ops.push({
    type: "set",
    collection: META,
    docId: "episode_index",
    data: { version: st.chunk_versions.episodes, hash: quickHash(epIdxPayload), updated_at: st.updated_at, payload: epIdxPayload },
  });
  ops.push({ type: "set", collection: META, docId: "state", data: st });

  await fsBatchWrite(ops);
  return makeJsonResponse({ message: "Episode deleted successfully" });
}

// --- Channels, Categories, Schedules, Custom Sources, Users, Settings, Clear ---

async function handleGetChannels(params) {
  const [channels, categories] = await Promise.all([loadMetaList("channels"), loadMetaList("categories")]);
  const catMap = Object.fromEntries(categories.map((c) => [Number(c.id), c.name]));
  const search = (params.get("search") || "").trim().toLowerCase();
  const categoryId = params.get("category_id") ? Number(params.get("category_id")) : null;
  const source = params.get("source") || "";
  const page = Math.max(1, parseInt(params.get("page") || "1", 10));
  const pageSize = Math.max(1, parseInt(params.get("page_size") || "15", 10));

  let list = [...channels];
  if (search) list = list.filter((c) => (c.name || "").toLowerCase().includes(search));
  if (categoryId) list = list.filter((c) => Number(c.category_id) === categoryId);
  if (source) list = list.filter((c) => c.source === source);

  list.sort((a, b) => Number(b.id) - Number(a.id));
  const total = list.length;
  const slice = list.slice((page - 1) * pageSize, page * pageSize);

  return makeJsonResponse({
    total,
    page,
    page_size: pageSize,
    channels: slice.map((ch) => ({
      id: ch.id,
      name: ch.name,
      stream_url: ch.stream_url,
      logo: ch.logo || "",
      category_id: ch.category_id,
      category_name: catMap[Number(ch.category_id)] || "Uncategorized",
      source: ch.source || "custom",
      added_at: ch.added_at || "",
    })),
  });
}

async function handleDeleteCategories(catIds) {
  const catIdSet = new Set(catIds.map(Number));
  const categories = await loadMetaList("categories");
  const remCats = categories.filter((c) => !catIdSet.has(Number(c.id)));
  const validCatIds = new Set(remCats.map((c) => Number(c.id)));

  const channels = await loadMetaList("channels");
  await ensureMoviesLoaded();
  await ensureSeriesLoaded();

  const movieIdsToDel = getAllCachedMovies()
    .filter((m) => catIdSet.has(Number(m.category_id)) || (m.category_id != null && !validCatIds.has(Number(m.category_id))))
    .map((m) => m.id);
  const seriesIdsToDel = getAllCachedSeries()
    .filter((s) => catIdSet.has(Number(s.category_id)) || (s.category_id != null && !validCatIds.has(Number(s.category_id))))
    .map((s) => s.id);

  if (movieIdsToDel.length) await handleDeleteMoviesByIds(movieIdsToDel);
  if (seriesIdsToDel.length) await handleDeleteSeriesByIds(seriesIdsToDel);

  const remChannels = channels.filter(
    (ch) => !catIdSet.has(Number(ch.category_id)) && (ch.category_id == null || validCatIds.has(Number(ch.category_id)))
  );
  const deletedChannels = channels.length - remChannels.length;
  if (deletedChannels > 0) await saveMetaList("channels", remChannels);

  await saveMetaList("categories", remCats);

  // Also trigger backend poll/sync if Python backend is reachable so its SQLite cache updates immediately
  tryBackendFetch("/api/dashboard/firestore/sync-now", { method: "POST" }, 4000).catch(() => {});

  return makeJsonResponse({
    message: `Deleted ${catIdSet.size} category(ies) along with ${movieIdsToDel.length} movies, ${seriesIdsToDel.length} series, and ${deletedChannels} channels.`,
  });
}

async function handleClearDatabase(body) {
  const target = (body && body.target) || "all";
  const source = body && body.source && body.source !== "all" ? body.source : null;

  if (target === "movies" || target === "all") {
    await ensureMoviesLoaded();
    const mIds = getAllCachedMovies()
      .filter((m) => !source || m.source === source)
      .map((m) => m.id);
    if (mIds.length) await handleDeleteMoviesByIds(mIds);
  }
  if (target === "series" || target === "all") {
    await ensureSeriesLoaded();
    const sIds = getAllCachedSeries()
      .filter((s) => !source || s.source === source)
      .map((s) => s.id);
    if (sIds.length) await handleDeleteSeriesByIds(sIds);
  }

  const cats = await loadMetaList("categories");
  const remCats = cats.filter((c) => {
    const srcMatch = !source || c.source === source;
    if (!srcMatch) return true;
    if (target === "movies") return (c.type || "movie") !== "movie";
    if (target === "series") return c.type !== "series";
    return false;
  });
  await saveMetaList("categories", remCats);
  return makeJsonResponse({ message: `Cleared ${target}${source ? ` for source '${source}'` : ""} in Firestore.` });
}

// --- Main Fetch Router (Intercepts /api/admin/* and /api/dashboard/*) ---

export async function routeApiRequest(urlStr, options = {}) {
  const method = (options.method || "GET").toUpperCase();
  const parsed = new URL(urlStr, window.location.origin);
  const path = parsed.pathname;
  const params = parsed.searchParams;
  let body = null;
  if (options.body && typeof options.body === "string") {
    try {
      body = JSON.parse(options.body);
    } catch {
      body = null;
    }
  }

  try {
    // --- Auth ---
    if (path === "/api/admin/login" && method === "POST") return await handleLogin(body || {});
    if (path === "/api/admin/logout" && method === "POST") {
      clearSessionUser();
      await signOut(auth).catch(() => {});
      return makeJsonResponse({ message: "Logged out", redirect: "/login.html" });
    }
    if (path === "/api/dashboard/me" && method === "GET") {
      const u = getSessionUser();
      if (!u) return makeJsonResponse({ detail: "Not authenticated" }, 401);
      return makeJsonResponse(u);
    }

    // --- Overview Stats ---
    if (path === "/api/dashboard/stats" && method === "GET") return await handleStats();

    // --- Movies ---
    if (path === "/api/dashboard/movies" && method === "GET") return await handleGetMovies(params);
    if (path === "/api/dashboard/movies" && method === "POST") return await handleCreateMovie(body || {});
    if (path === "/api/dashboard/movies/bulk-delete" && method === "POST") {
      return await handleDeleteMoviesByIds((body && body.ids) || []);
    }
    if (path === "/api/dashboard/movies/cleanup-duplicates" && method === "POST") {
      return await handleCleanupDuplicateMovies(body || {});
    }
    let m = /^\/api\/dashboard\/movies\/(\d+)$/.exec(path);
    if (m) {
      const id = Number(m[1]);
      if (method === "PUT") return await handleUpdateMovie(id, body || {});
      if (method === "DELETE") return await handleDeleteMoviesByIds([id]);
    }

    // --- Series & Episodes ---
    if (path === "/api/dashboard/series/list" && method === "GET") {
      await ensureSeriesLoaded();
      const all = getAllCachedSeries().sort((a, b) => (a.title || "").localeCompare(b.title || ""));
      return makeJsonResponse(all.map((s) => ({ id: s.id, title: s.title, source: s.source })));
    }
    if (path === "/api/dashboard/series" && method === "GET") return await handleGetSeries(params);
    if (path === "/api/dashboard/series" && method === "POST") return await handleCreateSeries(body || {});
    if (path === "/api/dashboard/series/bulk-delete" && method === "POST") {
      return await handleDeleteSeriesByIds((body && body.ids) || []);
    }
    if (path === "/api/dashboard/series/bulk-sync" && method === "POST") {
      const res = await tryBackendFetch(path, options, 10000);
      if (res) return res;
      return makeJsonResponse({ error: "Python Backend Worker is offline. Configure its URL in Server Settings to run Playwright scrapers." }, 503);
    }
    m = /^\/api\/dashboard\/series\/(\d+)\/episodes$/.exec(path);
    if (m && method === "GET") return await handleGetSeriesEpisodes(Number(m[1]));

    m = /^\/api\/dashboard\/series\/(\d+)\/sync$/.exec(path);
    if (m && method === "POST") {
      const res = await tryBackendFetch(path, options, 10000);
      if (res) return res;
      return makeJsonResponse({ error: "Python Backend Worker is offline. Configure its URL in Server Settings to run scrapers." }, 503);
    }
    m = /^\/api\/dashboard\/series\/(\d+)$/.exec(path);
    if (m) {
      const id = Number(m[1]);
      if (method === "PUT") return await handleUpdateSeries(id, body || {});
      if (method === "DELETE") return await handleDeleteSeriesByIds([id]);
    }
    m = /^\/api\/dashboard\/episodes\/(\d+)$/.exec(path);
    if (m && method === "DELETE") return await handleDeleteEpisode(Number(m[1]));

    // --- Channels ---
    if (path === "/api/dashboard/channels" && method === "GET") return await handleGetChannels(params);
    if (path === "/api/dashboard/channels" && method === "POST") {
      const st = await ensureState();
      const channels = await loadMetaList("channels");
      const id = nextAutoId(st, "channels");
      channels.push({
        id,
        name: body.name,
        stream_url: body.stream_url,
        logo: body.logo || "",
        category_id: Number(body.category_id),
        source: "custom",
        external_id: `custom_${id}`,
        channel_number: channels.length + 1,
        added_at: nowIso(),
      });
      await saveMetaList("channels", channels);
      return makeJsonResponse({ message: "Channel created successfully", channel_id: id });
    }
    if (path === "/api/dashboard/channels/bulk-delete" && method === "POST") {
      const ids = new Set(((body && body.ids) || []).map(Number));
      const channels = (await loadMetaList("channels")).filter((c) => !ids.has(Number(c.id)));
      await saveMetaList("channels", channels);
      return makeJsonResponse({ message: `Successfully deleted ${ids.size} channels` });
    }
    m = /^\/api\/dashboard\/channels\/(\d+)$/.exec(path);
    if (m) {
      const id = Number(m[1]);
      const channels = await loadMetaList("channels");
      if (method === "PUT") {
        const ch = channels.find((c) => Number(c.id) === id);
        if (!ch) return makeJsonResponse({ detail: "Channel not found" }, 404);
        ch.name = body.name;
        ch.stream_url = body.stream_url;
        ch.logo = body.logo || "";
        ch.category_id = Number(body.category_id);
        ch.source = body.source || ch.source;
        await saveMetaList("channels", channels);
        return makeJsonResponse({ message: "Channel updated successfully" });
      }
      if (method === "DELETE") {
        await saveMetaList("channels", channels.filter((c) => Number(c.id) !== id));
        return makeJsonResponse({ message: "Channel deleted successfully" });
      }
    }

    // --- Categories ---
    if (path === "/api/dashboard/categories" && method === "GET") {
      const cats = [...(await loadMetaList("categories"))].sort((a, b) => (a.order || 0) - (b.order || 0) || a.id - b.id);
      return makeJsonResponse(cats.map((c) => ({
        id: c.id,
        name: c.name,
        source: c.source || "unknown",
        type: c.type || "movie",
        order: c.order || 0,
        target_url: c.target_url || "",
        sync_subtitles: c.sync_subtitles || 0,
      })));
    }
    if (path === "/api/dashboard/categories" && method === "POST") {
      const st = await ensureState();
      const cats = await loadMetaList("categories");
      const ctype = body.type || "movie";
      if (cats.some((c) => c.name === body.name && (c.type || "movie") === ctype)) {
        return makeJsonResponse({ detail: "Category name with same type already exists" }, 400);
      }
      const id = nextAutoId(st, "categories");
      cats.push({
        id,
        name: body.name,
        source: body.source || "custom",
        type: ctype,
        order: cats.length,
        target_url: body.target_url || null,
        sync_subtitles: body.sync_subtitles ? 1 : 0,
      });
      await saveMetaList("categories", cats);
      return makeJsonResponse({ message: "Category created successfully", category_id: id });
    }
    if (path === "/api/dashboard/categories/reorder" && method === "PUT") {
      const orderIds = (body && body.order) || [];
      const cats = await loadMetaList("categories");
      const map = new Map(orderIds.map((id, idx) => [Number(id), idx]));
      for (const c of cats) {
        if (map.has(Number(c.id))) c.order = map.get(Number(c.id));
      }
      await saveMetaList("categories", cats);
      return makeJsonResponse({ message: "Category order updated successfully" });
    }
    if (path === "/api/dashboard/categories/bulk-delete" && method === "POST") {
      return await handleDeleteCategories((body && body.ids) || []);
    }
    m = /^\/api\/dashboard\/categories\/(\d+)\/sync$/.exec(path);
    if (m && method === "POST") {
      const res = await tryBackendFetch(path, options, 30000);
      if (res) return res;
      return makeJsonResponse({ error: "Cloud Backend Worker did not respond (it may be waking up — wait 15s and click Refresh again)." }, 503);
    }
    m = /^\/api\/dashboard\/categories\/(\d+)$/.exec(path);
    if (m) {
      const id = Number(m[1]);
      if (method === "PUT") {
        const cats = await loadMetaList("categories");
        const c = cats.find((x) => Number(x.id) === id);
        if (!c) return makeJsonResponse({ detail: "Category not found" }, 404);
        c.name = body.name;
        c.source = body.source || c.source;
        c.type = body.type || c.type;
        c.target_url = body.target_url;
        c.sync_subtitles = body.sync_subtitles ? 1 : 0;
        await saveMetaList("categories", cats);
        return makeJsonResponse({ message: "Category updated successfully" });
      }
      if (method === "DELETE") return await handleDeleteCategories([id]);
    }

    // --- Sources ---
    if (path === "/api/dashboard/sources" && method === "GET") {
      const core = {
        egydead: { name: "egydead", display_name: "EgyDead", type: "html" },
        tukcam: { name: "tukcam", display_name: "TukCam", type: "html" },
        cimanow: { name: "cimanow", display_name: "CimaNow", type: "html" },
        tuktukarab: { name: "tuktukarab", display_name: "TuktukArab", type: "html" },
        fasselhd: { name: "fasselhd", display_name: "FasselHD", type: "html" },
      };
      const [customs, st] = await Promise.all([loadMetaList("custom_sources"), ensureState()]);
      for (const cs of customs) core[cs.name] = { name: cs.name, display_name: cs.display_name, type: cs.type };
      const bySrc = (st.stats && st.stats.movies_by_source) || {};
      for (const src of Object.keys(bySrc)) {
        if (src && !core[src]) {
          core[src] = { name: src, display_name: src.charAt(0).toUpperCase() + src.slice(1), type: "database" };
        }
      }
      return makeJsonResponse(Object.values(core));
    }

    // --- Custom Sources ---
    if (path === "/api/dashboard/custom_sources" && method === "GET") {
      const list = await loadMetaList("custom_sources");
      return makeJsonResponse(list.map((s) => ({
        ...s,
        username: s.username || "",
        password: s.password || "",
        item_selector: s.item_selector || "",
        title_selector: s.title_selector || "",
        link_selector: s.link_selector || "",
        image_selector: s.image_selector || "",
        next_selector: s.next_selector || "",
        ruleset_yaml: s.ruleset_yaml || "",
        requires_resolver: Boolean(s.requires_resolver),
        enabled: Boolean(s.enabled),
      })));
    }
    if (path === "/api/dashboard/custom_sources" && method === "POST") {
      const st = await ensureState();
      const list = await loadMetaList("custom_sources");
      if (list.some((s) => s.name === body.name)) {
        return makeJsonResponse({ detail: "Custom source identifier name already exists" }, 400);
      }
      const id = nextAutoId(st, "custom_sources");
      const newSrc = {
        id,
        name: body.name,
        display_name: body.display_name,
        type: body.type,
        url: body.url,
        username: body.username || null,
        password: body.password || null,
        item_selector: body.item_selector || null,
        title_selector: body.title_selector || null,
        link_selector: body.link_selector || null,
        image_selector: body.image_selector || null,
        next_selector: body.next_selector || null,
        ruleset_yaml: body.ruleset_yaml || null,
        requires_resolver: body.requires_resolver ? 1 : 0,
        enabled: body.enabled ? 1 : 0,
      };
      list.push(newSrc);
      await saveMetaList("custom_sources", list);

      // Auto-create a default category for brand-new HTML custom sources so syncing works immediately
      if (body.type === "html" && body.url) {
        const cats = await loadMetaList("categories");
        if (!cats.some((c) => c.source === body.name)) {
          const catId = nextAutoId(st, "categories");
          const inferredType = (body.url.toLowerCase().includes("series") || (body.display_name || "").includes("مسلسل")) ? "series" : "movie";
          const catName = cats.some((c) => c.name === body.display_name) ? `${body.display_name} (${body.name})` : body.display_name;
          cats.push({
            id: catId,
            name: catName,
            source: body.name,
            type: inferredType,
            order: cats.length,
            target_url: body.url,
            sync_subtitles: 0,
          });
          await saveMetaList("categories", cats);
        }
      }
      return makeJsonResponse({ message: "Custom source created successfully", source_id: id });
    }
    m = /^\/api\/dashboard\/custom_sources\/(\d+)$/.exec(path);
    if (m) {
      const id = Number(m[1]);
      const list = await loadMetaList("custom_sources");
      if (method === "PUT") {
        const s = list.find((x) => Number(x.id) === id);
        if (!s) return makeJsonResponse({ detail: "Custom source not found" }, 404);
        const oldUrl = (s.url || "").trim();
        const newUrl = (body.url || "").trim();
        Object.assign(s, {
          name: body.name,
          display_name: body.display_name,
          type: body.type,
          url: body.url,
          username: body.username || null,
          password: body.password || null,
          ruleset_yaml: body.ruleset_yaml || null,
          requires_resolver: body.requires_resolver ? 1 : 0,
          enabled: body.enabled ? 1 : 0,
        });
        await saveMetaList("custom_sources", list);

        // Propagate URL change to associated categories
        if (newUrl && oldUrl !== newUrl) {
          const cats = await loadMetaList("categories");
          const srcCats = cats.filter((c) => c.source === s.name);
          let catsChanged = false;
          try {
            const newParsed = new URL(newUrl);
            const newIsRoot = (newParsed.pathname.replace(/\/+$/, "") === "") && !newParsed.search;
            const oldClean = oldUrl.replace(/\/+$/, "");
            for (const cat of srcCats) {
              const cUrl = (cat.target_url || "").trim();
              if (!cUrl || (oldClean && cUrl.replace(/\/+$/, "") === oldClean)) {
                cat.target_url = newUrl;
                catsChanged = true;
              } else if (srcCats.length === 1 && !newIsRoot) {
                cat.target_url = newUrl;
                catsChanged = true;
              } else {
                const cp = new URL(cUrl);
                if (cp.host.toLowerCase() !== newParsed.host.toLowerCase()) {
                  cp.protocol = newParsed.protocol;
                  cp.host = newParsed.host;
                  cat.target_url = cp.toString();
                  catsChanged = true;
                }
              }
            }
          } catch {}
          if (catsChanged) await saveMetaList("categories", cats);
        }
        return makeJsonResponse({ message: "Custom source and linked categories updated successfully" });
      }
      if (method === "DELETE") {
        await saveMetaList("custom_sources", list.filter((x) => Number(x.id) !== id));
        return makeJsonResponse({ message: "Custom source deleted successfully" });
      }
    }

    // --- Scheduler Info & Run Now ---
    if (path === "/api/dashboard/scheduler/info" && method === "GET") {
      const res = await tryBackendFetch(path, options, 6000);
      if (res && res.ok) return res;
      return makeJsonResponse({ timezone: "Asia/Jerusalem", current_time: "--:--", running: false });
    }
    m = /^\/api\/dashboard\/schedules\/(\d+)\/run$/.exec(path);
    if (m && method === "POST") {
      const res = await tryBackendFetch(path, options, 30000);
      if (res) return res;
      return makeJsonResponse({ error: "Cloud Backend Worker did not respond (it may be waking up — try again in 15s)." }, 503);
    }

    // --- Schedules ---
    if (path === "/api/dashboard/schedules" && method === "GET") {
      const list = [...(await loadMetaList("sync_schedules"))].sort((a, b) => String(a.time).localeCompare(String(b.time)));
      const hasSeriesIds = list.some((s) => s.series_ids);
      let seriesTitleMap = {};
      if (hasSeriesIds) {
        await ensureSeriesLoaded();
        for (const s of getAllCachedSeries()) seriesTitleMap[Number(s.id)] = s.title;
      }
      return makeJsonResponse(list.map((s) => {
        const sids = s.series_ids ? String(s.series_ids).split(",").map((x) => Number(x.trim())).filter(Boolean) : [];
        return {
          id: s.id,
          time: s.time,
          sources: String(s.sources || "").split(",").map((x) => x.trim()).filter(Boolean),
          sync_movies: Boolean(s.sync_movies),
          sync_series: Boolean(s.sync_series),
          max_pages: Number(s.max_pages || 5),
          enabled: Boolean(s.enabled),
          series_ids: sids,
          series_details: sids.map((id) => ({ id, title: seriesTitleMap[id] || `Series #${id}` })),
        };
      }));
    }
    if (path === "/api/dashboard/schedules" && method === "POST") {
      const st = await ensureState();
      const list = await loadMetaList("sync_schedules");
      const id = nextAutoId(st, "sync_schedules");
      list.push({
        id,
        time: body.time,
        sources: (body.sources || []).join(","),
        sync_movies: body.sync_movies ? 1 : 0,
        sync_series: body.sync_series ? 1 : 0,
        max_pages: Number(body.max_pages || 5),
        enabled: body.enabled ? 1 : 0,
        series_ids: body.series_ids && body.series_ids.length ? body.series_ids.join(",") : null,
      });
      await saveMetaList("sync_schedules", list);
      return makeJsonResponse({ message: "Sync schedule created successfully", schedule_id: id });
    }
    m = /^\/api\/dashboard\/schedules\/(\d+)\/toggle$/.exec(path);
    if (m && method === "PUT") {
      const id = Number(m[1]);
      const list = await loadMetaList("sync_schedules");
      const s = list.find((x) => Number(x.id) === id);
      if (!s) return makeJsonResponse({ detail: "Schedule not found" }, 404);
      s.enabled = s.enabled ? 0 : 1;
      await saveMetaList("sync_schedules", list);
      return makeJsonResponse({ message: "Sync schedule status updated", enabled: Boolean(s.enabled) });
    }
    m = /^\/api\/dashboard\/schedules\/(\d+)$/.exec(path);
    if (m) {
      const id = Number(m[1]);
      const list = await loadMetaList("sync_schedules");
      if (method === "PUT") {
        const s = list.find((x) => Number(x.id) === id);
        if (!s) return makeJsonResponse({ detail: "Schedule not found" }, 404);
        s.time = body.time;
        s.sources = (body.sources || []).join(",");
        s.sync_movies = body.sync_movies ? 1 : 0;
        s.sync_series = body.sync_series ? 1 : 0;
        s.max_pages = Number(body.max_pages || 5);
        s.enabled = body.enabled ? 1 : 0;
        s.series_ids = body.series_ids && body.series_ids.length ? body.series_ids.join(",") : null;
        await saveMetaList("sync_schedules", list);
        return makeJsonResponse({ message: "Sync schedule updated successfully" });
      }
      if (method === "DELETE") {
        await saveMetaList("sync_schedules", list.filter((x) => Number(x.id) !== id));
        return makeJsonResponse({ message: "Sync schedule deleted successfully" });
      }
    }

    // --- Users ---
    if (path === "/api/dashboard/users" && method === "GET") {
      const list = [...(await loadMetaList("users"))].sort((a, b) => Number(b.id) - Number(a.id));
      return makeJsonResponse(list.map((u) => ({ ...u, exp_date: u.exp_date || "", created_at: u.created_at || "" })));
    }
    if (path === "/api/dashboard/users" && method === "POST") {
      const st = await ensureState();
      const list = await loadMetaList("users");
      if (list.some((u) => u.username === body.username)) {
        return makeJsonResponse({ detail: "Username already exists" }, 400);
      }
      const id = nextAutoId(st, "users");
      list.push({
        id,
        username: body.username,
        password: body.password,
        role: body.role || "stream_user",
        status: body.status || "Active",
        exp_date: body.exp_date || null,
        max_connections: Number(body.max_connections || 1),
        created_at: nowIso(),
      });
      await saveMetaList("users", list);
      return makeJsonResponse({ message: "User created successfully", user_id: id });
    }
    m = /^\/api\/dashboard\/users\/(\d+)$/.exec(path);
    if (m) {
      const id = Number(m[1]);
      const me = getSessionUser();
      const list = await loadMetaList("users");
      const u = list.find((x) => Number(x.id) === id);
      if (!u) return makeJsonResponse({ detail: "User not found" }, 404);
      if (method === "PUT") {
        if (me && Number(me.id) === id && (body.role !== "admin" || body.status !== "Active")) {
          return makeJsonResponse({ detail: "You cannot change your own role or disable your own admin account." }, 400);
        }
        Object.assign(u, {
          username: body.username,
          password: body.password,
          role: body.role,
          status: body.status,
          exp_date: body.exp_date || null,
          max_connections: Number(body.max_connections || 1),
        });
        await saveMetaList("users", list);
        return makeJsonResponse({ message: "User updated successfully" });
      }
      if (method === "DELETE") {
        if (me && Number(me.id) === id) {
          return makeJsonResponse({ detail: "You cannot delete your own admin account." }, 400);
        }
        await saveMetaList("users", list.filter((x) => Number(x.id) !== id));
        return makeJsonResponse({ message: "User deleted successfully" });
      }
    }

    // --- Settings ---
    if (path === "/api/dashboard/settings" && method === "GET") {
      if (!cache.settings) {
        cache.settings = (await fsGetDoc(META, "settings")) || {
          app_name: "Pro IPTV Server",
          port: 8000,
          user_agent: "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
          default_referer: "https://streamruby.com/",
          backend_url: getBackendUrl() || "http://localhost:8000",
        };
      }
      return makeJsonResponse({
        app_name: cache.settings.app_name || "Pro IPTV Server",
        port: Number(cache.settings.port || 8000),
        user_agent: cache.settings.user_agent || "",
        default_referer: cache.settings.default_referer || "",
        backend_url: getBackendUrl() || cache.settings.backend_url || "",
        allowed_admin_emails: normalizeEmailList(cache.settings.allowed_admin_emails),
      });
    }
    if (path === "/api/dashboard/settings" && method === "POST") {
      const st = await ensureState();
      const nextVer = ((st.chunk_versions && st.chunk_versions.settings) || 0) + 1;
      const saved = {
        version: nextVer,
        app_name: body.app_name,
        port: Number(body.port || 8000),
        user_agent: body.user_agent,
        default_referer: body.default_referer,
        backend_url: (body.backend_url !== undefined ? body.backend_url : getBackendUrl()) || "",
        allowed_admin_emails: body.allowed_admin_emails !== undefined
          ? normalizeEmailList(body.allowed_admin_emails)
          : normalizeEmailList(cache.settings && cache.settings.allowed_admin_emails),
        updated_at: nowIso(),
      };
      if (body.backend_url !== undefined) setBackendUrl(body.backend_url);
      cache.settings = saved;
      st.chunk_versions = { ...(st.chunk_versions || {}), settings: nextVer };
      st.catalog_version = (st.catalog_version || 0) + 1;
      st.updated_at = saved.updated_at;
      st.updated_by = "web";
      await fsBatchWrite([
        { type: "set", collection: META, docId: "settings", data: saved },
        { type: "set", collection: META, docId: "state", data: st },
      ]);
      // Also notify Python backend if online
      tryBackendFetch(path, options, 3000).catch(() => {});
      return makeJsonResponse({ message: "Settings saved to Firestore successfully" });
    }

    // --- Clear Database ---
    if (path === "/api/dashboard/clear" && method === "POST") return await handleClearDatabase(body || {});

    // --- Crawler / Sync (Hybrid Python Worker with rate-limited Firestore fallback) ---
    if (path === "/api/dashboard/sync/status" && method === "GET") {
      if (document.hidden && cache.syncStatus) {
        return makeJsonResponse(cache.syncStatus);
      }
      const res = await tryBackendFetch(path, options, 2000);
      if (res && res.ok) {
        const data = await res.json();
        cache.syncStatus = data;
        cache.syncStatusFetchedAt = Date.now();
        return makeJsonResponse(data);
      }
      // Throttle Firestore reads to at most once every 30s to protect free-tier quota
      if (!cache.syncStatus || Date.now() - cache.syncStatusFetchedAt > 30000) {
        const fsSync = await fsGetDoc(META, "sync_status");
        cache.syncStatus = fsSync || { status: "idle", progress: 0, started_at: null, ended_at: null, log_count: 0 };
        cache.syncStatusFetchedAt = Date.now();
      }
      return makeJsonResponse(cache.syncStatus);
    }
    if (path === "/api/dashboard/sync/logs" && method === "GET") {
      const res = await tryBackendFetch(`${path}${parsed.search}`, options, 2500);
      if (res && res.ok) return res;
      const fsSync = cache.syncStatus || (await fsGetDoc(META, "sync_status"));
      const since = parseInt(params.get("since_line") || "0", 10);
      const logs = (fsSync && fsSync.recent_logs) || [];
      return makeJsonResponse({ logs: logs.slice(since), status: (fsSync && fsSync.status) || "idle", progress: (fsSync && fsSync.progress) || 0 });
    }
    if ((path === "/api/dashboard/sync" || path === "/api/dashboard/sync/stop") && method === "POST") {
      const res = await tryBackendFetch(path, options, 30000);
      if (res) return res;
      return makeJsonResponse({
        error: "Cloud Backend Worker did not respond (it may be waking up — wait 15s and try again).",
      }, 503);
    }

    return makeJsonResponse({ detail: `Unhandled route: ${method} ${path}` }, 404);
  } catch (err) {
    console.error("Firestore API Router error:", path, err);
    return makeJsonResponse({ detail: err.message || "Firestore operation failed" }, 500);
  }
}

// Install global fetch interceptor for /api/admin/* and /api/dashboard/*
export function installFirestoreFetchRouter() {
  window.fetch = async function (input, init) {
    const urlStr = typeof input === "string" ? input : (input && input.url) || "";
    if (urlStr.startsWith("/api/admin/") || urlStr.startsWith("/api/dashboard/")) {
      return routeApiRequest(urlStr, init);
    }
    // Rewrite relative stream preview requests to Python backend URL if configured
    if (
      urlStr.startsWith("/movie/") ||
      urlStr.startsWith("/series/") ||
      urlStr.startsWith("/live/")
    ) {
      const backend = getBackendUrl();
      if (backend) {
        return originalFetch(`${backend}${urlStr}`, init);
      }
    }
    return originalFetch(input, init);
  };

  window.iptvFirestore = {
    db,
    auth,
    loginWithGoogle,
    checkGoogleRedirectLogin,
    getSessionUser,
    clearSessionUser,
    getBackendUrl,
    setBackendUrl,
    clearMemoryCache,
    tryBackendFetch,
    getMetrics: () => ({
      reads: cache.firestoreReads,
      writes: cache.firestoreWrites,
      backendOnline: cache.backendOnline,
    }),
    getRawStreamUrl: (type, id) => {
      const numId = Number(id);
      if (type === "movie") {
        const m = getAllCachedMovies().find((x) => Number(x.id) === numId);
        return m ? m.stream_url : "";
      }
      if (type === "channel") {
        const ch = (cache.channels || []).find((x) => Number(x.id) === numId);
        return ch ? ch.stream_url : "";
      }
      if (type === "series") {
        for (const arr of cache.episodeChunks.values()) {
          const ep = arr.find((x) => Number(x.id) === numId);
          if (ep) return ep.stream_url;
        }
      }
      return "";
    },
  };
}
