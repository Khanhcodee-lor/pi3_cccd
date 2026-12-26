"""Hiển thị IP, web server, từng bước quy trình và trạng thái cửa lên OLED I2C."""

from __future__ import annotations

from dataclasses import dataclass
import fcntl
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
from typing import Callable
import unicodedata

from PIL import Image, ImageDraw, ImageFont

_I2C_SLAVE = 0x0703
_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
)
_IGNORED_IFACES = ("lo", "docker", "br-", "veth", "virbr", "tun", "tap")


@dataclass(frozen=True)
class OledConfig:
    enabled: bool
    controller: str
    i2c_bus: int
    i2c_addresses: tuple[int, ...]
    width: int
    height: int
    rotate: int


@dataclass(frozen=True)
class OledStepInfo:
    active_step: int  # 1: MRZ, 2: NFC, 3: Face/Door, 4: Completed all
    detail_line: str
    door_line: str
    door_open: bool
    progress_percent: int | None = None


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None or not value.strip():
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Giá trị boolean không hợp lệ: {value}")


def load_oled_config() -> OledConfig:
    enabled = _parse_bool(os.environ.get("CCCD_OLED_ENABLED"), True)
    controller = os.environ.get("CCCD_OLED_CONTROLLER", "ssd1306").strip().lower() or "ssd1306"
    if controller not in {"ssd1306", "sh1106"}:
        raise ValueError("CCCD_OLED_CONTROLLER chỉ nhận `ssd1306` hoặc `sh1106`.")

    bus = int(os.environ.get("CCCD_OLED_I2C_BUS", "1").strip() or "1")
    addr_raw = os.environ.get("CCCD_OLED_I2C_ADDR", "").strip()
    if addr_raw:
        addresses = (int(addr_raw, 0),)
    else:
        addresses = (0x3C, 0x3D)

    width = int(os.environ.get("CCCD_OLED_WIDTH", "128").strip() or "128")
    height = int(os.environ.get("CCCD_OLED_HEIGHT", "64").strip() or "64")
    if width <= 0 or height not in {32, 64}:
        raise ValueError("Kích thước OLED hiện hỗ trợ width > 0 và height là 32 hoặc 64.")

    rotate = int(os.environ.get("CCCD_OLED_ROTATE", "0").strip() or "0")
    if rotate not in {0, 180}:
        raise ValueError("CCCD_OLED_ROTATE chỉ nhận 0 hoặc 180.")

    return OledConfig(
        enabled=enabled,
        controller=controller,
        i2c_bus=bus,
        i2c_addresses=addresses,
        width=width,
        height=height,
        rotate=rotate,
    )


def _to_ascii(text: str) -> str:
    replaced = text.replace("đ", "d").replace("Đ", "D")
    normalized = unicodedata.normalize("NFD", replaced)
    return "".join(ch for ch in normalized if unicodedata.category(ch) != "Mn")


def _load_font(size: int) -> tuple[ImageFont.ImageFont | ImageFont.FreeTypeFont, bool]:
    for font_path in _FONT_CANDIDATES:
        if Path(font_path).is_file():
            try:
                return ImageFont.truetype(font_path, size), True
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size), False
    except TypeError:
        return ImageFont.load_default(), False


def _iface_priority(iface: str) -> tuple[int, str]:
    if iface.startswith(("eth", "en")):
        return (0, iface)
    if iface.startswith(("wl", "wlan")):
        return (1, iface)
    return (2, iface)


def _iface_label(iface: str) -> str:
    if iface.startswith(("eth", "en")):
        return "LAN"
    if iface.startswith(("wl", "wlan")):
        return "WiFi"
    return iface


def get_local_ipv4_addresses() -> list[tuple[str, str]]:
    """Trả về danh sách (tên_giao_diện, IPv4) đang có trên máy."""
    results: list[tuple[str, str]] = []
    try:
        proc = subprocess.run(
            ["ip", "-4", "-o", "addr", "show", "scope", "global"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                parts = line.split()
                if "inet" not in parts or len(parts) < 4:
                    continue
                iface = parts[1].rstrip(":")
                if iface.startswith(_IGNORED_IFACES):
                    continue
                inet_index = parts.index("inet")
                if inet_index + 1 >= len(parts):
                    continue
                ip = parts[inet_index + 1].split("/", 1)[0]
                if ip and not ip.startswith("127."):
                    results.append((iface, ip))
    except (OSError, subprocess.TimeoutExpired):
        pass

    if results:
        results.sort(key=lambda item: _iface_priority(item[0]))
        return results

    # Fallback khi lệnh `ip` không khả dụng.
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.168.1.1", 80))
        ip = sock.getsockname()[0]
        if ip and not ip.startswith("127."):
            return [("IP", ip)]
    except OSError:
        pass
    finally:
        sock.close()
    return []


def _text_width(draw: ImageDraw.ImageDraw, text: str, font) -> float:
    if hasattr(draw, "textlength"):
        return float(draw.textlength(text, font=font))
    bbox = draw.textbbox((0, 0), text, font=font)
    return float(bbox[2] - bbox[0])


def _fit_text(draw: ImageDraw.ImageDraw, text: str, font, max_width: int) -> str:
    if _text_width(draw, text, font) <= max_width:
        return text
    ellipsis = "..."
    trimmed = text
    while trimmed and _text_width(draw, trimmed + ellipsis, font) > max_width:
        trimmed = trimmed[:-1]
    return (trimmed + ellipsis) if trimmed else ""


def describe_step_status(
    scan_state: dict | None,
    camera_state: dict | None = None,
) -> OledStepInfo:
    """Chuyển trạng thái ScanManager + WebcamManager thành thông tin từng bước cho OLED."""
    state = scan_state or {}
    cam = camera_state or {}
    status = str(state.get("status") or "idle")
    cam_status = str(cam.get("status") or "camera_stopped")
    cam_mode = cam.get("camera_mode")
    data = state.get("data") if isinstance(state.get("data"), dict) else {}
    full_name = str(data.get("full_name") or "").strip()
    progress = state.get("progress") if isinstance(state.get("progress"), dict) else None
    percent = None
    if progress is not None and progress.get("percent") is not None:
        try:
            percent = max(0, min(100, int(progress["percent"])))
        except (TypeError, ValueError):
            percent = None

    door_is_open = bool(state.get("door_is_open"))
    remaining = state.get("door_remaining_seconds")
    if door_is_open and isinstance(remaining, (int, float)) and remaining > 0:
        door_open_text = f"CỬA MỞ (đóng {int(remaining)}s)"
    else:
        door_open_text = "CỬA: ĐANG MỞ!"

    if status == "opening_door":
        return OledStepInfo(3, "B3: Khớp mặt -> Mở!", "CỬA: ĐANG MỞ!", True)
    if status == "door_opened":
        label = f"Xong: {full_name}" if full_name else "Hoàn tất 3/3 bước"
        return OledStepInfo(4, label, door_open_text if door_is_open else "Cửa: ĐÃ ĐÓNG", door_is_open)
    if status == "door_closed":
        label = f"Xong: {full_name}" if full_name else "Hoàn tất 3/3 bước"
        return OledStepInfo(4, label, "Cửa: ĐÃ ĐÓNG", False)
    if status == "face_matched":
        return OledStepInfo(3, "B3: Khớp, lỗi servo", "Cửa: LỖI SERVO", False)
    if status == "verifying_face":
        return OledStepInfo(3, "B3: Đang soi mặt...", door_open_text if door_is_open else "Cửa: ĐANG ĐÓNG", door_is_open)
    if status == "face_mismatch":
        return OledStepInfo(3, "B3: Mặt chưa khớp", door_open_text if door_is_open else "Cửa: ĐANG ĐÓNG", door_is_open)
    if status == "face_error":
        return OledStepInfo(3, "B3: Lỗi camera mặt", door_open_text if door_is_open else "Cửa: ĐANG ĐÓNG", door_is_open)
    if status == "done":
        if state.get("can_verify_face") is False:
            label = f"Xong: {full_name}" if full_name else "Đã lưu (ko ảnh)"
            return OledStepInfo(4, label, door_open_text if door_is_open else "Cửa: ĐANG ĐÓNG", door_is_open)
        if cam_status == "camera_scanning" and cam_mode == "face":
            return OledStepInfo(3, "B3: Nhìn thẳng cam", door_open_text if door_is_open else "Cửa: ĐANG ĐÓNG", door_is_open)
        return OledStepInfo(3, "B3: Chờ soi mặt", door_open_text if door_is_open else "Cửa: ĐANG ĐÓNG", door_is_open)

    if status == "waiting_for_card":
        return OledStepInfo(2, "B2: Đặt thẻ lên NFC", door_open_text if door_is_open else "Cửa: ĐANG ĐÓNG", door_is_open)
    if status == "authenticating":
        return OledStepInfo(2, "B2: Xác thực BAC...", door_open_text if door_is_open else "Cửa: ĐANG ĐÓNG", door_is_open)
    if status == "reading_dg1":
        suffix = f" ({percent}%)" if percent is not None else "..."
        return OledStepInfo(2, f"B2: Đọc MRZ{suffix}", door_open_text if door_is_open else "Cửa: ĐANG ĐÓNG", door_is_open, percent)
    if status == "reading_dg2":
        suffix = f" ({percent}%)" if percent is not None else "..."
        return OledStepInfo(2, f"B2: Đọc ảnh{suffix}", door_open_text if door_is_open else "Cửa: ĐANG ĐÓNG", door_is_open, percent)
    if status == "saving_firebase":
        return OledStepInfo(2, "B2: Lưu Firebase...", door_open_text if door_is_open else "Cửa: ĐANG ĐÓNG", door_is_open, 100)
    if status == "error":
        return OledStepInfo(2, "B2: Lỗi đọc thẻ!", door_open_text if door_is_open else "Cửa: ĐANG ĐÓNG", door_is_open)

    if cam_status == "camera_scanning" and cam_mode == "mrz":
        return OledStepInfo(1, "B1: Đưa mặt sau CCCD", door_open_text if door_is_open else "Cửa: ĐANG ĐÓNG", door_is_open)
    return OledStepInfo(1, "B1: Nhập/quét MRZ", door_open_text if door_is_open else "Cửa: ĐANG ĐÓNG", door_is_open)


def describe_door_and_scan(
    scan_state: dict | None,
    camera_state: dict | None = None,
) -> tuple[str, str, bool]:
    """Tương thích ngược: trả về (dòng bước hiện tại, dòng cửa, cửa_đang_mở)."""
    info = describe_step_status(scan_state, camera_state)
    return info.detail_line, info.door_line, info.door_open


def _draw_stepper(
    draw: ImageDraw.ImageDraw,
    *,
    width: int,
    y: int,
    height: int,
    active_step: int,
    font,
    fmt: Callable[[str], str],
) -> None:
    steps = (
        (1, "1.MRZ"),
        (2, "2.NFC"),
        (3, "3.MẶT"),
    )
    gap = 3
    box_w = (width - gap * 2) // 3
    for idx, (step_num, raw_label) in enumerate(steps):
        x0 = idx * (box_w + gap)
        x1 = x0 + box_w - 1 if idx < 2 else width - 1
        y1 = y + height - 1

        if active_step > step_num:
            label = fmt(f"✓{step_num}")
            draw.rectangle((x0, y, x1, y1), outline=1, fill=0)
            text_x = x0 + max(2, int((x1 - x0 + 1 - _text_width(draw, label, font)) / 2))
            draw.text((text_x, y + 1), label, font=font, fill=1)
        elif active_step == step_num:
            label = fmt(raw_label)
            draw.rectangle((x0, y, x1, y1), outline=1, fill=1)
            text_x = x0 + max(1, int((x1 - x0 + 1 - _text_width(draw, label, font)) / 2))
            draw.text((text_x, y + 1), _fit_text(draw, label, font, x1 - x0 - 1), font=font, fill=0)
        else:
            label = fmt(raw_label)
            draw.rectangle((x0, y, x1, y1), outline=1, fill=0)
            text_x = x0 + max(1, int((x1 - x0 + 1 - _text_width(draw, label, font)) / 2))
            draw.text((text_x, y + 1), _fit_text(draw, label, font, x1 - x0 - 1), font=font, fill=1)


def render_status_image(
    *,
    ips: list[tuple[str, str]],
    port: int,
    web_running: bool,
    scan_state: dict | None,
    camera_state: dict | None = None,
    width: int = 128,
    height: int = 64,
    ip_index: int = 0,
) -> Image.Image:
    """Vẽ khung hình monochrome hiển thị IP:Port, thanh 3 bước và trạng thái cửa."""
    image = Image.new("1", (width, height), 0)
    draw = ImageDraw.Draw(image)

    font_size = 10 if height >= 64 else 8
    font, unicode_ok = _load_font(font_size)
    step_font, step_unicode_ok = _load_font(9 if height >= 64 else 8)

    def fmt(text: str) -> str:
        return text if unicode_ok else _to_ascii(text)

    def fmt_step(text: str) -> str:
        return text if step_unicode_ok else _to_ascii(text)

    if not web_running:
        header_line = fmt("Web: ĐÃ TẮT")
    elif ips:
        iface, ip = ips[ip_index % len(ips)]
        prefix = _iface_label(iface)
        with_prefix = fmt(f"{prefix} {ip}:{port}")
        header_line = with_prefix if _text_width(draw, with_prefix, font) <= width - 2 else f"{ip}:{port}"
    else:
        header_line = fmt(f"Chưa có IP (:{port})")

    step_info = describe_step_status(scan_state, camera_state)
    detail_line = fmt(step_info.detail_line)
    door_line = fmt(step_info.door_line)

    if height >= 64:
        draw.text((1, 0), _fit_text(draw, header_line, font, width - 2), font=font, fill=1)
        _draw_stepper(
            draw,
            width=width,
            y=14,
            height=13,
            active_step=step_info.active_step,
            font=step_font,
            fmt=fmt_step,
        )
        draw.text((1, 31), _fit_text(draw, detail_line, font, width - 2), font=font, fill=1)
        if step_info.progress_percent is not None:
            fill_w = int((width - 2) * step_info.progress_percent / 100)
            draw.rectangle((0, 44, width - 1, 46), outline=1, fill=0)
            if fill_w > 0:
                draw.rectangle((1, 44, 1 + fill_w, 46), fill=1)
        else:
            draw.line((0, 45, width - 1, 45), fill=1)

        if step_info.door_open:
            draw.rectangle((0, 49, width - 1, height - 1), fill=1)
            text_x = max(2, int((width - _text_width(draw, door_line, font)) / 2))
            draw.text((text_x, 51), _fit_text(draw, door_line, font, width - 4), font=font, fill=0)
        else:
            draw.text((1, 50), _fit_text(draw, door_line, font, width - 2), font=font, fill=1)
    else:
        draw.text((1, 0), _fit_text(draw, header_line, font, width - 2), font=font, fill=1)
        draw.text((1, 11), _fit_text(draw, detail_line, font, width - 2), font=font, fill=1)
        if step_info.door_open:
            draw.rectangle((0, 22, width - 1, height - 1), fill=1)
            draw.text((2, 22), _fit_text(draw, door_line, font, width - 4), font=font, fill=0)
        else:
            draw.text((1, 22), _fit_text(draw, door_line, font, width - 2), font=font, fill=1)

    return image


def pack_image_buffer(image: Image.Image) -> bytes:
    """Đóng gói ảnh 1-bit thành bộ đệm theo từng trang 8 dòng cho SSD1306/SH1106."""
    mono = image.convert("1")
    width, height = mono.size
    pixels = list(mono.getdata())
    pages = height // 8
    buffer = bytearray(width * pages)
    for page in range(pages):
        base_y = page * 8
        row_offset = page * width
        for x in range(width):
            byte = 0
            for bit in range(8):
                if pixels[(base_y + bit) * width + x]:
                    byte |= 1 << bit
            buffer[row_offset + x] = byte
    return bytes(buffer)


class LinuxI2COled:
    """Giao tiếp I2C trực tiếp qua /dev/i2c-N bằng ioctl I2C_SLAVE (không cần smbus2)."""

    def __init__(self, config: OledConfig):
        self.config = config
        self._fd: int | None = None
        self.active_address: int | None = None

    def open(self) -> None:
        dev_path = f"/dev/i2c-{self.config.i2c_bus}"
        if not os.path.exists(dev_path):
            raise FileNotFoundError(
                f"Không thấy {dev_path}. Hãy bật I2C trong raspi-config và khởi động lại."
            )

        last_exc: Exception | None = None
        for addr in self.config.i2c_addresses:
            fd = os.open(dev_path, os.O_RDWR)
            try:
                fcntl.ioctl(fd, _I2C_SLAVE, addr)
                self._fd = fd
                self.active_address = addr
                self._init_display()
                return
            except OSError as exc:
                last_exc = exc
                os.close(fd)
                self._fd = None
                self.active_address = None

        addrs_text = ", ".join(hex(a) for a in self.config.i2c_addresses)
        raise OSError(f"Không tìm thấy OLED tại địa chỉ {addrs_text} trên {dev_path}: {last_exc}")

    def close(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
            self.active_address = None

    def _write_commands(self, *commands: int) -> None:
        if self._fd is None:
            raise OSError("Thiết bị I2C chưa được mở.")
        os.write(self._fd, b"\x00" + bytes(commands))

    def _write_data(self, payload: bytes) -> None:
        if self._fd is None:
            raise OSError("Thiết bị I2C chưa được mở.")
        for offset in range(0, len(payload), 32):
            os.write(self._fd, b"\x40" + payload[offset : offset + 32])

    def _init_display(self) -> None:
        height = self.config.height
        seg_remap = 0xA0 if self.config.rotate == 180 else 0xA1
        com_scan = 0xC0 if self.config.rotate == 180 else 0xC8
        com_pins = 0x12 if height == 64 else 0x02

        if self.config.controller == "sh1106":
            self._write_commands(
                0xAE,
                0xD5, 0x80,
                0xA8, height - 1,
                0xD3, 0x00,
                0x40,
                0xAD, 0x8B,
                seg_remap,
                com_scan,
                0xDA, com_pins,
                0x81, 0xCF,
                0xD9, 0xF1,
                0xDB, 0x40,
                0xA4,
                0xA6,
                0xAF,
            )
            return

        self._write_commands(
            0xAE,
            0xD5, 0x80,
            0xA8, height - 1,
            0xD3, 0x00,
            0x40,
            0x8D, 0x14,
            0x20, 0x00,
            seg_remap,
            com_scan,
            0xDA, com_pins,
            0x81, 0xCF,
            0xD9, 0xF1,
            0xDB, 0x40,
            0xA4,
            0xA6,
            0x2E,
            0xAF,
        )

    def display_image(self, image: Image.Image) -> None:
        buffer = pack_image_buffer(image)
        width = self.config.width
        pages = self.config.height // 8

        if self.config.controller == "sh1106":
            for page in range(pages):
                self._write_commands(0xB0 | page, 0x02, 0x10)
                start = page * width
                self._write_data(buffer[start : start + width])
            return

        self._write_commands(0x21, 0x00, width - 1, 0x22, 0x00, pages - 1)
        self._write_data(buffer)

    def clear(self) -> None:
        self.display_image(Image.new("1", (self.config.width, self.config.height), 0))


class OledManager:
    """Luồng nền cập nhật IP, URL web, tiến trình 3 bước và trạng thái cửa lên OLED."""

    def __init__(
        self,
        *,
        port: int,
        get_scan_state: Callable[[], dict],
        get_camera_state: Callable[[], dict] | None = None,
        config: OledConfig | None = None,
        refresh_interval: float = 3.0,
    ):
        self.port = port
        self._get_scan_state = get_scan_state
        self._get_camera_state = get_camera_state
        self._config = config or load_oled_config()
        self._refresh_interval = refresh_interval
        self._wakeup = threading.Event()
        self._stop_event = threading.Event()
        self._web_running = True
        self._thread: threading.Thread | None = None
        self._last_buffer: bytes | None = None
        self._warned = False
        self._ip_tick = 0
        self._last_ip_cycle = time.monotonic()

    def start(self) -> None:
        if not self._config.enabled or self._thread is not None:
            return
        self._stop_event.clear()
        self._web_running = True
        self._thread = threading.Thread(target=self._run, name="oled-display", daemon=True)
        self._thread.start()

    def notify(self) -> None:
        self._wakeup.set()

    def stop(self) -> None:
        self._web_running = False
        self._stop_event.set()
        self._wakeup.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _render_current(self) -> Image.Image:
        now = time.monotonic()
        ips = get_local_ipv4_addresses()
        if len(ips) > 1 and now - self._last_ip_cycle >= 4.0:
            self._ip_tick += 1
            self._last_ip_cycle = now
        elif len(ips) <= 1:
            self._ip_tick = 0
        camera_state = self._get_camera_state() if self._get_camera_state is not None else None
        return render_status_image(
            ips=ips,
            port=self.port,
            web_running=self._web_running,
            scan_state=self._get_scan_state(),
            camera_state=camera_state,
            width=self._config.width,
            height=self._config.height,
            ip_index=self._ip_tick,
        )

    def _run(self) -> None:
        driver = LinuxI2COled(self._config)
        retry_at = 0.0
        try:
            while not self._stop_event.is_set():
                now = time.monotonic()
                if driver.active_address is None:
                    if now < retry_at:
                        self._wakeup.wait(timeout=min(self._refresh_interval, retry_at - now))
                        self._wakeup.clear()
                        continue
                    try:
                        driver.open()
                        self._last_buffer = None
                        if self._warned:
                            print(
                                f"OLED đã kết nối tại I2C bus {self._config.i2c_bus} địa chỉ {hex(driver.active_address)}.",
                                file=sys.stderr,
                            )
                            self._warned = False
                    except Exception as exc:
                        if not self._warned:
                            print(f"Chưa dùng được OLED ({exc}); web server vẫn chạy bình thường.", file=sys.stderr)
                            self._warned = True
                        retry_at = time.monotonic() + 10.0
                        self._wakeup.wait(timeout=self._refresh_interval)
                        self._wakeup.clear()
                        continue

                try:
                    image = self._render_current()
                    encoded = pack_image_buffer(image)
                    if encoded != self._last_buffer:
                        driver.display_image(image)
                        self._last_buffer = encoded
                except Exception as exc:
                    if not self._warned:
                        print(f"Lỗi ghi OLED ({exc}); sẽ thử kết nối lại.", file=sys.stderr)
                        self._warned = True
                    driver.close()
                    self._last_buffer = None
                    retry_at = time.monotonic() + 10.0

                self._wakeup.wait(timeout=self._refresh_interval)
                self._wakeup.clear()

            if driver.active_address is not None:
                try:
                    driver.display_image(self._render_current())
                except Exception:
                    pass
        finally:
            driver.close()


def main() -> int:
    """Kiểm tra nhanh màn hình OLED trực tiếp từ dòng lệnh."""
    try:
        config = load_oled_config()
    except ValueError as exc:
        print(f"Cấu hình OLED không hợp lệ: {exc}")
        return 1

    if not config.enabled:
        print("OLED đang bị tắt bởi CCCD_OLED_ENABLED=false.")
        return 0

    ips = get_local_ipv4_addresses()
    port = int(os.environ.get("CCCD_WEB_PORT", "8000"))
    image = render_status_image(
        ips=ips,
        port=port,
        web_running=True,
        scan_state={"status": "idle"},
        width=config.width,
        height=config.height,
    )

    driver = LinuxI2COled(config)
    try:
        driver.open()
        driver.display_image(image)
    except Exception as exc:
        print(f"Không kết nối được OLED: {exc}")
        return 1
    finally:
        driver.close()

    ip_text = ", ".join(f"{iface}={ip}" for iface, ip in ips) if ips else "chưa có mạng"
    print(f"Đã hiển thị lên OLED ({config.controller}, bus={config.i2c_bus}, {config.width}x{config.height}): {ip_text}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
