"""Nhận dạng MRZ TD1 từ ảnh CCCD bằng Tesseract (C-API hoặc CLI) và OpenCV."""

from __future__ import annotations

import atexit
import ctypes
import ctypes.util
from io import BytesIO
import os
import re
import shutil
import subprocess
import tempfile
import threading
import warnings
from collections.abc import Iterator
from pathlib import Path


_ALLOWED = re.compile(r"[^A-Z0-9<]")
_DIGIT_FIXES = str.maketrans({
    "O": "0", "Q": "0", "D": "0",
    "I": "1", "L": "1",
    "Z": "2", "E": "3", "A": "4", "S": "5", "G": "6", "T": "7", "B": "8",
})

_TESS_WHITELIST = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789<"
_LIBTESS_CANDIDATES = (
    "/usr/lib/aarch64-linux-gnu/libtesseract.so.5",
    "/usr/lib/x86_64-linux-gnu/libtesseract.so.5",
    "/usr/lib/arm-linux-gnueabihf/libtesseract.so.5",
    "/usr/lib/libtesseract.so.5",
)


class _TesseractEngine:
    """Giữ TessBaseAPI trong bộ nhớ để không phải nạp lại eng.traineddata mỗi lần OCR."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._lib = None
        self._api = None
        self._init_failed = False

    def _ensure_ready(self) -> bool:
        if self._api is not None:
            return True
        if self._init_failed:
            return False

        lib_path = next((p for p in _LIBTESS_CANDIDATES if os.path.isfile(p)), None)
        if not lib_path:
            lib_path = ctypes.util.find_library("tesseract")
        if not lib_path:
            self._init_failed = True
            return False

        try:
            lib = ctypes.CDLL(lib_path)
            lib.TessBaseAPICreate.restype = ctypes.c_void_p
            lib.TessBaseAPIInit3.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
            lib.TessBaseAPIInit3.restype = ctypes.c_int
            lib.TessBaseAPISetVariable.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
            lib.TessBaseAPISetVariable.restype = ctypes.c_int
            lib.TessBaseAPISetPageSegMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
            lib.TessBaseAPISetImage.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
            ]
            lib.TessBaseAPIGetUTF8Text.argtypes = [ctypes.c_void_p]
            lib.TessBaseAPIGetUTF8Text.restype = ctypes.c_void_p
            lib.TessDeleteText.argtypes = [ctypes.c_void_p]
            lib.TessBaseAPIEnd.argtypes = [ctypes.c_void_p]
            lib.TessBaseAPIDelete.argtypes = [ctypes.c_void_p]

            api = lib.TessBaseAPICreate()
            if not api:
                self._init_failed = True
                return False
            if lib.TessBaseAPIInit3(api, None, b"eng") != 0:
                lib.TessBaseAPIDelete(api)
                self._init_failed = True
                return False

            lib.TessBaseAPISetVariable(api, b"load_system_dawg", b"0")
            lib.TessBaseAPISetVariable(api, b"load_freq_dawg", b"0")
            lib.TessBaseAPISetVariable(api, b"tessedit_char_whitelist", _TESS_WHITELIST.encode("ascii"))
            lib.TessBaseAPISetVariable(api, b"user_defined_dpi", b"300")

            self._lib = lib
            self._api = api
            atexit.register(self.close)
            return True
        except OSError:
            self._init_failed = True
            return False

    def close(self) -> None:
        with self._lock:
            if self._lib is not None and self._api is not None:
                try:
                    self._lib.TessBaseAPIEnd(self._api)
                    self._lib.TessBaseAPIDelete(self._api)
                except Exception:
                    pass
                self._api = None

    def preload(self) -> bool:
        with self._lock:
            return self._ensure_ready()

    def recognize(self, gray_array, psm: int = 6) -> str | None:
        import numpy as np

        with self._lock:
            if not self._ensure_ready():
                return None
            arr = np.ascontiguousarray(gray_array, dtype=np.uint8)
            height, width = arr.shape[:2]
            self._lib.TessBaseAPISetPageSegMode(self._api, int(psm))
            self._lib.TessBaseAPISetImage(self._api, arr.ctypes.data, width, height, 1, width)
            ptr = self._lib.TessBaseAPIGetUTF8Text(self._api)
            if not ptr:
                return ""
            try:
                return ctypes.string_at(ptr).decode("utf-8", errors="ignore")
            finally:
                self._lib.TessDeleteText(ptr)


_TESS_ENGINE = _TesseractEngine()


def preload_ocr_engine() -> None:
    """Nạp sẵn Tesseract C-API để ảnh chụp đầu tiên không bị trễ."""
    _TESS_ENGINE.preload()


def _check_digit(value: str) -> str:
    weights = (7, 3, 1)
    total = 0
    for index, char in enumerate(value):
        if char == "<":
            number = 0
        elif char.isdigit():
            number = int(char)
        elif "A" <= char <= "Z":
            number = ord(char) - ord("A") + 10
        else:
            return "?"
        total += number * weights[index % 3]
    return str(total % 10)


def _normalized_digits(value: str) -> str:
    return value.translate(_DIGIT_FIXES)


def _mrz_rows(text: str) -> list[str]:
    rows = []
    for line in text.upper().splitlines():
        cleaned = _ALLOWED.sub("", line)
        if len(cleaned) >= 18:
            rows.append(cleaned)
    return rows


def _first_mrz_row(row: str) -> str | None:
    """Repair common OCR confusions in the fixed TD1 document-code prefix."""
    if len(row) >= 18:
        vnm_index = row.find("VNM", 1, 7)
        if vnm_index >= 1:
            if vnm_index == 1 and row[0] in "D0OQ":
                return "ID" + row[1:]
            if vnm_index >= 2 and row[vnm_index - 2] in "I1LTJ" and row[vnm_index - 1] in "D0OQ":
                return "ID" + row[vnm_index:]
    if len(row) < 18 or row[0] not in "I1L" or row[1] not in "D0OQ":
        return None
    return "ID" + row[2:]


def _key_from_text(text: str, diagnostics: dict[str, bool] | None = None) -> str | None:
    rows = _mrz_rows(text)
    first_rows = [
        fixed for row in rows
        if (fixed := _first_mrz_row(row)) is not None and len(fixed) >= 18
    ]
    second_rows = [
        row for row in rows
        if len(row) >= 18 and any(row[i : i + 6].translate(_DIGIT_FIXES).isdigit() for i in range(min(5, len(row) - 17)))
    ]
    if diagnostics is not None:
        diagnostics["first_row"] = diagnostics.get("first_row", False) or bool(first_rows)
        diagnostics["second_row"] = diagnostics.get("second_row", False) or bool(second_rows)

    for first in first_rows:
        for second in second_rows:
            # MRZ TD1 có 30 ký tự/dòng nhưng 24 ký tự khóa chỉ dùng đến vị trí 15.
            # Cho phép cửa sổ trượt từ 18..30 ký tự đề phòng Tesseract nuốt bớt dấu '<' ở cuối dòng.
            max_f_start = max(1, len(first) - 17)
            max_s_start = max(1, len(second) - 17)
            first_variants = [first[start : start + 30] for start in range(min(6, max_f_start)) if len(first[start : start + 30]) >= 18]
            second_variants = [second[start : start + 30] for start in range(min(6, max_s_start)) if len(second[start : start + 30]) >= 18]
            for line1 in first_variants:
                if line1[:2] == "1D":
                    line1 = "ID" + line1[2:]
                for line2 in second_variants:
                    document = line1[5:14]
                    document_check = _normalized_digits(line1[14:15])
                    birth = _normalized_digits(line2[0:6])
                    birth_check = _normalized_digits(line2[6:7])
                    expiry = _normalized_digits(line2[8:14])
                    expiry_check = _normalized_digits(line2[14:15])
                    if not birth.isdigit() or not expiry.isdigit():
                        continue

                    if document.isalnum():
                        document = _normalized_digits(document)
                    if diagnostics is not None and document.isdigit():
                        diagnostics["key_fields"] = True
                    if (
                        document.isdigit()
                        and document_check.isdigit()
                        and birth_check.isdigit()
                        and expiry_check.isdigit()
                        and _check_digit(document) == document_check
                        and _check_digit(birth) == birth_check
                        and _check_digit(expiry) == expiry_check
                    ):
                        return document + document_check + birth + birth_check + expiry + expiry_check
                    if diagnostics is not None and document.isdigit():
                        diagnostics["check_digit_mismatch"] = True
    return None


def _run_tesseract(gray_array, psm: int = 6, timeout: int = 8) -> str:
    """Nhận dạng trực tiếp qua libtesseract trong RAM, fallback sang CLI nếu thiếu thư viện."""
    text = _TESS_ENGINE.recognize(gray_array, psm=psm)
    if text is not None:
        return text

    executable = shutil.which("tesseract")
    if not executable:
        raise RuntimeError("Pi chưa cài Tesseract OCR. Chạy: sudo apt install tesseract-ocr")

    from PIL import Image

    buf = BytesIO()
    Image.fromarray(gray_array, mode="L").save(buf, format="PPM")
    try:
        result = subprocess.run(
            [
                executable, "stdin", "stdout", "-l", "eng", "--psm", str(psm),
                "-c", "load_system_dawg=0", "-c", "load_freq_dawg=0",
                "-c", f"tessedit_char_whitelist={_TESS_WHITELIST}",
                "-c", "user_defined_dpi=300",
            ],
            input=buf.getvalue(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return ""
    except OSError as exc:
        raise RuntimeError("Không khởi chạy được Tesseract OCR trên Pi.") from exc

    if result.returncode == 0:
        return result.stdout.decode("utf-8", errors="ignore")
    return ""


def _prepare_variants(gray_array, *, fast: bool = False) -> list:
    """Chuẩn hóa kích thước vùng ảnh, thêm viền trắng và tạo biến thể tương phản / adaptive."""
    import cv2
    import numpy as np

    h, w = gray_array.shape[:2]
    target_min_w = 850 if fast else 1000
    target_max_w = 1500
    if w < target_min_w:
        scale = min(2.5, target_min_w / max(1, w))
        gray = cv2.resize(gray_array, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_LINEAR)
    elif w > target_max_w:
        scale = target_max_w / w
        gray = cv2.resize(gray_array, (target_max_w, int(h * scale)), interpolation=cv2.INTER_AREA)
    else:
        gray = gray_array

    # Auto-contrast nhẹ để kéo chữ đậm và nền sáng
    norm = cv2.normalize(gray, None, 0, 255, cv2.NORM_MINMAX)
    border = 16 if not fast else 10
    padded_norm = cv2.copyMakeBorder(norm, border, border, border, border, cv2.BORDER_CONSTANT, value=255)
    if fast:
        return [padded_norm]

    # Adaptive threshold xử lý tốt ảnh chụp điện thoại bị bóng đổ / chói sáng không đều
    nh = norm.shape[0]
    block_size = max(15, min(51, (nh // 6) | 1))
    adaptive = cv2.adaptiveThreshold(
        norm, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, block_size, 11
    )
    padded_adaptive = cv2.copyMakeBorder(adaptive, border, border, border, border, cv2.BORDER_CONSTANT, value=255)
    return [padded_norm, padded_adaptive]


def _detect_mrz_crops(gray_0) -> list[tuple[int, object]]:
    """Dùng OpenCV Blackhat phát hiện, xoay thẳng và cắt chính xác dải MRZ (cả 0° và 90°)."""
    import cv2
    import numpy as np

    candidates: list[tuple[float, int, object]] = []
    for base_angle, img in ((0, gray_0), (90, cv2.rotate(gray_0, cv2.ROTATE_90_CLOCKWISE))):
        ih, iw = img.shape[:2]
        scale = min(1.0, 720.0 / max(ih, iw))
        small = (
            cv2.resize(img, (int(iw * scale), int(ih * scale)), interpolation=cv2.INTER_AREA)
            if scale < 1.0
            else img
        )
        sh, sw = small.shape[:2]
        kw = max(13, (sw // 42) | 1)
        kh = max(5, (kw // 3) | 1)
        rect_k = cv2.getStructuringElement(cv2.MORPH_RECT, (kw, kh))
        sq_k = cv2.getStructuringElement(cv2.MORPH_RECT, (max(19, (sw // 26) | 1), max(13, (sh // 28) | 1)))

        blur = cv2.GaussianBlur(small, (3, 3), 0)
        blackhat = cv2.morphologyEx(blur, cv2.MORPH_BLACKHAT, rect_k)
        grad_x = np.absolute(cv2.Sobel(blackhat, cv2.CV_32F, 1, 0, ksize=-1))
        max_val = float(grad_x.max())
        if max_val <= 0:
            continue
        grad_x = (255.0 * (grad_x / max_val)).astype(np.uint8)
        grad_x = cv2.morphologyEx(grad_x, cv2.MORPH_CLOSE, rect_k)
        thresh = cv2.threshold(grad_x, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)[1]
        thresh = cv2.morphologyEx(thresh, cv2.MORPH_CLOSE, sq_k)
        thresh = cv2.erode(thresh, None, iterations=2)
        thresh[:2, :] = 0
        thresh[-2:, :] = 0
        thresh[:, :2] = 0
        thresh[:, -2:] = 0

        contours, _ = cv2.findContours(thresh, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for cnt in contours:
            (cx, cy), (rw, rh), angle = cv2.minAreaRect(cnt)
            if rw < rh:
                rw, rh = rh, rw
                angle += 90.0
            if angle > 45.0:
                angle -= 180.0
            elif angle < -45.0:
                angle += 180.0
            if rh < 10 or rw < sw * 0.22:
                continue
            ar = rw / float(rh)
            if not (2.4 <= ar <= 9.0):
                continue

            # Ưu tiên tỉ lệ chuẩn TD1 (~4.7) và kích thước lớn
            ar_score = max(0.2, 1.0 - abs(ar - 4.7) / 5.0)
            score = (rw * rh) * ar_score * (1.15 if base_angle == 0 else 1.0)
            candidates.append((score, base_angle, (cx / scale, cy / scale, rw / scale, rh / scale, angle, img)))

    candidates.sort(key=lambda item: item[0], reverse=True)
    crops: list[tuple[int, object]] = []
    for _, base_angle, (cx, cy, rw, rh, angle, img) in candidates[:2]:
        ih, iw = img.shape[:2]
        if abs(angle) > 1.2:
            matrix = cv2.getRotationMatrix2D((cx, cy), angle, 1.0)
            work = cv2.warpAffine(img, matrix, (iw, ih), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
        else:
            work = img
        pad_w = max(12, int(rw * 0.12))
        pad_h = max(10, int(rh * 0.28))
        x1 = max(0, int(cx - rw / 2 - pad_w))
        y1 = max(0, int(cy - rh / 2 - pad_h))
        x2 = min(iw, int(cx + rw / 2 + pad_w))
        y2 = min(ih, int(cy + rh / 2 + pad_h))
        if x2 > x1 + 40 and y2 > y1 + 20:
            crops.append((base_angle, work[y1:y2, x1:x2]))
    return crops


def _decode_gray(image_bytes: bytes):
    import numpy as np
    from PIL import Image, ImageOps

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            image = Image.open(BytesIO(image_bytes))
            if image.width * image.height > 25_000_000:
                raise ValueError("Ảnh quá lớn; hãy chụp hoặc chọn ảnh nhỏ hơn 25 megapixel.")
            image = ImageOps.exif_transpose(image).convert("L")
            # Giảm kích thước ảnh chụp khổng lồ từ điện thoại xuống tối đa 1600px để xử lý nhanh
            max_dim = max(image.width, image.height)
            if max_dim > 1600:
                scale = 1600.0 / max_dim
                image = image.resize(
                    (max(1, int(image.width * scale)), max(1, int(image.height * scale))),
                    Image.Resampling.BILINEAR,
                )
            image.load()
            return np.asarray(image, dtype=np.uint8)
    except (OSError, Image.DecompressionBombWarning, Image.DecompressionBombError) as exc:
        raise ValueError("Không đọc được ảnh. Chọn ảnh JPG, PNG hoặc WebP rõ nét.") from exc


def _ocr(
    image_bytes: bytes,
    *,
    rotations: tuple[int, ...] = (0, 90, 270, 180),
    fast: bool = False,
) -> Iterator[str]:
    import cv2

    gray_0 = _decode_gray(image_bytes)

    # Giai đoạn 1: Dùng OpenCV cắt chính xác dải MRZ (xoay thẳng nếu nghiêng) -> OCR cực nhanh (~0.3s)
    mrz_crops = _detect_mrz_crops(gray_0)
    for _, roi in mrz_crops:
        for variant in _prepare_variants(roi, fast=fast):
            yield _run_tesseract(variant, psm=6, timeout=5 if fast else 8)
        if not fast:
            roi_180 = cv2.rotate(roi, cv2.ROTATE_180)
            for variant in _prepare_variants(roi_180, fast=False):
                yield _run_tesseract(variant, psm=6, timeout=8)

    # Giai đoạn 2 (Fallback): Nếu OpenCV chưa tách được khung MRZ, thử cắt nửa dưới rồi toàn ảnh
    rotate_map = {
        0: None,
        90: cv2.ROTATE_90_CLOCKWISE,
        180: cv2.ROTATE_180,
        270: cv2.ROTATE_90_COUNTERCLOCKWISE,
    }
    for angle in rotations:
        rot_flag = rotate_map.get(angle)
        oriented = cv2.rotate(gray_0, rot_flag) if rot_flag is not None else gray_0
        oh = oriented.shape[0]
        lower_crop = oriented[oh * 2 // 5 :, :]
        crops = [lower_crop] if fast else [lower_crop, oriented]
        for crop_idx, crop in enumerate(crops):
            variants = _prepare_variants(crop, fast=fast or crop_idx == 1)
            for variant in variants:
                yield _run_tesseract(variant, psm=6, timeout=5 if fast else 8)


def read_mrz_key(image_bytes: bytes) -> str:
    """Đọc MRZ key info 24 ký tự từ ảnh; từ chối nếu check digit không khớp."""
    if not image_bytes:
        raise ValueError("Chưa nhận được ảnh.")
    outputs: list[str] = []
    diagnostics: dict[str, bool] = {}
    for output in _ocr(image_bytes):
        if not output.strip():
            continue
        outputs.append(output)
        key = _key_from_text("\n".join(outputs), diagnostics)
        if key:
            return key
    if diagnostics.get("key_fields") or diagnostics.get("check_digit_mismatch"):
        raise ValueError(
            "Đã nhận ra vùng MRZ nhưng chữ/số chưa đủ chắc để qua kiểm tra. Hãy chụp gần hơn, tránh lóa và để thẻ chiếm gần hết khung hình."
        )
    if diagnostics.get("first_row") or diagnostics.get("second_row"):
        raise ValueError(
            "Ảnh mới nhận ra được một dòng MRZ. Hãy đặt trọn mặt sau CCCD nằm ngang trong ảnh, thấy rõ ít nhất hai dòng đầu."
        )
    raise ValueError(
        "Chưa tìm thấy vùng MRZ trong ảnh. Hãy chụp mặt sau gần hơn, nằm ngang, không lóa và để cả ba dòng MRZ trong ảnh."
    )


def capture_camera_image() -> bytes:
    """Chụp một khung hình tạm từ webcam USB nối với Pi."""
    executable = shutil.which("fswebcam")
    if not executable:
        raise RuntimeError("Pi chưa cài fswebcam. Chạy: sudo apt install fswebcam")

    device = os.environ.get("CCCD_CAMERA_DEVICE", "/dev/video0")
    try:
        with tempfile.TemporaryDirectory(prefix="cccd-mrz-") as temp_dir:
            image_path = Path(temp_dir) / "capture.jpg"
            result = subprocess.run(
                [
                    executable,
                    "--device", device,
                    "--resolution", "1280x720",
                    "--skip", "2",
                    "--no-banner",
                    str(image_path),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8,
                check=False,
            )
            if result.returncode != 0 or not image_path.is_file() or image_path.stat().st_size == 0:
                raise RuntimeError(
                    f"Không chụp được từ {device}. Kiểm tra webcam và quyền truy cập nhóm video trên Pi."
                )
            image_bytes = image_path.read_bytes()
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Webcam Pi không phản hồi. Kiểm tra webcam có đang được ứng dụng khác sử dụng không.") from exc
    except OSError as exc:
        raise RuntimeError("Không khởi chạy được fswebcam trên Pi.") from exc

    return image_bytes


def read_mrz_key_live(image_bytes: bytes) -> str:
    """Thử nhanh MRZ trên một khung hình webcam đang chạy."""
    if not image_bytes:
        raise ValueError("Chưa có ảnh webcam.")
    for output in _ocr(image_bytes, rotations=(0,), fast=True):
        key = _key_from_text(output)
        if key:
            return key
    raise ValueError("MRZ chưa nhận diện được trong khung hình.")


def read_mrz_key_from_camera() -> str:
    """Chụp một ảnh từ webcam USB nối với Pi rồi nhận dạng MRZ."""
    return read_mrz_key(capture_camera_image())
