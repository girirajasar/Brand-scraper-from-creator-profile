from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import inspect
import json
import os
import re
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from scraper import (
    BrandCollabScanner,
    ScanStorage,
    aggregate_master_brands,
    create_instaloader,
    normalize_username,
    parse_cookie_input,
    parse_profile_inputs,
)

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = BASE_DIR / "data"
SESSIONS_DIR = DATA_DIR / "sessions"
SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
STATIC_DIR.mkdir(parents=True, exist_ok=True)

@asynccontextmanager
async def lifespan(app_instance: FastAPI):
    manager.set_loop(asyncio.get_running_loop())
    yield


_fastapi_kwargs: Dict[str, Any] = {
    "title": "Instagram Brand Collab Extractor",
    "version": "1.0.0",
    "lifespan": lifespan,
}
if "telemetry" in inspect.signature(FastAPI.__init__).parameters:
    _fastapi_kwargs["telemetry"] = {
        "tracing": False,
        "metrics": False,
        "logs": False,
        "operation_spans": False,
    }

app = FastAPI(**_fastapi_kwargs)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class ParseProfilesRequest(BaseModel):
    raw_text: str = ""


class AuthConfigRequest(BaseModel):
    auth_mode: str = "anonymous"  # anonymous | session_file | cookies
    session_username: Optional[str] = None
    session_file_path: Optional[str] = None
    cookies_raw: Optional[str] = None


class StartScanRequest(BaseModel):
    profiles_raw: str = ""
    max_posts: Optional[int] = Field(default=50)
    speed_mode: str = "balanced"
    include_bio: bool = True
    include_reels: bool = False
    include_tagged: bool = False
    include_verified_tags: bool = True
    auth_mode: str = "anonymous"
    session_username: Optional[str] = None
    session_file_path: Optional[str] = None
    cookies_raw: Optional[str] = None
    append_results: bool = False


class ResumeScanRequest(BaseModel):
    max_posts: Optional[int] = Field(default=50)
    speed_mode: str = "balanced"
    include_bio: bool = True
    include_reels: bool = False
    include_tagged: bool = False
    include_verified_tags: bool = True
    auth_mode: str = "anonymous"
    session_username: Optional[str] = None
    session_file_path: Optional[str] = None
    cookies_raw: Optional[str] = None


class ScanManager:
    """Thread-safe coordinator for background scanning and SSE subscribers."""

    def __init__(self, data_dir: Path) -> None:
        self.storage = ScanStorage(data_dir)
        self._lock = threading.Lock()
        self._scanner: Optional[BrandCollabScanner] = None
        self._thread: Optional[threading.Thread] = None
        self._subscribers: Set[asyncio.Queue] = set()
        self._loop: Optional[asyncio.AbstractEventLoop] = None

        saved = self.storage.load_latest()
        self._state: Dict[str, Any] = {
            "status": "idle",
            "status_text": (
                f"Loaded {len(saved['master_brands'])} brand(s) from previous local scan."
                if saved["posts"]
                else "Ready. Paste Instagram profile URLs or @handles to start."
            ),
            "current_profile": None,
            "profile_index": 0,
            "total_profiles": 0,
            "post_index": 0,
            "post_total": None,
            "remaining_profiles": [],
            "posts": saved["posts"],
            "master_brands": saved["master_brands"],
            "logs": saved["logs"],
            "auth_info": "Anonymous mode (no login)",
            "error_message": None,
        }

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def get_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "status": self._state["status"],
                "status_text": self._state["status_text"],
                "current_profile": self._state["current_profile"],
                "profile_index": self._state["profile_index"],
                "total_profiles": self._state["total_profiles"],
                "post_index": self._state["post_index"],
                "post_total": self._state["post_total"],
                "remaining_profiles": list(self._state["remaining_profiles"]),
                "posts": list(self._state["posts"]),
                "master_brands": list(self._state["master_brands"]),
                "logs": list(self._state["logs"][-120:]),
                "auth_info": self._state["auth_info"],
                "error_message": self._state["error_message"],
            }

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=50)
        with self._lock:
            self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        with self._lock:
            self._subscribers.discard(queue)

    def _broadcast(self, snapshot: Dict[str, Any]) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        with self._lock:
            subscribers = list(self._subscribers)
        payload = json.dumps(snapshot, ensure_ascii=False)
        for queue in subscribers:
            def _push(q: asyncio.Queue = queue, data: str = payload) -> None:
                if q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                try:
                    q.put_nowait(data)
                except asyncio.QueueFull:
                    pass

            loop.call_soon_threadsafe(_push)

    def _on_scanner_update(self, new_state: Dict[str, Any]) -> None:
        with self._lock:
            self._state.update(new_state)
            snapshot = {
                "status": self._state["status"],
                "status_text": self._state["status_text"],
                "current_profile": self._state["current_profile"],
                "profile_index": self._state["profile_index"],
                "total_profiles": self._state["total_profiles"],
                "post_index": self._state["post_index"],
                "post_total": self._state["post_total"],
                "remaining_profiles": list(self._state["remaining_profiles"]),
                "posts": list(self._state["posts"]),
                "master_brands": list(self._state["master_brands"]),
                "logs": list(self._state["logs"][-120:]),
                "auth_info": self._state["auth_info"],
                "error_message": self._state["error_message"],
            }
        self._broadcast(snapshot)

    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def start_scan(
        self,
        profiles: List[str],
        max_posts: Optional[int],
        auth_config: Dict[str, Any],
        append_results: bool = False,
        speed_mode: str = "balanced",
        include_bio: bool = True,
        include_reels: bool = False,
        include_tagged: bool = False,
        include_verified_tags: bool = True,
    ) -> Dict[str, Any]:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                raise RuntimeError("A scan is already running.")

            initial_posts = list(self._state["posts"]) if append_results else []
            initial_logs = list(self._state["logs"]) if append_results else []

            self._scanner = BrandCollabScanner(
                storage=self.storage,
                on_update=self._on_scanner_update,
                speed_mode=speed_mode,
            )

            self._state.update(
                {
                    "status": "running",
                    "status_text": f"Starting scan for {len(profiles)} profile(s)...",
                    "current_profile": profiles[0] if profiles else None,
                    "profile_index": 0,
                    "total_profiles": len(profiles),
                    "post_index": 0,
                    "post_total": max_posts,
                    "remaining_profiles": list(profiles),
                    "posts": initial_posts,
                    "master_brands": aggregate_master_brands(initial_posts),
                    "logs": initial_logs,
                    "error_message": None,
                }
            )
            if not append_results:
                self.storage.save(initial_posts, initial_logs, {"status": "running"})

            scanner = self._scanner

            def _worker() -> None:
                final_state = scanner.run_scan(
                    profiles=profiles,
                    max_posts=max_posts,
                    auth_config=auth_config,
                    initial_posts=initial_posts,
                    initial_logs=initial_logs,
                    include_bio=include_bio,
                    include_reels=include_reels,
                    include_tagged=include_tagged,
                    include_verified_tags=include_verified_tags,
                )
                self._on_scanner_update(final_state)

            self._thread = threading.Thread(target=_worker, daemon=True)
            self._thread.start()

        snapshot = self.get_snapshot()
        self._broadcast(snapshot)
        return snapshot

    def resume_scan(
        self,
        max_posts: Optional[int],
        auth_config: Dict[str, Any],
        speed_mode: str = "balanced",
        include_bio: bool = True,
        include_reels: bool = False,
        include_tagged: bool = False,
        include_verified_tags: bool = True,
    ) -> Dict[str, Any]:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                raise RuntimeError("A scan is already running.")
            remaining = list(self._state.get("remaining_profiles") or [])
        if not remaining:
            raise ValueError("No remaining profiles to resume.")
        return self.start_scan(
            profiles=remaining,
            max_posts=max_posts,
            auth_config=auth_config,
            append_results=True,
            speed_mode=speed_mode,
            include_bio=include_bio,
            include_reels=include_reels,
            include_tagged=include_tagged,
            include_verified_tags=include_verified_tags,
        )

    def stop_scan(self) -> Dict[str, Any]:
        with self._lock:
            scanner = self._scanner
            if scanner and self._thread and self._thread.is_alive():
                scanner.request_stop()
                self._state["status_text"] = "Stopping scan cleanly..."
        snapshot = self.get_snapshot()
        self._broadcast(snapshot)
        return snapshot

    def clear_results(self) -> Dict[str, Any]:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                raise RuntimeError("Cannot clear results while a scan is running.")
            self._state.update(
                {
                    "status": "idle",
                    "status_text": "Cleared previous results. Ready to scan.",
                    "current_profile": None,
                    "profile_index": 0,
                    "total_profiles": 0,
                    "post_index": 0,
                    "post_total": None,
                    "remaining_profiles": [],
                    "posts": [],
                    "master_brands": [],
                    "logs": [],
                    "error_message": None,
                }
            )
            self.storage.save([], [], {"status": "idle"})
        snapshot = self.get_snapshot()
        self._broadcast(snapshot)
        return snapshot


manager = ScanManager(DATA_DIR)


def _build_auth_config(
    auth_mode: str,
    session_username: Optional[str],
    session_file_path: Optional[str],
    cookies_raw: Optional[str],
) -> Dict[str, Any]:
    mode = (auth_mode or "anonymous").strip().lower()
    cookies = parse_cookie_input(cookies_raw or "") if mode == "cookies" else None
    return {
        "auth_mode": mode,
        "session_username": session_username,
        "session_file_path": session_file_path,
        "cookies": cookies,
    }


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.post("/api/parse-profiles")
async def api_parse_profiles(payload: ParseProfilesRequest) -> JSONResponse:
    valid, ignored = parse_profile_inputs(payload.raw_text)
    return JSONResponse({"valid_handles": valid, "ignored": ignored})


@app.post("/api/upload-session")
async def api_upload_session(
    username: str = Form(...),
    session_file: UploadFile = File(...),
) -> JSONResponse:
    clean_username = normalize_username(username)
    if not clean_username or not re.match(r"^[a-z0-9._]{1,30}$", clean_username):
        raise HTTPException(status_code=400, detail="Please enter a valid Instagram username for the session file.")

    content = await session_file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Uploaded session file is empty.")

    target_path = SESSIONS_DIR / f"session-{clean_username}"
    with open(target_path, "wb") as f:
        f.write(content)

    try:
        _, info = create_instaloader(
            auth_mode="session_file",
            session_username=clean_username,
            session_file_path=str(target_path),
        )
    except Exception as exc:
        if target_path.exists():
            os.remove(target_path)
        raise HTTPException(status_code=400, detail=f"Invalid Instaloader session file: {exc}")

    return JSONResponse(
        {
            "ok": True,
            "username": clean_username,
            "session_file_path": str(target_path),
            "message": info,
        }
    )


@app.post("/api/test-auth")
async def api_test_auth(payload: AuthConfigRequest) -> JSONResponse:
    auth_config = _build_auth_config(
        payload.auth_mode,
        payload.session_username,
        payload.session_file_path,
        payload.cookies_raw,
    )
    try:
        loader, info = create_instaloader(**auth_config)
        logged_in_user = None
        if auth_config["auth_mode"] != "anonymous":
            try:
                logged_in_user = loader.test_login()
            except Exception as test_exc:
                return JSONResponse(
                    {
                        "ok": True,
                        "verified": False,
                        "message": f"{info} (Loaded locally; live verification note: {test_exc})",
                    }
                )
        return JSONResponse(
            {
                "ok": True,
                "verified": bool(logged_in_user) if auth_config["auth_mode"] != "anonymous" else True,
                "logged_in_as": logged_in_user,
                "message": (
                    f"Authenticated & verified as @{logged_in_user}"
                    if logged_in_user
                    else info
                ),
            }
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/scan/start")
async def api_scan_start(payload: StartScanRequest) -> JSONResponse:
    valid_handles, ignored = parse_profile_inputs(payload.profiles_raw)
    if not valid_handles:
        raise HTTPException(
            status_code=400,
            detail="No valid Instagram profile URLs or @handles found.",
        )

    max_posts = payload.max_posts if payload.max_posts and payload.max_posts > 0 else None
    auth_config = _build_auth_config(
        payload.auth_mode,
        payload.session_username,
        payload.session_file_path,
        payload.cookies_raw,
    )

    try:
        snapshot = manager.start_scan(
            profiles=valid_handles,
            max_posts=max_posts,
            auth_config=auth_config,
            append_results=payload.append_results,
            speed_mode=payload.speed_mode,
            include_bio=payload.include_bio,
            include_reels=payload.include_reels,
            include_tagged=payload.include_tagged,
            include_verified_tags=payload.include_verified_tags,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    snapshot["ignored_inputs"] = ignored
    return JSONResponse(snapshot)


@app.post("/api/scan/resume")
async def api_scan_resume(payload: ResumeScanRequest) -> JSONResponse:
    max_posts = payload.max_posts if payload.max_posts and payload.max_posts > 0 else None
    auth_config = _build_auth_config(
        payload.auth_mode,
        payload.session_username,
        payload.session_file_path,
        payload.cookies_raw,
    )
    try:
        snapshot = manager.resume_scan(
            max_posts=max_posts,
            auth_config=auth_config,
            speed_mode=payload.speed_mode,
            include_bio=payload.include_bio,
            include_reels=payload.include_reels,
            include_tagged=payload.include_tagged,
            include_verified_tags=payload.include_verified_tags,
        )
        return JSONResponse(snapshot)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/scan/stop")
async def api_scan_stop() -> JSONResponse:
    return JSONResponse(manager.stop_scan())


@app.post("/api/scan/clear")
async def api_scan_clear() -> JSONResponse:
    try:
        return JSONResponse(manager.clear_results())
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@app.get("/api/status")
async def api_status() -> JSONResponse:
    return JSONResponse(manager.get_snapshot())


@app.get("/api/events")
async def api_events() -> StreamingResponse:
    queue = manager.subscribe()

    async def event_stream():
        try:
            initial = json.dumps(manager.get_snapshot(), ensure_ascii=False)
            yield f"data: {initial}\n\n"
            while True:
                try:
                    data = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"data: {data}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            manager.unsubscribe(queue)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/export/master-brands.csv")
async def api_export_master_brands() -> Response:
    snapshot = manager.get_snapshot()
    manager.storage.save(snapshot["posts"], snapshot["logs"], {"status": snapshot["status"]})
    csv_path = manager.storage.master_csv_path
    content = csv_path.read_bytes() if csv_path.exists() else b""
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="master_brand_list.csv"'},
    )


@app.get("/api/export/detailed-posts.csv")
async def api_export_detailed_posts() -> Response:
    snapshot = manager.get_snapshot()
    manager.storage.save(snapshot["posts"], snapshot["logs"], {"status": snapshot["status"]})
    csv_path = manager.storage.detailed_csv_path
    content = csv_path.read_bytes() if csv_path.exists() else b""
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="detailed_post_report.csv"'},
    )
