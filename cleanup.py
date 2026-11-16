"""Автоочистка кадров рендера выпущенного ролика (владелец: кадры выпущенных роликов удалять можно, финальные mp4 — никогда).
Срабатывает, когда владелец нажал «Выпустил на YouTube» (worker.py). Удаляются ТОЛЬКО папки кадров и запечённая сцена:
  stickmen/_build/<out>, <out>_draft, _bake/<сцена> — на Маке, ПК (D:\\Videos) и ноутбуке (C:\\Videos).
Сценарий, голоса, сцена (.py), черновик, финальное видео, коллаж, обложка остаются. Финального mp4 нет или он пустой — ничего не трогаем.
Вручную: python3 cleanup.py <папка ролика в drafts> [--dry]"""
import json, os, re, shutil, subprocess, sys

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


if __name__ == '__main__':
    a = [x for x in sys.argv[1:] if not x.startswith('--')]
    if not a: sys.exit(__doc__)
    fr, dn = run(os.path.abspath(a[0]), dry='--dry' in sys.argv)
    print('%.1f ГБ: %s' % (fr / 1e9, ', '.join(dn) or 'нечего удалять'))
