"""Stream Raspberry Pi CSI camera JPEG frames to stdout for the web app."""

from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
import traceback


_STOP = threading.Event()


def _request_stop(_signum, _frame) -> None:
    _STOP.set()


def _apply_camera_controls(camera) -> None:
    available = getattr(camera, "camera_controls", {}) or {}
    desired = {
        "AeEnable": True,
        "AwbEnable": True,
        "ExposureValue": 1.0,
        "Brightness": 0.05,
        "Contrast": 1.15,
        "Sharpness": 1.3,
        # Giữ ~8-12.5 fps để Pi 3 không quá tải CPU/điện áp khi vừa stream vừa chạy model AI.
        "FrameDurationLimits": (80000, 125000),
    }
    controls = {key: value for key, value in desired.items() if key in available}
    if controls:
        try:
            camera.set_controls(controls)
        except Exception as exc:
            print(f"Không áp dụng được cấu hình sáng camera: {exc}", file=sys.stderr, flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Stream Picamera2 MJPEG frames to stdout")
    parser.add_argument("--mode", choices=("mrz", "face"), default="mrz")
    args = parser.parse_args()

    # Keep stdout exclusively for the JPEG byte stream. Picamera2 diagnostics
    # and any library prints must not corrupt the frames sent to the parent.
    jpeg_stream = sys.stdout.buffer
    sys.stdout = sys.stderr
    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)

    camera = None
    recording = False
    try:
        from picamera2 import Picamera2
        from picamera2.encoders import JpegEncoder
        from picamera2.outputs import FileOutput

        tuning_noir = "/usr/share/libcamera/ipa/rpi/vc4/imx219_noir.json"
        camera = Picamera2(tuning=tuning_noir) if os.path.isfile(tuning_noir) else Picamera2()

        if args.mode == "face":
            # 800x600 giữ góc rộng 1640x1232 của cảm biến, giảm ~6 lần dung lượng mỗi frame
            # để stream mượt trên Wi-Fi và tăng tốc nhận diện khuôn mặt trên Pi 3.
            stream_size = (800, 600)
            jpeg_quality = 82
        else:
            stream_size = (1640, 1232)
            jpeg_quality = 88

        configuration = camera.create_video_configuration(
            main={"size": stream_size, "format": "RGB888"}
        )
        camera.configure(configuration)
        camera.start_recording(JpegEncoder(q=jpeg_quality), FileOutput(jpeg_stream))
        recording = True
        _apply_camera_controls(camera)

        while not _STOP.wait(0.5):
            pass
        return 0
    except Exception as exc:
        print(f"Picamera2 không khởi động được: {exc}", file=sys.stderr, flush=True)
        traceback.print_exc(file=sys.stderr)
        return 1
    finally:
        if camera is not None:
            if recording:
                try:
                    camera.stop_recording()
                except Exception as exc:
                    print(f"Không dừng được luồng Picamera2: {exc}", file=sys.stderr, flush=True)
            try:
                camera.close()
            except Exception as exc:
                print(f"Không đóng được Camera Pi: {exc}", file=sys.stderr, flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
