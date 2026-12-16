# SPDX-License-Identifier: GPL-2.0-or-later
"""Pinhole camera fitting from world-space control points and corresponding image pixels."""

import numpy as np

from .geometry import integer, points
from .projection import Projection


def _positive(value, key):
    if type(value) not in (int, float) or not np.isfinite(value) or value <= 0:
        raise ValueError(f"Expected positive finite {key}")
    return value


def _world(landmarks):
    if not isinstance(landmarks, dict) or not 4 <= len(landmarks) <= 4096:
        raise ValueError("Supply 4..4096 named world landmarks")
    xyz, samples = {}, {}
    for key, ref in landmarks.items():
        if not isinstance(key, str) or not key:
            raise ValueError("Landmarks need nonempty names")
        if not isinstance(ref, dict):
            xyz[key] = points([ref])[0]
        elif set(ref) == {"object"}:
            import bpy

            graph = bpy.context.evaluated_depsgraph_get()
            obj = bpy.context.scene.objects[ref["object"]].evaluated_get(graph)
            xyz[key] = np.array(obj.matrix_world.translation)
        elif "object" in ref and "pixel" not in ref:
            samples[key] = ref
        else:
            raise ValueError("Use known world points, object origins or mesh landmarks")
    if samples:
        from .deform import Batch
        from .landmarks import resolve

        batch = Batch(list(dict.fromkeys(s["object"] for s in samples.values())), allow_keys=True)
        xyz.update(resolve(batch, samples, [])[0])
    return xyz


def _initial_pose(x, uv, fixed):
    """Normalised homogeneous DLT, projected onto a square-pixel, zero-skew pinhole."""
    if len(x) < 6 or np.linalg.matrix_rank(x) < 3:
        raise ValueError("Use six or more non-coplanar landmarks, or supply an initial pose")
    scale = np.sqrt(np.mean(uv**2))
    a = np.column_stack((x, np.ones(len(x))))
    zeros = np.zeros_like(a)
    u, v = (uv / scale).T
    system = np.vstack([np.column_stack((a, zeros, -u[:, None]*a)),
                        np.column_stack((zeros, a, -v[:, None]*a))])
    _, s, vt = np.linalg.svd(system, full_matrices=False)
    if s[-2] < 1e-9 * s[0]:
        raise ValueError("Degenerate camera correspondences")
    p = vt[-1].reshape(3, 4).copy()
    if np.linalg.det(p[:, :3]) < 0:
        p *= -1
    depth_scale = np.linalg.norm(p[2, :3])
    if depth_scale < 1e-12:
        raise ValueError("Cannot infer perspective depth. Supply an initial pose")
    p /= depth_scale
    focal = fixed or np.linalg.norm(p[:2, :3]) * scale / np.sqrt(2)
    if not np.isfinite(focal) or focal < 1e-12:
        raise ValueError("Cannot infer a focal length. Supply an initial pose")
    p[:2] *= scale / focal
    left, _, right = np.linalg.svd(p[:, :3])
    return left @ right, p[:, 3], focal


def _seed(initial, center, span, fixed):
    from .optics import unit

    if set(initial) - {"eye", "target", "up", "focal_px"}:
        raise ValueError("Initial pose expects eye, target, up and optional focal_px")
    eye, target, up = points([initial["eye"], initial["target"], initial["up"]])
    z = unit(target - eye)
    x = unit(np.cross(z, up))
    rotation = np.stack([x, np.cross(z, x), z])
    f = fixed or _positive(initial.get("focal_px"), "initial focal_px")
    return rotation, rotation @ ((center - eye) / span), f


def _spin(v):
    """Rodrigues update, with the zero-angle limit of both coefficients."""
    x, y, z = v
    cross = np.array([[0., -z, y], [z, 0., -x], [-y, x, 0.]])
    a = np.linalg.norm(v) / np.pi
    return np.eye(3) + np.sinc(a) * cross + .5 * np.sinc(.5*a)**2 * (cross @ cross)


def _fit(world, *, pixels, size, iterations, robust_px, principal=None, focal_px=None, initial=None,
         check_pixels=None):
    size = points([size], 2)[0]
    if min(size) < 2 or not isinstance(pixels, dict) or not 4 <= len(pixels) <= len(world):
        raise ValueError("Provide image size and four or more named pixel observations")
    if not pixels.keys() <= world.keys():
        raise ValueError("Unknown world landmark in pixels")
    principal = size / 2 if principal is None else points([principal], 2)[0]
    fixed = None if focal_px is None else _positive(focal_px, "focal_px")
    xyz = points([world[k] for k in pixels])
    uv = points(list(pixels.values()), 2) - principal
    center = xyz.mean(axis=0)
    span = np.linalg.norm(xyz - center, axis=1).max()
    if not span or np.linalg.matrix_rank(xyz-center) < 2 or np.linalg.matrix_rank(uv-uv.mean(0)) < 2:
        raise ValueError("Collinear or coincident camera correspondences")
    x = (xyz-center) / span
    if initial is None:
        rotation, t, focal = _initial_pose(x, uv, fixed)
    else:
        rotation, t, focal = _seed(initial, center, span, fixed)

    def evaluate(r, translation, f, derivative=False):
        rotated = x @ r.T
        q = rotated + translation
        if np.min(q[:, 2]) <= 1e-8 or not np.isfinite(f):
            if derivative:
                raise ValueError("Camera starts behind landmarks. Supply an initial pose")
            return np.inf
        pred = f * q[:, :2] / q[:, 2:]
        err = pred - uv
        cost = np.sum(err**2, axis=1)
        weight = np.ones(len(q))
        if robust_px is not None:
            # Cauchy loss limits the leverage of grossly misidentified pixels.
            scaled = cost / robust_px**2
            weight = 1 / np.sqrt(1 + scaled)
            cost = robust_px**2 * np.log1p(scaled)
        if not derivative:
            return cost.sum()
        eye = np.eye(3)
        du = (f*eye[:2] - pred[:, :, None]*eye[2]) / q[:, 2:, None]
        rot = np.cross(rotated[:, None, :], du)
        jac = np.concatenate([rot, du] + ([] if fixed else [pred[:, :, None]]), axis=2)
        return (cost.sum(), (err * weight[:, None]).ravel(),
                (jac * weight[:, None, None]).reshape(-1, jac.shape[2]))

    damping = 1e-4
    accepted = 0
    for _ in range(iterations):
        loss, residual, jac = evaluate(rotation, t, focal, True)
        if loss < 1e-18:
            break
        step = np.linalg.solve(jac.T @ jac + damping * np.diag(np.maximum((jac*jac).sum(0), 1e-9)),
                               -jac.T @ residual)
        if np.linalg.norm(step) < 1e-11:
            break
        trial = _spin(step[:3]) @ rotation, t + step[3:6], focal if fixed else focal * np.exp(np.clip(step[6], -1, 1))
        if evaluate(*trial) < loss:
            rotation, t, focal = trial
            damping = max(damping / 3, 1e-12)
            accepted += 1
        else:
            damping *= 10
    jac = evaluate(rotation, t, focal, True)[2]
    singular = np.linalg.svd(jac, compute_uv=False)
    if singular[-1] < singular[0]*1e-10:
        raise ValueError("Unobservable camera parameters. Spread landmarks in depth or fix focal_px")
    trans = span*t - rotation @ center
    intrinsics = np.array([[focal, 0., principal[0]], [0., focal, principal[1]], [0., 0., 1.]])
    matrix = intrinsics @ np.column_stack([rotation, trans])
    matrix[:2] /= size[:, None]
    projected = Projection(matrix).project(xyz) * size
    error = np.linalg.norm(projected - (uv + principal), axis=1)
    pose = np.eye(4)
    pose[:3, :3] = rotation.T * [1, -1, -1]
    pose[:3, 3] = -rotation.T @ trans
    report = dict(focal_px=float(focal), principal=principal.tolist(), matrix_world=pose.tolist(),
                  iterations=accepted, rms_px=float(np.sqrt(np.mean(error**2))), max_px=float(max(error)),
                  errors_px=dict(zip(pixels, error.tolist())), condition=float(singular[0] / singular[-1]))
    if robust_px is not None:
        report["beyond_robust_scale"] = [key for key, e in zip(pixels, error) if e > robust_px]
    if check_pixels is not None:
        if (not isinstance(check_pixels, dict) or not check_pixels or pixels.keys() & check_pixels.keys()
                or not check_pixels.keys() <= world.keys()):
            raise ValueError("Use distinct known landmarks for independent check_pixels")
        held = points([world[k] for k in check_pixels])
        delta = Projection(matrix).project(held) * size - points(list(check_pixels.values()), 2)
        report["check_errors_px"] = dict(zip(check_pixels, np.linalg.norm(delta, axis=1).tolist()))
    return dict(matrix=matrix.tolist(), size=size.tolist()), report


def _publish(names, views, reports):
    import bpy
    from mathutils import Matrix

    if (not isinstance(names, (list, tuple)) or len(names) != len(views)
            or any(not isinstance(n, str) or not n.strip() or len(n.encode()) > 63 or n in bpy.data.objects
                   for n in names) or len(set(names)) != len(names)):
        raise ValueError("Use one distinct unused camera name per view")
    created, objects = [], []
    try:
        for name, view, report in zip(names, views, reports):
            cam = bpy.data.cameras.new(name)
            created.append(cam)
            width, height = view["size"]
            cx, cy = report["principal"]
            cam.sensor_fit = "HORIZONTAL"
            cam.lens = report["focal_px"] * cam.sensor_width / width
            cam.shift_x = (.5*width-cx)/width
            cam.shift_y = (cy-.5*height)/width
            actual = [cam.lens*width/cam.sensor_width, (.5-cam.shift_x)*width, .5*height+cam.shift_y*width]
            if not np.allclose(actual, [report["focal_px"], cx, cy], rtol=1e-5, atol=1e-3):
                raise ValueError("Calibrated lens or principal point outside Blender camera limits")
            obj = bpy.data.objects.new(name, cam)
            objects.append(obj)
            obj.matrix_world = Matrix(report["matrix_world"])
            bpy.context.scene.collection.objects.link(obj)
            report["camera"] = obj.name
    except Exception:
        for obj in objects:
            bpy.data.objects.remove(obj, do_unlink=True)
        for cam in created:
            bpy.data.cameras.remove(cam, do_unlink=True)
        raise


def calibrate(landmarks, views, *, robust_px=None, tolerance_px=None, iterations=50, cameras=None):
    """Estimate one perspective pose per view. Return ready-to-use normalized projections."""
    integer(iterations, 1, 200)
    if robust_px is not None:
        _positive(robust_px, "robust_px")
    if tolerance_px is not None:
        _positive(tolerance_px, "tolerance_px")
    if not isinstance(views, (list, tuple)) or not 1 <= len(views) <= 32:
        raise ValueError("Supply 1..32 views")
    world = _world(landmarks)
    projections, reports = [], []
    for view in views:
        projection, report = _fit(world, **view, iterations=iterations, robust_px=robust_px)
        if tolerance_px is not None and report["rms_px"] > tolerance_px:
            raise ValueError(f"View {len(reports)} exceeds calibration tolerance ({report['rms_px']:g} px RMS)")
        projections.append(projection)
        reports.append(report)
    if cameras is not None:
        _publish(cameras, projections, reports)
    return {"views": projections, "reports": reports}
