"""Điều khiển và kiểm tra servo/relay mở cửa qua GPIO BCM trên Raspberry Pi."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import time

_DEFAULT_ENV_FILE = Path.home() / ".config" / "p3_cccd" / "web.env"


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


def _import_angular_servo():
    try:
        from gpiozero import AngularServo
    except ImportError as exc:
        raise RuntimeError("Chưa cài gpiozero. Chạy pip install -r requirements.txt.") from exc
    return AngularServo


def unlock_door() -> str:
    actuator = os.environ.get("CCCD_DOOR_ACTUATOR", "servo").strip().lower()
    if actuator not in {"servo", "relay"}:
        raise RuntimeError("CCCD_DOOR_ACTUATOR chỉ nhận `servo` hoặc `relay`.")

    pin_value = os.environ.get("CCCD_DOOR_GPIO_PIN")
    if not pin_value:
        raise RuntimeError(f"Chưa cấu hình {actuator}. Đặt CCCD_DOOR_GPIO_PIN theo số chân BCM.")
    try:
        pin = int(pin_value)
        duration = float(os.environ.get("CCCD_DOOR_UNLOCK_SECONDS", "3"))
    except ValueError as exc:
        raise RuntimeError("Cấu hình chân GPIO hoặc thời gian mở cửa không hợp lệ.") from exc
    if not 0.1 <= duration <= 10:
        raise RuntimeError("CCCD_DOOR_UNLOCK_SECONDS phải nằm trong khoảng 0.1 đến 10 giây.")

    if actuator == "servo":
        _move_servo(pin, duration)
        return "servo"

    active_high = os.environ.get("CCCD_DOOR_RELAY_ACTIVE_HIGH", "false").strip().lower() in {
        "1", "true", "yes", "on"
    }
    try:
        from gpiozero import OutputDevice
    except ImportError as exc:
        raise RuntimeError("Chưa cài gpiozero. Chạy pip install -r requirements.txt.") from exc

    try:
        with OutputDevice(pin, active_high=active_high, initial_value=False) as relay:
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
    AngularServo = _import_angular_servo()

    try:
        with AngularServo(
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


def _print_env_hint(pin: int, closed_angle: float, open_angle: float, duration: float) -> None:
    print("\nCấu hình gợi ý cho ~/.config/p3_cccd/web.env:")
    print("CCCD_DOOR_ACTUATOR=servo")
    print(f"CCCD_DOOR_GPIO_PIN={pin}")
    print(f"CCCD_DOOR_SERVO_CLOSED_ANGLE={closed_angle:g}")
    print(f"CCCD_DOOR_SERVO_OPEN_ANGLE={open_angle:g}")
    print(f"CCCD_DOOR_UNLOCK_SECONDS={duration:g}")


def main(argv: list[str] | None = None) -> int:
    _load_env_defaults()
    default_pin = int(os.environ.get("CCCD_DOOR_GPIO_PIN", "18") or "18")
    default_closed = float(os.environ.get("CCCD_DOOR_SERVO_CLOSED_ANGLE", "0") or "0")
    default_open = float(os.environ.get("CCCD_DOOR_SERVO_OPEN_ANGLE", "90") or "90")
    default_min = float(os.environ.get("CCCD_DOOR_SERVO_MIN_ANGLE", "-90") or "-90")
    default_max = float(os.environ.get("CCCD_DOOR_SERVO_MAX_ANGLE", "90") or "90")
    default_duration = float(os.environ.get("CCCD_DOOR_UNLOCK_SECONDS", "3") or "3")
    default_min_pw = float(os.environ.get("CCCD_DOOR_SERVO_MIN_PULSE_WIDTH", "0.0005") or "0.0005")
    default_max_pw = float(os.environ.get("CCCD_DOOR_SERVO_MAX_PULSE_WIDTH", "0.0025") or "0.0025")

    parser = argparse.ArgumentParser(description="Kiểm tra và căn góc quay servo trên Raspberry Pi")
    parser.add_argument("--pin", type=int, default=default_pin, help=f"Chân GPIO BCM (mặc định {default_pin})")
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

    try:
        AngularServo = _import_angular_servo()
        initial = args.angle if args.angle is not None else None
        if initial is not None:
            _validate_angle(initial, args.min_angle, args.max_angle)
        _validate_angle(args.closed, args.min_angle, args.max_angle)
        _validate_angle(args.open_angle, args.min_angle, args.max_angle)
    except Exception as exc:
        print(f"Lỗi: {exc}")
        return 1

    try:
        with AngularServo(
            args.pin,
            initial_angle=initial,
            min_angle=args.min_angle,
            max_angle=args.max_angle,
            min_pulse_width=args.min_pulse,
            max_pulse_width=args.max_pulse,
        ) as servo:
            if args.angle is not None:
                print(f"GPIO BCM {args.pin}: quay servo tới góc {args.angle:g}°…")
                servo.angle = args.angle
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
            print("Nhập số góc (vd: 0, 45, 90, -45), gõ `cycle` để thử đóng->mở->đóng, `off` để thả PWM, `q` để thoát.")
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
                    if parts[0].lower() == "closed":
                        last_closed = val
                    else:
                        last_open = val
                    print(f"Đã đặt {parts[0].lower()} = {val:g}°")
                    continue
                try:
                    angle = float(raw)
                    _validate_angle(angle, args.min_angle, args.max_angle)
                except ValueError as exc:
                    print(f"Lệnh/góc không hợp lệ ({exc}). Nhập số góc hoặc `cycle` / `off` / `q`.")
                    continue
                servo.angle = angle
                print(f"Đã quay tới {angle:g}°")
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
