"""Web server cục bộ để bắt đầu quét và xem thông tin CCCD."""

from __future__ import annotations

import argparse
import base64
import binascii
import hmac
import json
import mimetypes
import os
import re
import sys
import threading
import time
import uuid
from copy import deepcopy
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlparse

from .oled import OledManager
from .scanner import ScanResult, scan_card
from .webcam import WebcamManager

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WEB_ROOT = PROJECT_ROOT / "web"
RUNNING_STATES = {
    "waiting_for_card",
    "authenticating",
    "reading_dg1",
    "reading_dg2",
    "saving_firebase",
    "verifying_face",
    "opening_door",
}


class DoorController:
    """Quản lý mở cửa có hẹn giờ tự đóng (mặc định 60s) và đóng ngay qua web."""

    def __init__(self, on_change: Callable[..., None] | None = None):
        self._lock = threading.Lock()
        self._on_change = on_change
        self._is_open = False
        self._closes_at: float | None = None
        self._duration: float | None = None
        self._timer: threading.Timer | None = None

    def set_on_change(self, on_change: Callable[..., None] | None) -> None:
        self._on_change = on_change

    def _cancel_timer_locked(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def status(self) -> dict[str, object]:
        with self._lock:
            remaining = 0
            if self._is_open and self._closes_at is not None:
                remaining = max(0, int(round(self._closes_at - time.monotonic())))
            return {
                "door_is_open": self._is_open,
                "door_remaining_seconds": remaining,
            }

    def open(self) -> tuple[str, float]:
        from .door import open_door

        with self._lock:
            self._cancel_timer_locked()
            actuator, duration = open_door()
            self._is_open = True
            self._duration = duration
            self._closes_at = time.monotonic() + duration
            timer = threading.Timer(duration, self._auto_close)
            timer.daemon = True
            self._timer = timer
            timer.start()
        if self._on_change is not None:
            self._on_change()
        return actuator, duration

    def _auto_close(self) -> None:
        try:
            self.close(auto=True)
        except Exception as exc:
            print(f"Không tự đóng được cửa sau khi hết giờ: {exc}", file=sys.stderr)

    def close(self, *, auto: bool = False) -> tuple[str, float | None]:
        from .door import close_door

        with self._lock:
            self._cancel_timer_locked()
            prev_duration = self._duration
            actuator = close_door()
            self._is_open = False
            self._closes_at = None
            self._duration = None
        if self._on_change is not None:
            self._on_change(auto=auto, duration=prev_duration)
        return actuator, prev_duration

    def shutdown(self) -> None:
        with self._lock:
            self._cancel_timer_locked()


class ScanManager:
    def __init__(
        self,
        on_change: Callable[[], None] | None = None,
        get_door_state: Callable[[], dict[str, object]] | None = None,
    ):
        self._lock = threading.Lock()
        self._on_change = on_change
        self._get_door_state = get_door_state
        self._photo_path: Path | None = None
        self._record_id: str | None = None
        self._scan_finished_at: float | None = None
        self._face_verifying = False
        self._last_face_frame: bytes | None = None
        self._face_frame_version = 0
        self._last_mismatch_logged_at: float | None = None
        self._last_mismatch_record_id: str | None = None
        self._face_history: list[dict[str, object]] = []
        self._face_history_frames: dict[str, bytes] = {}
        self._state = {
            "status": "idle",
            "message": "Nhập hoặc chụp MRZ 24 ký tự ở Bước 1 để bắt đầu đọc thẻ.",
            "progress": None,
            "data": None,
        }

    def set_on_change(self, on_change: Callable[[], None] | None) -> None:
        self._on_change = on_change

    def set_door_state_provider(self, provider: Callable[[], dict[str, object]] | None) -> None:
        self._get_door_state = provider

    def _notify(self) -> None:
        if self._on_change is not None:
            self._on_change()

    def snapshot(self) -> dict:
        with self._lock:
            snap = deepcopy(self._state)
        if self._get_door_state is not None:
            snap.update(self._get_door_state())
        return snap

    def start(self, mrz_key_info: str) -> tuple[bool, str]:
        key = "".join((mrz_key_info or "").split()).upper()
        if len(key) != 24 or any(char not in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ<" for char in key):
            return False, "MRZ key info cần đúng 24 ký tự gồm chữ in hoa, số hoặc dấu <."

        with self._lock:
            if self._state["status"] in RUNNING_STATES:
                return False, "Đang xử lý một lượt. Hãy đợi lượt đó kết thúc."
            self._photo_path = None
            self._record_id = None
            self._scan_finished_at = None
            self._face_verifying = False
            self._last_face_frame = None
            self._face_frame_version = 0
            self._last_mismatch_logged_at = None
            self._last_mismatch_record_id = None
            self._state = {
                "status": "waiting_for_card",
                "message": "Đang chờ CCCD trên đầu đọc NFC…",
                "progress": None,
                "data": None,
            }

        self._notify()
        thread = threading.Thread(target=self._scan, args=(key,), daemon=True)
        thread.start()
        return True, "Đã bắt đầu quét."

    def clear(self) -> None:
        with self._lock:
            if self._state["status"] in RUNNING_STATES:
                return
            self._photo_path = None
            self._record_id = None
            self._scan_finished_at = None
            self._face_verifying = False
            self._last_face_frame = None
            self._face_frame_version = 0
            self._last_mismatch_logged_at = None
            self._last_mismatch_record_id = None
            self._state = {
                "status": "idle",
                "message": "Nhập hoặc chụp MRZ 24 ký tự ở Bước 1 để bắt đầu đọc thẻ.",
                "progress": None,
                "data": None,
            }
        self._notify()

    def photo(self) -> tuple[bytes, str] | None:
        with self._lock:
            path = self._photo_path
        if path is None or not path.is_file():
            return None
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        return path.read_bytes(), content_type

    def last_face_frame(self) -> tuple[bytes, str] | None:
        with self._lock:
            frame = self._last_face_frame
        if not frame:
            return None
        return frame, "image/jpeg"

    def get_face_history_photo(self, scan_id: str) -> tuple[bytes, str] | None:
        with self._lock:
            frame = self._face_history_frames.get(scan_id)
        if frame:
            return frame, "image/jpeg"
        return None

    def delete_face_history_item(self, scan_id: str) -> bool:
        if not re.fullmatch(r"[0-9a-f]{32}", scan_id):
            raise ValueError("Mã lần quét mặt không hợp lệ.")

        removed_local = False
        with self._lock:
            before = len(self._face_history)
            self._face_history = [
                item for item in self._face_history if str(item.get("scan_id") or "") != scan_id
            ]
            removed_local = len(self._face_history) != before
            if self._face_history_frames.pop(scan_id, None) is not None:
                removed_local = True

        from .firebase_store import delete_face_scan

        removed_remote = delete_face_scan(scan_id)
        return removed_local or removed_remote

    def list_face_history(
        self,
        *,
        cursor: str | None = None,
        record_id: str | None = None,
    ) -> dict[str, object]:
        if record_id and not re.fullmatch(r"[0-9a-f]{64}", record_id):
            raise ValueError("Mã CCCD lọc lịch sử không hợp lệ.")

        with self._lock:
            local_items = [dict(item) for item in self._face_history]

        remote_page: dict[str, object] | None = None
        remote_error: Exception | None = None
        try:
            from .firebase_store import list_face_scans_page

            remote_page = list_face_scans_page(cursor=cursor)
        except ValueError:
            raise
        except Exception as exc:
            remote_error = exc

        if cursor and remote_page is None:
            raise RuntimeError(f"Không tải được lịch sử quét mặt từ Firebase: {remote_error}")

        merged: list[dict[str, object]] = []
        seen_ids: set[str] = set()
        if not cursor:
            for item in local_items:
                scan_id = str(item.get("scan_id") or "")
                if not scan_id or scan_id in seen_ids:
                    continue
                seen_ids.add(scan_id)
                merged.append(item)

        if remote_page is not None:
            for item in remote_page.get("items") or []:
                scan_id = str(item.get("scan_id") or "")
                if not scan_id or scan_id in seen_ids:
                    continue
                seen_ids.add(scan_id)
                merged.append(dict(item))
            has_more = bool(remote_page.get("has_more"))
            next_cursor = remote_page.get("next_cursor")
        else:
            if not local_items and remote_error is not None:
                raise RuntimeError(f"Không tải được lịch sử quét mặt từ Firebase: {remote_error}")
            has_more = False
            next_cursor = None

        if record_id:
            merged = [item for item in merged if item.get("record_id") == record_id]

        return {
            "items": merged,
            "has_more": has_more,
            "next_cursor": next_cursor,
        }

    def _update(self, stage: str, message: str, done: int | None, total: int | None) -> None:
        if stage == "done":
            stage = "saving_firebase"
            message = "Đã đọc CCCD. Đang lưu thông tin lên Firebase…"
        progress = None
        if done is not None and total is not None:
            progress = {"done": done, "total": total, "percent": int(done * 100 / total) if total else 100}
        with self._lock:
            self._state.update({"status": stage, "message": message, "progress": progress})
        self._notify()

    def _scan(self, key: str) -> None:
        try:
            result: ScanResult = scan_card(key, progress=self._update)
            from .firebase_store import save_cccd

            record_id = save_cccd(result.fields)
            photo_in_firebase = False
            photo_storage = None
            photo_message = ""
            photo_upload_error = None
            if result.photo_path is not None:
                try:
                    from .firebase_store import save_cccd_photo

                    photo_storage = save_cccd_photo(record_id, result.photo_path)
                    photo_in_firebase = True
                    storage_names = {
                        "cloudinary": "Cloudinary",
                        "storage": "Firebase Storage",
                        "firestore": "Firestore",
                    }
                    photo_message = f" Đã lưu cả ảnh chân dung lên {storage_names.get(photo_storage, 'Firebase')}."
                except Exception as exc:
                    photo_upload_error = str(exc) or "Lỗi không xác định khi lưu ảnh chân dung."
                    photo_message = f" Ảnh chân dung chưa được lưu: {photo_upload_error}"
            else:
                photo_message = " Không trích xuất được ảnh DG2, chỉ lưu dữ liệu chữ."
            with self._lock:
                self._photo_path = result.photo_path
                self._record_id = record_id
                self._scan_finished_at = time.monotonic()
                self._state = {
                    "status": "done",
                    "message": "Đọc CCCD thành công và đã lưu dữ liệu lên Firebase." + photo_message,
                    "progress": None,
                    "data": result.fields,
                    "mrz_lines": result.mrz_lines,
                    "record_id": record_id,
                    "photo_in_firebase": photo_in_firebase,
                    "photo_storage": photo_storage,
                    "photo_upload_error": photo_upload_error,
                    "can_verify_face": result.photo_path is not None,
                }
            self._notify()
        except Exception as exc:
            with self._lock:
                self._photo_path = None
                self._state = {
                    "status": "error",
                    "message": str(exc) or "Không đọc được thẻ.",
                    "progress": None,
                    "data": None,
                }
            self._notify()

    def begin_face_verification(self) -> Path:
        with self._lock:
            if self._state["status"] in {"door_opened", "door_closed"}:
                raise RuntimeError("Cửa đã mở cho CCCD này. Quét thẻ mới để bắt đầu lượt khác.")
            if self._face_verifying:
                raise RuntimeError("Đang xác thực khuôn mặt. Hãy đợi lượt đó kết thúc.")
            if self._state["status"] not in {"done", "face_mismatch", "face_error", "face_matched"}:
                raise RuntimeError("Hãy đọc và lưu CCCD lên Firebase trước khi xác thực khuôn mặt.")
            if not self._record_id:
                raise RuntimeError("Chưa có bản ghi CCCD đã lưu trên Firebase.")
            if self._photo_path is None:
                raise RuntimeError("Không có ảnh chân dung từ DG2 trên CCCD để đối chiếu.")
            if self._scan_finished_at is None or time.monotonic() - self._scan_finished_at > 300:
                raise RuntimeError("Lượt quét CCCD đã hết hạn. Hãy quét lại thẻ.")
            self._face_verifying = True
            self._state = {
                **self._state,
                "status": "verifying_face",
                "message": "Đang so khớp khuôn mặt với ảnh trên CCCD…",
                "progress": None,
            }
            photo_path = self._photo_path
        self._notify()
        return photo_path

    def _persist_face_scan_async(
        self,
        *,
        scan_id: str,
        record_id: str,
        full_name: str,
        document_number: str,
        status: str,
        matched: bool | None,
        unlocked: bool,
        score: float | None,
        message: str,
        frame_jpeg: bytes | None,
    ) -> None:
        def _worker() -> None:
            try:
                from .firebase_store import save_face_scan

                save_face_scan(
                    scan_id=scan_id,
                    record_id=record_id,
                    full_name=full_name,
                    document_number=document_number,
                    status=status,
                    matched=matched,
                    unlocked=unlocked,
                    score=score,
                    message=message,
                    frame_jpeg=frame_jpeg,
                )
            except Exception as exc:
                print(f"Chưa lưu được lịch sử quét mặt lên Firebase: {exc}", file=sys.stderr)

        threading.Thread(
            target=_worker,
            name=f"face-scan-save-{scan_id[:8]}",
            daemon=True,
        ).start()

    def _compact_face_frame(self, frame: bytes) -> bytes:
        try:
            from .firebase_store import _encode_photo_bytes

            encoded, _content_type = _encode_photo_bytes(frame, ".jpg")
            return encoded
        except Exception:
            return frame

    def finish_face_verification(
        self,
        *,
        status: str,
        message: str,
        score: float | None = None,
        frame: bytes | None = None,
        matched: bool | None = None,
        unlocked: bool = False,
    ) -> None:
        persist_payload: dict[str, object] | None = None
        compact_frame = self._compact_face_frame(frame) if frame else None
        now_iso = datetime.now(timezone.utc).isoformat()
        now_mono = time.monotonic()

        with self._lock:
            self._face_verifying = False
            next_state = {
                **self._state,
                "status": status,
                "message": message,
                "progress": None,
                "face_score": score,
            }
            if matched is not None:
                next_state["face_matched"] = matched

            if compact_frame and (score is not None or self._last_face_frame is None):
                self._last_face_frame = compact_frame
                self._face_frame_version += 1
                next_state["has_face_frame"] = True
                next_state["face_frame_version"] = self._face_frame_version
                next_state["last_face_scan_at"] = now_iso

            record_id = self._record_id
            data = self._state.get("data") if isinstance(self._state.get("data"), dict) else {}
            full_name = str(data.get("full_name") or "")
            document_number = str(data.get("document_number") or "")

            should_log = False
            if record_id and matched is True:
                should_log = True
            elif record_id and matched is False and score is not None:
                if (
                    self._last_mismatch_record_id != record_id
                    or self._last_mismatch_logged_at is None
                    or now_mono - self._last_mismatch_logged_at >= 4.0
                ):
                    should_log = True
                    self._last_mismatch_record_id = record_id
                    self._last_mismatch_logged_at = now_mono

            if should_log and record_id:
                scan_id = uuid.uuid4().hex
                entry: dict[str, object] = {
                    "scan_id": scan_id,
                    "record_id": record_id,
                    "full_name": full_name,
                    "document_number": document_number,
                    "status": status,
                    "matched": matched,
                    "unlocked": bool(unlocked),
                    "score": round(float(score), 4) if score is not None else None,
                    "message": message,
                    "scanned_at": now_iso,
                    "has_face_photo": bool(compact_frame),
                }
                self._face_history.insert(0, entry)
                if len(self._face_history) > 40:
                    removed = self._face_history.pop()
                    removed_id = str(removed.get("scan_id") or "")
                    self._face_history_frames.pop(removed_id, None)
                if compact_frame:
                    self._face_history_frames[scan_id] = compact_frame
                    if len(self._face_history_frames) > 40:
                        oldest_key = next(iter(self._face_history_frames))
                        if oldest_key != scan_id:
                            self._face_history_frames.pop(oldest_key, None)

                persist_payload = {
                    "scan_id": scan_id,
                    "record_id": record_id,
                    "full_name": full_name,
                    "document_number": document_number,
                    "status": status,
                    "matched": matched,
                    "unlocked": bool(unlocked),
                    "score": score,
                    "message": message,
                    "frame_jpeg": compact_frame,
                }

            self._state = next_state

        self._notify()
        if persist_payload is not None:
            self._persist_face_scan_async(**persist_payload)

    def set_face_opening(
        self,
        message: str,
        score: float,
        *,
        frame: bytes | None = None,
    ) -> None:
        """Show a successful match while the servo/relay is being actuated."""
        compact_frame = self._compact_face_frame(frame) if frame else None
        with self._lock:
            next_state = {
                **self._state,
                "status": "opening_door",
                "message": message,
                "progress": None,
                "face_score": score,
                "face_matched": True,
            }
            if compact_frame:
                self._last_face_frame = compact_frame
                self._face_frame_version += 1
                next_state["has_face_frame"] = True
                next_state["face_frame_version"] = self._face_frame_version
                next_state["last_face_scan_at"] = datetime.now(timezone.utc).isoformat()
            self._state = next_state
        self._notify()

    def mark_door_closed(self, *, auto: bool = False, duration: float | None = None) -> None:
        with self._lock:
            if self._state["status"] == "door_opened":
                if auto:
                    sec_text = f" {int(round(duration))} giây" if duration else ""
                    msg = f"Đã hết{sec_text}, cửa đã tự đóng lại."
                else:
                    msg = "Đã đóng cửa qua web."
                self._state = {
                    **self._state,
                    "status": "door_closed",
                    "message": msg,
                }
        self._notify()


class WebHandler(BaseHTTPRequestHandler):
    server: "CCCDHTTPServer"
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args) -> None:
        # Không ghi body, MRZ key hoặc dữ liệu CCCD vào log truy cập.
        super().log_message(format, *args)

    def _send(self, status: int, body: bytes, content_type: str, no_store: bool = True) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store" if no_store else "public, max-age=60")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _authorized(self) -> bool:
        password = self.server.password
        if not password:
            return True
        supplied = self.headers.get("Authorization", "")
        if not supplied.startswith("Basic "):
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="CCCD NFC", charset="UTF-8"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False
        try:
            actual = base64.b64decode(supplied[6:], validate=True)
        except (ValueError, binascii.Error):
            actual = b""
        expected = f"cccd:{password}".encode("utf-8")
        if hmac.compare_digest(actual, expected):
            return True
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="CCCD NFC", charset="UTF-8"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def do_GET(self) -> None:
        if not self._authorized():
            return
        path = urlparse(self.path).path
        if path == "/":
            index = WEB_ROOT / "index.html"
            self._send(200, index.read_bytes(), "text/html; charset=utf-8")
        elif path == "/api/status":
            self._send_json(200, self.server.scan_manager.snapshot())
        elif path == "/api/history":
            cursor = parse_qs(urlparse(self.path).query).get("cursor", [""])[0] or None
            try:
                from .firebase_store import list_cccd_page

                self._send_json(200, list_cccd_page(cursor=cursor))
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
            except Exception as exc:
                self._send_json(503, {"error": f"Không tải được lịch sử Firestore: {exc}"})
        elif path.startswith("/api/history/photo/"):
            record_id = path.removeprefix("/api/history/photo/")
            try:
                from .firebase_store import get_cccd_photo

                photo = get_cccd_photo(record_id)
                if photo is None:
                    self._send(404, b"No photo", "text/plain; charset=utf-8")
                else:
                    self._send(200, photo[0], photo[1])
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
            except Exception as exc:
                self._send_json(503, {"error": f"Không tải được ảnh CCCD: {exc}"})
        elif path == "/api/photo":
            photo = self.server.scan_manager.photo()
            if photo is None:
                self._send(404, b"No photo", "text/plain; charset=utf-8")
            else:
                self._send(200, photo[0], photo[1])
        elif path == "/api/face/last-frame":
            photo = self.server.scan_manager.last_face_frame()
            if photo is None:
                self._send(404, b"No face frame", "text/plain; charset=utf-8")
            else:
                self._send(200, photo[0], photo[1])
        elif path == "/api/face/history":
            query = parse_qs(urlparse(self.path).query)
            cursor = query.get("cursor", [""])[0] or None
            record_id = query.get("record_id", [""])[0] or None
            try:
                self._send_json(
                    200,
                    self.server.scan_manager.list_face_history(
                        cursor=cursor,
                        record_id=record_id,
                    ),
                )
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
            except Exception as exc:
                self._send_json(503, {"error": str(exc)})
        elif path.startswith("/api/face/history/photo/"):
            scan_id = path.removeprefix("/api/face/history/photo/")
            cached = self.server.scan_manager.get_face_history_photo(scan_id)
            if cached is not None:
                self._send(200, cached[0], cached[1])
                return
            try:
                from .firebase_store import get_face_scan_photo

                photo = get_face_scan_photo(scan_id)
                if photo is None:
                    self._send(404, b"No photo", "text/plain; charset=utf-8")
                else:
                    self._send(200, photo[0], photo[1])
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
            except Exception as exc:
                self._send_json(503, {"error": f"Không tải được ảnh quét mặt: {exc}"})
        elif path == "/api/camera/status":
            self._send_json(200, self.server.webcam_manager.snapshot())
        elif path == "/api/camera/frame":
            frame = self.server.webcam_manager.frame()
            if frame is None:
                self._send(404, b"No camera frame", "text/plain; charset=utf-8")
            else:
                self._send(200, frame, "image/jpeg")
        else:
            self._send(404, b"Not found", "text/plain; charset=utf-8")

    def do_POST(self) -> None:
        if not self._authorized():
            return
        path = urlparse(self.path).path
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "Content-Length không hợp lệ."})
            return
        if length < 0 or length > (8 * 1024 * 1024 if path == "/api/mrz-ocr" else 4096):
            self._send_json(413, {"error": "Yêu cầu quá lớn."})
            return
        if path == "/api/camera/start":
            try:
                payload = json.loads(self.rfile.read(length) or b"{}") if length else {}
            except (json.JSONDecodeError, UnicodeDecodeError):
                self._send_json(400, {"error": "Dữ liệu bật camera không hợp lệ."})
                return
            blocked_mrz_key = payload.get("blocked_mrz_key") if isinstance(payload, dict) else None
            if blocked_mrz_key is not None:
                blocked_mrz_key = str(blocked_mrz_key).replace(" ", "").upper()
                if len(blocked_mrz_key) != 24 or any(
                    char not in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ<" for char in blocked_mrz_key
                ):
                    self._send_json(400, {"error": "MRZ của thẻ vừa quét không hợp lệ."})
                    return
            started, message = self.server.webcam_manager.start(blocked_mrz_key=blocked_mrz_key)
            if not started:
                self._send_json(409 if message.startswith("Camera Pi đang chạy") else 503, {"error": message})
                return
            self._send_json(202, {"message": message})
            return
        if path == "/api/face/camera/start":
            if length:
                self.rfile.read(length)
            started, message = self.server.webcam_manager.start(recognize_mrz=False)
            if not started:
                self._send_json(409 if message.startswith("Camera Pi đang chạy") else 503, {"error": message})
                return
            self._send_json(202, {"message": message})
            return
        if path == "/api/camera/stop":
            if length:
                self.rfile.read(length)
            self.server.webcam_manager.stop()
            self._send_json(200, {"message": "Camera Pi đã tắt."})
            return
        if path == "/api/face/camera/stop":
            if length:
                self.rfile.read(length)
            self.server.webcam_manager.stop()
            self._send_json(200, {"message": "Camera xác thực đã tắt."})
            return
        if path == "/api/mrz-ocr":
            if length == 0:
                self._send_json(400, {"error": "Chưa nhận được ảnh."})
                return
            image_bytes = self.rfile.read(length)
            try:
                from .mrz_ocr import read_mrz_key

                key = read_mrz_key(image_bytes)
            except RuntimeError as exc:
                self._send_json(503, {"error": str(exc)})
                return
            except ValueError as exc:
                self._send_json(422, {"error": str(exc)})
                return
            self._send_json(200, {"mrz_key_info": key, "message": "Đã nhận diện MRZ. Kiểm tra mã rồi bấm Quét thẻ."})
            return
        if path == "/api/mrz-camera":
            if length:
                self.rfile.read(length)
                self._send_json(400, {"error": "Endpoint webcam không nhận nội dung gửi lên."})
                return
            try:
                from .mrz_ocr import read_mrz_key_from_camera

                key = read_mrz_key_from_camera()
            except RuntimeError as exc:
                self._send_json(503, {"error": str(exc)})
                return
            except ValueError as exc:
                self._send_json(422, {"error": str(exc)})
                return
            self._send_json(200, {"mrz_key_info": key, "message": "Đã đọc MRZ bằng webcam Pi. Kiểm tra mã rồi bấm Quét thẻ."})
            return
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._send_json(400, {"error": "JSON không hợp lệ."})
            return
        if not isinstance(payload, dict):
            self._send_json(400, {"error": "Dữ liệu gửi lên không hợp lệ."})
            return

        if path == "/api/scan":
            value = payload.get("mrz_key_info")
            if not isinstance(value, str) or not value.strip():
                self._send_json(400, {"error": "MRZ key info cần đúng 24 ký tự."})
                return
            try:
                from .firebase_store import ensure_firebase_ready

                ensure_firebase_ready()
            except RuntimeError as exc:
                self._send_json(503, {"error": str(exc)})
                return
            started, message = self.server.scan_manager.start(value)
            if not started:
                self._send_json(409 if message.startswith("Đang xử lý") else 400, {"error": message})
                return
            self._send_json(202, {"message": message})
        elif path == "/api/face/verify":
            photo_path = None
            score = None
            landmarks = None
            frame = None
            try:
                photo_path = self.server.scan_manager.begin_face_verification()
                frame, age = self.server.webcam_manager.frame_snapshot()
                if frame is None or age is None or age > 2.0:
                    raise RuntimeError("Chưa có khung hình webcam mới. Bật camera xác thực và thử lại.")

                from .face_verification import compare_faces_with_details

                try:
                    threshold = float(os.environ.get("CCCD_FACE_THRESHOLD", "0.363"))
                except ValueError as exc:
                    raise RuntimeError("CCCD_FACE_THRESHOLD cần là số từ 0 đến 1.") from exc
                if not 0 < threshold <= 1:
                    raise RuntimeError("CCCD_FACE_THRESHOLD cần nằm trong khoảng lớn hơn 0 đến 1.")

                score, matched, landmarks = compare_faces_with_details(
                    photo_path, frame, threshold
                )
                if not matched:
                    message = f"Khuôn mặt chưa khớp với ảnh CCCD (điểm {score:.3f}). Hãy thử lại."
                    self.server.scan_manager.finish_face_verification(
                        status="face_mismatch",
                        message=message,
                        score=score,
                        frame=frame,
                        matched=False,
                        unlocked=False,
                    )
                    self._send_json(200, {
                        "matched": False,
                        "unlocked": False,
                        "score": score,
                        "landmarks": landmarks,
                        "message": message,
                    })
                    return

                match_message = f"Khuôn mặt đã khớp (điểm {score:.3f})."
                self.server.scan_manager.set_face_opening(
                    f"{match_message} Đang kích hoạt chốt cửa…",
                    score,
                    frame=frame,
                )
                try:
                    actuator, duration = self.server.door_controller.open()
                except Exception as exc:
                    message = f"{match_message} Chưa mở được cửa: {exc}"
                    self.server.scan_manager.finish_face_verification(
                        status="face_matched",
                        message=message,
                        score=score,
                        frame=frame,
                        matched=True,
                        unlocked=False,
                    )
                    self._send_json(
                        200,
                        {
                            "matched": True,
                            "unlocked": False,
                            "status": "face_matched",
                            "score": score,
                            "landmarks": landmarks,
                            "message": message,
                        },
                    )
                    return

                seconds_text = int(round(duration))
                message = (
                    f"{match_message} Đã điều khiển {actuator} mở cửa "
                    f"(tự đóng sau {seconds_text} giây)."
                )
                self.server.scan_manager.finish_face_verification(
                    status="door_opened",
                    message=message,
                    score=score,
                    frame=frame,
                    matched=True,
                    unlocked=True,
                )
                self._send_json(
                    200,
                    {
                        "matched": True,
                        "unlocked": True,
                        "status": "door_opened",
                        "door_is_open": True,
                        "door_remaining_seconds": seconds_text,
                        "score": score,
                        "landmarks": landmarks,
                        "message": message,
                    },
                )
            except RuntimeError as exc:
                message = str(exc) or "Không xác thực được khuôn mặt."
                if photo_path is not None:
                    self.server.scan_manager.finish_face_verification(
                        status="face_error",
                        message=message,
                        score=score,
                        frame=frame,
                        matched=None,
                    )
                self._send_json(503, {"matched": False, "unlocked": False, "score": score, "error": message})
            except Exception as exc:
                message = f"Lỗi xác thực/mở cửa: {exc}"
                if photo_path is not None:
                    self.server.scan_manager.finish_face_verification(
                        status="face_error",
                        message=message,
                        score=score,
                        frame=frame,
                        matched=None,
                    )
                self._send_json(503, {"matched": score is not None, "unlocked": False, "score": score, "error": message})
        elif path == "/api/door/close":
            try:
                actuator, _duration = self.server.door_controller.close(auto=False)
            except Exception as exc:
                self._send_json(503, {"error": f"Chưa đóng được cửa: {exc}"})
                return
            self.server.scan_manager.mark_door_closed(auto=False)
            self._send_json(
                200,
                {
                    "closed": True,
                    "door_is_open": False,
                    "status": self.server.scan_manager.snapshot().get("status"),
                    "message": f"Đã điều khiển {actuator} đóng cửa.",
                },
            )
        elif path == "/api/face/history/delete":
            scan_id = payload.get("scan_id")
            if not isinstance(scan_id, str) or not scan_id.strip():
                self._send_json(400, {"error": "Thiếu mã lần quét mặt cần xóa."})
                return
            try:
                deleted = self.server.scan_manager.delete_face_history_item(scan_id.strip())
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except Exception as exc:
                self._send_json(503, {"error": f"Không xóa được lần quét mặt: {exc}"})
                return
            if not deleted:
                self._send_json(404, {"error": "Không tìm thấy lần quét mặt này hoặc đã bị xóa."})
                return
            self._send_json(200, {"deleted": True, "scan_id": scan_id.strip(), "message": "Đã xóa lần quét mặt."})
        elif path == "/api/history/delete":
            record_id = payload.get("record_id")
            if not isinstance(record_id, str) or not record_id.strip():
                self._send_json(400, {"error": "Thiếu mã CCCD cần xóa."})
                return
            try:
                from .firebase_store import delete_cccd

                deleted = delete_cccd(record_id.strip())
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except Exception as exc:
                self._send_json(503, {"error": f"Không xóa được CCCD: {exc}"})
                return
            if not deleted:
                self._send_json(404, {"error": "Không tìm thấy CCCD này hoặc đã bị xóa."})
                return
            self._send_json(200, {"deleted": True, "record_id": record_id.strip(), "message": "Đã xóa CCCD khỏi Firebase."})
        elif path == "/api/clear":
            self.server.scan_manager.clear()
            self._send_json(200, {"message": "Đã xóa thông tin khỏi trang."})
        else:
            self._send_json(404, {"error": "Not found"})


class CCCDHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, password: str | None = None):
        self.door_controller = DoorController()
        self.scan_manager = ScanManager(get_door_state=self.door_controller.status)
        self.webcam_manager = WebcamManager()
        self.password = password
        self.oled_manager: OledManager | None = None
        super().__init__(address, handler)
        self.door_controller.set_on_change(self._handle_door_change)
        try:
            self.oled_manager = OledManager(
                port=self.server_address[1],
                get_scan_state=self.scan_manager.snapshot,
                get_camera_state=self.webcam_manager.snapshot,
            )
            self.scan_manager.set_on_change(self.oled_manager.notify)
            self.webcam_manager.set_on_change(self.oled_manager.notify)
            self.oled_manager.start()
        except Exception as exc:
            print(f"Không khởi tạo được OLED ({exc}); web server vẫn chạy bình thường.", file=sys.stderr)

    def _handle_door_change(self, *, auto: bool | None = None, duration: float | None = None) -> None:
        if auto is not None:
            self.scan_manager.mark_door_closed(auto=auto, duration=duration)
        elif self.oled_manager is not None:
            self.oled_manager.notify()

    def handle_error(self, request, client_address) -> None:
        _exc_type, exc_value, _tb = sys.exc_info()
        if isinstance(exc_value, (BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)

    def server_close(self) -> None:
        self.door_controller.shutdown()
        if self.oled_manager is not None:
            self.oled_manager.stop()
        super().server_close()


def _preload_face_models() -> None:
    try:
        from .face_verification import preload_face_models

        preload_face_models()
        print("Model nhận diện khuôn mặt đã sẵn sàng.", flush=True)
    except Exception as exc:
        print(f"Chưa nạp được model khuôn mặt lúc khởi động: {exc}", flush=True)
    try:
        from .mrz_ocr import preload_ocr_engine

        preload_ocr_engine()
        print("Engine OCR đọc MRZ đã sẵn sàng.", flush=True)
    except Exception as exc:
        print(f"Chưa nạp được engine OCR lúc khởi động: {exc}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Web server đọc CCCD qua đầu đọc NFC trên Pi")
    parser.add_argument("--host", default="127.0.0.1", help="Mặc định chỉ truy cập ngay trên Pi")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    password = os.environ.get("CCCD_WEB_PASSWORD")
    if args.host not in {"127.0.0.1", "localhost", "::1"} and not password:
        parser.error("Đặt CCCD_WEB_PASSWORD trước khi mở server ra mạng LAN.")

    server = CCCDHTTPServer((args.host, args.port), WebHandler, password=password)
    threading.Thread(
        target=_preload_face_models,
        name="face-model-preload",
        daemon=True,
    ).start()
    print(f"Web server đang chạy tại http://{args.host}:{args.port}")
    print("Nhấn Ctrl+C để dừng.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nĐang dừng web server…")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
