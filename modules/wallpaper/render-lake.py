#!/usr/bin/python3
"""Render a seamless, silent 32:9 twilight loop for DMS. No network or Workshop assets."""

import os
from math import cos, sin, tau
from pathlib import Path
from random import Random
from subprocess import PIPE, Popen
from tempfile import TemporaryDirectory

import cairo

W, H = 3840, 1080
HORIZON = 745
MOON = 2620
FPS, SECONDS = 24, 16


def rgb(hex_color):
    return tuple(channel / 255 for channel in bytes.fromhex(hex_color))


def gradient(top, bottom, stops):
    paint = cairo.LinearGradient(0, top, 0, bottom)
    for offset, color in stops:
        paint.add_color_stop_rgb(offset, *rgb(color))
    return paint


def disc(ctx, x, y, radius):
    ctx.arc(x, y, radius, 0, tau)
    ctx.fill()


def landscape(rng):
    surface = cairo.ImageSurface(cairo.FORMAT_RGB24, W, H)
    c = cairo.Context(surface)
    c.set_source(gradient(0, HORIZON, [(0, "080a1c"), (.43, "222346"), (.76, "655787"), (.93, "c583a1"), (1, "f9b998")]))
    c.paint()
    glow = cairo.RadialGradient(MOON, 380, 50, MOON, 380, 580)
    for r, alpha in [(0, .33), (.13, .12), (.5, .05), (1, 0)]:
        glow.add_color_stop_rgba(r, .99, .72, .81, alpha)
    c.set_source(glow)
    c.paint()
    for _ in range(1550):
        x, y = rng.uniform(0, W), rng.uniform(0, 520)
        c.set_source_rgba(.91, .88, 1, rng.uniform(.1, .8) * (1 - y / 550))
        disc(c, x, y, rng.uniform(.4, 1.5))
    c.set_source(gradient(300, 460, [(0, "fff4eb"), (1, "f7c7d8")]))
    disc(c, MOON, 380, 83)

    # Fractal ridges open onto a narrow pass under the moon.
    def ridge(x, y, end, height, rough):
        if end - x < 3:
            c.line_to(end, height)
            return
        mid = (x + end) / 2
        peak = (y + height) / 2 + rng.uniform(-rough, rough)
        ridge(x, y, mid, peak, rough * .57)
        ridge(mid, peak, end, height, rough * .57)

    for i, colors in enumerate([("574773", "a57497"), ("393660", "765d84"), ("262746", "4e456b"), ("181c37", "302f54"), ("101329", "181c37")]):
        base = 480 + i * 63
        points = [(0, 170 + 81 * i), (620, base - 155), (1380, base + 44),
                  (2090, base + 18), (MOON, 632 + i * 34), (3070, base + 12),
                  (3500, base - 166), (W, 225 + 72 * i)]
        c.move_to(*points[0])
        for left, right in zip(points, points[1:]):
            ridge(*left, *right, 74 - i * 10)
        c.line_to(W, HORIZON)
        c.line_to(0, HORIZON)
        c.close_path()
        c.set_source(gradient(base - 150, HORIZON, [(0, colors[0]), (1, colors[1])]))
        c.fill()

    c.set_source(gradient(HORIZON, H, [(0, "655780"), (.25, "303156"), (1, "101327")]))
    c.rectangle(0, HORIZON, W, H - HORIZON)
    c.fill()
    for _ in range(4500):
        x, y = rng.uniform(0, W), rng.uniform(HORIZON, H)
        c.set_source_rgba(.65, .65, .87, rng.uniform(.015, .11))
        c.rectangle(x, y, rng.uniform(4, 120), rng.uniform(.3, 1.5))
        c.fill()
    for side, extent in [(0, 1680), (W, 850)]:
        c.save()
        if side:
            c.translate(W, 0)
            c.scale(-1, 1)
        for layer in range(3):
            end = extent * (.96 - layer * .18)
            c.set_source_rgb(*rgb(["12152c", "0e1024", "080b19"][layer]))
            for x in range(0, int(end), 3):
                t = 1 - x / end
                y = 814 + layer * 104 - t * (215 + 36 * sin(x / 144) + 20 * cos(x / 61))
                c.rectangle(x, y, 4, 815 + layer * 104 - y + t * (110 if layer == 2 else 8))
                c.fill()
                h = (1 + t * 115) * rng.uniform(.4, 1.36)
                for j in range(5):
                    w = h * (.035 + j * .025)
                    tip = y - h * (1 - .16 * j)
                    c.move_to(x, tip)
                    c.line_to(x - w, tip + h * .4)
                    c.line_to(x + w, tip + h * .4)
                    c.fill()
        c.restore()
    return surface


def render(output):
    rng = Random(41)
    still = landscape(rng)
    frame = cairo.ImageSurface(cairo.FORMAT_RGB24, W, H)
    c = cairo.Context(frame)
    stars = [(rng.uniform(0, W), rng.uniform(0, 345), rng.random() * tau) for _ in range(110)]
    ripples = [(rng.gauss(0, 1), rng.random(), rng.uniform(5, 48), rng.random() * tau) for _ in range(570)]
    args = ["ffmpeg", "-loglevel", "error", "-f", "rawvideo", "-pixel_format", "bgr0",
            "-video_size", f"{W}x{H}", "-framerate", str(FPS), "-i", "pipe:0",
            "-an", "-vcodec", "libx264", "-threads", "6", "-preset", "veryfast",
            "-crf", "15", "-pix_fmt", "yuv420p", str(output)]
    with Popen(args, stdin=PIPE) as encoder:
        with encoder.stdin as stream:
            for n in range(FPS * SECONDS):
                phase = tau * n / (FPS * SECONDS)
                c.set_source_surface(still)
                c.paint()
                for x, y, p in stars:
                    c.set_source_rgba(.95, .89, 1, .35 + .3 * sin(phase * 2 + p))
                    disc(c, x, y, 1.3)
                for offset, depth, width, p in ripples:
                    wave = phase * 3 + p
                    x = MOON + offset * (40 + depth * 120) + 9 * sin(wave)
                    c.set_source_rgba(1, .81, .85, (.19 + .16 * cos(wave)) * (1 - depth))
                    c.rectangle(x - width / 2, HORIZON + depth * 336, width, 1 + depth * 2)
                    c.fill()
                frame.flush()
                stream.write(frame.get_data())
        if encoder.wait():
            raise SystemExit("Failed to encode the wallpaper")


if __name__ == "__main__":
    data = Path(os.getenv("XDG_DATA_HOME", ""))
    folder = (data if data.is_absolute() else Path.home() / ".local/share") / "wallpapers"
    folder.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=folder) as tmp:
        movie = Path(tmp) / "Mocha Lake.mp4"
        render(movie)
        movie.replace(folder / movie.name)
        print(folder / movie.name)
