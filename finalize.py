"""finalize — этап монтажа БЕЗ Claude: финал собран → проверка Whisper (речь против реплик сценария), коллаж, описание.txt, строка в final/README.md.
usage: python3 finalize.py <папка ролика в drafts>   → stickmen/final/<ролик>/: final_collage.jpg, описание.txt, whisper.txt, finalize.json
Whisper не узнал реплику / нет блока «Название / описание» — пишет причину в finalize.json (ok=false), офис зовёт Монтажёра только с ней."""
import glob, json, os, re, subprocess, sys, time
from difflib import SequenceMatcher

V = os.path.expanduser(os.environ.get('OFFICE_VIDEOS', '~/projects/Videos')); B = os.path.join(V, 'stickmen', '_build'); FIN = os.path.join(V, 'stickmen', 'final')
d = os.path.abspath(sys.argv[1]); film = os.path.basename(d)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); import pipeline
mp4 = pipeline.final_mp4(d); fin = os.path.dirname(mp4); title = pipeline.title_of(d)
TEST = sys.argv[sys.argv.index('--out') + 1] if '--out' in sys.argv else None   # проверка: всё — в эту папку, final/ и README не трогаем
if TEST: fin = TEST; os.makedirs(fin, exist_ok=True)
sc = open(os.path.join(d, 'сценарий.md'), encoding='utf-8').read()
res = {'t': time.time(), 'mp4': os.path.relpath(mp4, V), 'problems': []}
norm = lambda t: re.sub(r'[^а-яёa-z0-9 ]', ' ', t.lower().replace('ё', 'е'))

# 1) Whisper: реплики из «Реплики для AI Studio» (текст в «…») против расшифровки
w = subprocess.run([sys.executable, os.path.join(V, '_shared', '_tools', 'whisper_check.py'), mp4] + (['--lang', 'en'] if film.startswith('W') else []), capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=900).stdout   # W… (Blocky Lab) — английский
open(os.path.join(fin, 'whisper.txt'), 'w', encoding='utf-8').write(w)
heard = norm(' '.join(l.split(' ', 1)[1] if ' ' in l else l for l in w.splitlines()))
part = sc[sc.find('## Реплики'):] if '## Реплики' in sc else sc
part = part[:part.find('\n## ', 5)] if '\n## ' in part[5:] else part
lines = []
for ln in part.splitlines():
    m = re.match(r'\s*\d+\.\s.*?«(.+?)»', ln)
    if m and len(norm(m.group(1)).split()) >= 1: lines.append(m.group(1))
miss = []
for t in lines:
    words = [x for x in norm(t).split() if len(x) > 2]
    if not words: continue
    got = sum(1 for x in words if x in heard or any(SequenceMatcher(None, x, h).ratio() > 0.8 for h in heard.split()))
    if got / len(words) < 0.6: miss.append('«%s» (узнано %d из %d слов)' % (t, got, len(words)))
res['lines'] = len(lines); res['whisper_miss'] = miss
if not lines: res['problems'].append('в сценарии не нашёл реплик («Реплики для AI Studio» с текстом в «…»)')
if miss: res['problems'].append('Whisper не узнал: ' + '; '.join(miss))

# 2) описание: блок под «## Название / описание» + музыка CC BY (Kevin MacLeod) из *_mix.py
m = re.search(r'## Название / описание\s*```\s*(.+?)```', sc, re.S)
desc = m.group(1).strip() if m else ''
stem = os.path.splitext(json.load(open(os.path.join(d, 'render.json'))).get('scene', ''))[0] if os.path.exists(os.path.join(d, 'render.json')) else ''
mix = os.path.join(B, stem + '_mix.py')
if desc and os.path.exists(mix):
    tracks = sorted(set(re.findall(r"kevin_macleod[^\n]*?'([^'/]+)\.mp3'|MUS, '([^']+)\.mp3'", open(mix, encoding='utf-8').read())))
    names = sorted({a or b for a, b in tracks if (a or b)})
    if names: desc += '\nМузыка: ' + ', '.join('«%s» — Kevin MacLeod (incompetech.com)' % n for n in names) + ', CC BY 4.0'
if desc: open(os.path.join(fin, 'описание.txt'), 'w', encoding='utf-8').write(desc + '\n')
elif not pipeline.long_of(d): res['problems'].append('в сценарии нет блока «## Название / описание» с ```…```')   # у эпизода лонга описание — в плане

# 3) коллаж: 8 кадров по ролику, 4 × 2
dur = float(subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', mp4], capture_output=True, text=True, encoding='utf-8', errors='replace').stdout or 0)
res['sec'] = round(dur, 1)
from PIL import Image
tmp = os.path.join(fin, '_collage_tmp'); os.makedirs(tmp, exist_ok=True); tiles = []
for i in range(8):
    p = os.path.join(tmp, '%d.jpg' % i)
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-ss', '%.2f' % (dur * (i + 0.5) / 8), '-i', mp4, '-frames:v', '1', '-vf', 'scale=540:-2', p])
    if os.path.exists(p): tiles.append(Image.open(p).convert('RGB'))
if tiles:
    tw, th = tiles[0].size; g = 8
    col = Image.new('RGB', (4 * tw + 5 * g, 2 * th + 3 * g), (24, 26, 34))
    for i, t in enumerate(tiles): col.paste(t.resize((tw, th)), (g + (i % 4) * (tw + g), g + (i // 4) * (th + g)))
    col.save(os.path.join(fin, 'final_collage.jpg'), quality=88)
for f in glob.glob(os.path.join(tmp, '*')): os.remove(f)
os.rmdir(tmp)

import staff
if getattr(staff, 'SHORT_AUTOCOVER', True) and not pipeline.long_of(d):   # одна автообложка шорта (cover.py); варианты Художника у шортов выключены 2026-11-21; не вышла — ролик это не задерживает
    try:
        import cover; cover.make(d, fin, mp4, title)
    except Exception as e: res['cover_error'] = str(e)[:200]

# 4) строка в final/README.md (только если всё ок — иначе Монтажёр допишет сам после проверки)
res['ok'] = not res['problems']
if res['ok'] and not TEST and not pipeline.long_of(d):                  # эпизод лонга — не отдельный ролик, в README не пишем
    rd = os.path.join(FIN, 'README.md'); rel = os.path.relpath(mp4, FIN)
    text = open(rd, encoding='utf-8').read() if os.path.exists(rd) else ''
    if os.path.basename(fin) not in text:
        first = desc.splitlines()[1] if len(desc.splitlines()) > 1 else ''
        with open(rd, 'a', encoding='utf-8') as f:
            f.write('| %s | «%s» (RU, %s с, %s): %s |\n' % (rel, title, ('%.1f' % dur).replace('.', ','), time.strftime('%Y-%m-%d'), first))
json.dump(res, open(os.path.join(fin, 'finalize.json'), 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
print(json.dumps(res, ensure_ascii=False))
