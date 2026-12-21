import json
import os
import time
import threading
from typing import Any, Dict, List, Optional
import httpx
from ..core.config import settings


def to_firestore_value(val: Any) -> Dict[str, Any]:
    if val is None:
        return {"nullValue": None}
    if isinstance(val, bool):
        return {"booleanValue": val}
    if isinstance(val, int):
        return {"integerValue": str(val)}
    if isinstance(val, float):
        return {"doubleValue": val}
    if isinstance(val, str):
        return {"stringValue": val}
    if isinstance(val, list):
        return {"arrayValue": {"values": [to_firestore_value(v) for v in val]}}
    if isinstance(val, dict):
        return {"mapValue": {"fields": {str(k): to_firestore_value(v) for k, v in val.items()}}}
    return {"stringValue": str(val)}


def from_firestore_value(val: Dict[str, Any]) -> Any:
    if not isinstance(val, dict):
        return val
    if "nullValue" in val:
        return None
    if "booleanValue" in val:
        return bool(val["booleanValue"])
    if "integerValue" in val:
        return int(val["integerValue"])
    if "doubleValue" in val:
        return float(val["doubleValue"])
    if "stringValue" in val:
        return val["stringValue"]
    if "timestampValue" in val:
        return val["timestampValue"]
    if "arrayValue" in val:
        return [from_firestore_value(v) for v in val["arrayValue"].get("values", [])]
    if "mapValue" in val:
        return {k: from_firestore_value(v) for k, v in val["mapValue"].get("fields", {}).items()}
    return None


def to_firestore_fields(data: Dict[str, Any]) -> Dict[str, Any]:
    return {str(k): to_firestore_value(v) for k, v in data.items()}


def from_firestore_document(doc: Dict[str, Any]) -> Dict[str, Any]:
    fields = doc.get("fields", {})
    out = {k: from_firestore_value(v) for k, v in fields.items()}
    name = doc.get("name", "")
    if name:
        out["_doc_id"] = name.rsplit("/", 1)[-1]
    return out


class FirestoreRestClient:
    """
    Zero-dependency (httpx-only) Cloud Firestore REST API client optimized for
    Firebase Spark Free Tier. Supports:
      1) Service Account JSON (optional, via FIREBASE_SERVICE_ACCOUNT + google-auth)
      2) Firebase Auth Email/Password (optional, via FIREBASE_AUTH_EMAIL/PASSWORD)
      3) Firebase Web API Key (default, zero extra setup)
    """

    def __init__(
        self,
        project_id: Optional[str] = None,
        api_key: Optional[str] = None,
        database_id: Optional[str] = None,
    ):
        self.project_id = project_id or settings.FIREBASE_PROJECT_ID
        self.api_key = api_key or settings.FIREBASE_API_KEY
        self.database_id = database_id or settings.FIREBASE_DATABASE_ID or "(default)"
        self.base_url = (
            f"https://firestore.googleapis.com/v1/projects/{self.project_id}"
            f"/databases/{self.database_id}/documents"
        )
        self.doc_root = (
            f"projects/{self.project_id}/databases/{self.database_id}/documents"
        )
        self._token_lock = threading.Lock()
        self._bearer_token: Optional[str] = None
        self._token_expiry: float = 0.0
        self._client = httpx.Client(
            timeout=httpx.Timeout(30.0, connect=10.0),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )

    def close(self):
        try:
            self._client.close()
        except Exception:
            pass

    def _get_auth_headers_and_params(self) -> tuple[Dict[str, str], Dict[str, str]]:
        headers: Dict[str, str] = {"Content-Type": "application/json"}
        params: Dict[str, str] = {}

        token = self._ensure_bearer_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        elif self.api_key:
            params["key"] = self.api_key
        return headers, params

    def _ensure_bearer_token(self) -> Optional[str]:
        now = time.time()
        if self._bearer_token and now < self._token_expiry - 60:
            return self._bearer_token

        with self._token_lock:
            now = time.time()
            if self._bearer_token and now < self._token_expiry - 60:
                return self._bearer_token

            # Mode 1: Service Account JSON
            sa_path = settings.FIREBASE_SERVICE_ACCOUNT
            if sa_path and os.path.exists(sa_path):
                try:
                    from google.oauth2 import service_account
                    from google.auth.transport.requests import Request as GoogleAuthRequest

                    creds = service_account.Credentials.from_service_account_file(
                        sa_path,
                        scopes=["https://www.googleapis.com/auth/datastore"],
                    )
                    creds.refresh(GoogleAuthRequest())
                    self._bearer_token = creds.token
                    self._token_expiry = now + 3000
                    return self._bearer_token
                except Exception as e:
                    print(f"WARNING: Service account auth failed, falling back: {e}")

            # Mode 2: Firebase Auth Email/Password via Identity Toolkit
            if settings.FIREBASE_AUTH_EMAIL and settings.FIREBASE_AUTH_PASSWORD and self.api_key:
                try:
                    resp = self._client.post(
                        f"https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key={self.api_key}",
                        json={
                            "email": settings.FIREBASE_AUTH_EMAIL,
                            "password": settings.FIREBASE_AUTH_PASSWORD,
                            "returnSecureToken": True,
                        },
                    )
                    if resp.status_code == 200:
                        body = resp.json()
                        self._bearer_token = body["idToken"]
                        expires_in = int(body.get("expiresIn", 3600))
                        self._token_expiry = now + expires_in
                        return self._bearer_token
                    else:
                        print(f"WARNING: Firebase Auth sign-in failed ({resp.status_code}): {resp.text[:200]}")
                except Exception as e:
                    print(f"WARNING: Firebase Auth sign-in error: {e}")

            # Mode 3: Firebase CLI / Google ADC token (only if explicitly enabled via env)
            return None

    def _request(self, method: str, url: str, json_body: Any = None, extra_params: Optional[Dict[str, str]] = None, retries: int = 3) -> httpx.Response:
        last_exc = None
        for attempt in range(retries):
            headers, params = self._get_auth_headers_and_params()
            if extra_params:
                params.update(extra_params)
            try:
                resp = self._client.request(method, url, headers=headers, params=params, json=json_body)
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                    time.sleep(0.5 * (2 ** attempt))
                    continue
                return resp
            except Exception as e:
                last_exc = e
                if attempt < retries - 1:
                    time.sleep(0.5 * (2 ** attempt))
                    continue
                raise
        if last_exc:
            raise last_exc
        raise RuntimeError("Firestore request failed unexpectedly")

    def get_doc(self, collection: str, doc_id: str) -> Optional[Dict[str, Any]]:
        url = f"{self.base_url}/{collection}/{doc_id}"
        resp = self._request("GET", url)
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise RuntimeError(f"Firestore GET {collection}/{doc_id} failed ({resp.status_code}): {resp.text[:300]}")
        return from_firestore_document(resp.json())

    def set_doc(self, collection: str, doc_id: str, data: Dict[str, Any]) -> None:
        url = f"{self.base_url}/{collection}/{doc_id}"
        body = {"fields": to_firestore_fields(data)}
        resp = self._request("PATCH", url, json_body=body)
        if resp.status_code != 200:
            raise RuntimeError(f"Firestore SET {collection}/{doc_id} failed ({resp.status_code}): {resp.text[:300]}")

    def delete_doc(self, collection: str, doc_id: str) -> None:
        url = f"{self.base_url}/{collection}/{doc_id}"
        resp = self._request("DELETE", url)
        if resp.status_code not in (200, 404):
            raise RuntimeError(f"Firestore DELETE {collection}/{doc_id} failed ({resp.status_code}): {resp.text[:300]}")

    def list_docs(self, collection: str, page_size: int = 100) -> List[Dict[str, Any]]:
        url = f"{self.base_url}/{collection}"
        docs: List[Dict[str, Any]] = []
        page_token: Optional[str] = None
        while True:
            extra: Dict[str, str] = {"pageSize": str(page_size)}
            if page_token:
                extra["pageToken"] = page_token
            resp = self._request("GET", url, extra_params=extra)
            if resp.status_code == 404:
                return []
            if resp.status_code != 200:
                raise RuntimeError(f"Firestore LIST {collection} failed ({resp.status_code}): {resp.text[:300]}")
            body = resp.json()
            for raw_doc in body.get("documents", []):
                docs.append(from_firestore_document(raw_doc))
            page_token = body.get("nextPageToken")
            if not page_token:
                break
        return docs

    def batch_commit(self, writes: List[Dict[str, Any]]) -> None:
        """
        Commits writes in chunks of up to 20 ops per HTTP request (keeps each request
        comfortably under Firestore's 10 MiB batch payload cap even when chunks are 420 KB).
        Each write dict is either:
          {"op": "set", "collection": "...", "doc_id": "...", "data": {...}}
          {"op": "delete", "collection": "...", "doc_id": "..."}
        """
        if not writes:
            return
        url = f"{self.base_url}:commit"
        batch_size = 15  # 15 * 420 KB ~= 6.3 MB < 10 MB Firestore request limit
        for i in range(0, len(writes), batch_size):
            slice_ops = writes[i : i + batch_size]
            fs_writes = []
            for w in slice_ops:
                doc_name = f"{self.doc_root}/{w['collection']}/{w['doc_id']}"
                if w["op"] == "set":
                    fs_writes.append({
                        "update": {
                            "name": doc_name,
                            "fields": to_firestore_fields(w["data"]),
                        }
                    })
                elif w["op"] == "delete":
                    fs_writes.append({"delete": doc_name})
            resp = self._request("POST", url, json_body={"writes": fs_writes})
            if resp.status_code != 200:
                raise RuntimeError(
                    f"Firestore batch_commit failed ({resp.status_code}): {resp.text[:400]}"
                )
