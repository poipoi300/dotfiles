# SPDX-License-Identifier: GPL-2.0-or-later
"""Calibrated views with normalized, top-left image coordinates. No camera assumptions in the solver."""

import numpy as np


class Projection:
    def __init__(self, matrix):
        self.matrix = np.asarray(matrix, dtype=float)
        if (
            self.matrix.shape != (3, 4)
            or not np.isfinite(self.matrix).all()
            or np.linalg.matrix_rank(self.matrix) < 3
        ):
            raise ValueError("Expected a finite, full-rank 3 by 4 projection matrix")

    @classmethod
    def from_view(cls, view, aspect=None):
        if sum(key in view for key in ("camera", "matrix", "frame")) != 1:
            raise ValueError("Specify one camera, projection matrix or orthographic frame")
        if "frame" in view:
            frame = np.asarray(view["frame"], float)
            if frame.shape != (3, 3) or not np.isfinite(frame).all():
                raise ValueError("Use frame [top-left point, right span, down span] in world units")
            # Dual basis for the image plane, including oblique pixel axes.
            origin, axes = frame[0], frame[1:]
            if np.linalg.matrix_rank(axes) != 2:
                raise ValueError("Use two independent frame axes")
            basis = np.linalg.pinv(axes.T)
            return cls(np.vstack((np.column_stack((basis, -basis @ origin)), [0, 0, 0, 1])))
        if "matrix" in view:
            return cls(view["matrix"])
        import bpy

        scene = bpy.context.scene
        graph = bpy.context.evaluated_depsgraph_get()
        obj = scene.objects[view["camera"]].evaluated_get(graph)
        if obj.type != "CAMERA" or obj.data.type not in ("ORTHO", "PERSP"):
            raise ValueError("Expected a perspective or orthographic camera")
        r = scene.render
        if aspect is None:
            aspect = r.resolution_x * r.pixel_aspect_x / (r.resolution_y * r.pixel_aspect_y)
        clip = np.asarray(obj.calc_matrix_camera(graph, x=round(10000 * aspect), y=10000))
        view_matrix = np.asarray(obj.matrix_world.normalized().inverted())
        to_image = np.array([[0.5, 0, 0, 0.5], [0, -0.5, 0, 0.5], [0, 0, 0, 1]])
        return cls(to_image @ clip @ view_matrix)

    def project(self, xyz, *, derivative=False):
        m = self.matrix
        q = np.asarray(xyz) @ m[:, :3].T + m[:, 3]
        w = q[:, 2, None]
        if np.any(w <= 1.0e-10):
            raise ValueError("Projected geometry is at or behind the camera")
        uv = q[:, :2] / w
        if not derivative:
            return uv
        jac = (m[None, :2, :3] - uv[:, :, None] * m[2, :3]) / w[:, :, None]
        return uv, jac

    def depth_axis(self):
        """Unit normal to the camera's constant-depth planes, including affine views."""
        axis = self.matrix[2, :3]
        if not np.any(axis):
            axis = np.cross(self.matrix[0, :3], self.matrix[1, :3])
        return axis / np.linalg.norm(axis)

    def rays(self, uv, geometry):
        """Back-project image samples. Orthographic rays start ahead of all supplied parts."""
        linear, offset = self.matrix[:, :3], self.matrix[:, 3]
        image = np.column_stack((uv, np.ones(len(uv))))
        if np.any(linear[2]):
            if np.linalg.matrix_rank(linear) != 3:
                raise ValueError("Expected a finite camera centre or an orthographic projection")
            inverse = np.linalg.inv(linear)
            directions = image @ inverse.T
            directions /= np.linalg.norm(directions, axis=1, keepdims=True)
            return np.broadcast_to(-inverse @ offset, directions.shape), directions
        # Image y points down. X crossed with Y therefore points into the view.
        forward = self.depth_axis()
        front = min((xyz @ forward).min() for xyz in geometry)
        extent = max(np.ptp(xyz, axis=0).max() for xyz in geometry)
        samples = image * offset[2] - offset
        samples[:, 2] = front - max(0.01 * extent, abs(front) * 1e-5)
        origins = samples @ np.linalg.inv(np.vstack((linear[:2], forward))).T
        return origins, np.broadcast_to(forward, origins.shape)


def check_views(cameras, center):
    axes = np.vstack([c.project(center[None], derivative=True)[1][0] for c in cameras])
    s = np.linalg.svd(axes, compute_uv=False)
    if len(cameras) < 2 or len(s) < 3 or s[-1] < 0.0001 * s[0]:
        raise ValueError("Use at least two independently oriented calibrated views")
