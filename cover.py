"""cover — обложка шорта (cover.jpg, 1080×1920): кадр финала + крупная надпись. Вызывает finalize.py; можно и вручную.
Кадр и надпись выбирает Аниматор в render.json: "cover": {"frame": <номер кадра>, "text": "2–4 слова"}. Нет — кадр на 35 % ролика и название.
usage: python3 cover.py <папка ролика в drafts> [--out ПАПКА]"""
import json, os, re, subprocess, sys

from PIL import Image, ImageDraw, ImageEnhance, ImageFont

V = os.path.expanduser('~/projects/Videos'); FONT = os.path.join(V, '_shared', 'fonts', 'RussoOne-Regular.ttf')
W, H = 1080, 1920; FPS = 30


def wrap(draw, text, font, width):
    lines = []
    for w in text.split():
        t = (lines[-1] + ' ' + w) if lines else w
        if lines and draw.textlength(t, font=font) <= width: lines[-1] = t
        else: lines.append(w)
    return lines


def make(d, fin, mp4, title):
    try: rc = json.load(open(os.path.join(d, 'render.json'), encoding='utf-8')).get('cover') or {}
    except (OSError, ValueError): rc = {}
    dur = float(subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', mp4], capture_output=True, text=True).stdout or 0)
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
    k = max(W / im.width, H / im.height); im = im.resize((round(im.width * k), round(im.height * k)), Image.LANCZOS)
    x, y = (im.width - W) // 2, (im.height - H) // 2; im = im.crop((x, y, x + W, y + H))
    im = ImageEnhance.Color(im).enhance(1.15)                            # на маленькой картинке цвета должны быть ярче

    text = re.sub(r'[^\w\s?!.,…—-]', '', str(rc.get('text') or title)).strip().upper()
    draw = ImageDraw.Draw(im); size = 150
    while True:                                                          # самая крупная надпись: до 3 строк по ширине кадра
        font = ImageFont.truetype(FONT, size); lines = wrap(draw, text, font, W - 120)
        if size <= 70 or (len(lines) <= 3 and all(draw.textlength(l, font=font) <= W - 120 for l in lines)): break
        size -= 6
    yy = 210                                                             # сверху: снизу шорт закрывает интерфейс YouTube
    for l in lines:
        draw.text((W / 2, yy), l, font=font, fill=(255, 221, 40), anchor='ma', stroke_width=max(8, size // 11), stroke_fill=(15, 15, 20))
        yy += round(size * 1.14)
    out = os.path.join(fin, 'cover.jpg'); im.save(out, quality=92)
    return out


if __name__ == '__main__':
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); import pipeline
    d = os.path.abspath(sys.argv[1]); mp4 = pipeline.final_mp4(d)
    if not mp4: sys.exit('нет финала: ' + d)
    fin = sys.argv[sys.argv.index('--out') + 1] if '--out' in sys.argv else os.path.dirname(mp4)
    print(make(d, fin, mp4, pipeline.title_of(d)))
