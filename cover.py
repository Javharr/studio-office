"""cover — обложка шорта (cover.jpg, 1080×1920): кадр финала + крупная надпись. Вызывает finalize.py; можно и вручную.
Кадр и надпись выбирает Аниматор (оформление — style(): плашки, надпись вне лиц, с 2026-11-12) в render.json: "cover": {"frame": <номер кадра>, "text": "2–4 слова"}. Нет — кадр на 35 % ролика и название.
usage: python3 cover.py <папка ролика в drafts> [--out ПАПКА]"""
import json, os, re, subprocess, sys

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

V = os.path.expanduser(os.environ.get('OFFICE_VIDEOS', '~/projects/Videos')); FONT = os.path.join(V, '_shared', 'fonts', 'RussoOne-Regular.ttf')
W, H = 1080, 1920; FPS = 30


SAFE_TOP, SAFE_BOT = 150, 1500          # снизу шорт закрывают название, подпись и кнопки

def skin(im):
    a = np.asarray(im.resize((108, 192))).astype(int); r, g, b = a[..., 0], a[..., 1], a[..., 2]
    return (r > 150) & (g > 105) & (b < 120) & (r - b > 85) & (g - b > 50) | ((r + g + b > 690) & (abs(r - g) < 25) & (abs(g - b) < 25))   # жёлтая кожа (и в тени) и белки глаз        # жёлтая кожа Blocky Life

def frame_crop(im):
    k = max(W / im.width, H / im.height); im = im.resize((round(im.width * k), round(im.height * k)), Image.LANCZOS)
    x, y = (im.width - W) // 2, (im.height - H) // 2; im = im.crop((x, y, x + W, y + H))
    m = skin(im); frac = m.mean()
    if frac < 0.06 and m.sum() > 20:                                # общий план, лица мелкие — приблизить к ним
        ys, xs = np.nonzero(m); cx, cy = xs.mean() * 10, ys.mean() * 10
        z = 1.35; cw, ch = W / z, H / z
        x0 = min(max(cx - cw / 2, 0), W - cw); y0 = min(max(cy - ch * 0.45, 0), H - ch)
        im = im.crop((round(x0), round(y0), round(x0 + cw), round(y0 + ch))).resize((W, H), Image.LANCZOS)
    return im

def lines_of(draw, text, font, width):
    out = []
    for w in text.split():
        t = (out[-1] + ' ' + w) if out else w
        if out and draw.textlength(t, font=font) <= width: out[-1] = t
        else: out.append(w)
    return out

def style(im, text):
    """оформление (2026-11-12): кадр ярче и резче; общий план — приблизить к лицам; надпись на плашках (тёмная + жёлтая на последней строке),
    крупно, до 2 строк, наклон −2,5°; место — там, где нет лиц (жёлтая кожа, белки глаз), между верхом и интерфейсом YouTube снизу."""
    im = frame_crop(im.convert('RGB'))
    im = ImageEnhance.Color(im).enhance(1.2); im = ImageEnhance.Contrast(im).enhance(1.06)
    im = im.filter(ImageFilter.UnsharpMask(2, 60, 2))
    text = re.sub(r'[^\w\s?!.,…—-]', '', text).strip().upper()
    d = ImageDraw.Draw(im)
    def best(n):                                                    # самый крупный размер, при котором надпись влезает в n строк
        for size in range(170, 64, -6):
            font = ImageFont.truetype(FONT, size); ls = lines_of(d, text, font, W - 150)
            if len(ls) <= n and all(d.textlength(l, font=font) <= W - 150 for l in ls): return size, font, ls
        return size, font, ls
    s2, s3 = best(2), best(3)
    size, font, ls = s2 if s2[0] >= 0.8 * s3[0] else s3              # 2 строки, если они не сильно мельче трёх
    size = min(size, 158); m = skin(im)                             # куда ставить надпись: где нет лиц (кожа, белки глаз)
    while True:                                                     # лицо на весь кадр — надпись мельче, пока не найдёт свободное место
        font = ImageFont.truetype(FONT, size); ls = lines_of(d, text, font, W - 150)
        lh = round(size * 1.26); bh = lh * len(ls) + 40
        tw = max(d.textlength(l, font=font) for l in ls) + 80; x0, x1 = int((W - tw) / 20), int((W + tw) / 20)
        def score(y0): return m[y0 // 10:(y0 + bh) // 10, x0:x1].mean() + 0.0001 * abs(y0 - 220)   # при равенстве — повыше
        y0 = min(range(SAFE_TOP, SAFE_BOT - bh, 20), key=score)
        if score(y0) < 0.10 or size <= 118: break
        size -= 8
    # плашки: по строке, тёмная + жёлтая на последней (вопрос / поворот)
    layer = Image.new('RGBA', (W, H), (0, 0, 0, 0)); ld = ImageDraw.Draw(layer)
    yy = y0 + 20
    for i, l in enumerate(ls):
        last = i == len(ls) - 1
        tw = d.textlength(l, font=font); pad = 34
        box = (W / 2 - tw / 2 - pad, yy, W / 2 + tw / 2 + pad, yy + lh - 14)
        ld.rounded_rectangle((box[0] + 8, box[1] + 10, box[2] + 8, box[3] + 10), 26, fill=(0, 0, 0, 110))
        ld.rounded_rectangle(box, 26, fill=(255, 214, 0, 255) if last else (22, 22, 30, 235))
        ld.text((W / 2, yy + (lh - 14) / 2), l, font=font, anchor='mm', fill=(20, 20, 25) if last else (255, 255, 255))
        yy += lh
    layer = layer.rotate(-2.5, resample=Image.BICUBIC, center=(W / 2, y0 + bh / 2))
    im = Image.alpha_composite(im.convert('RGBA'), layer).convert('RGB')
    return im


def make(d, fin, mp4, title):
    pk = os.path.join(d, 'cover', 'cover.jpg')                          # владелец уже выбрал обложку Художника — автообложка из кадра её не затирает (2026-11-19)
    if os.path.exists(pk) and os.path.exists(os.path.join(d, 'cover', '.pick')):
        import shutil; shutil.copyfile(pk, os.path.join(fin, 'cover.jpg')); return
    try: rc = json.load(open(os.path.join(d, 'render.json'), encoding='utf-8')).get('cover') or {}
    except (OSError, ValueError): rc = {}
    dur = float(subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', mp4], capture_output=True, text=True, encoding='utf-8', errors='replace').stdout or 0)
    t = (int(rc['frame']) - 1) / FPS if rc.get('frame') else dur * 0.35
    try: rj = json.load(open(os.path.join(d, 'render.json'), encoding='utf-8'))
    except (OSError, ValueError): rj = {}
    raw = os.path.join(V, 'stickmen', '_build', rj.get('out') or '-', '%04d.png' % (int(rc['frame']) if rc.get('frame') else max(1, round(t * FPS) + 1)))
    if rj.get('out') and os.path.isfile(raw):                            # чистый кадр рендера: в видео поверх уже есть свои надписи — они слипались с надписью обложки
        im = Image.open(raw).convert('RGB')
    else:
        tmp = os.path.join(fin, '_cover.png')
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-ss', '%.3f' % min(t, max(dur - 0.1, 0)), '-i', mp4, '-frames:v', '1', tmp], check=True)
        im = Image.open(tmp).convert('RGB'); os.remove(tmp)
    im = style(im, str(rc.get('text') or title))
    out = os.path.join(fin, 'cover.jpg'); im.save(out, quality=92)
    return out


if __name__ == '__main__':
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); import pipeline
    d = os.path.abspath(sys.argv[1]); mp4 = pipeline.final_mp4(d)
    if not mp4: sys.exit('нет финала: ' + d)
    fin = sys.argv[sys.argv.index('--out') + 1] if '--out' in sys.argv else os.path.dirname(mp4)
    print(make(d, fin, mp4, pipeline.title_of(d)))
