"""Автоочистка кадров рендера выпущенного ролика (владелец: кадры выпущенных роликов удалять можно, финальные mp4 — никогда).
Срабатывает, когда владелец нажал «Выпустил на YouTube» (worker.py). Удаляются ТОЛЬКО папки кадров и запечённая сцена:
  stickmen/_build/<out>, <out>_draft, _bake/<сцена> — на Маке, ПК (D:\\Videos) и ноутбуке (C:\\Videos).
Сценарий, голоса, сцена (.py), черновик, финальное видео, коллаж, обложка остаются. Финального mp4 нет или он пустой — ничего не трогаем.
Вручную: python3 cleanup.py <папка ролика в drafts> [--dry]
Все выпущенные разом (кнопка внизу «Роликов»): python3 cleanup.py --all [--dry] [--local]"""
import glob, json, os, re, shutil, subprocess, sys

import pipeline
from pipeline import V

BUILD = os.path.join(V, 'stickmen', '_build')
REMOTE = (('winrender', 'D:\\Videos'), ('laprender', 'C:\\Videos'))


def targets(d):
    """имена папок в _build, которые можно удалить для этого ролика (только frames_* и _bake/<сцена>)."""
    try: rc = json.load(open(os.path.join(d, 'render.json'), encoding='utf-8'))
    except Exception: return []
    out = str(rc.get('out') or ''); stem = os.path.splitext(os.path.basename(str(rc.get('scene') or '')))[0]
    t = []
    if re.fullmatch(r'frames_[\w.-]+', out): t += [out, out + '_draft']
    if re.fullmatch(r'[\w.-]+', stem): t.append(os.path.join('_bake', stem))
    return t


def size(p):
    n = 0
    for dp, _, fn in os.walk(p):
        for f in fn:
            try: n += os.path.getsize(os.path.join(dp, f))
            except OSError: pass
    return n


def run(d, dry=False, remote=True):
    """→ (освобождено байт на Маке, список удалённого). Финала нет — (0, [])."""
    mp4 = pipeline.final_mp4(d)
    if not mp4 or os.path.getsize(mp4) < 1e6: return 0, []
    freed, done = 0, []
    for t in targets(d):
        p = os.path.join(BUILD, t)
        if not os.path.isdir(p) or os.path.islink(p) or os.path.realpath(p).rstrip('/') == os.path.realpath(BUILD).rstrip('/'): continue
        freed += size(p); done.append(t)
        if not dry: shutil.rmtree(p, ignore_errors=True)
    if remote and not dry:
        for host, root in REMOTE:                                       # кадры на ПК и ноутбуке — по возможности (машина выключена — пропустим)
            for t in targets(d):
                wp = root + '\\stickmen\\_build\\' + t.replace('/', '\\')
                try: subprocess.run(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', host, 'if exist "%s" rmdir /s /q "%s"' % (wp, wp)], capture_output=True, timeout=120)
                except Exception: pass
    return freed, done


def published_dirs():
    """папки drafts выпущенных роликов: шорты с отметкой «выпущено» и эпизоды лонгов, которые выпущены целиком."""
    import longs
    out = []
    for d in sorted(glob.glob(os.path.join(pipeline.DRAFTS, '*'))):
        if not os.path.isdir(d) or os.path.basename(d).startswith('_'): continue
        lc = pipeline.long_of(d)
        if lc: ld = longs.find(lc); pub = bool(ld and (pipeline.status(ld) or {}).get('published'))
        else: pub = bool((pipeline.status(d) or {}).get('published'))
        if pub: out.append(d)
    return out


def busy_films():
    """ролики, у которых рендер стоит в очереди или идёт (на Маке и на ноутбуке) — их кадры не трогаем."""
    b = set(); here = os.path.dirname(os.path.abspath(__file__))
    for fn in ('renders.json', 'lapq.json'):
        try: q = json.load(open(os.path.join(here, fn), encoding='utf-8'))
        except Exception: continue
        for j in (q if isinstance(q, list) else q.get('jobs', [])):
            if isinstance(j, dict) and j.get('state') in ('queued', 'running'): b.add(j.get('film'))
    return b


def run_all(dry=False, remote=True):
    """кнопка «Очистить кадры выпущенных роликов» (владелец 2026-11-22): кадры ВСЕХ выпущенных роликов этой машины, финальные видео не трогаем.
    → (байт освобождено здесь, роликов почищено, [ролики без финала — пропущены], [(машина, папок удалено)])."""
    freed, n, skip, want = 0, 0, [], []
    busy = busy_films()
    for d in published_dirs():
        f = os.path.basename(d)
        if f in busy or not targets(d): continue
        mp4 = pipeline.final_mp4(d)
        if not mp4 or os.path.getsize(mp4) < 1e6:                        # финала нет — кадры последнее, из чего ролик можно пересобрать: оставляем
            if any(os.path.isdir(os.path.join(BUILD, t)) for t in targets(d)): skip.append(f)
            continue
        want += targets(d); hit = False
        for t in targets(d):
            p = os.path.join(BUILD, t)
            if not os.path.isdir(p) or os.path.islink(p) or os.path.realpath(p).rstrip('/') == os.path.realpath(BUILD).rstrip('/'): continue
            freed += size(p); hit = True
            if not dry: shutil.rmtree(p, ignore_errors=True)
        n += hit
    rem = []
    if remote and want:
        for host, root in REMOTE:                                       # ПК и ноутбук: их копии кадров роликов Мака (куски, которые они считали в помощь)
            b = root + '\\stickmen\\_build'
            try:
                r = subprocess.run(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', host, 'dir /b /ad "%s" & echo ==== & dir /b /ad "%s\\_bake"' % (b, b)], capture_output=True, timeout=60)
                if r.returncode == 255: continue                              # машина выключена
                top, _, bake = r.stdout.decode('utf-8', 'replace').partition('====')
                have = {x.strip() for x in top.splitlines()} | {os.path.join('_bake', x.strip()) for x in bake.splitlines() if x.strip()}
                todo = [t for t in want if t in have]
                if not dry:
                    for i in range(0, len(todo), 20):
                        cmd = ' & '.join('rmdir /s /q "%s\\%s"' % (b, t.replace('/', '\\')) for t in todo[i:i + 20])
                        subprocess.run(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', host, cmd], capture_output=True, timeout=600)
                rem.append((host, len(todo)))
            except Exception: pass
    return freed, n, skip, rem


if __name__ == '__main__':
    a = [x for x in sys.argv[1:] if not x.startswith('--')]
    if '--all' in sys.argv:
        fr, n, sk, rem = run_all(dry='--dry' in sys.argv, remote='--local' not in sys.argv)
        sys.exit(print('%.1f ГБ, роликов %d; без финала (оставлены): %s; другие машины: %s' % (fr / 1e9, n, ', '.join(sk) or 'нет', rem)))
    if not a: sys.exit(__doc__)
    fr, dn = run(os.path.abspath(a[0]), dry='--dry' in sys.argv)
    print('%.1f ГБ: %s' % (fr / 1e9, ', '.join(dn) or 'нечего удалять'))
