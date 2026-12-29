"""Image geometry in displayed pixel-edge coordinates (x right, y down)."""

import math

import cv2
import numpy as np


def project(points, matrix):
    points = np.asarray(points, dtype=np.float64)
    homogeneous = np.column_stack((points, np.ones(len(points)))) @ matrix.T
    return homogeneous[:, :2] / homogeneous[:, 2:]


def warp(gray, matrix, size):
    # OpenCV locates the first pixel center at zero; our stored boxes start at its edge.
    center = np.array([[1, 0, 0.5], [0, 1, 0.5], [0, 0, 1]])
    return cv2.warpPerspective(
        gray,
        np.linalg.inv(center) @ matrix @ center,
        size,
        flags=cv2.INTER_LINEAR,
        borderValue=255,
    )


def deskew(gray):
    h, w = gray.shape
    scale = min(1, 1100 / max(w, h))
    small = cv2.resize(
        gray,
        (max(1, round(w * scale)), max(1, round(h * scale))),
        interpolation=cv2.INTER_AREA,
    )
    length = max(18, round(max(small.shape) * 0.07))
    edges = cv2.Canny(small, 40, 120)
    lines = cv2.HoughLinesP(
        edges,
        1,
        np.pi / 360,
        threshold=max(12, length // 2),
        minLineLength=length,
        maxLineGap=5,
    )
    samples = []
    for x0, y0, x1, y1 in () if lines is None else lines[:, 0]:
        angle = (math.degrees(math.atan2(y1 - y0, x1 - x0)) + 45) % 90 - 45
        if abs(angle) <= 12:
            samples.append((angle, math.hypot(x1 - x0, y1 - y0)))
    if len(samples) < 3:
        return 0.0, np.eye(3), (w, h)
    angles, weights = np.array(sorted(samples)).T
    angle = angles[np.searchsorted(weights.cumsum(), weights.sum() / 2)]
    if (
        abs(angle) < 0.35
        or weights[abs(angles - angle) < 1.5].sum() < 0.60 * weights.sum()
    ):
        return 0.0, np.eye(3), (w, h)
    matrix = np.vstack([cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1), [0, 0, 1]])
    corners = project([(0, 0), (w, 0), (w, h), (0, h)], matrix)
    origin = corners.min(axis=0)
    matrix[:2, 2] -= origin
    size = tuple(map(int, np.ceil(corners.max(axis=0) - origin)))
    return float(angle), matrix, size


def enhance(gray):
    # Percentiles from page tiles capture uneven lighting without thresholding faint ink away.
    sample = gray[:: max(1, gray.shape[0] // 500), :: max(1, gray.shape[1] // 500)]
    lo, hi = np.percentile(sample, [1, 99])
    tiles = [
        tile
        for band in np.array_split(sample, 4)
        for tile in np.array_split(band, 4, axis=1)
        if tile.size
    ]
    uneven = np.ptp([np.percentile(tile, 85) for tile in tiles])
    if sample.min() < sample.max() and (hi - lo < 140 or uneven > 35):
        return cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(
            gray
        ), "local_contrast"
    return gray, "grayscale"


def intersections(gray):
    h, w = gray.shape
    ink = cv2.adaptiveThreshold(
        gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 31, 9
    )
    horizontal = cv2.morphologyEx(
        ink, cv2.MORPH_OPEN, np.ones((1, max(9, w // 35)), np.uint8)
    )
    vertical = cv2.morphologyEx(
        ink, cv2.MORPH_OPEN, np.ones((max(9, h // 35), 1), np.uint8)
    )
    count, _, stats, centers = cv2.connectedComponentsWithStats(
        cv2.bitwise_and(horizontal, vertical)
    )
    return np.array(
        [
            centers[i] + 0.5
            for i in range(1, count)
            if stats[i, cv2.CC_STAT_WIDTH] < max(10, 0.03 * w)
            and stats[i, cv2.CC_STAT_HEIGHT] < max(10, 0.03 * h)
        ],
        dtype=float,
    ).reshape(-1, 2)


def match_anchors(centers, w, h, layout):
    """Accept only distinct nearby grid intersections spanning a substantial part of the page."""
    pairs = []
    for expected in np.asarray(layout["anchors"]):
        distances = np.linalg.norm(centers - expected, axis=1)
        order = np.argsort(distances)[:2]
        if not len(order) or distances[order[0]] > 0.085:
            continue
        if len(order) > 1 and distances[order[1]] - distances[order[0]] < 0.012:
            continue
        pairs.append((order[0], expected))
    info = {"anchors_expected": len(layout["anchors"]), "anchors_matched": len(pairs)}
    if len(pairs) < 4 or len({index for index, _ in pairs}) != len(pairs):
        return None, "Too few distinct grid anchors could be matched.", info
    src = np.array([centers[i] for i, _ in pairs])
    dst = np.array([point for _, point in pairs])
    size = np.array([layout["width"], layout["height"]])
    matrix, mask = cv2.findHomography(
        src * [w, h], dst * size, cv2.RANSAC, max(2, 0.003 * min(size))
    )
    if matrix is None or mask is None:
        return None, "Grid anchors do not define a stable perspective transform.", info
    inliers = mask.ravel().astype(bool)
    info["anchors_inliers"] = int(inliers.sum())
    if inliers.sum() < max(4, math.ceil(0.8 * len(layout["anchors"]))):
        return None, "Grid anchors disagree about the page position.", info
    if cv2.contourArea(cv2.convexHull(dst[inliers].astype(np.float32))) < 0.12:
        return None, "Matched anchors cover too little of the template.", info
    frame = np.array([(0, 0), (w, 0), (w, h), (0, h)], dtype=float)
    denominator = frame @ matrix[2, :2] + matrix[2, 2]
    if np.min(denominator) <= 1e-6:
        return None, "Perspective transform crosses the page boundary.", info
    corners = (project(frame, matrix) / size).astype(np.float32)
    area = cv2.contourArea(corners, oriented=True)
    if (
        not cv2.isContourConvex(corners)
        or not 0.55 <= area <= 1.7
        or np.max(abs(corners - frame / [w, h])) > 0.25
    ):
        return None, "The projected page is inconsistent with the template.", info
    info["max_error_px"] = float(
        np.linalg.norm(
            project(src[inliers] * [w, h], matrix) - dst[inliers] * size, axis=1
        ).max()
    )
    return matrix, "Grid intersections matched the template.", info


def align(gray, layout):
    """Use the displayed orientation first; recover a unique quarter-turn match if needed."""
    h, w = gray.shape
    centers = intersections(gray)
    if len(centers) < 4:
        return (
            None,
            "Too few grid intersections on the page.",
            {"anchors_expected": len(layout["anchors"]), "anchors_matched": 0},
        )
    turns = (
        (np.eye(3), w, h),
        (np.array([[0, 1, 0], [-1, 0, w], [0, 0, 1]]), h, w),
        (np.array([[-1, 0, w], [0, -1, h], [0, 0, 1]]), w, h),
        (np.array([[0, -1, h], [1, 0, 0], [0, 0, 1]]), h, w),
    )
    matches = []
    failure = (
        None,
        "Page proportions differ from the template.",
        {"anchors_expected": len(layout["anchors"])},
    )
    for index, (turn, width, height) in enumerate(turns):
        aspect_ratio = (width / height) / (layout["width"] / layout["height"])
        if not 0.7 <= aspect_ratio <= 1.43:
            continue
        matrix, reason, info = match_anchors(
            project(centers, turn) / [width, height], width, height, layout
        )
        if matrix is not None:
            info["template_rotation_ccw_degrees"] = 90 * index
            result = matrix @ turn, reason, info
            if index == 0:
                return result
            matches.append(result)
        elif index == 0:
            failure = None, reason, info
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        return (
            None,
            "Grid anchors match multiple page orientations.",
            {"anchors_expected": len(layout["anchors"])},
        )
    return failure
