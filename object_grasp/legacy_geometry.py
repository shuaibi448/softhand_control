# Ultralytics 🚀 AGPL-3.0 License - https://ultralytics.com/license
"""Shared helpers for the soft-arm vision scripts.

Camera intrinsics loading, ArUco detection and PnP math, resolution checks
and the translucent Chinese info panel used by the GUI programs live here,
so the three main scripts do not drift apart.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont


def load_camera_matrix(
    path: str | None,
    width: int,
    height: int,
    focal_px: float = 0.0,
    fov_deg: float = 67.0,
    *,
    camera_id: int | None = None,
) -> tuple[np.ndarray, np.ndarray, bool, tuple[int, int] | None]:
    """Return (K, distortion, calibrated, calibration_image_size).

    Without a calibration file the focal length comes from ``focal_px`` when
    given, otherwise from an assumed horizontal field of view. A camera index
    check catches obvious file mismatches, but indices may change on replug.
    """
    if path:
        with np.load(path, allow_pickle=False) as data:
            matrix = np.asarray(data["camera_matrix"], dtype=np.float64)
            distortion = (
                np.asarray(data["dist_coeffs"], dtype=np.float64)
                if "dist_coeffs" in data.files
                else np.zeros((5, 1))
            )
            if matrix.shape != (3, 3):
                raise ValueError("camera_matrix must have shape (3, 3)")
            if not np.isfinite(matrix).all() or matrix[0, 0] <= 0 or matrix[1, 1] <= 0:
                raise ValueError("camera_matrix 必须有限且焦距为正")
            if not np.isfinite(distortion).all():
                raise ValueError("畸变系数必须为有限数值")
            image_size = None
            if "image_size" in data.files:
                values = np.asarray(data["image_size"]).flatten()
                if values.size != 2 or not np.isfinite(values).all() or np.any(values <= 0) or np.any(values != np.floor(values)):
                    raise ValueError("image_size 必须是两个正整数")
                image_size = (int(values[0]), int(values[1]))
            if camera_id is not None:
                if "camera_id" in data.files:
                    saved_id = int(np.asarray(data["camera_id"]).item())
                    if saved_id != camera_id:
                        raise ValueError(
                            f"标定文件属于 camera {saved_id}，当前请求 camera {camera_id}；"
                            "请核对物理相机并使用对应标定，不要混用内参。"
                        )
                else:
                    print("警告：标定文件缺少 camera_id，请人工核对相机身份。")
                print("提示：相机编号可能随插拔变化，请确认标定对应当前物理相机及焦点/采集模式。")
        return matrix, distortion, True, image_size
    if focal_px > 0:
        fx = focal_px
    else:
        fx = (width / 2.0) / math.tan(math.radians(fov_deg) / 2.0)
    matrix = np.array([[fx, 0.0, width / 2], [0.0, fx, height / 2], [0.0, 0.0, 1.0]])
    return matrix, np.zeros((5, 1)), False, None


def make_aruco_detector(dictionary_name: str) -> tuple[Any, Any]:
    """Create an ArUco detector compatible with OpenCV 4.x and 5.x."""
    if not hasattr(cv2, "aruco"):
        raise RuntimeError("当前 OpenCV 没有 aruco 模块，请安装 opencv-contrib-python")
    if not hasattr(cv2.aruco, dictionary_name):
        raise ValueError(f"未知的 ArUco 字典名称：{dictionary_name}（例如 DICT_4X4_50）")
    dictionary = cv2.aruco.getPredefinedDictionary(getattr(cv2.aruco, dictionary_name))
    parameters = cv2.aruco.DetectorParameters()
    # 亚像素角点精化：PnP 测距对角点精度敏感，这一步直接减小距离误差
    parameters.cornerRefinementMethod = cv2.aruco.CORNER_REFINE_SUBPIX
    detector = cv2.aruco.ArucoDetector(dictionary, parameters) if hasattr(cv2.aruco, "ArucoDetector") else None
    return dictionary, detector


def detect_markers(gray: np.ndarray, dictionary: Any, detector: Any):
    if detector is not None:
        return detector.detectMarkers(gray)
    return cv2.aruco.detectMarkers(gray, dictionary)


def marker_object_points(marker_size_m: float) -> np.ndarray:
    """Corners of a square marker in its own plane, in IPPE_SQUARE order."""
    half = marker_size_m / 2.0
    return np.array(
        [[-half, half, 0], [half, half, 0], [half, -half, 0], [-half, -half, 0]], dtype=np.float32
    )


def marker_pose(corners: np.ndarray, marker_size_m: float, K: np.ndarray, dist: np.ndarray):
    """Solve PnP for one square marker; return (rvec, tvec) or None."""
    image_points = np.asarray(corners, dtype=np.float32).reshape(4, 2)
    ok, rvec, tvec = cv2.solvePnP(
        marker_object_points(marker_size_m), image_points, K, dist, flags=cv2.SOLVEPNP_IPPE_SQUARE
    )
    return (rvec, tvec) if ok else None


def marker_distance_m(corners: np.ndarray, marker_size_m: float, K: np.ndarray, dist: np.ndarray) -> float | None:
    """Camera-center to marker-center distance in meters."""
    pose = marker_pose(corners, marker_size_m, K, dist)
    return float(np.linalg.norm(pose[1])) if pose is not None else None


def marker_tilt_deg(rvec: np.ndarray) -> float:
    """Angle between the marker normal and the camera optical axis, in degrees."""
    rotation, _ = cv2.Rodrigues(rvec)
    normal = rotation @ np.array([0.0, 0.0, 1.0])
    return float(np.degrees(np.arccos(min(1.0, abs(float(normal[2]))))))


def check_frame_size(
    actual: tuple[int, int],
    requested: tuple[int, int],
    calibration_size: tuple[int, int] | None,
) -> None:
    """Warn when the camera ignores the requested size.

    A mismatch with the calibration resolution is fatal: PnP distances would
    be wrong by a fixed scale factor with no visible symptom, so fail loudly.
    """
    if actual != requested:
        print(f"警告：相机实际输出 {actual[0]}x{actual[1]}，与请求的 {requested[0]}x{requested[1]} 不同。")
    if calibration_size is not None and actual != calibration_size:
        raise RuntimeError(
            f"标定分辨率 {calibration_size[0]}x{calibration_size[1]} 与相机实际输出 "
            f"{actual[0]}x{actual[1]} 不一致，PnP 距离会整体错比例；"
            "请用相同分辨率运行（--width/--height）或在该分辨率下重新标定。"
        )


def find_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        r"/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        r"/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    ]
    for candidate in candidates:
        if Path(candidate).exists():
            return ImageFont.truetype(candidate, size)
    return ImageFont.load_default()


def draw_panel(
    frame: np.ndarray,
    lines: list[str],
    recording: bool,
    title: str = "信息",
    box_width: int = 330,
) -> np.ndarray:
    """Draw a translucent Chinese info panel on the frame; returns the BGR frame."""
    overlay = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)).convert("RGBA")
    panel = Image.new("RGBA", overlay.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(panel)
    rows_y = 52
    state_y = rows_y + len(lines) * 24 + 8
    box_height = state_y + 28
    draw.rounded_rectangle(
        (12, 12, box_width, box_height), radius=8, fill=(20, 25, 30, 190), outline=(100, 220, 180, 220), width=1
    )
    font = find_font(16)
    draw.text((25, 20), title, font=find_font(18), fill=(240, 250, 245, 255))
    for row, text in enumerate(lines):
        draw.text((25, rows_y + row * 24), text, font=font, fill=(225, 235, 230, 255))
    state = "录制中（按 r 停止）" if recording else "未录制（按 r 开始）"
    draw.text((25, state_y), state, font=font, fill=(255, 205, 100, 255) if recording else (190, 200, 200, 255))
    overlay = Image.alpha_composite(overlay, panel)
    return cv2.cvtColor(np.asarray(overlay.convert("RGB")), cv2.COLOR_RGB2BGR)
