"""Build the vector camera/target launcher icon; no application dependencies."""
from pathlib import Path
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / 'object_grasp' / 'assets'
SVG = '''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256">
<rect x="8" y="8" width="240" height="240" rx="54" fill="#151F33"/>
<path d="M78 78V64Q78 54 88 54H122Q132 54 132 64V78" fill="none" stroke="#7C9CFF" stroke-width="12"/>
<rect x="40" y="78" width="176" height="120" rx="25" fill="#243964" stroke="#7C9CFF" stroke-width="10"/>
<circle cx="128" cy="138" r="36" fill="#151F33" stroke="#F7F9FC" stroke-width="10"/>
<path d="M128 114V126M128 150V162M104 138H116M140 138H152" stroke="#7C9CFF" stroke-width="8" stroke-linecap="round"/>
<circle cx="184" cy="102" r="7" fill="#53D69A"/>
</svg>'''


def build():
    ASSETS.mkdir(parents=True, exist_ok=True)
    (ASSETS/'grasp_workbench.svg').write_text(SVG, encoding='utf-8')
    scale = 4
    im = Image.new('RGBA', (256*scale, 256*scale))
    d = ImageDraw.Draw(im)
    box = lambda coords: tuple(round(x*scale) for x in coords)
    d.rounded_rectangle(box((8,8,248,248)), radius=54*scale, fill='#151F33')
    d.rounded_rectangle(box((78,54,132,92)), radius=10*scale, outline='#7C9CFF', width=12*scale)
    d.rounded_rectangle(box((35,73,221,203)), radius=30*scale, fill='#7C9CFF')
    d.rounded_rectangle(box((45,83,211,193)), radius=20*scale, fill='#243964')
    d.ellipse(box((87,97,169,179)), fill='#F7F9FC')
    d.ellipse(box((97,107,159,169)), fill='#151F33')
    for segment in ((128,114,128,126),(128,150,128,162),(104,138,116,138),(140,138,152,138)):
        d.line(box(segment), fill='#7C9CFF', width=8*scale)
    d.ellipse(box((177,95,191,109)), fill='#53D69A')
    im = im.resize((256,256), Image.Resampling.LANCZOS)
    im.save(ASSETS/'grasp_workbench.png')
    im.save(ASSETS/'grasp_workbench.ico', sizes=[(n,n) for n in (16,24,32,48,64,128,256)])


if __name__ == '__main__':
    build()
