"""Điều khiển và căn góc quay servo/relay mở cửa qua GPIO BCM trên Raspberry Pi."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import select
import sys
import threading
import time

_DEFAULT_ENV_FILE = Path.home() / ".config" / "p3_cccd" / "web.env"
_RELAY_LOCK = threading.Lock()
_ACTIVE_RELAY = None


def _load_door_base_settings() -> tuple[str, int, float]:
    actuator = os.environ.get("CCCD_DOOR_ACTUATOR", "servo").strip().lower()
    if actuator not in {"servo", "relay"}:
        raise RuntimeError("CCCD_DOOR_ACTUATOR chỉ nhận `servo` hoặc `relay`.")

    pin_value = os.environ.get("CCCD_DOOR_GPIO_PIN")
    if not pin_value:
        raise RuntimeError(f"Chưa cấu hình {actuator}. Đặt CCCD_DOOR_GPIO_PIN theo số chân BCM.")
    try:
        pin = int(pin_value)
        duration = float(os.environ.get("CCCD_DOOR_UNLOCK_SECONDS", "60"))
    except ValueError as exc:
        raise RuntimeError("Cấu hình chân GPIO hoặc thời gian mở cửa không hợp lệ.") from exc
    if not 0.1 <= duration <= 600:
        raise RuntimeError("CCCD_DOOR_UNLOCK_SECONDS phải nằm trong khoảng 0.1 đến 600 giây.")
    return actuator, pin, duration


def _load_servo_settings() -> tuple[float, float, float, float, float, float]:
    try:
        closed_angle = float(os.environ.get("CCCD_DOOR_SERVO_CLOSED_ANGLE", "0"))
        open_angle = float(os.environ.get("CCCD_DOOR_SERVO_OPEN_ANGLE", "90"))
        min_angle = float(os.environ.get("CCCD_DOOR_SERVO_MIN_ANGLE", "-90"))
        max_angle = float(os.environ.get("CCCD_DOOR_SERVO_MAX_ANGLE", "90"))
        min_pulse_width = float(os.environ.get("CCCD_DOOR_SERVO_MIN_PULSE_WIDTH", "0.0005"))
        max_pulse_width = float(os.environ.get("CCCD_DOOR_SERVO_MAX_PULSE_WIDTH", "0.0025"))
    except ValueError as exc:
        raise RuntimeError("Cấu hình góc hoặc xung PWM của servo không hợp lệ.") from exc

    if min_angle >= max_angle or not min_angle <= closed_angle <= max_angle or not min_angle <= open_angle <= max_angle:
        raise RuntimeError("Góc đóng/mở servo phải nằm trong khoảng CCCD_DOOR_SERVO_MIN_ANGLE đến MAX_ANGLE.")
    if closed_angle == open_angle:
        raise RuntimeError("Góc đóng và góc mở servo phải khác nhau.")
    if min_pulse_width <= 0 or max_pulse_width <= min_pulse_width:
        raise RuntimeError("CCCD_DOOR_SERVO pulse width không hợp lệ.")
    return closed_angle, open_angle, min_angle, max_angle, min_pulse_width, max_pulse_width


def _angle_to_pulse_us(
    angle: float,
    *,
    min_angle: float,
    max_angle: float,
    min_pulse_width: float,
    max_pulse_width: float,
) -> int:
    ratio = (angle - min_angle) / (max_angle - min_angle)
    pulse_s = min_pulse_width + ratio * (max_pulse_width - min_pulse_width)
    pulse_us = round(pulse_s * 1_000_000)
    return max(500, min(2500, pulse_us))


class _LgpioServo:
    """Điều khiển servo theo từng microsecond bằng lgpio.tx_servo (tránh làm tròn 18° của gpiozero)."""

    def __init__(
        self,
        pin: int,
        *,
        initial_angle: float | None,
        min_angle: float,
        max_angle: float,
        min_pulse_width: float,
        max_pulse_width: float,
    ):
        import lgpio

        self._lgpio = lgpio
        self.pin = pin
        self.min_angle = min_angle
        self.max_angle = max_angle
        self.min_pulse_width = min_pulse_width
        self.max_pulse_width = max_pulse_width
        self._handle: int | None = None
        self._claimed = False
        self._angle: float | None = None
        self.last_pulse_us: int = 0
        self._initial_angle = initial_angle

    def __enter__(self) -> "_LgpioServo":
        last_exc: Exception | None = None
        for chip in (0, 4):
            try:
                handle = self._lgpio.gpiochip_open(chip)
            except Exception as exc:
                last_exc = exc
                continue
            try:
                self._lgpio.gpio_claim_output(handle, self.pin, 0)
                self._handle = handle
                self._claimed = True
                break
            except Exception as exc:
                last_exc = exc
                try:
                    self._lgpio.gpiochip_close(handle)
                except Exception:
                    pass
        if self._handle is None:
            raise RuntimeError(f"Không mở được GPIO BCM {self.pin} qua lgpio: {last_exc}")

        if self._initial_angle is not None:
            self.angle = self._initial_angle
        return self

    def __exit__(self, *args) -> None:
        if self._handle is not None:
            if self._claimed:
                if self._angle is not None:
                    try:
                        self._lgpio.tx_servo(self._handle, self.pin, 0, 50)
                    except Exception:
                        pass
                    self._angle = None
                try:
                    self._lgpio.gpio_free(self._handle, self.pin)
                except Exception:
                    pass
            try:
                self._lgpio.gpiochip_close(self._handle)
            except Exception:
                pass
            self._handle = None
            self._claimed = False

    @property
    def angle(self) -> float | None:
        return self._angle

    @angle.setter
    def angle(self, value: float | None) -> None:
        if self._handle is None:
            raise RuntimeError("Servo chưa được mở.")
        if value is None:
            self._lgpio.tx_servo(self._handle, self.pin, 0, 50)
            self._angle = None
            self.last_pulse_us = 0
            return
        pulse_us = _angle_to_pulse_us(
            float(value),
            min_angle=self.min_angle,
            max_angle=self.max_angle,
            min_pulse_width=self.min_pulse_width,
            max_pulse_width=self.max_pulse_width,
        )
        self._lgpio.tx_servo(self._handle, self.pin, pulse_us, 50)
        self._angle = float(value)
        self.last_pulse_us = pulse_us


def _open_servo(
    pin: int,
    *,
    initial_angle: float | None,
    min_angle: float,
    max_angle: float,
    min_pulse_width: float,
    max_pulse_width: float,
):
    pin_factory = os.environ.get("GPIOZERO_PIN_FACTORY", "").strip().lower()
    if not pin_factory or pin_factory == "lgpio":
        try:
            import lgpio  # noqa: F401
        except ImportError:
            pass
        else:
            return _LgpioServo(
                pin,
                initial_angle=initial_angle,
                min_angle=min_angle,
                max_angle=max_angle,
                min_pulse_width=min_pulse_width,
                max_pulse_width=max_pulse_width,
            )

    try:
        from gpiozero import AngularServo
    except ImportError as exc:
        raise RuntimeError("Chưa cài lgpio/gpiozero. Chạy pip install -r requirements.txt.") from exc
    return AngularServo(
        pin,
        initial_angle=initial_angle,
        min_angle=min_angle,
        max_angle=max_angle,
        min_pulse_width=min_pulse_width,
        max_pulse_width=max_pulse_width,
    )


def _set_servo_angle(pin: int, angle: float, settle_seconds: float = 0.6) -> None:
    _closed_angle, _open_angle, min_angle, max_angle, min_pulse_width, max_pulse_width = _load_servo_settings()
    try:
        with _open_servo(
            pin,
            initial_angle=None,
            min_angle=min_angle,
            max_angle=max_angle,
            min_pulse_width=min_pulse_width,
            max_pulse_width=max_pulse_width,
        ) as servo:
            servo.angle = angle
            time.sleep(settle_seconds)
            servo.angle = None
    except Exception as exc:
        raise RuntimeError(f"Không điều khiển được servo GPIO BCM {pin}: {exc}") from exc


def _relay_active_high() -> bool:
    return os.environ.get("CCCD_DOOR_RELAY_ACTIVE_HIGH", "false").strip().lower() in {
        "1", "true", "yes", "on"
    }


def open_door() -> tuple[str, float]:
    """Mở cửa và trả về (tên_cơ_cấu, số_giây_giữ_mở) mà không block chờ đóng."""
    global _ACTIVE_RELAY
    actuator, pin, duration = _load_door_base_settings()

    if actuator == "servo":
        _closed_angle, open_angle, *_rest = _load_servo_settings()
        _set_servo_angle(pin, open_angle)
        return "servo", duration

    try:
        from gpiozero import OutputDevice
    except ImportError as exc:
        raise RuntimeError("Chưa cài gpiozero. Chạy pip install -r requirements.txt.") from exc

    active_high = _relay_active_high()
    with _RELAY_LOCK:
        if _ACTIVE_RELAY is not None:
            try:
                _ACTIVE_RELAY.close()
            except Exception:
                pass
            _ACTIVE_RELAY = None
        try:
            relay = OutputDevice(pin, active_high=active_high, initial_value=False)
            relay.on()
            _ACTIVE_RELAY = relay
        except Exception as exc:
            raise RuntimeError(f"Không kích hoạt được relay GPIO BCM {pin}: {exc}") from exc
    return "relay", duration


def close_door() -> str:
    """Đóng cửa ngay lập tức (quay servo về góc đóng hoặc ngắt relay)."""
    global _ACTIVE_RELAY
    actuator, pin, _duration = _load_door_base_settings()

    if actuator == "servo":
        closed_angle, _open_angle, *_rest = _load_servo_settings()
        _set_servo_angle(pin, closed_angle)
        return "servo"

    try:
        from gpiozero import OutputDevice
    except ImportError as exc:
        raise RuntimeError("Chưa cài gpiozero. Chạy pip install -r requirements.txt.") from exc

    active_high = _relay_active_high()
    with _RELAY_LOCK:
        relay = _ACTIVE_RELAY
        _ACTIVE_RELAY = None
        if relay is not None:
            try:
                relay.off()
            finally:
                relay.close()
            return "relay"
    try:
        with OutputDevice(pin, active_high=active_high, initial_value=False) as relay:
            relay.off()
    except Exception as exc:
        raise RuntimeError(f"Không tắt được relay GPIO BCM {pin}: {exc}") from exc
    return "relay"


def unlock_door() -> str:
    actuator, pin, duration = _load_door_base_settings()

    if actuator == "servo":
        _move_servo(pin, duration)
        return "servo"

    try:
        from gpiozero import OutputDevice
    except ImportError as exc:
        raise RuntimeError("Chưa cài gpiozero. Chạy pip install -r requirements.txt.") from exc

    try:
        with OutputDevice(pin, active_high=_relay_active_high(), initial_value=False) as relay:
            relay.on()
            try:
                time.sleep(duration)
            finally:
                relay.off()
    except Exception as exc:
        raise RuntimeError(f"Không kích hoạt được relay GPIO BCM {pin}: {exc}") from exc
    return "relay"


def _move_servo(pin: int, duration: float) -> None:
    closed_angle, open_angle, min_angle, max_angle, min_pulse_width, max_pulse_width = _load_servo_settings()

    try:
        with _open_servo(
            pin,
            initial_angle=closed_angle,
            min_angle=min_angle,
            max_angle=max_angle,
            min_pulse_width=min_pulse_width,
            max_pulse_width=max_pulse_width,
        ) as servo:
            servo.angle = open_angle
            time.sleep(duration)
            servo.angle = closed_angle
            time.sleep(0.5)
    except Exception as exc:
        raise RuntimeError(f"Không điều khiển được servo GPIO BCM {pin}: {exc}") from exc


def _load_env_defaults(env_path: Path = _DEFAULT_ENV_FILE) -> None:
    if not env_path.is_file():
        return
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _validate_angle(angle: float, min_angle: float, max_angle: float) -> None:
    if not min_angle <= angle <= max_angle:
        raise ValueError(f"Góc {angle:g} nằm ngoài khoảng {min_angle:g}..{max_angle:g}.")


def _clamp_angle(angle: float, min_angle: float, max_angle: float) -> float:
    return max(min_angle, min(max_angle, round(angle, 2)))


def _print_env_hint(pin: int, closed_angle: float, open_angle: float, duration: float) -> None:
    print("\nCấu hình gợi ý cho ~/.config/p3_cccd/web.env:")
    print("CCCD_DOOR_ACTUATOR=servo")
    print(f"CCCD_DOOR_GPIO_PIN={pin}")
    print(f"CCCD_DOOR_SERVO_CLOSED_ANGLE={closed_angle:g}")
    print(f"CCCD_DOOR_SERVO_OPEN_ANGLE={open_angle:g}")
    print(f"CCCD_DOOR_UNLOCK_SECONDS={duration:g}")


def _read_keypress() -> str:
    import termios
    import tty

    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        ch = sys.stdin.read(1)
        if ch == "\x1b":
            ready, _, _ = select.select([fd], [], [], 0.05)
            if ready:
                nxt = sys.stdin.read(1)
                if nxt == "[":
                    ready2, _, _ = select.select([fd], [], [], 0.05)
                    if ready2:
                        code = sys.stdin.read(1)
                        return {"A": "UP", "B": "DOWN", "C": "RIGHT", "D": "LEFT"}.get(code, "ESC")
            return "ESC"
        return ch
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


def _pulse_hint(servo) -> str:
    pulse_us = getattr(servo, "last_pulse_us", 0)
    return f" [{pulse_us}µs]" if pulse_us else ""


def _run_jog_mode(
    servo,
    *,
    pin: int,
    start_angle: float,
    step: float,
    min_angle: float,
    max_angle: float,
    closed_angle: float,
    open_angle: float,
    duration: float,
) -> tuple[float, float]:
    if not sys.stdin.isatty():
        raise RuntimeError("Chế độ --jog cần chạy trong terminal tương tác (TTY).")

    current = _clamp_angle(start_angle, min_angle, max_angle)
    servo.angle = current
    last_closed = closed_angle
    last_open = open_angle
    coarse = max(step * 5.0, 5.0)

    print(f"\nChế độ nhích từng góc LIVE (GPIO BCM {pin}, bước nhỏ {step:g}°, bước lớn {coarse:g}°):")
    print("  [→ / d / +] Tăng 1 bước    [← / a / -] Giảm 1 bước")
    print(f"  [↑ / w]     Tăng {coarse:g}°       [↓ / s]     Giảm {coarse:g}°")
    print("  [0] Về 0°   [c] Lưu góc ĐÓNG   [o] Lưu góc MỞ   [t] Chạy thử mở-đóng")
    print("  [r] Thả PWM [q] Thoát & in cấu hình web.env\n")

    def render_line(note: str = "") -> None:
        extra = f" | {note}" if note else ""
        sys.stdout.write(
            f"\rGóc: {current:6.1f}°{_pulse_hint(servo)}  (Đóng={last_closed:g}° | Mở={last_open:g}°){extra}   "
        )
        sys.stdout.flush()

    render_line()
    while True:
        key = _read_keypress()
        if key in {"q", "Q", "\x03", "\x04"}:
            print()
            return last_closed, last_open
        if key in {"RIGHT", "d", "D", "+", "="}:
            current = _clamp_angle(current + step, min_angle, max_angle)
            servo.angle = current
            render_line()
        elif key in {"LEFT", "a", "A", "-", "_"}:
            current = _clamp_angle(current - step, min_angle, max_angle)
            servo.angle = current
            render_line()
        elif key in {"UP", "w", "W"}:
            current = _clamp_angle(current + coarse, min_angle, max_angle)
            servo.angle = current
            render_line()
        elif key in {"DOWN", "s", "S"}:
            current = _clamp_angle(current - coarse, min_angle, max_angle)
            servo.angle = current
            render_line()
        elif key == "0":
            current = _clamp_angle(0.0, min_angle, max_angle)
            servo.angle = current
            render_line("Về 0°")
        elif key in {"c", "C"}:
            last_closed = current
            render_line(f"Đã lưu ĐÓNG={last_closed:g}°")
        elif key in {"o", "O"}:
            last_open = current
            render_line(f"Đã lưu MỞ={last_open:g}°")
        elif key in {"r", "R"}:
            servo.angle = None
            render_line("Đã thả PWM")
        elif key in {"t", "T"}:
            render_line(f"Đang thử {last_closed:g}° -> {last_open:g}°...")
            servo.angle = last_closed
            time.sleep(0.5)
            servo.angle = last_open
            time.sleep(duration)
            servo.angle = last_closed
            time.sleep(0.5)
            current = last_closed
            render_line("Xong chu kỳ")


def _run_sweep(
    servo,
    *,
    pin: int,
    start: float,
    end: float,
    step: float,
    delay: float,
    min_angle: float,
    max_angle: float,
) -> None:
    _validate_angle(start, min_angle, max_angle)
    _validate_angle(end, min_angle, max_angle)
    if step <= 0:
        raise ValueError("--step phải lớn hơn 0.")
    if delay < 0:
        raise ValueError("--delay không được âm.")

    delta = step if end >= start else -step
    print(f"GPIO BCM {pin}: quét từng bước {delta:+g}° từ {start:g}° tới {end:g}° (nghỉ {delay:g}s/bước)...")
    angle = start
    while (delta > 0 and angle <= end + 1e-9) or (delta < 0 and angle >= end - 1e-9):
        clamped = _clamp_angle(angle, min_angle, max_angle)
        servo.angle = clamped
        print(f"  Góc hiện tại: {clamped:g}°{_pulse_hint(servo)}", flush=True)
        time.sleep(delay)
        angle += delta
    print("Hoàn tất quét góc.")


def main(argv: list[str] | None = None) -> int:
    _load_env_defaults()
    default_pin = int(os.environ.get("CCCD_DOOR_GPIO_PIN", "18") or "18")
    default_closed = float(os.environ.get("CCCD_DOOR_SERVO_CLOSED_ANGLE", "0") or "0")
    default_open = float(os.environ.get("CCCD_DOOR_SERVO_OPEN_ANGLE", "90") or "90")
    default_min = float(os.environ.get("CCCD_DOOR_SERVO_MIN_ANGLE", "-90") or "-90")
    default_max = float(os.environ.get("CCCD_DOOR_SERVO_MAX_ANGLE", "90") or "90")
    default_duration = float(os.environ.get("CCCD_DOOR_UNLOCK_SECONDS", "60") or "60")
    default_min_pw = float(os.environ.get("CCCD_DOOR_SERVO_MIN_PULSE_WIDTH", "0.0005") or "0.0005")
    default_max_pw = float(os.environ.get("CCCD_DOOR_SERVO_MAX_PULSE_WIDTH", "0.0025") or "0.0025")

    parser = argparse.ArgumentParser(description="Kiểm tra và căn góc quay servo trên Raspberry Pi")
    parser.add_argument("--pin", type=int, default=default_pin, help=f"Chân GPIO BCM (mặc định {default_pin})")
    parser.add_argument("--jog", action="store_true", help="Nhích từng độ bằng phím mũi tên / +/- (live)")
    parser.add_argument("--sweep", nargs=2, type=float, metavar=("START", "END"), help="Quét từng bước từ START tới END độ")
    parser.add_argument("--step", type=float, default=1.0, help="Bước nhảy góc khi dùng --jog hoặc --sweep (mặc định 1°)")
    parser.add_argument("--delay", type=float, default=0.15, help="Thời gian dừng mỗi bước khi --sweep (giây, mặc định 0.15)")
    parser.add_argument("--angle", type=float, help="Quay thử tới một góc cụ thể rồi giữ")
    parser.add_argument("--hold", type=float, default=2.0, help="Số giây giữ khi chạy --angle (0 = giữ tới Ctrl+C)")
    parser.add_argument("--cycle", action="store_true", help="Chạy thử 1 chu kỳ mở rồi đóng như khi quét thẻ")
    parser.add_argument("--closed", type=float, default=default_closed, help=f"Góc đóng (mặc định {default_closed:g})")
    parser.add_argument("--open", dest="open_angle", type=float, default=default_open, help=f"Góc mở (mặc định {default_open:g})")
    parser.add_argument("--duration", type=float, default=default_duration, help=f"Số giây giữ mở (mặc định {default_duration:g})")
    parser.add_argument("--min-angle", type=float, default=default_min, help=f"Góc nhỏ nhất (mặc định {default_min:g})")
    parser.add_argument("--max-angle", type=float, default=default_max, help=f"Góc lớn nhất (mặc định {default_max:g})")
    parser.add_argument("--min-pulse", type=float, default=default_min_pw, help=f"Độ rộng xung min (s, mặc định {default_min_pw:g})")
    parser.add_argument("--max-pulse", type=float, default=default_max_pw, help=f"Độ rộng xung max (s, mặc định {default_max_pw:g})")
    args = parser.parse_args(argv)

    if args.min_angle >= args.max_angle:
        parser.error("--min-angle phải nhỏ hơn --max-angle.")
    if args.min_pulse <= 0 or args.max_pulse <= args.min_pulse:
        parser.error("Pulse width không hợp lệ.")
    if args.step <= 0:
        parser.error("--step phải lớn hơn 0.")

    try:
        initial = args.angle if args.angle is not None else None
        if initial is not None:
            _validate_angle(initial, args.min_angle, args.max_angle)
        _validate_angle(args.closed, args.min_angle, args.max_angle)
        _validate_angle(args.open_angle, args.min_angle, args.max_angle)
    except Exception as exc:
        print(f"Lỗi: {exc}")
        return 1

    try:
        with _open_servo(
            args.pin,
            initial_angle=initial,
            min_angle=args.min_angle,
            max_angle=args.max_angle,
            min_pulse_width=args.min_pulse,
            max_pulse_width=args.max_pulse,
        ) as servo:
            if args.jog:
                last_closed, last_open = _run_jog_mode(
                    servo,
                    pin=args.pin,
                    start_angle=args.closed,
                    step=args.step,
                    min_angle=args.min_angle,
                    max_angle=args.max_angle,
                    closed_angle=args.closed,
                    open_angle=args.open_angle,
                    duration=args.duration,
                )
                _print_env_hint(args.pin, last_closed, last_open, args.duration)
                return 0

            if args.sweep is not None:
                _run_sweep(
                    servo,
                    pin=args.pin,
                    start=args.sweep[0],
                    end=args.sweep[1],
                    step=args.step,
                    delay=args.delay,
                    min_angle=args.min_angle,
                    max_angle=args.max_angle,
                )
                return 0

            if args.angle is not None:
                servo.angle = args.angle
                print(f"GPIO BCM {args.pin}: quay servo tới góc {args.angle:g}°{_pulse_hint(servo)}…")
                if args.hold <= 0:
                    print("Đang giữ góc. Nhấn Ctrl+C để dừng.")
                    while True:
                        time.sleep(0.5)
                else:
                    time.sleep(args.hold)
                return 0

            if args.cycle:
                print(
                    f"GPIO BCM {args.pin}: đóng ({args.closed:g}°) -> mở ({args.open_angle:g}°) "
                    f"giữ {args.duration:g}s -> đóng ({args.closed:g}°)"
                )
                servo.angle = args.closed
                time.sleep(0.6)
                servo.angle = args.open_angle
                time.sleep(args.duration)
                servo.angle = args.closed
                time.sleep(0.6)
                print("Hoàn tất chu kỳ thử servo.")
                return 0

            print(
                f"Chế độ căn góc servo trực tiếp (GPIO BCM {args.pin}, phạm vi {args.min_angle:g}°..{args.max_angle:g}°)."
            )
            print(
                "Nhập số góc (vd: 0, 45), `+5` để nhích, `j` dùng phím mũi tên live, "
                "`closed <góc>`/`open <góc>`, `cycle`, `off`, `q` để thoát."
            )
            current_angle = args.closed
            last_closed = args.closed
            last_open = args.open_angle
            while True:
                try:
                    raw = input("Góc servo> ").strip()
                except EOFError:
                    break
                if not raw:
                    continue
                lowered = raw.lower()
                if lowered in {"q", "quit", "exit"}:
                    break
                if lowered in {"j", "jog"}:
                    last_closed, last_open = _run_jog_mode(
                        servo,
                        pin=args.pin,
                        start_angle=current_angle,
                        step=args.step,
                        min_angle=args.min_angle,
                        max_angle=args.max_angle,
                        closed_angle=last_closed,
                        open_angle=last_open,
                        duration=args.duration,
                    )
                    continue
                if lowered == "off":
                    servo.angle = None
                    print("Đã thả xung PWM (servo thả lỏng).")
                    continue
                if lowered == "cycle":
                    print(f"Chạy thử: {last_closed:g}° -> {last_open:g}° ({args.duration:g}s) -> {last_closed:g}°")
                    servo.angle = last_closed
                    time.sleep(0.6)
                    servo.angle = last_open
                    time.sleep(args.duration)
                    servo.angle = last_closed
                    time.sleep(0.6)
                    current_angle = last_closed
                    continue
                parts = raw.split()
                if parts[0].lower() in {"closed", "open"} and len(parts) == 2:
                    try:
                        val = float(parts[1])
                        _validate_angle(val, args.min_angle, args.max_angle)
                    except ValueError as exc:
                        print(f"Góc không hợp lệ: {exc}")
                        continue
                    servo.angle = val
                    current_angle = val
                    if parts[0].lower() == "closed":
                        last_closed = val
                    else:
                        last_open = val
                    print(f"Đã đặt {parts[0].lower()} = {val:g}°{_pulse_hint(servo)}")
                    continue
                if raw.startswith("+"):
                    try:
                        delta = float(raw[1:])
                        angle = _clamp_angle(current_angle + delta, args.min_angle, args.max_angle)
                    except ValueError as exc:
                        print(f"Góc không hợp lệ: {exc}")
                        continue
                    servo.angle = angle
                    current_angle = angle
                    print(f"Nhích +{delta:g}° -> {angle:g}°{_pulse_hint(servo)}")
                    continue
                try:
                    angle = float(raw)
                    _validate_angle(angle, args.min_angle, args.max_angle)
                except ValueError as exc:
                    print(f"Lệnh/góc không hợp lệ ({exc}). Nhập số góc, `j` (phím mũi tên), `cycle`, `off`, `q`.")
                    continue
                servo.angle = angle
                current_angle = angle
                print(f"Đã quay tới {angle:g}°{_pulse_hint(servo)}")
            _print_env_hint(args.pin, last_closed, last_open, args.duration)
            return 0
    except KeyboardInterrupt:
        print("\nĐã dừng kiểm tra servo.")
        return 0
    except Exception as exc:
        print(f"Không điều khiển được servo GPIO BCM {args.pin}: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
