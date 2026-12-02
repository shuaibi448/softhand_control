"""Measured planar geometry, colour observations and measured target observations."""
from __future__ import annotations

from dataclasses import dataclass, field
import math

import cv2
import numpy as np


def finite_number(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{label}须为有限数值 / Expected a finite number")
    return float(value)


@dataclass
class PlaneCalibration:
    points: np.ndarray
    matrix: np.ndarray
    width_mm: float
    height_mm: float
    image_size: tuple[int, int]
    source_epoch: int
    checks: list = field(default_factory=list)

    @classmethod
    def create(cls, points, width_mm, height_mm, image_size, source_epoch):
        width = finite_number(width_mm, "矩形宽度")
        height = finite_number(height_mm, "矩形高度")
        if width <= 0 or height <= 0:
            raise ValueError("请填写实测的正数尺寸 / Enter positive measured dimensions")
        if not isinstance(points, list) or len(points) != 4:
            raise ValueError("按左上、右上、右下、左下顺序选择四点 / Select four ordered corners")
        clean = []
        for point in points:
            if not isinstance(point, list) or len(point) != 2:
                raise ValueError("标定点须为二维坐标 / Expected 2D points")
            x, y = [finite_number(v, "像素坐标") for v in point]
            if not (0 <= x < image_size[0] and 0 <= y < image_size[1]):
                raise ValueError("标定点超出图像 / Point outside image")
            clean.append((x, y))
        src = np.array(clean, dtype=np.float32)
        edges = np.roll(src, -1, axis=0) - src
        cross = edges[:, 0] * np.roll(edges, -1, axis=0)[:, 1] - edges[:, 1] * np.roll(edges, -1, axis=0)[:, 0]
        if (not np.all(cross > 1) or np.min(np.linalg.norm(edges, axis=1)) < 10
                or cv2.contourArea(src) < 400):
            raise ValueError("四点须顺时针围成足够大的凸四边形 / Invalid or degenerate quadrilateral")
        dst = np.array([[0, 0], [width, 0], [width, height], [0, height]], dtype=np.float32)
        matrix = cv2.getPerspectiveTransform(src, dst)
        if not np.isfinite(matrix).all() or abs(np.linalg.det(matrix)) < 1e-12:
            raise ValueError("标定变换无效 / Invalid calibration transform")
        return cls(src, matrix, width, height, tuple(image_size), source_epoch)

    def locate(self, point, image_size, source_epoch):
        if tuple(image_size) != self.image_size or source_epoch != self.source_epoch:
            raise ValueError("画面来源或尺寸已变，请重新标定 / Source changed; recalibrate")
        pixel = tuple(finite_number(v, "目标坐标") for v in point)
        if cv2.pointPolygonTest(self.points, pixel, False) < 0:
            raise ValueError("目标超出标定区域 / Target outside calibrated region")
        result = cv2.perspectiveTransform(np.array([[pixel]], dtype=np.float32), self.matrix)[0, 0]
        if not np.isfinite(result).all():
            raise ValueError("定位失败 / Invalid projected point")
        return {"x_mm": round(float(result[0]), 2), "y_mm": round(float(result[1]), 2),
                "frame": "measured_plane",
                "kind": "planar_projection", "simulated": False,
                "robot_pose_available": False}

    def check_point(self, pixel, measured, image_size, source_epoch):
        if not isinstance(pixel, list) or len(pixel) != 2 or not isinstance(measured, list) or len(measured) != 2:
            raise ValueError("请提供二维像素与实测坐标 / Provide 2D pixel and measured coordinates")
        pixel = [finite_number(v, "像素坐标") for v in pixel]
        measured = [finite_number(v, "实测坐标") for v in measured]
        if not (0 <= measured[0] <= self.width_mm and 0 <= measured[1] <= self.height_mm):
            raise ValueError("实测坐标须在矩形内 / Measured point must be inside the rectangle")
        if any(math.dist(pixel, p) < 10 for p in self.points.tolist() + [c["pixel"] for c in self.checks]):
            raise ValueError("请选择远离四角及已有测点的新位置（至少10像素） / Choose a new point at least 10 px from corners and prior checks")
        if len(self.checks) >= 30:
            raise ValueError("已记录30个测点，请清空核验记录后再测 / Checkpoint limit reached; clear checks first")
        projected = self.locate(pixel, image_size, source_epoch)
        delta = [projected["x_mm"] - measured[0], projected["y_mm"] - measured[1]]
        result = {"pixel": pixel, "measured_mm": measured,
                  "projected_mm": [projected["x_mm"], projected["y_mm"]],
                  "error_mm": round(math.hypot(*delta), 3)}
        self.checks.append(result)
        return result

    def summary(self):
        errors = [c["error_mm"] for c in self.checks]
        return {"points": self.points.tolist(), "width_mm": self.width_mm, "height_mm": self.height_mm,
                "image_size": list(self.image_size), "source_epoch": self.source_epoch,
                "simulated": False, "independent_validation": bool(errors),
                "validation": {"count": len(errors), "points": [dict(c) for c in self.checks],
                    "max_error_mm": max(errors) if errors else None,
                    "rmse_mm": round(math.sqrt(sum(e * e for e in errors) / len(errors)), 3) if errors else None,
                    "accuracy_accepted": False}}


COLOURS = {
    "red": [((0, 90, 60), (10, 255, 255)), ((170, 90, 60), (179, 255, 255))],
    "green": [((35, 80, 60), (85, 255, 255))],
    "blue": [((90, 80, 60), (135, 255, 255))],
}


def normalize_axis_deg(angle):
    """Undirected image angle, clockwise from right in image coordinates."""
    return round(angle % 180, 2) % 180


def axis_from_image_points(start, end):
    if start == end:
        raise ValueError('长轴的两点重合，请选择不同的第二点')
    return normalize_axis_deg(math.degrees(math.atan2(end[1] - start[1], end[0] - start[0])))


def appearance(frame, bbox):
    """Central object patch, six normalized Lab moments; retain illumination/ROI limits in the trial metadata."""
    x, y, w, h = bbox
    height, width = frame.shape[:2]
    roi = frame[max(0, int(y+h/4)):min(height, int(y+3*h/4)+1),
                max(0, int(x+w/4)):min(width, int(x+3*w/4)+1)]
    if not roi.size:
        return None
    lab = cv2.cvtColor(roi, cv2.COLOR_BGR2LAB)
    mean, deviation = cv2.meanStdDev(lab)
    return (np.concatenate((mean, deviation)).ravel()/255).round(5).tolist()


def detect(frame, colour):
    """HSV regions, NOT semantic object recognition or calibrated probabilities."""
    if colour not in COLOURS:
        raise ValueError("请选择红、绿或蓝色 / Choose red, green or blue")
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    mask = np.zeros(frame.shape[:2], dtype=np.uint8)
    for low, high in COLOURS[colour]:
        mask |= cv2.inRange(hsv, np.array(low, dtype=np.uint8), np.array(high, dtype=np.uint8))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    candidates = []
    for contour in contours:
        area = cv2.contourArea(contour)
        if area < 120:
            continue
        m = cv2.moments(contour)
        if m["m00"] <= 0:
            continue
        x, y, w, h = cv2.boundingRect(contour)
        _, (side_a, side_b), angle = cv2.minAreaRect(contour)
        shape = {'major_px': round(max(side_a, side_b), 2), 'minor_px': round(min(side_a, side_b), 2),
                 'axis_deg': normalize_axis_deg(angle + (90 if side_a < side_b else 0)),
                 'area_px': round(area, 1), 'method': 'colour_contour'}
        candidates.append({"shape": shape, "colour": colour, "center": [round(m["m10"] / m["m00"], 2), round(m["m01"] / m["m00"], 2)],
                           "bbox": [x, y, w, h], "area_px": round(area, 1)})
    candidates.sort(key=lambda item: item["area_px"], reverse=True)
    # Ambiguity must be resolved in the scene; never silently switch same-colour objects.
    return candidates
