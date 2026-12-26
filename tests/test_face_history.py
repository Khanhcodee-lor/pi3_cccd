"""Kiểm tra lưu, trả về ảnh quét mặt mới nhất và lịch sử các lần quét mặt."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
from io import BytesIO
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

from PIL import Image

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# Stub Raspberry Pi hardware dependencies when running unit tests off-device.
if "smartcard" not in sys.modules:
    scanner_stub = types.ModuleType("cccd_reader.scanner")
    scanner_stub.ScanResult = object
    scanner_stub.scan_card = lambda *_args, **_kwargs: None
    webcam_stub = types.ModuleType("cccd_reader.webcam")
    webcam_stub.WebcamManager = object
    oled_stub = types.ModuleType("cccd_reader.oled")
    oled_stub.OledManager = object
    sys.modules.setdefault("cccd_reader.scanner", scanner_stub)
    sys.modules.setdefault("cccd_reader.webcam", webcam_stub)
    sys.modules.setdefault("cccd_reader.oled", oled_stub)

from cccd_reader import firebase_store  # noqa: E402
from cccd_reader.web import ScanManager  # noqa: E402


def _make_jpeg_bytes(color: tuple[int, int, int]) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (120, 120), color=color).save(buf, format="JPEG", quality=85)
    return buf.getvalue()


class ScanManagerFaceHistoryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.record_id = hashlib.sha256(b"204030341").hexdigest()
        self.manager = ScanManager()
        with self.manager._lock:
            self.manager._record_id = self.record_id
            self.manager._state = {
                "status": "done",
                "message": "OK",
                "progress": None,
                "data": {
                    "full_name": "NGUYEN QUOC KHANH",
                    "document_number": "204030341",
                },
            }

    def test_records_mismatch_debounced_and_match_always_logged(self) -> None:
        mismatch_frame = _make_jpeg_bytes((200, 50, 50))
        match_frame = _make_jpeg_bytes((40, 170, 90))

        with patch.object(self.manager, "_persist_face_scan_async") as mock_persist:
            # Lần mismatch đầu tiên: cập nhật ảnh gần nhất & ghi 1 dòng lịch sử
            self.manager.finish_face_verification(
                status="face_mismatch",
                message="Chưa khớp (0.210)",
                score=0.21,
                frame=mismatch_frame,
                matched=False,
                unlocked=False,
            )
            # Lần mismatch ngay sau đó (<4s): vẫn cập nhật ảnh gần nhất nhưng không spam lịch sử
            mismatch_frame_2 = _make_jpeg_bytes((220, 70, 70))
            self.manager.finish_face_verification(
                status="face_mismatch",
                message="Chưa khớp (0.240)",
                score=0.24,
                frame=mismatch_frame_2,
                matched=False,
                unlocked=False,
            )
            # Lần lỗi không thấy khuôn mặt (score=None): KHÔNG xóa mất ảnh khuôn mặt vừa quét
            empty_frame = _make_jpeg_bytes((20, 20, 20))
            self.manager.finish_face_verification(
                status="face_error",
                message="Không tìm thấy khuôn mặt trong camera.",
                score=None,
                frame=empty_frame,
                matched=None,
            )
            # Lần khớp: LUÔN ghi ngay lịch sử & cập nhật ảnh mới nhất
            self.manager.finish_face_verification(
                status="door_opened",
                message="Khuôn mặt đã khớp (0.612)",
                score=0.612,
                frame=match_frame,
                matched=True,
                unlocked=True,
            )

            self.assertEqual(mock_persist.call_count, 2)

        snap = self.manager.snapshot()
        self.assertTrue(snap["has_face_frame"])
        self.assertEqual(snap["face_score"], 0.612)
        self.assertTrue(snap["face_matched"])

        last_frame = self.manager.last_face_frame()
        self.assertIsNotNone(last_frame)
        self.assertEqual(last_frame[0], match_frame)

        history = self.manager.list_face_history(record_id=self.record_id)
        items = history["items"]
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["status"], "door_opened")
        self.assertTrue(items[0]["unlocked"])
        self.assertEqual(items[1]["status"], "face_mismatch")
        self.assertEqual(items[1]["document_number"], "204030341")

        # Kiểm tra lấy lại được từng ảnh lịch sử từ cache RAM
        matched_scan_id = str(items[0]["scan_id"])
        photo = self.manager.get_face_history_photo(matched_scan_id)
        self.assertIsNotNone(photo)
        self.assertEqual(photo[0], match_frame)

        # Kiểm tra không xóa ảnh khuôn mặt bằng empty_frame trước lúc match:
        # nếu thử lọc với record_id khác thì trả rỗng
        other_id = hashlib.sha256(b"999999999").hexdigest()
        self.assertEqual(self.manager.list_face_history(record_id=other_id)["items"], [])


class FirebaseFaceHistoryStoreTest(unittest.TestCase):
    def test_save_and_list_face_scan_via_firestore_and_cloudinary(self) -> None:
        docs: dict[str, dict] = {}
        scan_id = "a" * 32
        record_id = "b" * 64
        frame = _make_jpeg_bytes((15, 110, 95))

        class _FakeSnapshot:
            def __init__(self, doc_id: str, data: dict | None):
                self.id = doc_id
                self._data = data
                self.exists = data is not None

            def to_dict(self):
                return self._data

        class _FakeDoc:
            def __init__(self, doc_id: str):
                self._doc_id = doc_id

            def set(self, data: dict, merge: bool = False):
                existing = dict(docs.get(self._doc_id, {})) if merge else {}
                for k, v in data.items():
                    if v is _FakeFirestore.DELETE_FIELD:
                        existing.pop(k, None)
                    elif v is _FakeFirestore.SERVER_TIMESTAMP:
                        existing[k] = datetime(2026, 12, 27, 0, 45, tzinfo=timezone.utc)
                    else:
                        existing[k] = v
                docs[self._doc_id] = existing

            def get(self):
                return _FakeSnapshot(self._doc_id, docs.get(self._doc_id))

        class _FakeQuery:
            def __init__(self, items):
                self._items = items
                self._limit = None

            def order_by(self, *_args, **_kwargs):
                return self

            def start_after(self, _snapshot):
                return self

            def limit(self, n: int):
                self._limit = n
                return self

            def stream(self):
                snaps = [_FakeSnapshot(k, v) for k, v in self._items.items()]
                return snaps[: self._limit] if self._limit else snaps

        class _FakeCollection:
            def document(self, doc_id: str):
                return _FakeDoc(doc_id)

            def order_by(self, *args, **kwargs):
                return _FakeQuery(docs).order_by(*args, **kwargs)

        class _FakeClient:
            def collection(self, _name: str):
                return _FakeCollection()

        class _FakeFirestore:
            DELETE_FIELD = object()
            SERVER_TIMESTAMP = object()

            class Query:
                DESCENDING = "DESCENDING"

        with (
            patch.object(firebase_store, "_firestore_client", return_value=(_FakeClient(), _FakeFirestore)),
            patch.object(
                firebase_store,
                "_cloudinary_post_form",
                return_value={
                    "public_id": f"cccd_photos_face_scans/{record_id}/{scan_id}",
                    "format": "jpg",
                    "type": "private",
                },
            ) as mock_upload,
            patch.object(
                firebase_store,
                "_cloudinary_download_photo",
                return_value=(frame, "image/jpeg"),
            ),
        ):
            storage_used = firebase_store.save_face_scan(
                scan_id=scan_id,
                record_id=record_id,
                full_name="NGUYEN QUOC KHANH",
                document_number="204030341",
                status="door_opened",
                matched=True,
                unlocked=True,
                score=0.584,
                message="Khuôn mặt đã khớp (điểm 0.584).",
                frame_jpeg=frame,
            )
            self.assertEqual(storage_used, "cloudinary")
            self.assertEqual(mock_upload.call_count, 1)

            page = firebase_store.list_face_scans_page()
            self.assertEqual(len(page["items"]), 1)
            item = page["items"][0]
            self.assertEqual(item["scan_id"], scan_id)
            self.assertEqual(item["record_id"], record_id)
            self.assertTrue(item["has_face_photo"])
            self.assertEqual(item["score"], 0.584)

            downloaded = firebase_store.get_face_scan_photo(scan_id)
            self.assertEqual(downloaded, (frame, "image/jpeg"))


if __name__ == "__main__":
    unittest.main()
