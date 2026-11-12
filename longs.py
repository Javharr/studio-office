"""Лонги — длинные ролики 16:9 на 5–6 мин (комната «Лонг», с 2026-11-01): бонусом к шортам, на низком приоритете.
stickmen/longs/LNN_Latin/: план.md (пишет Сценарист лонгов: «# LNN. «Название» — план лонга», «Эпизодов: N», эпизоды, «## Название / описание»),
office.json (plan_ok, glued), итог — <Latin>.mp4 (склейка эпизодов) и описание.txt.
Эпизод — обычный ролик stickmen/drafts/LNN_K_Latin/ (тот же конвейер, Аниматор — lanim), финал эпизода — stickmen/final_longs/LNN_K_…/.
usage: python3 longs.py list | plan-ok LNN | glue LNN | en LNN (собрать <Имя>_en.m4a из audio_en.wav эпизодов)"""
import glob, json, os, re, subprocess, sys, time

import pipeline
from pipeline import DRAFTS, LONGS, V


def projects():
    return sorted(d for d in glob.glob(os.path.join(LONGS, 'L*_*')) if os.path.isdir(d))


def find(code):
    code = os.path.basename(str(code)).split('_')[0].upper()
    return next((d for d in projects() if os.path.basename(d).split('_')[0] == code), None)


def episodes(ld):
    """эпизоды лонга по порядку: [(K, папка в drafts)]."""
    code = os.path.basename(ld).split('_')[0]; out = []
    for d in glob.glob(os.path.join(DRAFTS, code + '_*')):
        m = pipeline.LONG_RE.match(os.path.basename(d))
        if os.path.isdir(d) and m and m.group(1) == code: out.append((int(m.group(2)), d))
    return sorted(out)


def plan_text(ld):
    try: return open(os.path.join(ld, 'план.md'), encoding='utf-8').read()
    except OSError: return ''


def title(ld):
    m = re.search(r'«([^»]+)»', plan_text(ld).split('\n', 1)[0]); return m.group(1) if m else re.sub(r'^L\d+_', '', os.path.basename(ld)).replace('_', ' ')


def planned(ld):
    m = re.search(r'Эпизодов:\s*(\d+)', plan_text(ld)); return int(m.group(1)) if m else 0


def glued(ld):
    v = [p for p in glob.glob(os.path.join(ld, '*.mp4')) if not os.path.basename(p).startswith('_')]
    return max(v, key=os.path.getmtime) if v else None


def info(ld):
    st = pipeline.status(ld); eps = episodes(ld); n = planned(ld) or len(eps); ens = en_state(ld, st)
    done = [k for k, d in eps if pipeline.state(d)['stage_i'] == 5]
    v = glued(ld); mt = int(os.path.getmtime(v)) if v else 0; rv = os.path.join(ld, 'review_long.md')   # общий монтаж: Ревьюер смотрит склейку целиком
    fresh = bool(v) and os.path.exists(rv) and os.path.getmtime(rv) >= st.get('greview_t', 0)
    review = open(rv, encoding='utf-8').read().strip()[:3500] if fresh and st.get('greview_done') == mt else ''
    rstate = 'done' if review else 'none' if v and st.get('greview_done') == mt else 'checking' if v else ''
    return {'titles': dict((int(a), b) for a, b in re.findall(r'## Эпизод (\d+)\. «([^»]+)»', plan_text(ld))), 'review': review, 'review_state': rstate, 'published': st.get('published', 0),
            'id': os.path.basename(ld), 'code': os.path.basename(ld).split('_')[0], 'title': title(ld), 'plan': plan_text(ld)[:9000],
            'plan_ok': bool(st.get('plan_ok')), 'n': n, 'eps': [os.path.basename(d) for _, d in eps], 'done': len(done),
            'ready': bool(n) and len(done) >= n and len(eps) >= n, 'video': glued(ld), 'since': st.get('since', 0),
            'en_state': ens[0], 'en_n': ens[1], 'en': en_file(ld) if ens[0] == 'ready' else None}


def en_parts(ld):
    """audio_en.wav каждого эпизода по порядку (рядом с финалом, а пока финала нет — в drafts/<эпизод>/); нет — None."""
    out = []
    for _, d in episodes(ld):
        mp4 = pipeline.final_mp4(d); c = ([os.path.join(os.path.dirname(mp4), 'audio_en.wav')] if mp4 else []) + [os.path.join(d, 'audio_en.wav')]
        out.append(next((p for p in c if os.path.exists(p)), None))
    return out


def en_file(ld):
    return os.path.join(ld, re.sub(r'^L\d+_', '', os.path.basename(ld)) + '_en.m4a')


def en_state(ld, st=None):
    """английская дорожка лонга: ('ready' | 'recorded' | 'work' | '', записано эпизодов). ready — <Имя>_en.m4a собран и не старше дорожек эпизодов;
    recorded — у всех эпизодов есть audio_en.wav, файл соберётся при склейке; work — владелец нажал кнопку, Озвучка пишет."""
    st = st if st is not None else pipeline.status(ld); parts = en_parts(ld); have = [p for p in parts if p]; n = planned(ld) or len(parts); en = en_file(ld)
    full = bool(parts) and len(have) == len(parts) and len(parts) >= n
    if full and os.path.exists(en) and os.path.getmtime(en) >= max(os.path.getmtime(p) for p in have): return 'ready', len(have)
    return ('recorded' if full else 'work' if st.get('en_req') else ''), len(have)


MASTER = os.path.join(V, 'stickmen', '_build', 'long_master.py')    # мастер-монтаж: переходы с номером главы, фон в тихих местах, концовка «лайк и подпишись» (2026-11-13)


def master(ld):
    """long_master.py собирает и видео, и <Имя>_en.m4a (заставки и концовка в обеих дорожках — длины совпадают)."""
    r = subprocess.run([sys.executable, MASTER, ld], capture_output=True, text=True, timeout=3 * 3600, cwd=os.path.dirname(MASTER))
    out = os.path.join(ld, re.sub(r'^L\d+_', '', os.path.basename(ld)) + '.mp4')
    if r.returncode or not os.path.exists(out): raise RuntimeError('мастер-монтаж: ' + (r.stderr or r.stdout)[-500:])
    return out


def glue_en(ld):
    """audio_en.wav всех эпизодов подряд → <Имя>_en.m4a (та же громкость, что у склейки); длина должна совпасть с видео, если лонг уже склеен."""
    ens = en_parts(ld)
    if not ens or not all(ens): raise RuntimeError('английская дорожка записана не для всех эпизодов')
    if os.path.exists(MASTER) and glued(ld): master(ld); return en_file(ld)      # с заставками и концовкой дорожку собирает мастер-монтаж (иначе длины разойдутся)
    en = en_file(ld); tmp = os.path.join(ld, '_glue_en.txt')
    open(tmp, 'w').write(''.join("file '%s'\n" % p.replace("'", "'\\''") for p in ens))
    r = subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'concat', '-safe', '0', '-i', tmp, '-af', 'loudnorm=I=-14:TP=-1.5:LRA=11', '-c:a', 'aac', '-b:a', '192k', '-ar', '48000', en], capture_output=True, text=True, timeout=1800)
    os.remove(tmp)
    if r.returncode: raise RuntimeError('ffmpeg en: ' + r.stderr[-400:])
    dur = lambda f: float(subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', f], capture_output=True, text=True).stdout or 0)
    v = glued(ld)
    if v and abs(dur(en) - dur(v)) > 0.5: raise RuntimeError('английская дорожка %.1f с, видео %.1f с — длины должны совпадать' % (dur(en), dur(v)))
    return en


def glue(ld):
    """все эпизоды готовы → один ролик: эпизоды подряд (перекодируем — у эпизодов могут чуть отличаться параметры), описание из плана."""
    eps = episodes(ld); mp4s = [pipeline.final_mp4(d) for _, d in eps]
    if not eps or not all(mp4s): raise RuntimeError('не все эпизоды собраны')
    name = re.sub(r'^L\d+_', '', os.path.basename(ld)); out = os.path.join(ld, name + '.mp4'); tmp = os.path.join(ld, '_glue.txt')
    if os.path.exists(MASTER):
        out = master(ld)
        m = re.search(r'## Название / описание\s*```\s*(.+?)```', plan_text(ld), re.S)
        if m: open(os.path.join(ld, 'описание.txt'), 'w', encoding='utf-8').write(m.group(1).strip() + '\n')
        pipeline.save_status(ld, glued=int(os.path.getmtime(out))); return out
    open(tmp, 'w').write(''.join("file '%s'\n" % p.replace("'", "'\\''") for p in mp4s))
    r = subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'concat', '-safe', '0', '-i', tmp, '-vf', 'scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2,fps=30',
                        '-af', 'loudnorm=I=-14:TP=-1.5:LRA=11', '-c:v', 'libx264', '-preset', 'slow', '-crf', '18', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '192k', '-ar', '48000', '-movflags', '+faststart', out],
                       capture_output=True, text=True, timeout=3 * 3600)
    os.remove(tmp)
    if r.returncode or not os.path.exists(out): raise RuntimeError('ffmpeg: ' + r.stderr[-400:])
    m = re.search(r'## Название / описание\s*```\s*(.+?)```', plan_text(ld), re.S)
    if m: open(os.path.join(ld, 'описание.txt'), 'w', encoding='utf-8').write(m.group(1).strip() + '\n')
    if all(en_parts(ld)): glue_en(ld)                                                   # вторая дорожка: Studio → Языки → Дублировать
    pipeline.save_status(ld, glued=int(os.path.getmtime(out)))
    return out


if __name__ == '__main__':
    a = sys.argv[1:]
    if a[:1] == ['list']:
        for ld in projects(): i = info(ld); print('%s «%s»: план %s, эпизодов %d/%d готово%s' % (i['id'], i['title'], 'одобрен' if i['plan_ok'] else 'ждёт OK', i['done'], i['n'], ', склеен' if i['video'] else ''))
    elif len(a) == 2 and a[0] == 'plan-ok':
        ld = find(a[1])
        if not ld or not plan_text(ld): sys.exit('нет лонга или план.md: ' + a[1])
        pipeline.save_status(ld, plan_ok=True, since=time.time()); print('отмечено: план «%s» одобрен — пиши сценарии эпизодов' % title(ld))
    elif len(a) == 2 and a[0] == 'en':
        ld = find(a[1]) or sys.exit('нет лонга ' + a[1]); print('английская дорожка:', en_state(ld), '→', glue_en(ld))
    elif len(a) == 2 and a[0] == 'glue':
        ld = find(a[1])
        if not ld: sys.exit('нет лонга ' + a[1])
        print(glue(ld))
    else: sys.exit(__doc__)
