"""Очередь рендера студии: ролики рендерятся по одному на выбранных машинах (Mac / ПК / ноутбук) — сразу после твоего «Ок».
Рецепт ролика — stickmen/drafts/<ролик>/render.json (пишет Аниматор, когда сцена готова):
  {"scene": "sam.py", "end": 660, "out": "frames_sam", "sub": "", "draft_args": "--res 40 --samples 6", "final_args": "--samples 24",
   "assemble_draft": "python3 sam_assemble.py {frames} sam_mix.wav ../drafts/35_Sam_prigotovlyu/draft.mp4",
   "assemble_final": "python3 sam_assemble.py {frames} sam_mix.wav ../final/35_Sam_prigotovlyu/Sam_prigotovlyu.mp4 --upscale"}
Задание: vqueue.py раздаёт куски кадров свободным машинам (чужой Blender не трогает) → vrender fetch с ПК и ноутбука →
проверка всех кадров (пустые / битые — ещё круг только по ним) → сборка командой из рецепта (в stickmen/_build) → draft.mp4 / финал;
дальше офис сам показывает их владельцу. Нет рецепта или сборка упала — офис пишет Аниматору.
Очередь — renders.json; переживает перезапуск офиса (vqueue живёт сам по себе).
CLI: python3 renders.py add <ролик> draft|final [mac,pc,lap] | list | cancel <id>"""
import glob, json, os, re, signal, subprocess, sys, threading, time

import pipeline
from staff import TEAMS, VIDEOS as V

HERE = os.path.dirname(os.path.abspath(__file__)); Q = os.path.join(HERE, 'renders.json'); LOGS = os.path.join(HERE, 'logs')
B = os.path.join(V, 'stickmen', '_build'); DRAFTS = os.path.join(V, 'stickmen', 'drafts')
T = os.path.join(V, '_shared', '_tools'); VQ = os.path.join(T, 'vqueue.py'); VR = os.path.join(T, 'vrender')
DEVS = {'mac': 'Mac', 'pc': 'ПК', 'lap': 'ноутбук'}; KIND = {'draft': 'черновик', 'final': 'финал'}
ACTIVE = ('running', 'fetching', 'assembling'); TRIES = 3
lock = threading.RLock(); THREADS = {}; PROCS = {}
STEP = set()                                                         # задания, которые сейчас забирают кадры / собирают — офис не перезапускается


def load():
    try: return json.load(open(Q, encoding='utf-8'))
    except Exception: return []


def save(q):
    keep = [j for j in q if j['state'] in ACTIVE + ('queued',)]
    old = [j for j in q if j not in keep][-15:]                         # история — последние 15
    json.dump([j for j in q if j in keep or j in old], open(Q, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)


def update(jid, **kw):
    with lock:
        q = load()
        for j in q:
            if j['id'] == jid: j.update(kw)
        save(q)


def get(jid):
    return next((j for j in load() if j['id'] == jid), None)


LAPD = os.path.join(DRAFTS, '_lap'); LAP_SSH = os.environ.get('OFFICE_LAP_SSH', 'laprender'); LAP_V = 'C:/Videos'   # ролики второго офиса (ноутбук): здесь только копия папки для рендера


def is_lap(film):
    return not os.path.isdir(os.path.join(DRAFTS, film)) and os.path.isdir(os.path.join(LAPD, film))


def fdir(film):
    """папка ролика: свой — drafts/<ролик>, ролик ноутбука — drafts/_lap/<ролик> (Мак его не ведёт, только рендерит)."""
    return os.path.join(LAPD, film) if is_lap(film) else os.path.join(DRAFTS, film)


def _ssh(cmd, timeout=120):
    r = subprocess.run(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15', LAP_SSH, cmd], capture_output=True, timeout=timeout)
    if r.returncode: raise RuntimeError('ноутбук не отвечает (выключен или спит?): ' + (r.stderr or b'').decode('utf-8', 'replace')[-200:])
    return r.stdout.decode('utf-8', 'replace')


def lap_small(dirs):
    """файлы папок из _build ноутбука (пути от _build, через «/») — без тех, что крупнее pipeline.BIG."""
    root = 'C:\\Videos\\stickmen\\_build\\'; fl = []
    ps = "Get-ChildItem -Recurse -File %s | ForEach-Object { '{0}|{1}' -f $_.Length, $_.FullName }" % ','.join(root + d for d in dirs)
    for ln in _ssh('powershell -NoProfile -Command "%s"' % ps).splitlines():
        sz, _, fp = ln.strip().partition('|')
        if not sz.isdigit() or not fp.lower().startswith(root.lower()): continue
        rel = fp[len(root):].replace('\\', '/')
        if int(sz) > pipeline.BIG: print('lap_pull: пропустил %s — %.1f ГБ, похоже на битый файл' % (rel, int(sz) / 1e9), flush=True)
        elif re.fullmatch(r'[\w./-]+', rel): fl.append(rel)
    return fl


def lap_pull(film):
    """перед рендером ролика ноутбука: свежая папка ролика (render.json, голоса) и файлы его сцены из stickmen/_build ноутбука → на Мак.
    Из _build берём только файлы этой сцены (<сцена>.py, <сцена>_*.*) и те, которых на Маке нет; общие библиотеки Мака не перезаписываем."""
    os.makedirs(LAPD, exist_ok=True)
    r = pipeline.shrun('ssh -o BatchMode=yes -o ConnectTimeout=15 %s "tar -cf - -C %s/stickmen/drafts %s" | tar -xf - -C "%s"' % (LAP_SSH, LAP_V, film, LAPD),
                       shell=True, capture_output=True, timeout=900)
    if r.returncode: raise RuntimeError('не забрал папку ролика с ноутбука: ' + (r.stderr or b'').decode('utf-8', 'replace')[-200:])
    rc = recipe(film)
    if not rc: return
    stem = os.path.splitext(os.path.basename(rc['scene']))[0]
    names = [n.strip() for n in _ssh('cmd /c dir /b /a-d C:\\Videos\\stickmen\\_build').splitlines() if n.strip()]
    ok = re.compile(r'^[\w.-]+\.(py|wav|json|png|jpg|txt|npy|mp3|m4a|blend)$')
    want = [n for n in names if ok.match(n) and (n == stem + '.py' or n.startswith(stem + '_') or not os.path.exists(os.path.join(B, n)))]
    for i in range(0, len(want), 60):
        r = pipeline.shrun('ssh -o BatchMode=yes %s "tar -cf - -C %s/stickmen/_build %s" | tar -xf - -C "%s"' % (LAP_SSH, LAP_V, ' '.join(want[i:i + 60]), B),
                           shell=True, capture_output=True, timeout=1800)
        if r.returncode: raise RuntimeError('не забрал файлы сцены с ноутбука: ' + (r.stderr or b'').decode('utf-8', 'replace')[-200:])
    # папки с репликами (voice_<…>) — сборка заново сводит звук, без них на Маке падает (2026-11-17: 504, 505 застряли на «собирает Аниматор»)
    dirs = set()
    for n in want + [stem + '.py']:
        if n.endswith('.py') and os.path.exists(os.path.join(B, n)):
            dirs |= set(re.findall(r"['\"](voice_[\w.-]+)['\"]", open(os.path.join(B, n), encoding='utf-8', errors='replace').read()))
    have = set(n.strip() for n in _ssh('cmd /c dir /b /ad C:\\Videos\\stickmen\\_build').splitlines())
    dirs = sorted(d for d in dirs if d in have)
    if dirs:                                                           # по файлам и без гигантов: в папке голосов может лежать битый wav на десятки ГБ (01.12.2026, №527)
        fl = lap_small(dirs)
        for i in range(0, len(fl), 60):
            r = pipeline.shrun('ssh -o BatchMode=yes %s "tar -cf - -C %s/stickmen/_build %s" | tar -xf - -C "%s"' % (LAP_SSH, LAP_V, ' '.join(fl[i:i + 60]), B), capture_output=True, timeout=900)
            if r.returncode: raise RuntimeError('не забрал папку голосов с ноутбука: ' + (r.stderr or b'').decode('utf-8', 'replace')[-200:])
    if dirs:                                                           # сцены ноутбука читают реплики при сборке (…_timing.py) — на ПК папку голосов кладём сами: общая синхронизация wav не возит (508 падал на ПК)
        try: pipeline.shrun('COPYFILE_DISABLE=1 tar -cf - -C "%s" %s | ssh -o BatchMode=yes -o ConnectTimeout=10 winrender "tar -xf - -C D:/Videos/stickmen/_build"' % (B, ' '.join(dirs)), shell=True, capture_output=True, timeout=900)
        except Exception as e: print('lap_pull: голоса на ПК не ушли —', e, flush=True)
    # текстуры ролика (stickmen/_build/tex/<сцена>_*.png и те, что названы в его скриптах) — без них сцена на Маке и ПК падает (507: sg507_can_label.png)
    try: tex = [n.strip() for n in _ssh('cmd /c dir /b /a-d C:\\Videos\\stickmen\\_build\\tex').splitlines() if n.strip()]
    except Exception: tex = []
    named = set()
    for n in want + [stem + '.py']:
        if n.endswith('.py') and os.path.exists(os.path.join(B, n)):
            named |= set(re.findall(r"['\"/]([\w.-]+\.(?:png|jpg|jpeg))['\"]", open(os.path.join(B, n), encoding='utf-8', errors='replace').read()))
    okn = re.compile(r'^[\w.-]+$')
    tw = [n for n in tex if okn.match(n) and (n.startswith(stem + '_') or n in named) and not os.path.exists(os.path.join(B, 'tex', n))]
    for i in range(0, len(tw), 60):
        r = pipeline.shrun('ssh -o BatchMode=yes %s "tar -cf - -C %s/stickmen/_build/tex %s" | tar -xf - -C "%s"' % (LAP_SSH, LAP_V, ' '.join(tw[i:i + 60]), os.path.join(B, 'tex')),
                           shell=True, capture_output=True, timeout=1800)
        if r.returncode: raise RuntimeError('не забрал текстуры с ноутбука: ' + (r.stderr or b'').decode('utf-8', 'replace')[-200:])


def lap_push(film, kind, res):
    """готовое видео ролика ноутбука → обратно на ноутбук (черновик — в папку ролика, финал — папкой в stickmen/final); на Маке финал тоже остаётся."""
    if kind == 'draft':
        r = subprocess.run(['scp', '-q', '-o', 'BatchMode=yes', res, '%s:%s/stickmen/drafts/%s/draft.mp4' % (LAP_SSH, LAP_V, film)], capture_output=True, timeout=1800)
    else:
        fin = os.path.dirname(res); _ssh('cmd /c if not exist C:\\Videos\\stickmen\\final mkdir C:\\Videos\\stickmen\\final')
        r = pipeline.shrun('COPYFILE_DISABLE=1 tar -cf - -C "%s" "%s" | ssh -o BatchMode=yes %s "tar -xf - -C %s/stickmen/final"' % (os.path.dirname(fin), os.path.basename(fin), LAP_SSH, LAP_V),
                           shell=True, capture_output=True, timeout=1800)
    if r.returncode: raise RuntimeError('видео готово (%s), но на ноутбук не ушло: %s' % (os.path.relpath(res, V), (r.stderr or b'').decode('utf-8', 'replace')[-200:]))


def recipe(film):
    try: return json.load(open(os.path.join(fdir(film), 'render.json'), encoding='utf-8'))
    except Exception: return None


LAP_OFF = os.path.join(HERE, 'lap_off.flag')   # владелец занял ноутбук (2026-11-30): пока файл лежит, ноутбуку рендер не раздаём; вернуть — удалить файл


DEV_OFF = os.path.join(HERE, 'render_off.json')   # {"mac": время, "lap": время} — машина не рендерит до этого часа (владелец 2026-12-10: «на ноутбуке и на маке отключи до 20:00»); прошло — работает снова сама


def dev_off(d):
    """до какого часа машина выключена из рендера (unix-время); работает — 0."""
    try:
        t = json.load(open(DEV_OFF)).get(d, 0)                     # число — «до часа»; [с, до] — окно (владелец 11.12: Мак с 16:30 до 19:00)
        if isinstance(t, list): return t[1] if t[0] <= time.time() < t[1] else 0
        return t if t > time.time() else 0
    except Exception: return 0


def nolap(devs):
    if devs and os.path.exists(LAP_OFF): devs = [d for d in devs if d != 'lap'] or ['mac', 'pc']
    if devs and any(dev_off(d) for d in devs): devs = [d for d in devs if not dev_off(d)] or ['pc']
    return devs


def parse_devs(s):
    """'mac,pc,lap' / 'Mac + ПК + ноутбук' / 'Только ПК' → ['mac', 'pc', 'lap']."""
    s = (s or '').lower(); d = [k for k, keys in (('mac', ('mac',)), ('pc', ('pc', 'пк')), ('lap', ('lap', 'ноут'))) if any(x in s for x in keys)]
    return d or ['mac', 'pc', 'lap']


def devs_text(devs):
    t = ' + '.join(DEVS[d] for d in devs if d in DEVS); return t[:1].upper() + t[1:]


def out_dir(rc, kind):
    return rc['out'] + ('_draft' if kind == 'draft' else '')           # черновик — своя папка (другое разрешение)


def add(film, kind, devs=None, **extra):
    """поставить ролик в очередь (тот же ролик и вид уже стоит — только обновить машины). → (задание, место в очереди)."""
    with lock:
        q = load()
        j = next((x for x in q if x['film'] == film and x['kind'] == kind and x['state'] in ACTIVE + ('queued',)), None)
        if j:
            if devs and j['state'] == 'queued': j['devs'] = nolap(devs)
            if j['state'] == 'queued': j.update(extra)
        else:
            jid = 'r%d' % (time.time() * 1000)
            while any(x['id'] == jid for x in q): jid += 'x'                # два нажатия в одну миллисекунду
            j = {'id': jid, 'film': film, 'kind': kind, 'devs': nolap(devs or ['mac', 'pc', 'lap']), 'state': 'queued', 't_add': time.time(), **extra}
            q.append(j)
        save(q)
        line = [x['id'] for x in q if x['state'] in ACTIVE] + [x['id'] for x in q if x['state'] == 'queued']
        return j, line.index(j['id']) + 1


def ctl_of(j):
    return os.path.join(LOGS, j['id'] + '.devs.json')                # vqueue читает его на ходу: какие машины сейчас работают


def set_devs(jid, devs):
    """машины ролика — до старта и прямо во время рендера (выключил ноутбук — его кусок вернётся в очередь, доделают другие)."""
    devs = nolap([d for d in ('mac', 'pc', 'lap') if d in devs])
    j = get(jid)
    if not j or j['state'] not in ACTIVE + ('queued',) or not devs: return None
    update(jid, devs=devs); os.makedirs(LOGS, exist_ok=True)
    json.dump({'devs': devs}, open(ctl_of(j), 'w'))
    return get(jid)


def cancel(jid):
    """убрать из очереди; идёт — остановить (vqueue и Blender этого ролика на всех машинах)."""
    with lock:
        j = get(jid)
        if not j or j['state'] not in ACTIVE + ('queued',): return None
        update(jid, state='cancelled', t_end=time.time())
    if j['state'] == 'running': kill(j)
    return j


def kill(j):
    """остановить vqueue и Blender этого ролика на всех машинах."""
    try: os.killpg(j['pid'], signal.SIGTERM)
    except Exception: pass
    rc = recipe(j['film']) or {}; out = out_dir(rc, j['kind']) if rc else ''
    if out:
        subprocess.run(['pkill', '-f', '[-]-out %s ' % out], capture_output=True)   # только Blender этого ролика (не все, как vrender stop mac)
        for host in ('winrender', 'laprender'):
            subprocess.run([os.path.join(T, 'winps'), 'Get-CimInstance Win32_Process | Where-Object { $_.Name -eq "blender.exe" -and $_.CommandLine -like "*%s *" } '
                            '| ForEach-Object { Stop-Process -Id $_.ProcessId -Force }' % out], env=dict(os.environ, WINHOST=host), capture_output=True, timeout=60)


MARK = '=== vqueue start'


def crashed(j):
    """все машины, что брали куски, бросили их после 3 падений и ни один кусок не готов → сцена падает (было: «Собрание» 1 ч 46 мин на 0 кадров,
    Мак ждал свободы, а очередь рендера стояла). Возвращает (машины, хвост лога с ошибкой) или None."""
    try: txt = open(log_of(j), encoding='utf-8', errors='replace').read()
    except OSError: return None
    txt = txt[txt.rfind(MARK) + 1:] if MARK in txt else txt
    if 'finished' in txt: return None
    started = set(re.findall(r'(\w+) start \d', txt))
    stopped = set(re.findall(r'(\w+) FAILED .*(?:worker stops|mac stops)', txt))
    if not started or not started <= stopped: return None
    rc = recipe(j['film']) or {}; out = out_dir(rc, j['kind']); tail = ''
    for tag in sorted(started):
        try:
            if tag == 'mac': tail = open(os.path.join(B, out + '.log'), encoding='utf-8', errors='replace').read()[-4000:]
            else:
                sys.path.insert(0, os.path.join(V, '_shared', '_tools')); import vstill
                host, root = ('laprender', 'C:\\Videos') if tag == 'lap' else ('winrender', 'D:\\Videos')
                tail = vstill.ps(host, "Get-Content '%s\\stickmen\\_build\\%s_%s.log' -Tail 30" % (root, out, tag), 60)[-4000:]
        except Exception: continue
        if 'Error' in tail or 'Traceback' in tail: break
    i = tail.rfind('Traceback'); tail = tail[i:] if i >= 0 else tail
    return ', '.join(sorted(started)), tail.strip()[-900:]


def alive(pid):
    if not pid: return False
    if pid in PROCS: return PROCS[pid].poll() is None                   # свой ребёнок (иначе зомби «живой»)
    try: os.kill(pid, 0)
    except OSError: return False
    return 'vqueue' in subprocess.run(['ps', '-p', str(pid), '-o', 'command='], capture_output=True, text=True).stdout


def log_of(j): return os.path.join(LOGS, 'render-%s.log' % j['id'])


def done_frames(j):
    """сколько кадров готово — по логу vqueue («… finished a b»)."""
    try: txt = open(log_of(j), encoding='utf-8', errors='replace').read()
    except OSError: return 0
    got = set()
    try: end = int((recipe(j['film']) or {}).get('end') or 0) or 10 ** 5
    except (TypeError, ValueError): end = 10 ** 5
    for a, b in re.findall(r'finished (\d+) (\d+)\b', txt):
        a, b = int(a), int(b)
        if 1 <= a <= b <= end and b - a < 2000: got.update(range(a, b + 1))   # склеенная строка лога «finished 1171 12001231» давала 12 млн «кадров» (04.12.2026, «Списыватель»: 12001231/1904)
    return min(len(got) + in_progress(j, txt, got), end)


LIVE = {}                                                               # задание → (время, кадров в недоделанных кусках)


def in_progress(j, txt, got):
    """кадры недоделанных кусков: на Маке — по файлам, на ПК / ноутбуке — раз в 2 мин спросить (иначе до конца куска счётчик стоит на 0)."""
    t, n, g = LIVE.get(j['id'], (0, 0, 0))
    if time.time() - t < 120 and g == len(got): return n                # кусок досчитан — старое число уже нельзя прибавлять (было 780/750)
    rc = recipe(j['film']) or {}; out = out_dir(rc, j['kind']); sub = rc.get('sub') or ''
    runs = {}
    for tag, a, b in re.findall(r'(\w+) start (\d+) (\d+)', txt):
        a, b = int(a), int(b)
        if a not in got: runs[(a, b)] = tag
    n = 0
    try:
        sys.path.insert(0, os.path.join(V, '_shared', '_tools')); import vstill
        for (a, b), tag in runs.items():
            if tag == 'mac':
                n += sum(1 for f in range(a, b + 1) if os.path.exists(os.path.join(B, out, sub, '%04d.png' % f)))
                continue
            host, root = ('laprender', 'C:\\Videos') if tag == 'lap' else ('winrender', 'D:\\Videos')
            c = vstill.ps(host, "(Get-ChildItem '%s\\stickmen\\_build\\%s' -Filter *.png -ErrorAction SilentlyContinue | Where-Object { [int]$_.BaseName -ge %d -and [int]$_.BaseName -le %d } | Measure-Object).Count"
                          % (root, out + ('\\' + sub if sub else ''), a, b), 30)
            n += int(c) if c.isdigit() else 0
    except Exception: pass
    LIVE[j['id']] = (time.time(), n, len(got)); return n


def pull(dev, out, frames):
    """с ПК / ноутбука — только эти кадры (а не всю папку: Wi‑Fi ноутбука медленный)."""
    host, root = ('laprender', 'C:') if dev == 'lap' else ('winrender', 'D:')
    sys.path.insert(0, os.path.join(V, '_shared', '_tools')); import vstill
    try: there = set(vstill.ps(host, "Get-ChildItem '%s\\Videos\\stickmen\\_build\\%s' -Filter *.png -Name -ErrorAction SilentlyContinue" % (root, out), 120).split())
    except Exception: return
    want = [n for n in ('%04d.png' % f for f in frames) if n in there]
    for i in range(0, len(want), 80):
        subprocess.run('ssh -o BatchMode=yes %s "tar cf - -C %s/Videos/stickmen/_build/%s %s" | tar xf - --keep-newer-files -C "%s"' % (host, root, out, ' '.join(want[i:i + 80]), os.path.join(B, out)),
                       shell=True, capture_output=True, timeout=1800)


def stale(rc, out):
    """кадры старше сцены (её .py и своих модулей) — отрисованы до правки; рендер считал их «готовыми» и черновик собирался из них
    (владелец 20.11, 142: «куртка наполовину», хотя сцену исправили). render.json "same": "1-480" — кадры, которые правка не задела. 2026-11-22, _improve/2026-11-21_fresh_draft."""
    try:
        sys.path.insert(0, os.path.join(V, '_shared', '_tools')); import fresh
        return fresh.stale_frames(rc['scene'], os.path.join(B, out, rc.get('sub', '')), rc['end'], rc.get('same'), B)
    except Exception as e: print(time.strftime('%H:%M:%S'), 'stale:', out, e, flush=True); return []


def missing(rc, out):
    """кадры, которых нет, они битые (пустой / недописанный PNG) или старше сцены."""
    old = set(stale(rc, out)); bad = []
    for f in range(1, int(rc['end']) + 1):
        p = os.path.join(B, out, rc.get('sub', ''), '%04d.png' % f)
        try:
            ok = os.path.getsize(p) > 100
            if ok:
                with open(p, 'rb') as fh: fh.seek(-12, 2); ok = b'IEND' in fh.read()
        except OSError: ok = False
        if not ok or f in old: bad.append(f)
    return bad


def drop_stale_comp(rc, out, cmd=''):
    """кэш сборки <кадры>/_comp/NNNNN.png (кадр с надписями): *_assemble.py берёт его, если файл просто есть, и не видит, что сам кадр потом перерендерили —
    видео собиралось из СТАРЫХ кадров (владелец 20.11 о черновиках: «куртка наполовину», хотя сцена исправлена; 21.11 финал L04·1 — рывок двери остался после перерендера).
    Перед сборкой убираем из кэша всё, что старше самого свежего кадра рендера или самого скрипта сборки; сборка сделает эти кадры заново."""
    try:
        fd = os.path.join(B, out, rc.get('sub', '')); cd = os.path.join(fd, '_comp')
        raws = glob.glob(os.path.join(fd, '[0-9][0-9][0-9][0-9].png'))
        if not os.path.isdir(cd) or not raws: return 0
        newest = max(os.path.getmtime(p) for p in raws)
        for s in re.findall(r'[\w.-]+_assemble\.py', cmd or ''):
            if os.path.exists(os.path.join(B, s)): newest = max(newest, os.path.getmtime(os.path.join(B, s)))
        n = 0
        for p in glob.glob(os.path.join(cd, '[0-9]*.png')):
            if os.path.getmtime(p) < newest: os.remove(p); n += 1
        if n: print(time.strftime('%H:%M:%S'), 'сборка %s: из кэша _comp убрано устаревших кадров: %d' % (out, n), flush=True)
        return n
    except Exception as e: print(time.strftime('%H:%M:%S'), 'drop_stale_comp:', out, e, flush=True); return 0


def clear_broken(rc, out, bad, devs=()):
    """битые кадры (файл есть, но PNG недописан) убрать в _build/_broken_frames/<out>/: vqueue считает кадр готовым по одному наличию файла и не перерисовывает его —
    финал L04·1 дважды (19 и 21.11) падал «после 3 кругов нет 5 кадров (1328-1332)», хотя докат «рендерил» их за 5 секунд."""
    n = 0
    for f in bad:
        p = os.path.join(B, out, rc.get('sub', ''), '%04d.png' % f)
        if not os.path.exists(p): continue
        try:
            dst = os.path.join(B, '_broken_frames', out, rc.get('sub', '')); os.makedirs(dst, exist_ok=True)
            os.replace(p, os.path.join(dst, '%04d_%d.png' % (f, time.time()))); n += 1
        except OSError as e: print(time.strftime('%H:%M:%S'), 'clear_broken:', p, e, flush=True)
    if rc.get('sub'): return n
    for dev in devs:                                                    # тот же битый файл лежит на машине, которая его рендерила (L04·1: ноутбук) — там его тоже убрать, иначе она его «уже сделала»
        if dev not in ('pc', 'lap'): continue
        host, root = ('laprender', 'C:') if dev == 'lap' else ('winrender', 'D:')
        try:
            sys.path.insert(0, os.path.join(V, '_shared', '_tools')); import vstill
            src = '%s\\Videos\\stickmen\\_build\\%s' % (root, out); dst = '%s\\Videos\\stickmen\\_build\\_broken_frames\\%s' % (root, out)
            for i in range(0, min(len(bad), 600), 150):
                names = ','.join("'%04d.png'" % f for f in bad[i:i + 150])
                vstill.ps(host, "New-Item -ItemType Directory -Force '%s' | Out-Null; foreach ($n in %s) { $p = Join-Path '%s' $n; if (Test-Path $p) { Move-Item -Force $p (Join-Path '%s' $n) } }" % (dst, names, src, dst), 120)
        except Exception as e: print(time.strftime('%H:%M:%S'), 'clear_broken', dev, e, flush=True)
    return n


def ranges(frames):
    out = []
    for f in frames:
        if out and out[-1][1] == f - 1: out[-1][1] = f
        else: out.append([f, f])
    return ','.join('%d-%d' % (a, b) for a, b in out)


def start_vqueue(j, rc, only=None):
    out = out_dir(rc, j['kind']); os.makedirs(LOGS, exist_ok=True)
    if nolap(j['devs']) != j['devs']: j['devs'] = nolap(j['devs']); update(j['id'], devs=j['devs'])
    json.dump({'devs': j['devs']}, open(ctl_of(j), 'w'))
    env = dict(os.environ, VDEV=','.join(j['devs']), VCTL=ctl_of(j), VARGS=rc.get(j['kind'] + '_args') or ('--res 40 --samples 6' if j['kind'] == 'draft' else '--samples 24'),
               VSUB=rc.get('sub', ''), VWAIT='')                     # VWAIT='' — машина подключается, только когда на ней нет НИКАКОГО Blender
    if only: env['VRANGES'] = only
    if rc.get('same'): env['VSAME'] = str(rc['same'])                      # кадры, которые правка сцены не задела, — не пересчитывать (fresh.py)
    if rc.get('bake', True): env['VBAKE'] = '1'                              # render.json "bake": true — сцена собирается один раз (vqueue VBAKE, _docs/06); не вышло — очередь сама идёт старым путём
    with open(log_of(j), 'a') as fh: fh.write('%s %s\n' % (MARK, time.strftime('%H:%M:%S')))
    pr = subprocess.Popen([sys.executable, '-u', VQ, rc['scene'], out, str(rc['end']), str(rc.get('chunk', 120))], cwd=B, env=env,
                          stdin=subprocess.DEVNULL, stdout=open(log_of(j), 'a'), stderr=subprocess.STDOUT, start_new_session=True)
    PROCS[pr.pid] = pr
    return pr.pid


def anim_of(film):
    if is_lap(film):
        d = pipeline.status(fdir(film)).get('desk'); return d if str(d).startswith('lap_anim') else 'lap_anim'                                  # ролик ноутбука — его Аниматор (сообщение уйдёт туда через облако)
    st = pipeline.status(os.path.join(DRAFTS, film)); return st.get('desk') if st.get('desk') in TEAMS['animator'] else TEAMS['animator'][0]


def run(jid, ctx):
    """одно задание целиком: рендер → забрать кадры → проверить → собрать. Продолжает с того шага, на котором остановилось."""
    j = get(jid); film = j['film']; rc = recipe(film); title = pipeline.title_of(fdir(film)); kind = KIND[j['kind']]; lapf = is_lap(film)
    if rc and j.get('same'): rc = dict(rc, same=j['same'])              # «пересчитать исправленную часть черновика»: остальные кадры не трогаем (pipeline.same_of)
    anim = anim_of(film); out = out_dir(rc, j['kind'])
    try:
        while True:
            j = get(jid)
            if not j or j['state'] in ('cancelled', 'queued'): return      # queued — лонг уступил шорту (tick), продолжит с готовых кадров
            if j['state'] == 'running':
                if not alive(j.get('pid')):
                    if not j.get('pid') or j.get('relaunch'):
                        pid = start_vqueue(j, rc, j.get('only')); update(jid, pid=pid, relaunch=False, t_start=j.get('t_start') or time.time())
                        if not j.get('t_start'): ctx['event'](f'Рендер: {kind} «{title}» начат — {devs_text(j["devs"])}', 'start', desk='editor')
                        continue
                    update(jid, state='fetching'); continue                 # vqueue закончил (или умер) — забираем кадры и смотрим, чего нет
                cr = crashed(j)
                if cr:
                    kill(j); scene = os.path.join(B, rc['scene'])
                    if not j.get('crash_retry') and os.path.getmtime(scene) > j.get('t_start', 0):     # сцену уже поправили после запуска — ещё раз, с новой
                        update(jid, crash_retry=True, relaunch=True)
                        ctx['event'](f'Рендер: {kind} «{title}» — сцена падала ({cr[0]}), её уже поправили, перезапуск', 'info', desk='editor')
                        time.sleep(5); continue
                    update(jid, state='failed', t_end=time.time(), note='сцена падает: ' + cr[1][-200:])
                    ctx['dispatch']({'id': 'cr%d' % (time.time() * 1000), 'desk': anim, 'film': film, 'text':
                        f'Рендер ({kind}) «{title}» остановлен: сцена stickmen/_build/{rc["scene"]} падает в Blender на всех машинах ({cr[0]}), кадров 0.\n'
                        f'Хвост лога:\n```\n{cr[1]}\n```\nПоправь сцену, проверь её на паре кадров (vstill) и поставь {kind} в очередь заново.'})
                    ctx['event'](f'Рендер: {kind} «{title}» — сцена падает, вернул {ctx["name"](anim)}', 'info', desk='editor')
                    return
                update(jid, done=done_frames(j)); time.sleep(20); continue
            if j['state'] == 'fetching':
                STEP.add(jid)
                for d, vh in (('pc', 'win'), ('lap', 'lap')):
                    bad = missing(rc, out)
                    if d in j['devs'] and bad:                              # vqueue уже забирает куски по ходу — здесь только недостающие
                        if rc.get('sub'): subprocess.run([VR, 'fetch', out], env=dict(os.environ, VHOST=vh), capture_output=True, timeout=1800)
                        else: pull(d, out, bad)
                for p in glob.glob(os.path.join(B, out, '**', '._*'), recursive=True): os.remove(p)   # AppleDouble из архивов
                bad = missing(rc, out); STEP.discard(jid)
                if bad:
                    tries = j.get('tries', 0) + 1
                    if tries >= TRIES:
                        old = stale(rc, out)
                        if old:                                             # черновик из старых кадров не собираем — Аниматору строка, что не так
                            sys.path.insert(0, os.path.join(V, '_shared', '_tools')); import fresh
                            ctx['dispatch']({'id': 'st%d' % (time.time() * 1000), 'desk': anim, 'film': film, 'text':
                                f'Рендер ({kind}) «{title}» не собран: КАДРЫ СТАРШЕ СЦЕНЫ: {fresh.ranges(old)[:200]} (stickmen/_build/{out}). '
                                f'Их перерендер {tries} раза не дал свежих кадров — скорее всего, сцену правят прямо во время рендера. '
                                f'Закончи правки stickmen/_build/{rc["scene"]} и поставь {kind} в очередь заново; если правка точно не задела часть кадров — '
                                f'запиши их в render.json: "same": "1-480".'})
                        raise RuntimeError('после %d кругов нет %d кадров (%s)%s' % (tries, len(bad), ranges(bad)[:80], ', из них старше сцены %d' % len(old) if old else ''))
                    clear_broken(rc, out, bad, j.get('devs') or ())                              # иначе рендер пропустит их как «уже есть»
                    update(jid, state='running', tries=tries, relaunch=True, only=ranges(bad), done=int(rc['end']) - len(bad)); continue
                update(jid, state='assembling', done=int(rc['end'])); continue
            if j['state'] == 'assembling':
                STEP.add(jid); cmd = rc.get('assemble_' + j['kind']); t0 = time.time(); err = ''
                if cmd:
                    if lapf: cmd = cmd.replace('../drafts/%s/' % film, '../drafts/_lap/%s/' % film).replace('py -3.12 ', 'python3 ')   # ролик ноутбука: его папка на Маке — в drafts/_lap
                    drop_stale_comp(rc, out, cmd)                           # иначе сборка возьмёт из кэша кадры до перерендера
                    r = subprocess.run(cmd.replace('{frames}', out), shell=True, cwd=B, capture_output=True, text=True, timeout=3600)
                    err = '' if r.returncode == 0 else (r.stderr or r.stdout)[-600:]
                STEP.discard(jid)
                d = fdir(film)
                res = os.path.join(d, 'draft.mp4') if j['kind'] == 'draft' else pipeline.final_mp4(d)
                if cmd and not err and res and os.path.exists(res) and os.path.getmtime(res) >= t0 - 5:
                    if lapf: lap_push(film, j['kind'], res)                 # видео — обратно на ноутбук: там его увидит офис ноутбука и покажет дальше
                    update(jid, state='done', t_end=time.time(), result=os.path.relpath(res, V))
                    ctx['event'](f'Рендер: {kind} «{title}» готов и собран', 'done', desk='editor')
                    return
                why = ('сборка командой из render.json не прошла:\n' + err) if cmd and err else ('после сборки нет видео' if cmd else 'в render.json нет команды сборки')
                ctx['dispatch']({'id': 'as%d' % (time.time() * 1000), 'desk': anim, 'film': film,
                                 'text': f'Кадры ({kind}) «{title}» отрендерены и проверены: stickmen/_build/{out} ({rc["end"]} шт.). Но {why}\n'
                                         f'Собери {"stickmen/drafts/" + film + "/draft.mp4" if j["kind"] == "draft" else "финал в stickmen/final/"} по процессу '
                                         f'и поправь команду сборки в stickmen/drafts/{film}/render.json, чтобы дальше офис собирал сам.'
                                         + (' ВНИМАНИЕ: это ролик ноутбука — кадры лежат на Маке (stickmen/_build/' + out + '), собирает их Мак. Сам из неполных кадров не собирай: '
                                            'исправь причину в своих файлах на ноутбуке (скрипт сборки, сведение, папка голосов voice_…) и закончи ответ словами «повтори сборку» — '
                                            'владелец или офис поставит рендер ещё раз, готовые кадры заново не считаются.' if lapf else '')})
                update(jid, state='done', t_end=time.time(), note='собирает ' + ctx['name'](anim))
                return
            return
    except Exception as e:
        STEP.discard(jid); update(jid, state='failed', t_end=time.time(), note=str(e)[:300])
        ctx['post']({'desk': 'editor', 'role': 'bot', 'film': film, 'text': f'⚠️ Рендер ({kind}) «{title}» не получился: {e}'})
        ctx['notify'](f'⚠️ Рендер ({kind}) «{title}» не получился: {e}')
        ctx['event'](f'Рендер: {kind} «{title}» — ошибка', 'info', desk='editor')


def rendered(j):
    """vqueue досчитал все куски и только докачивает кадры на Мак — машины свободны для следующего ролика."""
    try: txt = open(log_of(j), encoding='utf-8', errors='replace').read()
    except OSError: return False
    i = txt.rfind('ALL CHUNKS DONE')                                    # после повторного запуска (докрутка недостающих) старая строка не считается
    if i >= 0 and not re.search(r' start \d|synced', txt[i:]): return True
    k = txt.rfind(MARK); tail = txt[k:] if k >= 0 else txt               # раздавать больше нечего: какой-то машине уже не досталось куска,
    m = list(re.finditer(r'^\S+ \w+ (?:done|not needed|offline, not needed)$', tail, re.M))   # а остальные досчитывают свои — свободные машины берут
    return bool(m) and not re.search(r'back in the queue', tail[m[-1].end():])   # следующий ролик (владелец 2026-11-14: «че они просто так сидят»)


def tick(ctx):
    """раз в ~15 с из worker.loop: идёт задание — следим (после перезапуска офиса — подхватываем); нет — запускаем следующее."""
    with lock:
        q = load()
        act = [j for j in q if j['state'] in ACTIVE]
        for j in act:
            if not (THREADS.get(j['id']) and THREADS[j['id']].is_alive()):
                THREADS[j['id']] = threading.Thread(target=run, args=(j['id'], ctx), daemon=True); THREADS[j['id']].start()
        if any(j['state'] == 'queued' and not pipeline.long_of(j['film']) and recipe(j['film']) for j in q):   # шорт ждёт, а считается лонг →
            for j in act:                                               # лонг встаёт на паузу и продолжит после шортов (владелец, 2026-11-28: «почему всё ещё первым идут лонги»)
                if j['state'] == 'running' and pipeline.long_of(j['film']) and not rendered(j):
                    old = dict(j); j.update(state='queued', pid=None, relaunch=False, yield_lap=0, note='пауза: сначала шорты'); save(q)
                    threading.Thread(target=kill, args=(old,), daemon=True).start()   # vqueue и Blender лонга на всех машинах; готовые кадры остаются
                    ctx['event'](f'Рендер: лонг «{pipeline.title_of(fdir(j["film"]))}» на паузе — сначала шорты', 'info', desk='editor')
            act = [j for j in q if j['state'] in ACTIVE]
        if any(j['state'] == 'running' and not rendered(j) for j in act): return            # рендерит по одному ролику; как только кусков на раздачу не осталось (одна машина досчитывает, кадры докачиваются, сборка) — свободные машины берут следующийт следующий
        for j in sorted(q, key=lambda x: bool(pipeline.long_of(x['film']))):   # эпизоды лонгов — после шортов (лонг — бонус)
            if j['state'] != 'queued': continue
            if not recipe(j['film']):                                   # нет рецепта — просим Аниматора, следующий ролик идёт
                if not j.get('asked'):
                    j['asked'] = time.time(); save(q); a = anim_of(j['film'])
                    ctx['dispatch']({'id': 'rc%d' % (time.time() * 1000), 'desk': a, 'film': j['film'], 'text':
                        f'Ролик stickmen/drafts/{j["film"]} стоит в очереди рендера офиса ({KIND[j["kind"]]}), но нет рецепта. Запиши stickmen/drafts/{j["film"]}/render.json '
                        '(формат — в твоих правилах: scene, end, out, sub, draft_args, final_args, assemble_draft, assemble_final) — очередь начнёт сама. Сам рендер не запускай.'})
                continue
            j['state'] = 'running'; j['pid'] = None; save(q)
            THREADS[j['id']] = threading.Thread(target=run, args=(j['id'], ctx), daemon=True); THREADS[j['id']].start()
            return


def view():
    """для сайта: что рендерится, что в очереди, что недавно закончилось."""
    q = load(); out = []; n = 0
    for j in sorted(q, key=lambda x: (x['state'] not in ACTIVE, x['state'] != 'queued', x['state'] == 'queued' and bool(pipeline.long_of(x['film'])), x.get('t_add', 0))):   # в очереди лонги — после шортов, как и считаются
        if j['state'] not in ACTIVE + ('queued',) and time.time() - j.get('t_end', 0) > 86400: continue
        rc = recipe(j['film']) or {}
        if j['state'] in ACTIVE + ('queued',): n += 1
        out.append({'id': j['id'], 'film': j['film'], 'title': pipeline.title_of(fdir(j['film'])), 'node': 'lap' if is_lap(j['film']) else 'mac', 'kind': j['kind'], 'devs': j['devs'],
                    'state': j['state'], 'pos': n if j['state'] in ACTIVE + ('queued',) else 0, 'done': j.get('done', 0), 'end': rc.get('end', 0),
                    'recipe': bool(rc), 't_add': j.get('t_add'), 't_start': j.get('t_start'), 't_end': j.get('t_end'), 'note': j.get('note', ''), 'tries': j.get('tries', 0)})
    return out


if __name__ == '__main__':
    a = sys.argv[1:]
    if len(a) >= 3 and a[0] == 'add' and a[2] in KIND:
        f = os.path.basename(a[1].rstrip('/'))
        if not os.path.isdir(fdir(f)): sys.exit('нет такого ролика: ' + f)
        j, n = add(f, a[2], parse_devs(a[3]) if len(a) > 3 else None)
        print(f'в очереди рендера: {KIND[a[2]]} «{f}» — №{n}, {devs_text(j["devs"])}' + ('' if recipe(f) else '. Нет render.json — запиши, иначе очередь его пропустит.'))
    elif a[:1] == ['list']:
        for j in view(): print(j['pos'] or '-', j['state'], KIND[j['kind']], j['film'], devs_text(j['devs']), '%s/%s' % (j['done'], j['end']), j['note'])
    elif len(a) == 2 and a[0] == 'cancel':
        print('убрано' if cancel(a[1]) else 'нет такого задания в очереди')
    else: sys.exit(__doc__)
