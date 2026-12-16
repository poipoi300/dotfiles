# SPDX-License-Identifier: GPL-2.0-or-later
"""Calibrated Lambertian photometric stereo at known mesh correspondences."""

from pathlib import Path

import numpy as np

from .geometry import integer, points
from .projection import Projection


def raster_samples(name, images, view, vertices):
    """Sample linear, registered exposures, using the CLI's top-left camera convention."""
    import bpy

    from .deform import snapshot

    bpy.context.view_layer.update()
    xyz = snapshot(name, False).before
    if vertices is None:
        if len(xyz) > 16384:
            raise ValueError("Select up to 16384 known visible vertices")
        vertices = list(range(len(xyz)))
    if len(vertices) > 16384:
        raise ValueError("Too many image correspondences")
    selected = [integer(i, 0, len(xyz) - 1) for i in vertices]
    size = None
    exposures = []
    for filename in images:
        image = bpy.data.images.load(str(Path(filename).resolve()), check_existing=False)
        try:
            # Use raw linear data, including for untagged grayscale PNG measurements.
            image.colorspace_settings.name = "Non-Color"
            w, h = image.size
            if min(w, h) < 2 or image.channels != 4 or w * h > 16777216:
                raise ValueError("Use a valid registered exposure of at most 16 megapixels")
            if size is None:
                uv = Projection.from_view(view, w / h).project(xyz[selected])
                size = (w, h)
                if np.any((uv < 0) | (uv > 1)):
                    raise ValueError("Selected reference vertices project outside the images")
                x, y = np.clip(uv * size - 0.5, 0, np.array(size) - 1).T
                i, j = np.minimum(x.astype(int), w - 2), np.minimum(y.astype(int), h - 2)
                fx, fy = (x - i)[:, None], (y - j)[:, None]
            if size != (w, h):
                raise ValueError("Photometric exposures must be registered at identical resolution")
            rgba = np.empty(w * h * 4, "f")
            image.pixels.foreach_get(rgba)
            p = rgba.reshape(h, w, 4)[::-1]
            a = p[j, i] * (1 - fx) + p[j, i + 1] * fx
            b = p[j + 1, i] * (1 - fx) + p[j + 1, i + 1] * fx
            color = a * (1 - fy) + b * fy
            exposures.append(np.where(color[:, 3] >= 0.999, color[:, :3] @ [0.2126, 0.7152, 0.0722], 0.0))
        finally:
            bpy.data.images.remove(image)
    return [
        {"vertex": vertex, "intensity": row} for vertex, row in zip(selected, np.stack(exposures, axis=1))
    ]


def reconstruct(
    lights,
    *,
    samples=None,
    name=None,
    images=None,
    view=None,
    vertices=None,
    black=0.0,
    saturation=None,
    weight=1.0,
    max_residual=0.1,
):
    """Recover albedo-scaled world normals, excluding masked, dark and saturated observations."""
    from .surface import number

    light = points(lights, minimum=3)
    if len(light) > 64 or np.linalg.cond(light) > 1.0e5 or np.any(np.linalg.norm(light, axis=1) == 0):
        raise ValueError("Use 3 to 64 independent calibrated light vectors")
    black = number(black, "black level", zero=True)
    cutoff = np.inf if saturation is None else number(saturation, "saturation")
    weight = number(weight, "normal weight")
    max_residual = number(max_residual, "relative intensity tolerance")
    if images is not None:
        if samples is not None or len(images) != len(light) or not name or not view:
            raise ValueError("Use one image per light with mesh name and view, or supply intensity samples")
        samples = raster_samples(name, images, view, vertices)
    if not samples or len(samples) > 16384:
        raise ValueError("Expected 1 to 16384 intensity samples")
    values = np.asarray([row["intensity"] for row in samples], dtype=float)
    if values.shape != (len(samples), len(light)) or not np.isfinite(values).all() or values.min() < 0:
        raise ValueError("Expected one nonnegative intensity per light per sample")
    active = (values > black) & (values < cutoff)
    targets, errors = [], []
    for sample, valid, observed in zip(samples, active, values):
        if ("vertex" in sample) == ("position" in sample):
            raise ValueError("Supply one vertex or position for each measurement")
        if valid.sum() < 3:
            continue
        L = light[valid]
        intensity = observed[valid] - black
        g, _, rank, s = np.linalg.lstsq(L, intensity, rcond=1.0e-5)
        if rank < 3:
            continue
        error = float(np.linalg.norm(L @ g - intensity) / np.linalg.norm(intensity))
        scale = np.linalg.norm(g)
        if scale <= 1.0e-12 or error > max_residual:
            continue
        target = {key: sample[key] for key in ("vertex", "position", "snap") if key in sample}
        confidence = min(1.0, 3 * s[-1] / s[0]) * valid.mean() / (1 + (error / max_residual) ** 2)
        targets.append(dict(target, normal=(g / scale).tolist(), weight=float(weight * confidence)))
        errors.append(error)
    if not targets:
        raise ValueError("No valid normal measurements. Check calibration, shadows and saturation.")
    return {
        "normal_targets": targets,
        "rejected": len(samples) - len(targets),
        "relative_intensity_rms": float(np.sqrt(np.mean(np.square(errors)))),
    }
