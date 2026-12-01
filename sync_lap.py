"""Вечерний обмен Мак ↔ ноутбук (владелец, 2026-11-15: «пусть вечером мак и ноут обмениваются и обновляют всё что надо»).
Запускает офис на Маке раз в сутки после SYNC_HOUR (worker.night_sync); ноутбук не в сети — пробует снова, пока не получится.
Вручную: python3 ~/projects/office/sync_lap.py            (--dry — только показать, что уйдёт)

Мак → ноутбук (только новое и то, что на Маке новее; свои файлы ноутбука не затираются):
  библиотека _shared (без ai_models и _improve), общие скрипты stickmen/_build/*.py, _docs, CLAUDE.md, сводка ПМ.
Ноутбук → Мак:
  правки владельца по роликам ноутбука (owner_fixes.json → общие уроки и 3D-дизайнеру),
  готовые ролики stickmen/final/<ролик>/ (видео, коллаж, описание) и их строки в final/README.md,
  новые файлы библиотеки (персонажи, комнаты, вещи, которых на Маке ещё нет).
В конце общий final/README.md уходит на ноутбук — у обоих один список выпущенного."""
import base64, json, os, re, subprocess, sys, time

from staff import VIDEOS as V
import pipeline

HERE = os.path.dirname(os.path.abspath(__file__))
SSH = os.environ.get('OFFICE_LAP_SSH', 'laprender'); LV = 'C:/Videos'; LO = 'C:/office'
SKIP = ('/ai_models/', '/_improve/', '/__pycache__/', '.DS_Store', '/._')
FIN = os.path.join(V, 'stickmen', 'final')


def ps(script, timeout=300):
    s = '[Console]::OutputEncoding=[Text.Encoding]::UTF8; $ProgressPreference="SilentlyContinue"; ' + script
    r = subprocess.run(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', SSH, 'powershell -NoProfile -NonInteractive -EncodedCommand '
                        + base64.b64encode(s.encode('utf-16-le')).decode()], capture_output=True, timeout=timeout)
    if r.returncode == 255: raise ConnectionError('ноутбук не в сети')
    return r.stdout.decode('utf-8', 'replace')


def lap_files(roots, pattern='*'):
    """{относительный путь: (размер, время)} на ноутбуке под C:/Videos."""
    q = ' ; '.join("if (Test-Path '%s/%s') { Get-ChildItem '%s/%s' -Recurse -File -Filter '%s' | ForEach-Object { $_.FullName.Substring(%d).Replace('\\','/') + '|' + $_.Length + '|' + "
                   "[int64](($_.LastWriteTimeUtc - [datetime]'1970-01-01').TotalSeconds) } }" % (LV, r, LV, r, pattern, len(LV) + 1) for r in roots)
    out = {}
    for ln in ps(q, 600).splitlines():
        p = ln.strip().rsplit('|', 2)
        if len(p) == 3 and p[1].isdigit(): out[p[0]] = (int(p[1]), int(p[2]))
    return out


def mac_files(roots, top_only=()):
    out = {}
    for r in roots:
        base = os.path.join(V, r)
        if os.path.isfile(base): st = os.stat(base); out[r] = (st.st_size, int(st.st_mtime)); continue
        for dp, dn, fn in os.walk(base):
            if r in top_only: dn[:] = []
            for f in fn:
                p = os.path.join(dp, f); rel = os.path.relpath(p, V).replace(os.sep, '/')
                if any(x in '/' + rel for x in SKIP): continue
                try: st = os.stat(p); out[rel] = (st.st_size, int(st.st_mtime))
                except OSError: pass
    return out


def send(files):
    """файлы Мака → ноутбук, пачками."""
    for i in range(0, len(files), 400):
        lst = os.path.join(HERE, 'logs', 'sync_send.txt'); open(lst, 'w', encoding='utf-8').write('\n'.join(files[i:i + 400]) + '\n')
        r = pipeline.shrun('COPYFILE_DISABLE=1 tar -cf - -C "%s" -T "%s" | ssh -o BatchMode=yes %s "tar -xf - -C %s"' % (V, lst, SSH, LV), shell=True, capture_output=True, timeout=7200)
        if r.returncode: raise RuntimeError('копирование на ноутбук: ' + (r.stderr or b'').decode('utf-8', 'replace')[-200:])


def pull(files, dest=None):
    """файлы ноутбука → Мак, пачками. Имена — списком в файле на ноутбуке (в его кодировке, иначе tar Windows не находит русские имена вроде «описание.txt»);
    кавычки cmd не понимает, а ошибку tar ноутбука раньше не было видно (код возврата брался у tar Мака) — ролики ноутбука молча не копировались (2026-11-27)."""
    batch, n = [], 0
    if dest: os.makedirs(dest, exist_ok=True)
    def go(b):
        ps("New-Item -ItemType Directory -Force '%s/logs' | Out-Null; [IO.File]::WriteAllLines('%s/logs/sync_pull.txt', @(%s), [Text.Encoding]::Default)"
           % (LO, LO, ','.join("'%s'" % x.replace("'", "''") for x in b)))
        r = pipeline.shrun('set -o pipefail; ssh -o BatchMode=yes %s "tar -cf - -C %s -T %s/logs/sync_pull.txt" | tar -xf - -C "%s"' % (SSH, LV, LO, dest or V),
                           shell=True, executable='/bin/bash', capture_output=True, timeout=7200)
        if r.returncode: raise RuntimeError('копирование с ноутбука: ' + (r.stderr or b'').decode('utf-8', 'replace')[-200:])
    for f in files:
        if n + len(f) > 1500: go(batch); batch, n = [], 0                 # команда PowerShell идёт в base64 (UTF-16) — длина строки cmd ограничена
        batch.append(f); n += len(f) + 3
    if batch: go(batch)


def readme_merge():
    """строки готовых роликов ноутбука (final/README.md там) → в README Мака; потом общий README уйдёт на ноутбук."""
    mine = os.path.join(FIN, 'README.md')
    try: theirs = ps("if (Test-Path '%s/stickmen/final/README.md') { Get-Content '%s/stickmen/final/README.md' -Raw -Encoding UTF8 }" % (LV, LV))
    except ConnectionError: raise
    if not theirs.strip() or not os.path.exists(mine): return 0
    src = open(mine, encoding='utf-8').read(); have = set(x.strip() for x in src.splitlines()); add = []
    for ln in theirs.splitlines():
        s = ln.strip()
        if s.startswith('|') and s not in have and not re.match(r'^\|[\s:|-]+\|$', s) and re.search(r'\b\d{2,3}_\w+', s):   # строка таблицы про ролик (ноутбук ведёт и ролики с номерами Мака — 153, 155; раньше брали только с 500, и их строки стирались)
            key = re.search(r'\b(\d{2,3}_\w+)', s).group(1)
            if key not in src: add.append(s)
    if add: open(mine, 'w', encoding='utf-8').write(src.rstrip('\n') + '\n' + '\n'.join(add) + '\n')
    return len(add)


def fixes_merge():
    """правки владельца по роликам ноутбука → в общий список на Маке."""
    raw = ps("if (Test-Path '%s/owner_fixes.json') { Get-Content '%s/owner_fixes.json' -Raw -Encoding UTF8 }" % (LO, LO)).strip()
    if not raw: return 0
    try: theirs = json.loads(raw)
    except Exception: return 0
    p = os.path.join(HERE, 'owner_fixes.json')
    try: mine = json.load(open(p, encoding='utf-8'))
    except Exception: mine = []
    seen = {(x.get('film'), x.get('text')) for x in mine}; new = [x for x in theirs if (x.get('film'), x.get('text')) not in seen]
    if new: json.dump(sorted(mine + new, key=lambda x: x.get('t', 0))[-300:], open(p, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    return len(new)


BOTH = ('_shared/characters/', '_shared/locations/', '_shared/props/', 'third_channel/characters/', 'third_channel/locations/')   # ездят в обе стороны (владелец 2026-11-29); остальное — только Мак → ноутбук
QROOTS = ['_shared/characters', '_shared/locations', '_shared/props', 'third_channel']
MAN = os.path.join(HERE, 'sync_manifest.json'); CONF = '_shared/_sync_conflicts'


def plan(mac, lap, man):
    """что куда: → (на ноутбук, на Мак, конфликты). mac/lap: {путь: (размер, время)}; man: {путь: [время Мака, время ноутбука]} после прошлого обмена.
    Файл из BOTH: изменён с одной стороны — едет на другую; с обеих — конфликт (никого не затираем); пропал с одной стороны после обмена — не воскрешаем.
    Остальное — как раньше: с Мака, если там новее или на ноутбуке нет."""
    out, inn, conf = [], [], []
    for k in sorted(set(mac) | set(lap)):
        m, l, b = mac.get(k), lap.get(k), man.get(k)
        if not k.startswith(BOTH):
            if m and (not l or m[1] > l[1] + 2): out.append(k)
            continue
        if m and not l:
            if not b: out.append(k)
        elif l and not m:
            if not b: inn.append(k)
        elif m[0] != l[0] or abs(m[1] - l[1]) > 2:
            if not b:
                if abs(m[1] - l[1]) > 2: (out if m[1] > l[1] else inn).append(k)
                else: conf.append(k)
            else:
                mc, lc = m[1] > b[0] + 2, l[1] > b[1] + 2
                if mc and lc: conf.append(k)
                elif mc: out.append(k)
                elif lc: inn.append(k)
    return out, inn, conf


def run(dry=False, quick=False):
    """→ список строк «что обновилось» (пусто — всё и так одинаковое). quick — только библиотека (персонажи, локации, вещи) и третий канал."""
    os.makedirs(os.path.join(HERE, 'logs'), exist_ok=True); rep = []
    ps('echo ok', 30)                                                    # не в сети — сразу ConnectionError
    try: man = json.load(open(MAN, encoding='utf-8'))
    except Exception: man = {}
    if quick:
        mac = mac_files(QROOTS); lap = lap_files(QROOTS)
    else:
        roots = ['_shared', 'third_channel', 'stickmen/_build', '_docs', 'CLAUDE.md', '_pm/что_залетает.md']
        mac = {k: v for k, v in mac_files(roots, top_only=('stickmen/_build',)).items() if not k.startswith('stickmen/_build/') or k.endswith('.py')}
        lap = lap_files(['_shared', 'third_channel', '_docs']); lap.update(lap_files(['stickmen/_build'], '*.py')); lap.update(lap_files(['_pm']))
        c = ps("if (Test-Path '%s/CLAUDE.md') { $f = Get-Item '%s/CLAUDE.md'; '' + $f.Length + '|' + [int64](($f.LastWriteTimeUtc - [datetime]'1970-01-01').TotalSeconds) }" % (LV, LV)).strip().split('|')
        if len(c) == 2 and c[0].isdigit(): lap['CLAUDE.md'] = (int(c[0]), int(c[1]))
        lap = {k: v for k, v in lap.items() if not k.startswith('stickmen/_build/') or k.count('/') == 2}
    lap = {k: v for k, v in lap.items() if not any(x in '/' + k for x in SKIP) and not k.startswith(CONF + '/')}
    mac = {k: v for k, v in mac.items() if not k.startswith(CONF + '/')}
    out, inn, conf = plan(mac, lap, man)
    grp = lambda ks: ', '.join(sorted({'/'.join(k.split('/')[1:3]) for k in ks if k.startswith(BOTH)})[:6])
    if out:
        mb = sum(mac[k][0] for k in out) / 1e6
        if not dry: send(out)
        lib = sum(1 for k in out if k.startswith('_shared/')); ch3 = sum(1 for k in out if k.startswith('third_channel/')); bld = sum(1 for k in out if k.startswith('stickmen/_build/'))
        rep.append('на ноутбук: %d файлов, %.0f МБ (библиотека %d, третий канал %d, скрипты сцен %d, документы %d)%s' % (len(out), mb, lib, ch3, bld, len(out) - lib - ch3 - bld, (' — ' + grp(out)) if grp(out) else ''))
    if inn:
        if not dry: pull(inn)
        rep.append('с ноутбука: %d файлов, %.0f МБ — %s' % (len(inn), sum(lap[k][0] for k in inn) / 1e6, grp(inn)))
    if conf:
        day = time.strftime('%Y-%m-%d')
        if not dry: pull(conf, os.path.join(V, CONF, day))
        rep.append('⚠️ изменено и на Маке, и на ноутбуке (%d) — ничего не затёрто, версия ноутбука лежит в %s/%s/: %s. Скажи, какую оставить.'
                   % (len(conf), CONF, day, ', '.join(conf[:8]) + (' …' if len(conf) > 8 else '')))
    if not dry:
        for k in set(mac) | set(lap):
            if not k.startswith(BOTH): continue
            m, l = mac.get(k), lap.get(k)
            if k in out: man[k] = [m[1], m[1]]
            elif k in inn: man[k] = [l[1], l[1]]
            elif m and l: man[k] = [m[1], l[1]] if (k in conf or k not in man or (m[0] == l[0] and abs(m[1] - l[1]) <= 2)) else man[k]
        json.dump(man, open(MAN, 'w', encoding='utf-8'), ensure_ascii=False)
    if quick: return rep
    # ---- ноутбук → Мак: правки владельца, готовые ролики, список выпущенного
    n = 0 if dry else fixes_merge()
    if n: rep.append('с ноутбука: правок владельца %d — в общие уроки' % n)
    lfin = {k: v for k, v in lap_files(['stickmen/final']).items() if not k.endswith('README.md')}
    mfin = mac_files(['stickmen/final'])
    fin = sorted(k for k, (sz, mt) in lfin.items() if k not in mfin or mt > mfin[k][1] + 2)
    if fin:
        if not dry: pull(fin)
        rep.append('с ноутбука: готовые ролики — %s (%d файлов)' % (', '.join(sorted({k.split('/')[2] for k in fin})[:8]), len(fin)))
    if not dry:
        n = readme_merge()
        if n: rep.append('список выпущенного: добавлено строк с ноутбука — %d' % n)
        send(['stickmen/final/README.md'])                                # у обоих один список
    return rep


if __name__ == '__main__':
    try: r = run('--dry' in sys.argv, '--quick' in sys.argv)
    except ConnectionError as e: sys.exit(str(e))
    print('\n'.join(r) if r else 'всё одинаковое — обновлять нечего')
