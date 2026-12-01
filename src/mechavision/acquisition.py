"""Thu nhận webcam, video local và network stream.

API read() tương thích với pipeline hiện tại:
    (frame, timestamp_seconds, frame_id)

Video local trả về None khi hết video.
Webcam/network stream báo RuntimeError khi mất frame liên tục.
"""

from __future__ import annotations

import math
import time
from urllib.parse import urlsplit

import cv2
import numpy as np


class FrameSource:
    """Nguồn hình ảnh từ webcam, video local hoặc camera mạng."""

    NETWORK_SCHEMES = frozenset({"rtsp", "rtsps", "http", "https"})

    READ_RETRIES = 2
    RETRY_DELAY_SECONDS = 0.02
    FALLBACK_FPS = 30.0

    def __init__(
        self,
        source: int | str,
        width: int = 960,
        height: int = 540,
    ):
        if isinstance(source, bool) or not isinstance(source, (int, str)):
            raise TypeError(
                "source phải là camera index (int) hoặc đường dẫn/URL (str)."
            )

        if isinstance(source, str) and not source.strip():
            raise ValueError("Nguồn video hoặc camera không được để trống.")

        if isinstance(source, int) and source < 0:
            raise ValueError("Camera index không được âm.")

        self.source = source
        self.is_network_stream = self._is_network_source(source)
        self.is_file = isinstance(source, str) and not self.is_network_stream

        self.frame_id = 0
        self.last_ts = 0.0
        self._closed = False
        self._start_time = 0.0

        self.cap = None

        # Chuẩn hóa khoảng trắng của URL, không thay đổi đường dẫn file.
        capture_source = (
            source.strip() if self.is_network_stream else source
        )

        try:
            self.cap = cv2.VideoCapture(capture_source)

            if not self.cap.isOpened():
                raise RuntimeError(self._open_error_message())

            # Chỉ thiết lập độ phân giải cho camera USB.
            if isinstance(source, int):
                self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
                self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)

        except Exception:
            if self.cap is not None:
                self.cap.release()
            raise

        self._start_time = time.perf_counter()

    @classmethod
    def _is_network_source(cls, source: int | str) -> bool:
        """Nhận diện URL RTSP/HTTP/HTTPS mà không nhầm Windows path."""

        if not isinstance(source, str):
            return False

        value = source.strip()

        try:
            parsed = urlsplit(value)
            scheme = parsed.scheme.lower()

            if scheme in cls.NETWORK_SCHEMES:
                if not parsed.netloc or not parsed.hostname:
                    raise ValueError(
                        "URL camera mạng thiếu hostname hoặc địa chỉ máy chủ."
                    )
                return True

            # Không cho phép URL có scheme không được hỗ trợ.
            # Windows path như D:\videos\test.mp4 vẫn được xem là file.
            if "://" in value and scheme:
                raise ValueError(
                    "Scheme không được hỗ trợ. "
                    "Sử dụng RTSP, RTSPS, HTTP hoặc HTTPS."
                )

        except ValueError as exc:
            raise ValueError("URL camera mạng không hợp lệ.") from exc

        return False

    def _open_error_message(self) -> str:
        """Thông báo lỗi không để lộ thông tin đăng nhập trong URL."""

        if self.is_network_stream:
            return (
                "Không mở được Network Stream. "
                "Hãy kiểm tra URL, kết nối mạng và trạng thái camera."
            )

        if isinstance(self.source, int):
            return (
                f"Không mở được camera index {self.source}. "
                "Hãy kiểm tra camera và quyền truy cập."
            )

        return (
            "Không mở được tệp video. "
            "Hãy kiểm tra đường dẫn và định dạng tệp."
        )

    @staticmethod
    def _valid_frame(frame) -> bool:
        """Chỉ chấp nhận ảnh BGR uint8 có kích thước hợp lệ."""

        return (
            isinstance(frame, np.ndarray)
            and frame.dtype == np.uint8
            and frame.ndim == 3
            and frame.shape[2] == 3
            and frame.size > 0
        )

    def _capture_property(self, prop: int) -> float:
        """Đọc thuộc tính VideoCapture an toàn."""

        try:
            value = float(self.cap.get(prop))
        except (AttributeError, TypeError, ValueError, cv2.error):
            return 0.0

        return value if math.isfinite(value) else 0.0

    def _file_timestamp(self) -> float:
        """Lấy timestamp video, fallback theo FPS nếu metadata không hợp lệ."""

        position_ms = self._capture_property(cv2.CAP_PROP_POS_MSEC)
        fps = self._capture_property(cv2.CAP_PROP_FPS)

        if fps <= 0:
            fps = self.FALLBACK_FPS

        step = 1.0 / fps
        timestamp = position_ms / 1000.0

        if not math.isfinite(timestamp) or timestamp < 0:
            timestamp = 0.0

        # Frame đầu tiên cần timestamp dương nhỏ để giữ tính đơn điệu.
        if self.frame_id == 1 and timestamp <= 0.0:
            return 1e-6

        # Nếu metadata không tăng, tính lại theo FPS.
        if self.frame_id > 1 and timestamp <= self.last_ts:
            timestamp = (self.frame_id - 1) * step

        # Đảm bảo timestamp luôn tăng dần.
        if self.frame_id > 1 and timestamp <= self.last_ts:
            timestamp = self.last_ts + step

        return timestamp

    def _realtime_timestamp(self) -> float:
        """Timestamp tương đối cho webcam và network stream."""

        timestamp = time.perf_counter() - self._start_time

        return max(
            timestamp,
            self.last_ts + 1e-6,
        )

    def read(self):
        """Đọc một frame.

        Returns:
            tuple: (frame, timestamp_seconds, frame_id)
            None: Khi video local đã hết.

        Raises:
            RuntimeError: Khi camera/network stream mất frame liên tục
            hoặc nguồn trả về frame không hợp lệ.
        """

        if self._closed or self.cap is None:
            raise RuntimeError("Nguồn hình ảnh đã đóng.")

        ok, frame = self.cap.read()

        if not ok:
            # Video local có EOF hợp lệ.
            if self.is_file:
                return None

            # Webcam/network stream có thể mất frame tạm thời.
            for _ in range(self.READ_RETRIES):
                time.sleep(self.RETRY_DELAY_SECONDS)

                ok, frame = self.cap.read()

                if ok:
                    break

            if not ok:
                source_type = (
                    "Network Stream"
                    if self.is_network_stream
                    else "camera"
                )

                raise RuntimeError(
                    f"Mất khung hình {source_type} sau "
                    f"{self.READ_RETRIES + 1} lần đọc. "
                    "Hãy kiểm tra kết nối và khởi động lại phiên."
                )

        # Frame lỗi: giải phóng camera trước khi báo lỗi.
        if not self._valid_frame(frame):
            self.close()

            raise RuntimeError(
                "Nguồn trả về khung hình lỗi "
                "(cần ảnh BGR uint8, 3 kênh và không rỗng)."
            )

        self.frame_id += 1

        if self.is_file:
            timestamp = self._file_timestamp()
        else:
            timestamp = self._realtime_timestamp()

        # Bảo đảm timestamp luôn tăng, kể cả khi backend
        # trả về metadata thời gian không chính xác.
        timestamp = max(
            timestamp,
            self.last_ts + 1e-6,
        )

        self.last_ts = timestamp

        return frame, timestamp, self.frame_id

    def close(self):
        """Giải phóng VideoCapture an toàn; có thể gọi nhiều lần."""

        if self._closed:
            return

        self._closed = True

        if self.cap is not None:
            self.cap.release()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()