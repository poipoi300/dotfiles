"""Draw the Sunshine tile icons as SVG and render the 600x800 portrait PNGs Moonlight shows.

Run: python3 modules/gaming/sunshine-icons/make.py  (needs rsvg-convert and ImageMagick)
Writes into home/.config/sunshine/icons next to this module's apps.json.
"""
import subprocess
import tempfile
from pathlib import Path
out = Path(__file__).resolve().parents[1] / 'home/.config/sunshine/icons'
import math
def superellipse(n=4.5, r=256, steps=240):
    """Closed path for |x|^n + |y|^n = r^n, centred in the 512 tile (a smooth squircle)."""
    pts = []
    for i in range(steps):
        t = 2 * math.pi * i / steps
        c, s_ = math.cos(t), math.sin(t)
        pts.append((256 + r * math.copysign(abs(c) ** (2 / n), c),
                    256 + r * math.copysign(abs(s_) ** (2 / n), s_)))
    return 'M' + 'L'.join(f'{x:.1f} {y:.1f}' for x, y in pts) + 'z'
SQ = superellipse()

def svg(name, c1, c2, body, defs=''):
    (out / f'{name}.svg').write_text(
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512"><defs>'
        f'<linearGradient id="g" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="{c1}"/>'
        f'<stop offset="1" stop-color="{c2}"/></linearGradient>{defs}</defs>'
        f'<path d="{SQ}" fill="url(#g)"/>{body}</svg>\n')

def monitor(x, y, w=320, h=205, attrs=''):
    """Outline monitor (22px frame, cut-out screen), neck and base."""
    sx = x + w / 2
    return (f'<g {attrs}><path fill="#fff" fill-rule="evenodd" d="M{x+28} {y}h{w-56}a28 28 0 0 1 28 28'
            f'v{h-56}a28 28 0 0 1-28 28H{x+28}a28 28 0 0 1-28-28V{y+28}a28 28 0 0 1 28-28z'
            f'm-6 22a12 12 0 0 0-12 12v{h-68}a12 12 0 0 0 12 12h{w-44}a12 12 0 0 0 12-12'
            f'V{y+34}a12 12 0 0 0-12-12z"/>'
            f'<rect x="{sx-24}" y="{y+h-2}" width="48" height="26" fill="#fff"/>'
            f'<rect x="{sx-86}" y="{y+h+20}" width="172" height="28" rx="14" fill="#fff"/></g>')

svg('desktop', '#5b8cff', '#2f5fd6', monitor(96, 117))

# Device Desktop: monitor masked around a phone (real gap), resize arrow on the phone screen.
mask = ('<mask id="m"><rect width="512" height="512" fill="#fff"/>'
        '<rect x="296" y="178" width="140" height="224" rx="38" fill="#000"/></mask>')
phone = ('<path fill="#fff" fill-rule="evenodd" d="M340 194h52a26 26 0 0 1 26 26v136a26 26 0 0 1-26 26'
         'h-52a26 26 0 0 1-26-26V220a26 26 0 0 1 26-26zm4 22a10 10 0 0 0-10 10v124a10 10 0 0 0 10 10'
         'h44a10 10 0 0 0 10-10V226a10 10 0 0 0-10-10z"/>'
         '<path d="M366 246v84m-12-72l12-12 12 12m-24 60l12 12 12-12" fill="none" stroke="#fff" '
         'stroke-width="14" stroke-linecap="round" stroke-linejoin="round"/>')
svg('virtual-desktop', '#1ca398', '#0b7a75',
    '<g transform="translate(2 0)">' + monitor(76, 118, attrs='mask="url(#m)"') + phone + '</g>', mask)

# Controller: outlined like the monitors; outline mirrored around x=271, then scaled to the monitor's width and centred.
pad = ('<path fill="none" stroke="#fff" stroke-width="28" stroke-linejoin="round" d="M180 160h182c52 0 82 40 92 120l12 90c4 34-34 52-58 28l-48-50H182l-48 50'
       'c-24 24-62 6-58-28l12-90c10-80 40-120 92-120z"/>'
       '<path d="M171 214v76m-38-38h76" stroke="#fff" stroke-width="26" stroke-linecap="round" fill="none"/>'
       '<circle cx="338" cy="226" r="17" fill="#fff"/><circle cx="378" cy="266" r="17" fill="#fff"/>')
svg('steam-big-picture', '#ee6a2c', '#c43c10',
    '<g transform="translate(256 256) scale(.77) translate(-271 -279)">' + pad + '</g>')

with tempfile.TemporaryDirectory() as tmp:
    for svg_file in sorted(out.glob('*.svg')):
        square = Path(tmp) / f'{svg_file.stem}.png'
        subprocess.run(['rsvg-convert', '-w', '560', '-h', '560', svg_file, '-o', square], check=True)
        subprocess.run(['magick', square, '-background', 'none', '-gravity', 'center',
                        '-extent', '600x800', '-define', 'png:exclude-chunks=date,time', out / f'{svg_file.stem}.png'], check=True)
