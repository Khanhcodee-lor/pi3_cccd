"""Lưu thông tin CCCD vào Cloud Firestore bằng Firebase Admin SDK."""

from __future__ import annotations

import hashlib
import hmac
from io import BytesIO
import json
import mimetypes
import os
from pathlib import Path
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_LOCK = threading.Lock()
_MRZ_KEY_LOCK = threading.Lock()
_DEFAULT_STORAGE_BUCKET = "cccd-pi3.firebasestorage.app"
_DEFAULT_CLOUDINARY_CLOUD_NAME = "jcyc8w9i"
_DEFAULT_CLOUDINARY_API_KEY = "566445564523891"
_DEFAULT_CLOUDINARY_API_SECRET = "O1DnkPbP4_J4mr2b7It0V1-N8Yc"
_MAX_FIRESTORE_PHOTO_BYTES = 700_000
_FIELDS = (
    "full_name",
    "document_number",
    "sex",
    "date_of_birth",
    "nationality",
    "expiry_date",
    "document_type",
    "issuing_country",
)


def _firebase_app():
    try:
        import firebase_admin
        from firebase_admin import credentials
    except ImportError as exc:
        raise RuntimeError("Chưa cài Firebase Admin SDK. Chạy pip install -r requirements.txt.") from exc

    with _LOCK:
        try:
            app = firebase_admin.get_app()
        except ValueError:
            credential_file = os.environ.get("FIREBASE_SERVICE_ACCOUNT") or os.environ.get(
                "GOOGLE_APPLICATION_CREDENTIALS"
            )
            if credential_file:
                path = Path(credential_file).expanduser()
                if not path.is_file():
                    raise RuntimeError(f"Không tìm thấy Firebase service account: {path}")
                try:
                    credential = credentials.Certificate(str(path))
                except Exception as exc:
                    raise RuntimeError(f"Không đọc được Firebase service account: {exc}") from exc
            else:
                raise RuntimeError(
                    "Chưa cấu hình Firebase. Đặt FIREBASE_SERVICE_ACCOUNT trỏ tới service account JSON."
                )

            options = {}
            project_id = os.environ.get("FIREBASE_PROJECT_ID")
            if project_id:
                options["projectId"] = project_id
            try:
                app = firebase_admin.initialize_app(credential, options)
            except Exception as exc:
                raise RuntimeError(f"Không khởi tạo được Firebase Admin: {exc}") from exc

    return app


def _firestore_client():
    try:
        from firebase_admin import firestore
    except ImportError as exc:
        raise RuntimeError("Chưa cài Firebase Admin SDK. Chạy pip install -r requirements.txt.") from exc
    return firestore.client(app=_firebase_app()), firestore


def _storage_bucket():
    try:
        from firebase_admin import storage
    except ImportError as exc:
        raise RuntimeError("Firebase Admin SDK chưa có hỗ trợ Cloud Storage.") from exc

    bucket_name = os.environ.get("FIREBASE_STORAGE_BUCKET", "").strip() or _DEFAULT_STORAGE_BUCKET
    if bucket_name.startswith("gs://"):
        bucket_name = bucket_name[5:]
    return storage.bucket(bucket_name, app=_firebase_app())


def save_cccd(fields: dict[str, str]) -> str:
    """Ghi các trường đọc được vào Firestore; không lưu MRZ thô hay ảnh khuôn mặt."""
    document_number = (fields.get("document_number") or "").strip().upper()
    if not document_number or document_number == "KHÔNG CÓ DỮ LIỆU":
        raise RuntimeError("CCCD không có số giấy tờ hợp lệ để lưu Firebase.")

    client, firestore = _firestore_client()
    collection = os.environ.get("FIRESTORE_COLLECTION", "cccd_cards")
    record_id = hashlib.sha256(document_number.encode("utf-8")).hexdigest()
    data = {name: fields.get(name, "") for name in _FIELDS}
    data["updated_at"] = firestore.SERVER_TIMESTAMP
    client.collection(collection).document(record_id).set(data, merge=True)
    return record_id


def ensure_firebase_ready() -> None:
    """Fail before reading a card when the SDK or service account is not configured."""
    _firestore_client()


def _mrz_master_key() -> bytes:
    configured_path = os.environ.get("CCCD_MRZ_KEY_FILE", "").strip()
    key_path = Path(configured_path).expanduser() if configured_path else (
        Path.home() / ".config" / "p3_cccd" / "mrz-encryption.key"
    )
    with _MRZ_KEY_LOCK:
        key_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            descriptor = os.open(key_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            key = key_path.read_bytes()
        else:
            key = secrets.token_bytes(32)
            with os.fdopen(descriptor, "wb") as key_file:
                key_file.write(key)
                key_file.flush()
                os.fsync(key_file.fileno())
        if len(key) != 32:
            raise RuntimeError(
                f"Khóa mã hóa MRZ tại {key_path} phải có đúng 32 byte. Không xóa khóa này sau khi đăng ký thẻ."
            )
        try:
            os.chmod(key_path, 0o600)
        except OSError:
            pass
        return key


def _card_uid_hash(card_uid: str, master_key: bytes) -> str:
    try:
        uid = bytes.fromhex(card_uid)
    except ValueError as exc:
        raise ValueError("Đầu đọc trả mã NFC không hợp lệ.") from exc
    if len(uid) < 4 or len(uid) > 16:
        raise ValueError("Độ dài mã NFC của thẻ không hợp lệ.")
    lookup_key = hmac.new(master_key, b"cccd-nfc-uid-lookup-v1", hashlib.sha256).digest()
    return hmac.new(lookup_key, uid, hashlib.sha256).hexdigest()


def _encrypt_mrz_key(mrz_key_info: str, uid_hash: str, master_key: bytes) -> str:
    key_info = "".join(mrz_key_info.split()).upper()
    if len(key_info) != 24 or any(char not in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ<" for char in key_info):
        raise ValueError("MRZ key info cần đúng 24 ký tự ICAO.")
    encryption_key = hmac.new(master_key, b"cccd-mrz-aesgcm-v1", hashlib.sha256).digest()
    nonce = secrets.token_bytes(12)
    ciphertext = AESGCM(encryption_key).encrypt(
        nonce,
        key_info.encode("ascii"),
        bytes.fromhex(uid_hash),
    )
    return (nonce + ciphertext).hex()


def _decrypt_mrz_key(encrypted_value: str, uid_hash: str, master_key: bytes) -> str:
    try:
        sealed = bytes.fromhex(encrypted_value)
        nonce, ciphertext = sealed[:12], sealed[12:]
        encryption_key = hmac.new(master_key, b"cccd-mrz-aesgcm-v1", hashlib.sha256).digest()
        plaintext = AESGCM(encryption_key).decrypt(nonce, ciphertext, bytes.fromhex(uid_hash))
        key_info = plaintext.decode("ascii")
    except Exception as exc:
        raise RuntimeError(
            "Không giải mã được MRZ đã đăng ký. Kiểm tra khóa mã hóa cục bộ trên Pi; "
            "nếu khóa đã mất, cần đăng ký lại thẻ."
        ) from exc
    if len(key_info) != 24 or any(char not in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ<" for char in key_info):
        raise RuntimeError("MRZ giải mã từ Firebase không hợp lệ; cần đăng ký lại thẻ.")
    return key_info


def save_cccd_mrz(record_id: str, card_uid: str, mrz_key_info: str) -> None:
    """Store a UID lookup and encrypted BAC key; never write plaintext MRZ."""
    if not re.fullmatch(r"[0-9a-f]{64}", record_id):
        raise ValueError("Mã bản ghi CCCD không hợp lệ.")
    master_key = _mrz_master_key()
    uid_hash = _card_uid_hash(card_uid, master_key)
    encrypted_key = _encrypt_mrz_key(mrz_key_info, uid_hash, master_key)
    client, firestore = _firestore_client()
    collection = os.environ.get("CCCD_ACCESS_COLLECTION", "cccd_card_access")
    client.collection(collection).document(uid_hash).set({
        "record_id": record_id,
        "mrz_key_enc": encrypted_key,
        "key_version": 1,
        "updated_at": firestore.SERVER_TIMESTAMP,
    })


def find_cccd_mrz_by_uid(card_uid: str) -> str | None:
    """Find and decrypt a registered MRZ using only the local Pi key."""
    master_key = _mrz_master_key()
    uid_hash = _card_uid_hash(card_uid, master_key)
    collection = os.environ.get("CCCD_ACCESS_COLLECTION", "cccd_card_access")
    client, _firestore = _firestore_client()
    snapshot = client.collection(collection).document(uid_hash).get()
    if not snapshot.exists:
        return None
    data = snapshot.to_dict() or {}
    encrypted_key = data.get("mrz_key_enc")
    if not isinstance(encrypted_key, str):
        raise RuntimeError("Bản đăng ký NFC trên Firebase thiếu khóa MRZ; cần đăng ký lại thẻ.")
    return _decrypt_mrz_key(encrypted_key, uid_hash, master_key)


def _photo_storage_mode() -> str:
    mode = os.environ.get("FIREBASE_PHOTO_STORAGE", "cloudinary").strip().lower() or "cloudinary"
    if mode not in {"firestore", "cloudinary", "storage"}:
        raise RuntimeError("FIREBASE_PHOTO_STORAGE chỉ nhận `firestore`, `cloudinary` hoặc `storage`.")
    return mode


def _cloudinary_config() -> tuple[str, str, str, str, str]:
    cloud_name = os.environ.get("CLOUDINARY_CLOUD_NAME", "").strip() or _DEFAULT_CLOUDINARY_CLOUD_NAME
    api_key = os.environ.get("CLOUDINARY_API_KEY", "").strip() or _DEFAULT_CLOUDINARY_API_KEY
    api_secret = os.environ.get("CLOUDINARY_API_SECRET", "").strip() or _DEFAULT_CLOUDINARY_API_SECRET
    if not cloud_name or not api_key or not api_secret:
        raise RuntimeError(
            "Chưa cấu hình Cloudinary. Đặt CLOUDINARY_CLOUD_NAME, CLOUDINARY_API_KEY, "
            "CLOUDINARY_API_SECRET trong web.env."
        )
    folder = os.environ.get("CLOUDINARY_FOLDER", "cccd_photos").strip().strip("/") or "cccd_photos"
    delivery_type = os.environ.get("CLOUDINARY_DELIVERY_TYPE", "private").strip().lower() or "private"
    if delivery_type not in {"private", "authenticated", "upload"}:
        raise RuntimeError("CLOUDINARY_DELIVERY_TYPE chỉ nhận `private`, `authenticated` hoặc `upload`.")
    return cloud_name, api_key, api_secret, folder, delivery_type


def _cloudinary_signature(params: dict[str, str], api_secret: str) -> str:
    filtered = {key: str(val) for key, val in params.items() if val is not None and str(val) != ""}
    payload = "&".join(f"{key}={filtered[key]}" for key in sorted(filtered))
    return hashlib.sha1((payload + api_secret).encode("utf-8")).hexdigest()


def _multipart_form_data(
    fields: dict[str, str],
    file_field: tuple[str, str, str, bytes],
) -> tuple[bytes, str]:
    boundary = f"----cccd{uuid.uuid4().hex}"
    body = bytearray()
    for name, value in fields.items():
        body.extend(f"--{boundary}\r\n".encode("ascii"))
        body.extend(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        body.extend(f"{value}\r\n".encode("utf-8"))

    field_name, filename, content_type, data = file_field
    body.extend(f"--{boundary}\r\n".encode("ascii"))
    body.extend(
        f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'.encode("utf-8")
    )
    body.extend(f"Content-Type: {content_type}\r\n\r\n".encode("ascii"))
    body.extend(data)
    body.extend(f"\r\n--{boundary}--\r\n".encode("ascii"))
    return bytes(body), f"multipart/form-data; boundary={boundary}"


def _cloudinary_post_form(url: str, fields: dict[str, str], file_field: tuple[str, str, str, bytes] | None = None) -> dict:
    if file_field is not None:
        body, content_type = _multipart_form_data(fields, file_field)
    else:
        body = urllib.parse.urlencode(fields).encode("utf-8")
        content_type = "application/x-www-form-urlencoded"
    request = urllib.request.Request(url, data=body, method="POST")
    request.add_header("Content-Type", content_type)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"Lỗi Cloudinary ({exc.code}): {detail or exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Không kết nối được Cloudinary: {exc.reason}") from exc


def _cloudinary_upload_bytes(
    folder_prefix: str,
    item_id: str,
    photo_bytes: bytes,
    content_type: str,
) -> tuple[str, str, str]:
    cloud_name, api_key, api_secret, _folder, delivery_type = _cloudinary_config()
    timestamp = str(int(time.time()))
    public_id = f"{folder_prefix}/{item_id}/{uuid.uuid4().hex}"
    signed_params = {
        "public_id": public_id,
        "timestamp": timestamp,
        "type": delivery_type,
    }
    signature = _cloudinary_signature(signed_params, api_secret)
    fields = {
        **signed_params,
        "api_key": api_key,
        "signature": signature,
    }
    url = f"https://api.cloudinary.com/v1_1/{urllib.parse.quote(cloud_name)}/image/upload"
    payload = _cloudinary_post_form(url, fields, ("file", "photo.jpg", content_type, photo_bytes))
    uploaded_id = str(payload.get("public_id") or public_id)
    uploaded_format = str(payload.get("format") or "jpg")
    uploaded_type = str(payload.get("type") or delivery_type)
    return uploaded_id, uploaded_format, uploaded_type


def _cloudinary_upload_photo(record_id: str, path: Path) -> tuple[str, str, str, str]:
    _cloud_name, _api_key, _api_secret, folder, _delivery_type = _cloudinary_config()
    photo_bytes, content_type = _encode_firestore_photo(path)
    uploaded_id, uploaded_format, uploaded_type = _cloudinary_upload_bytes(
        folder,
        record_id,
        photo_bytes,
        content_type,
    )
    return uploaded_id, uploaded_format, uploaded_type, content_type


def _cloudinary_delete_photo(public_id: str, delivery_type: str) -> None:
    cloud_name, api_key, api_secret, _folder, default_type = _cloudinary_config()
    timestamp = str(int(time.time()))
    signed_params = {
        "invalidate": "true",
        "public_id": public_id,
        "timestamp": timestamp,
        "type": delivery_type or default_type,
    }
    fields = {
        **signed_params,
        "api_key": api_key,
        "signature": _cloudinary_signature(signed_params, api_secret),
    }
    url = f"https://api.cloudinary.com/v1_1/{urllib.parse.quote(cloud_name)}/image/destroy"
    _cloudinary_post_form(url, fields)


def _cloudinary_download_photo(public_id: str, img_format: str, delivery_type: str) -> tuple[bytes, str] | None:
    cloud_name, api_key, api_secret, _folder, default_type = _cloudinary_config()
    now = int(time.time())
    signed_params = {
        "expires_at": str(now + 120),
        "format": img_format or "jpg",
        "public_id": public_id,
        "timestamp": str(now),
        "type": delivery_type or default_type,
    }
    query = urllib.parse.urlencode({
        **signed_params,
        "api_key": api_key,
        "signature": _cloudinary_signature(signed_params, api_secret),
    })
    url = f"https://api.cloudinary.com/v1_1/{urllib.parse.quote(cloud_name)}/image/download?{query}"
    try:
        with urllib.request.urlopen(url, timeout=15) as response:
            content_type = response.headers.get_content_type() or "image/jpeg"
            return response.read(), content_type
    except Exception:
        return None


def _encode_photo_bytes(raw: bytes, source_suffix: str = ".jpg") -> tuple[bytes, str]:
    if source_suffix.lower() in {".jpg", ".jpeg"} and 0 < len(raw) <= _MAX_FIRESTORE_PHOTO_BYTES:
        return raw, "image/jpeg"

    try:
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError("Chưa cài Pillow để nén ảnh chân dung lưu vào Firestore.") from exc

    with Image.open(BytesIO(raw)) as source:
        rgb = source.convert("RGB")
        rgb.thumbnail((480, 640))
        for quality in (85, 72, 58):
            out = BytesIO()
            rgb.save(out, format="JPEG", quality=quality, optimize=True)
            encoded = out.getvalue()
            if len(encoded) <= _MAX_FIRESTORE_PHOTO_BYTES:
                return encoded, "image/jpeg"

        rgb.thumbnail((320, 420))
        out = BytesIO()
        rgb.save(out, format="JPEG", quality=60, optimize=True)
        encoded = out.getvalue()
        if len(encoded) <= _MAX_FIRESTORE_PHOTO_BYTES:
            return encoded, "image/jpeg"

    raise RuntimeError("Ảnh quá lớn để lưu trực tiếp vào Firestore.")


def _encode_firestore_photo(path: Path) -> tuple[bytes, str]:
    return _encode_photo_bytes(path.read_bytes(), path.suffix)


def _save_photo_to_document(
    document,
    firestore,
    *,
    storage_object_prefix: str,
    cloudinary_folder: str,
    item_id: str,
    encoded_bytes: bytes,
    content_type: str,
    extra_fields: dict | None = None,
    cleanup_previous: bool = True,
) -> str:
    mode = _photo_storage_mode()
    payload_base = dict(extra_fields or {})

    if mode == "firestore":
        document.set({
            **payload_base,
            "photo_bytes": encoded_bytes,
            "photo_content_type": content_type,
            "photo_object": firestore.DELETE_FIELD,
            "cloudinary_public_id": firestore.DELETE_FIELD,
            "cloudinary_format": firestore.DELETE_FIELD,
            "cloudinary_type": firestore.DELETE_FIELD,
        }, merge=True)
        return "firestore"

    if mode == "cloudinary":
        previous = (document.get().to_dict() or {}) if cleanup_previous else {}
        public_id, img_format, delivery_type = _cloudinary_upload_bytes(
            cloudinary_folder,
            item_id,
            encoded_bytes,
            content_type,
        )
        try:
            document.set({
                **payload_base,
                "cloudinary_public_id": public_id,
                "cloudinary_format": img_format,
                "cloudinary_type": delivery_type,
                "photo_content_type": content_type,
                "photo_bytes": firestore.DELETE_FIELD,
                "photo_object": firestore.DELETE_FIELD,
            }, merge=True)
        except Exception:
            try:
                _cloudinary_delete_photo(public_id, delivery_type)
            except Exception:
                pass
            raise
        if cleanup_previous:
            previous_id = previous.get("cloudinary_public_id")
            if isinstance(previous_id, str) and previous_id and previous_id != public_id:
                try:
                    _cloudinary_delete_photo(previous_id, str(previous.get("cloudinary_type") or delivery_type))
                except Exception:
                    pass
        return "cloudinary"

    bucket = _storage_bucket()
    previous = (document.get().to_dict() or {}) if cleanup_previous else {}
    object_name = f"{storage_object_prefix}/{item_id}/{uuid.uuid4().hex}"
    blob = bucket.blob(object_name)
    blob.upload_from_string(encoded_bytes, content_type=content_type)

    try:
        document.set({
            **payload_base,
            "photo_object": object_name,
            "photo_content_type": content_type,
            "photo_bytes": firestore.DELETE_FIELD,
            "cloudinary_public_id": firestore.DELETE_FIELD,
            "cloudinary_format": firestore.DELETE_FIELD,
            "cloudinary_type": firestore.DELETE_FIELD,
        }, merge=True)
    except Exception:
        try:
            blob.delete()
        except Exception:
            pass
        raise
    if cleanup_previous:
        previous_object = previous.get("photo_object")
        if isinstance(previous_object, str) and previous_object.startswith(f"{storage_object_prefix}/{item_id}/"):
            try:
                bucket.blob(previous_object).delete()
            except Exception:
                pass
    return "storage"


def _read_photo_from_document(data: dict, object_pattern: str) -> tuple[bytes, str] | None:
    photo_bytes = data.get("photo_bytes")
    if isinstance(photo_bytes, (bytes, bytearray)) and len(photo_bytes) > 0:
        return bytes(photo_bytes), data.get("photo_content_type") or "image/jpeg"

    cloudinary_id = data.get("cloudinary_public_id")
    if isinstance(cloudinary_id, str) and cloudinary_id:
        return _cloudinary_download_photo(
            cloudinary_id,
            str(data.get("cloudinary_format") or "jpg"),
            str(data.get("cloudinary_type") or "private"),
        )

    object_name = data.get("photo_object")
    if not object_name:
        return None
    if not isinstance(object_name, str) or not re.fullmatch(object_pattern, object_name):
        raise RuntimeError("Đường dẫn ảnh trong Firestore không hợp lệ.")

    try:
        blob = _storage_bucket().blob(object_name)
        if not blob.exists():
            return None
        return blob.download_as_bytes(), data.get("photo_content_type") or blob.content_type or "image/jpeg"
    except Exception:
        return None


def _delete_photo_from_document(data: dict, object_pattern: str) -> None:
    cloudinary_id = data.get("cloudinary_public_id")
    if isinstance(cloudinary_id, str) and cloudinary_id:
        try:
            _cloudinary_delete_photo(cloudinary_id, str(data.get("cloudinary_type") or "private"))
        except Exception:
            pass

    object_name = data.get("photo_object")
    if isinstance(object_name, str) and re.fullmatch(object_pattern, object_name):
        try:
            _storage_bucket().blob(object_name).delete()
        except Exception:
            pass


def delete_cccd(record_id: str) -> bool:
    """Xóa một bản ghi CCCD khỏi Firestore và xóa ảnh đính kèm (nếu có)."""
    if not re.fullmatch(r"[0-9a-f]{64}", record_id):
        raise ValueError("Mã CCCD không hợp lệ.")
    client, _firestore = _firestore_client()
    collection = os.environ.get("FIRESTORE_COLLECTION", "cccd_cards")
    document = client.collection(collection).document(record_id)
    snapshot = document.get()
    if not snapshot.exists:
        return False
    _delete_photo_from_document(snapshot.to_dict() or {}, rf"cccd_photos/{record_id}/[0-9a-f]{{32}}")
    document.delete()
    return True


def delete_face_scan(scan_id: str) -> bool:
    """Xóa một lần quét mặt khỏi Firestore và xóa ảnh camera đính kèm (nếu có)."""
    if not re.fullmatch(r"[0-9a-f]{32}", scan_id):
        raise ValueError("Mã lần quét mặt không hợp lệ.")
    client, _firestore = _firestore_client()
    collection = os.environ.get("FIRESTORE_FACE_HISTORY_COLLECTION", "cccd_face_scans")
    document = client.collection(collection).document(scan_id)
    snapshot = document.get()
    if not snapshot.exists:
        return False
    _delete_photo_from_document(snapshot.to_dict() or {}, r"cccd_face_scans/[0-9a-f]{64}/[0-9a-f]{32}")
    document.delete()
    return True


def save_cccd_photo(record_id: str, photo_path: Path) -> str:
    """Lưu ảnh DG2 lên Firestore (miễn phí), Cloudinary hoặc Cloud Storage."""
    if not re.fullmatch(r"[0-9a-f]{64}", record_id):
        raise ValueError("Mã CCCD không hợp lệ.")
    path = Path(photo_path)
    if not path.is_file():
        raise RuntimeError("Không tìm thấy ảnh DG2 để tải lên Firebase.")

    client, firestore = _firestore_client()
    collection = os.environ.get("FIRESTORE_COLLECTION", "cccd_cards")
    document = client.collection(collection).document(record_id)
    mode = _photo_storage_mode()

    if mode in {"firestore", "cloudinary"}:
        encoded_bytes, content_type = _encode_firestore_photo(path)
        cloudinary_folder = _cloudinary_config()[3] if mode == "cloudinary" else "cccd_photos"
        return _save_photo_to_document(
            document,
            firestore,
            storage_object_prefix="cccd_photos",
            cloudinary_folder=cloudinary_folder,
            item_id=record_id,
            encoded_bytes=encoded_bytes,
            content_type=content_type,
        )

    content_type = mimetypes.guess_type(path.name)[0] or {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".jp2": "image/jp2",
    }.get(path.suffix.lower(), "application/octet-stream")
    if not content_type.startswith("image/"):
        raise RuntimeError("Định dạng ảnh DG2 không được hỗ trợ.")
    return _save_photo_to_document(
        document,
        firestore,
        storage_object_prefix="cccd_photos",
        cloudinary_folder="cccd_photos",
        item_id=record_id,
        encoded_bytes=path.read_bytes(),
        content_type=content_type,
    )


def get_cccd_photo(record_id: str) -> tuple[bytes, str] | None:
    """Đọc ảnh DG2 đã lưu từ Firestore, Cloudinary hoặc Cloud Storage."""
    if not re.fullmatch(r"[0-9a-f]{64}", record_id):
        raise ValueError("Mã ảnh CCCD không hợp lệ.")
    client, _firestore = _firestore_client()
    collection = os.environ.get("FIRESTORE_COLLECTION", "cccd_cards")
    snapshot = client.collection(collection).document(record_id).get()
    if not snapshot.exists:
        return None
    data = snapshot.to_dict() or {}
    return _read_photo_from_document(data, rf"cccd_photos/{record_id}/[0-9a-f]{{32}}")


def save_face_scan(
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
    frame_jpeg: bytes | None = None,
) -> str | None:
    """Lưu một lần quét khuôn mặt kèm ảnh camera lên Firestore / Cloudinary."""
    if not re.fullmatch(r"[0-9a-f]{32}", scan_id):
        raise ValueError("Mã lần quét mặt không hợp lệ.")
    if not re.fullmatch(r"[0-9a-f]{64}", record_id):
        raise ValueError("Mã CCCD không hợp lệ.")

    client, firestore = _firestore_client()
    collection = os.environ.get("FIRESTORE_FACE_HISTORY_COLLECTION", "cccd_face_scans")
    document = client.collection(collection).document(scan_id)

    metadata = {
        "scan_id": scan_id,
        "record_id": record_id,
        "full_name": full_name or "",
        "document_number": document_number or "",
        "status": status,
        "matched": matched,
        "unlocked": bool(unlocked),
        "score": round(float(score), 4) if score is not None else None,
        "message": message or "",
        "scanned_at": firestore.SERVER_TIMESTAMP,
    }

    if frame_jpeg:
        encoded_bytes, content_type = _encode_photo_bytes(frame_jpeg, ".jpg")
        mode = _photo_storage_mode()
        base_folder = _cloudinary_config()[3] if mode == "cloudinary" else "cccd_photos"
        return _save_photo_to_document(
            document,
            firestore,
            storage_object_prefix="cccd_face_scans",
            cloudinary_folder=f"{base_folder}_face_scans",
            item_id=record_id,
            encoded_bytes=encoded_bytes,
            content_type=content_type,
            extra_fields=metadata,
            cleanup_previous=False,
        )

    document.set(metadata, merge=True)
    return None


def get_face_scan_photo(scan_id: str) -> tuple[bytes, str] | None:
    """Đọc ảnh camera của một lần quét mặt đã lưu từ Firestore/Cloudinary/Storage."""
    if not re.fullmatch(r"[0-9a-f]{32}", scan_id):
        raise ValueError("Mã ảnh quét mặt không hợp lệ.")
    client, _firestore = _firestore_client()
    collection = os.environ.get("FIRESTORE_FACE_HISTORY_COLLECTION", "cccd_face_scans")
    snapshot = client.collection(collection).document(scan_id).get()
    if not snapshot.exists:
        return None
    data = snapshot.to_dict() or {}
    return _read_photo_from_document(data, r"cccd_face_scans/[0-9a-f]{64}/[0-9a-f]{32}")


def list_face_scans_page(cursor: str | None = None, page_size: int = 20) -> dict:
    """Lấy một trang lịch sử các lần quét mặt, mới nhất trước."""
    if not 1 <= page_size <= 100:
        raise ValueError("Số dòng mỗi trang phải nằm trong khoảng 1 đến 100.")
    if cursor and not re.fullmatch(r"[0-9a-f]{32}", cursor):
        raise ValueError("Cursor lịch sử quét mặt không hợp lệ.")

    client, firestore = _firestore_client()
    collection = os.environ.get("FIRESTORE_FACE_HISTORY_COLLECTION", "cccd_face_scans")
    collection_ref = client.collection(collection)
    query = collection_ref.order_by("scanned_at", direction=firestore.Query.DESCENDING)
    if cursor:
        snapshot = collection_ref.document(cursor).get()
        if not snapshot.exists:
            raise ValueError("Không tìm thấy vị trí tiếp theo. Hãy tải lại lịch sử.")
        query = query.start_after(snapshot)

    snapshots = list(query.limit(page_size + 1).stream())
    has_more = len(snapshots) > page_size
    page = snapshots[:page_size]
    records = []
    for snapshot in page:
        data = snapshot.to_dict() or {}
        scanned_at = data.get("scanned_at")
        has_face_photo = bool(
            data.get("photo_bytes") or data.get("cloudinary_public_id") or data.get("photo_object")
        )
        records.append({
            "scan_id": snapshot.id,
            "record_id": data.get("record_id") or "",
            "full_name": data.get("full_name") or "",
            "document_number": data.get("document_number") or "",
            "status": data.get("status") or "",
            "matched": data.get("matched"),
            "unlocked": bool(data.get("unlocked")),
            "score": data.get("score"),
            "message": data.get("message") or "",
            "scanned_at": scanned_at.isoformat() if hasattr(scanned_at, "isoformat") else None,
            "has_face_photo": has_face_photo,
        })

    return {
        "items": records,
        "has_more": has_more,
        "next_cursor": page[-1].id if has_more and page else None,
    }


def list_cccd_page(cursor: str | None = None, page_size: int = 25) -> dict:
    """Lấy một trang CCCD đã lưu, mới cập nhật trước; cursor là document ID."""
    if not 1 <= page_size <= 100:
        raise ValueError("Số dòng mỗi trang phải nằm trong khoảng 1 đến 100.")
    if cursor and not re.fullmatch(r"[0-9a-f]{64}", cursor):
        raise ValueError("Cursor lịch sử không hợp lệ.")

    client, firestore = _firestore_client()
    collection = os.environ.get("FIRESTORE_COLLECTION", "cccd_cards")
    collection_ref = client.collection(collection)
    query = collection_ref.order_by("updated_at", direction=firestore.Query.DESCENDING)
    if cursor:
        snapshot = collection_ref.document(cursor).get()
        if not snapshot.exists:
            raise ValueError("Không tìm thấy vị trí tiếp theo. Hãy tải lại danh sách.")
        query = query.start_after(snapshot)

    snapshots = list(query.limit(page_size + 1).stream())
    has_more = len(snapshots) > page_size
    page = snapshots[:page_size]
    fields = (
        "full_name",
        "document_number",
        "sex",
        "date_of_birth",
        "nationality",
        "expiry_date",
        "document_type",
        "issuing_country",
    )
    records = []
    for snapshot in page:
        data = snapshot.to_dict() or {}
        updated_at = data.get("updated_at")
        records.append({
            **{name: data.get(name, "") for name in fields},
            "record_id": snapshot.id,
            "updated_at": updated_at.isoformat() if hasattr(updated_at, "isoformat") else None,
            "photo_id": snapshot.id if (
                data.get("photo_bytes") or data.get("cloudinary_public_id") or data.get("photo_object")
            ) else None,
        })

    return {
        "items": records,
        "has_more": has_more,
        "next_cursor": page[-1].id if has_more and page else None,
    }
