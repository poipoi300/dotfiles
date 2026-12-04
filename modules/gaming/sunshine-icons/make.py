"""Draw the Sunshine tile icons as SVG and render the 600x800 portrait PNGs Moonlight shows.

Style follows the Viral icon pack: flat dark-pastel shapes with a light top rim and a darker bottom
edge, filled aubergine glyphs with muted pastel accents, a light 45-degree long shadow that fades
toward the shape's edge, and a tight drop shadow under it.

Run: python3 modules/gaming/sunshine-icons/make.py  (needs rsvg-convert and ImageMagick)
Writes into home/.config/sunshine/icons; apps.json (it holds home paths) lives in the private
desktop-private module.
"""
import subprocess
import tempfile
from pathlib import Path

out = Path(__file__).resolve().parents[1] / 'home/.config/sunshine/icons'

INK = '#2e2142'        # aubergine glyphs
RASPBERRY = '#e0436b'
TEAL = '#3ed6c8'
LAVENDER = '#8fa8f0'
BUTTER = '#f7d36b'
MAUVE = '#8c6fa8'
SLATE = '#8b8fa3'      # muted screen
BEIGE = '#c9c7a6'
PEACH = '#f1a47f'

CIRCLE = '<circle cx="256" cy="256" r="224"/>'
SQUARE = '<rect x="40" y="40" width="432" height="432" rx="30"/>'


def svg(name, shape, colour, silhouette, details='', defs=''):
    """One icon: drop-shadowed shape with its rim, long shadow of the silhouette, glyph, details.

    `silhouette` is the glyph's outline shapes without fills; the long shadow is that outline
    repeated along the diagonal, faded out and clipped to the shape.
    """
    trail = ''.join(f'<use href="#sil" x="{k}" y="{k}"/>' for k in range(2, 300, 2))
    (out / f'{name}.svg').write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
        'viewBox="0 0 512 512"><defs>'
        f'<g id="sil">{silhouette}</g>'
        f'<clipPath id="clip">{shape}</clipPath>'
        '<linearGradient id="fade" gradientUnits="userSpaceOnUse" x1="200" y1="200" x2="460" y2="460">'
        '<stop offset="0" stop-color="#fff"/><stop offset="1" stop-color="#fff" stop-opacity=".2"/>'
        '</linearGradient>'
        '<mask id="fadeMask"><rect width="512" height="512" fill="url(#fade)"/></mask>'
        # Rim: the shape minus a copy of itself shifted down (top band) or up (bottom band).
        f'<mask id="rimTop"><g fill="#fff">{shape}</g><g fill="#000" transform="translate(0 10)">{shape}</g></mask>'
        f'<mask id="rimBottom"><g fill="#fff">{shape}</g><g fill="#000" transform="translate(0 -8)">{shape}</g></mask>'
        '<filter id="drop" x="-20%" y="-20%" width="140%" height="140%">'
        '<feGaussianBlur in="SourceAlpha" stdDeviation="2"/><feOffset dy="2.5"/>'
        '<feComponentTransfer><feFuncA type="linear" slope=".6"/></feComponentTransfer>'
        '<feMerge><feMergeNode/><feMergeNode in="SourceGraphic"/></feMerge></filter>'
        f'{defs}</defs>'
        f'<g fill="{colour}" filter="url(#drop)">{shape}</g>'
        f'<g fill="#fff" opacity=".18" mask="url(#rimTop)">{shape}</g>'
        f'<g fill="#000" opacity=".06" mask="url(#rimBottom)">{shape}</g>'
        f'<g clip-path="url(#clip)" mask="url(#fadeMask)" fill="#1a1028" opacity=".13">{trail}</g>'
        f'<use href="#sil" fill="{INK}"/>{details}</svg>\n')


# Desktop: chunky aubergine monitor on a lavender square, its screen a muted "wallpaper" with one
# raspberry stripe.
svg('desktop', SQUARE, LAVENDER,
    '<rect x="116" y="140" width="280" height="186" rx="18"/>'
    '<rect x="236" y="320" width="40" height="40"/><rect x="180" y="354" width="152" height="22" rx="11"/>',
    '<clipPath id="screen"><rect x="140" y="164" width="232" height="138" rx="6"/></clipPath>'
    f'<g clip-path="url(#screen)"><rect x="140" y="164" width="232" height="138" fill="{SLATE}"/>'
    f'<path d="M250 164h64L234 302h-64z" fill="{RASPBERRY}"/>'
    f'<path d="M314 164h58v12L298 302h-64z" fill="{BEIGE}"/></g>')

# Device Desktop: monitor and phone on a teal circle, both showing the same screen; the phone
# carries a diagonal resize arrow.
PHONE = 'x="300" y="196" width="106" height="178" rx="18"'
# The mask cuts a gap into the monitor around the phone; it moves with each long-shadow copy.
svg('virtual-desktop', CIRCLE, TEAL,
    '<g mask="url(#gap)"><rect x="106" y="146" width="236" height="158" rx="16"/>'
    '<rect x="204" y="300" width="40" height="34"/><rect x="160" y="328" width="128" height="20" rx="10"/></g>'
    f'<rect {PHONE}/>',
    f'<rect x="122" y="162" width="204" height="126" rx="6" fill="{LAVENDER}" mask="url(#gap)"/>'
    f'<rect x="312" y="214" width="82" height="140" rx="6" fill="{LAVENDER}"/>'
    f'<path d="M331 306l44-44m-22 0h22v22m-44 0v22h22" fill="none" stroke="{INK}" '
    'stroke-width="16" stroke-linecap="round" stroke-linejoin="round"/>',
    '<mask id="gap" maskUnits="userSpaceOnUse" x="0" y="0" width="1024" height="1024">'
    '<rect width="1024" height="1024" fill="#fff"/>'
    '<rect x="288" y="184" width="130" height="202" rx="28" fill="#000"/></mask>')

# Steam Big Picture: aubergine controller on a raspberry circle, peach d-pad, pastel buttons.
pad = 'translate(256 262) scale(.8) translate(-271 -279)'
svg('steam-big-picture', CIRCLE, RASPBERRY,
    f'<path transform="{pad}" d="M180 160h182c52 0 82 40 92 120l12 90c4 34-34 52-58 28l-48-50H182'
    'l-48 50c-24 24-62 6-58-28l12-90c10-80 40-120 92-120z"/>',
    f'<g transform="{pad}"><path d="M171 216v72m-36-36h72" stroke="{PEACH}" stroke-width="24" '
    'stroke-linecap="round" fill="none"/>'
    f'<circle cx="338" cy="228" r="18" fill="{TEAL}"/><circle cx="378" cy="268" r="18" fill="{BUTTER}"/>'
    f'<circle cx="230" cy="318" r="24" fill="{MAUVE}"/><circle cx="312" cy="318" r="24" fill="{MAUVE}"/></g>')

with tempfile.TemporaryDirectory() as tmp:
    for svg_file in sorted(out.glob('*.svg')):
        square = Path(tmp) / f'{svg_file.stem}.png'
        subprocess.run(['rsvg-convert', '-w', '560', '-h', '560', svg_file, '-o', square], check=True)
        subprocess.run(['magick', square, '-background', 'none', '-gravity', 'center',
                        '-extent', '600x800', '-define', 'png:exclude-chunks=date,time',
                        out / f'{svg_file.stem}.png'], check=True)
