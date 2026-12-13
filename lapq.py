"""Очередь рендера НОУТБУКА (владелец, 2026-11-17: «как Мак у себя главный, пусть так же будет и с ноутом; Мак помогает, только когда выбран»).

Ноутбук — хозяин своих роликов: сам режет ролик на куски кадров, сам считает их своим Blender'ом и сам склеивает видео
(команда сборки из render.json). Мак выключен — всё идёт дальше. Мак ПОМОГАЕТ, если выбран в машинах ролика («Рендерить на: Mac»)
и не занят рендером своих роликов: по ssh берёт кусок, считает у себя и кладёт кадры обратно на ноутбук (help_tick — на Маке).
ПК ноутбук берёт САМ, без Мака (владелец, 2026-11-28: «чтобы ноутбук сразу сам мог взять ПК»; вход ноутбук → ПК по ssh-ключу владелец настроил сам):
поток pc_worker кладёт на ПК файлы сцены, запускает там Blender на кусок run_pc_A_B и забирает кадры. ПК занят чужим рендером — ждёт.

Куски — файлы-метки в C:/Videos/stickmen/_build/_lapq/<задание>/: todo_A_B → run_<кто>_A_B → done_A_B (переименование — это «взял кусок»).
Задания — lapq.json рядом с офисом (тот же вид, что renders.json: сайт показывает одинаково)."""
import glob, json, os, re, shutil, subprocess, sys, threading, time

import pipeline, renders
from staff import VIDEOS as V

HERE = os.path.dirname(os.path.abspath(__file__)); Q = os.path.join(HERE, 'lapq.json'); LOGS = os.path.join(HERE, 'logs')
B = os.path.join(V, 'stickmen', '_build'); DRAFTS = os.path.join(V, 'stickmen', 'drafts'); LQ = os.path.join(B, '_lapq')
WINB = r'C:\Program Files\Blender Foundation\Blender 5.2\blender.exe'; MACB = '/Applications/Blender.app/Contents/MacOS/Blender'
ACTIVE = ('running', 'assembling'); CH = {'draft': 90, 'final': 45}; STALE = 50 * 60; TRIES = 3
lock = threading.Lock(); THREADS = {}; PROC = {}


RETRY_WAIT = 300                                          # пауза перед второй попыткой сорвавшегося рендера, с


def load():
    try: return json.load(open(Q, encoding='utf-8'))
    except Exception: return []


def save(q):
    tmp = Q + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f: json.dump(q[-60:], f, ensure_ascii=False, indent=1)
    for i in range(20):                                                  # Windows: файл очереди на миг занят другим процессом (WinError 5 / 32) — подождать, а не ронять рендер (27.11, №524)
        try: os.replace(tmp, Q); return
        except PermissionError:
            if i == 19: raise
            time.sleep(0.3)


def update(jid, **kw):
    with lock:
        q = load()
        for j in q:
            if j['id'] == jid: j.update(kw)
        save(q)


def get(jid): return next((j for j in load() if j['id'] == jid), None)


def parse_devs(s):
    d = renders.parse_devs(s)                                          # ПК ноутбук берёт сам по ssh (pc_worker), с 2026-11-28
    return ['lap'] + [x for x in d if x != 'lap']                       # ноутбук — хозяин, считает всегда


def add(film, kind, devs=None, **extra):
    with lock:
        q = load()
        j = next((x for x in q if x['film'] == film and x['kind'] == kind and x['state'] in ACTIVE + ('queued',) and not x.get('test')), None)
        if j and not extra:
            if devs and j['state'] == 'queued': j['devs'] = devs
        else:
            j = {'id': 'lr%d' % (time.time() * 1000), 'film': film, 'kind': kind, 'devs': devs or ['lap', 'mac', 'pc'], 'state': 'queued', 't_add': time.time(), **extra}; q.append(j)
        save(q)
        line = [x['id'] for x in q if x['state'] in ACTIVE] + [x['id'] for x in q if x['state'] == 'queued']
        return j, line.index(j['id']) + 1


def set_devs(jid, devs):
    j = get(jid)
    if not j or j['state'] not in ACTIVE + ('queued',): return None
    update(jid, devs=['lap'] + [d for d in ('mac', 'pc') if d in devs]); return get(jid)


def cancel(jid):
    j = get(jid)
    if not j or j['state'] not in ACTIVE + ('queued',): return None
    update(jid, state='cancelled', t_end=time.time())
    p = PROC.get(jid)
    if p and p.poll() is None:
        try: subprocess.run(['taskkill', '/PID', str(p.pid), '/T', '/F'], capture_output=True)
        except Exception: pass
    return j


def recipe(film):
    try: return json.load(open(os.path.join(DRAFTS, film, 'render.json'), encoding='utf-8'))
    except Exception: return None


def out_of(j, rc): return renders.out_dir(rc, j['kind']) + ('_lapqtest' if j.get('test') else '')


def frames_have(outp):
    try: return {int(f[:4]) for f in os.listdir(outp) if re.fullmatch(r'\d{4}\.png', f) and os.path.getsize(os.path.join(outp, f)) > 0}
    except OSError: return set()


def need(j, rc):
    if j.get('only'):
        a, b = [int(x) for x in j['only'].split('-')]; return set(range(a, b + 1))
    return set(range(1, int(rc['end']) + 1))


def chunks_of(frames, n):
    out = []; fr = sorted(frames); i = 0
    while i < len(fr):
        k = i
        while k + 1 < len(fr) and fr[k + 1] == fr[k] + 1 and k + 1 - i < n: k += 1
        out.append((fr[i], fr[k])); i = k + 1
    return out


def marks(jd):
    """{(a, b): (состояние, кто, файл)}"""
    out = {}
    for f in os.listdir(jd) if os.path.isdir(jd) else []:
        m = re.fullmatch(r'(todo|done)_(\d+)_(\d+)', f) or re.fullmatch(r'(run)_([a-z]+)_(\d+)_(\d+)', f)
        if not m: continue
        g = m.groups()
        if g[0] == 'run': out[(int(g[2]), int(g[3]))] = ('run', g[1], f)
        else: out[(int(g[1]), int(g[2]))] = (g[0], '', f)
    return out


def kill_stale(outp):
    """офис перезапускался — старый Blender этого ролика мог остаться: убрать, чтобы кусок не считался дважды."""
    try:
        q = "Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'blender.exe' -and $_.CommandLine -like '*%s*' -and $_.CommandLine -like '*--render*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }" % os.path.basename(outp)
        subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', q], capture_output=True, timeout=60, creationflags=0x08000000)
    except Exception: pass


# ============================================================ ПК в помощь (ноутбук ходит на него сам по ssh)
def _pc_host():
    """адрес ПК для ssh (пользователь@адрес) — из OFFICE_PC_SSH: переменная окружения или .env рядом с офисом, в коде его нет."""
    v = os.environ.get('OFFICE_PC_SSH', '')
    if not v:
        try:
            for line in open(os.path.join(HERE, '.env'), encoding='utf-8'):
                if line.startswith('OFFICE_PC_SSH='): v = line.strip().split('=', 1)[1]
        except Exception: pass
    return v or 'pcrender'                               # нет настройки — имя из ~/.ssh/config


PCH = _pc_host(); PCB = 'D:\\Videos\\stickmen\\_build'; NOWIN = 0x08000000
PCBL = 'C:\\Program Files\\Blender Foundation\\Blender 5.2\\blender.exe'


def pc_run(cmd, timeout=90, shell=False):
    """команда с ssh на ноутбуке: вывод — только в файл. Если Python читает вывод ssh.exe через свой канал (capture_output / PIPE),
    Windows-ssh зависает сразу после старта (проверено 2026-11-28), а в файл — отвечает за полсекунды."""
    os.makedirs(LOGS, exist_ok=True); tmp = os.path.join(LOGS, 'lapq_pc_%d_%d.out' % (os.getpid(), threading.get_ident()))
    with open(tmp, 'wb') as fo:
        p = subprocess.Popen(cmd, stdout=fo, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, shell=shell, creationflags=NOWIN)
        try: p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            if os.name == 'nt': subprocess.run(['taskkill', '/F', '/T', '/PID', str(p.pid)], capture_output=True, creationflags=NOWIN)   # всё дерево: иначе tar и ssh из конвейера живут дальше (01.12.2026 — 16 зависших)
            p.kill(); p.wait(); raise RuntimeError('ПК не ответил за %d с' % timeout)
    out = open(tmp, 'rb').read().decode('utf-8', 'replace').strip()
    try: os.remove(tmp)
    except OSError: pass
    return p.returncode, out


SSHPC = 'ssh -o BatchMode=yes -o ConnectTimeout=12 ' + PCH


def pc_ps(script, timeout=90):
    import base64
    rc_, out = pc_run(SSHPC.split() + ['powershell -NoProfile -NonInteractive -EncodedCommand ' + base64.b64encode(("$ProgressPreference='SilentlyContinue'; " + script).encode('utf-16-le')).decode()], timeout)
    if rc_: raise RuntimeError('ПК не отвечает: ' + out[-160:])
    return out


def pc_blenders(like=()):
    q = ' '.join('-and $_.CommandLine -like "*%s*"' % x for x in like) or '-and $_.CommandLine -notlike "*--clipcheck*"'   # проверки сцен (только процессор) рендеру не мешают
    n = pc_ps('(Get-CimInstance Win32_Process | Where-Object { $_.Name -eq "blender.exe" %s } | Measure-Object).Count' % q)
    return int(n) if n.isdigit() else 99


def pc_send(src, names, dst):
    """файлы и папки из src на ноутбуке → в dst на ПК (tar через ssh)."""
    if not names: return
    fl = []                                                            # папки — по файлам и без гигантов (битый wav на десятки ГБ в папке голосов №527, 01.12.2026)
    for n in names:
        pth = os.path.join(src, n)
        if not os.path.isdir(pth): fl.append(n); continue
        for dp, _, fs in os.walk(pth):
            for f in fs:
                fp = os.path.join(dp, f)
                try: big = os.path.getsize(fp) > pipeline.BIG
                except OSError: continue
                if big: print('pc_send: пропустил %s — крупнее 1 ГБ, похоже на битый файл' % fp, flush=True)
                else: fl.append(os.path.relpath(fp, src).replace('\\', '/'))
    names = fl
    if not names: return
    os.makedirs(LOGS, exist_ok=True); lst = os.path.join(LOGS, 'lapq_pc_send.txt'); open(lst, 'w', encoding='mbcs').write('\n'.join(names) + '\n')
    rc_, out = pc_run('tar -cf - -C "%s" -T "%s" | %s "tar -xf - -C %s"' % (src, lst, SSHPC, dst), 1800, shell=True)   # канал между tar и ssh делает cmd — так не виснет
    if rc_: raise RuntimeError('файлы на ПК не ушли: ' + out[-160:])


def pc_sync(rc):
    """на ПК — файлы этой сцены (<сцена>.py, <сцена>_*.*), модули, которых там нет, её папки голосов и текстуры. Общая библиотека (_shared, *_lib.py)
    на ПК — та же копия с Мака, что и на ноутбуке; её сюда не возим."""
    stem = os.path.splitext(os.path.basename(rc['scene']))[0]
    there = set(pc_ps("Get-ChildItem '%s' -File -Name" % PCB, 120).split())
    ok = re.compile(r'^[\w.-]+\.(py|wav|json|png|jpg|txt|npy|mp3|m4a|blend)$'); mod = re.compile(r'^[\w.-]+\.(py|json|npy|txt)$')
    names = [n for n in os.listdir(B) if os.path.isfile(os.path.join(B, n)) and ok.match(n) and (n == stem + '.py' or n.startswith(stem + '_') or (mod.match(n) and n not in there))]
    src = ''
    for n in names:
        if n.endswith('.py'): src += open(os.path.join(B, n), encoding='utf-8', errors='replace').read()
    names += sorted(d for d in set(re.findall(r"['\"](voice_[\w.-]+)['\"]", src)) if os.path.isdir(os.path.join(B, d)))
    pics = set(re.findall(r"['\"/]([\w.-]+\.(?:png|jpg|jpeg))['\"]", src)); tx = os.path.join(B, 'tex')
    names += ['tex/' + n for n in (os.listdir(tx) if os.path.isdir(tx) else []) if re.fullmatch(r'[\w.-]+', n) and (n.startswith(stem + '_') or n in pics)]
    pc_send(B, names, 'D:/Videos/stickmen/_build'); return len(names)


PCTURN = 'D:\\Videos\\lapq_turn.txt'


def pc_turn(on):
    """ПК ПО ОЧЕРЕДИ с Маком (владелец 2026-11-29): пока ноутбук ждёт ПК или считает на нём, он обновляет на ПК эту отметку — vqueue Мака,
    досчитав свой кусок, новый не берёт (_shared/_tools/vqueue.py, lap_turn). Отметка старше 150 с не считается (ноутбук выключили)."""
    try: pc_ps(("Set-Content -Path '%s' -Value 1" if on else "Remove-Item '%s' -ErrorAction SilentlyContinue") % PCTURN, 40)
    except Exception: pass


def pc_render(jid, rc, out, args, a, b, mine):
    """Blender на ПК на кадры a..b (через WMI — так он видит видеокарту); ждём конца, следим, что задание ещё идёт и ПК в нём выбран."""
    fr = '%d-%d' % (a, b); bat = 'D:\\Videos\\vrender_job_lapq.bat'
    line = '"%s" -b -P %s -- --out %s\\%s --render %s --frames %s >> %s\\%s_lapq.log 2>&1' % (PCBL, rc['scene'], PCB, out, ' '.join(args), fr, PCB, out)
    pc_ps("%d..%d | ForEach-Object { Remove-Item ('%s\\%s\\{0:D4}.png' -f $_) -ErrorAction SilentlyContinue }; "
          "Set-Content -Path '%s' -Encoding ASCII -Value @('@echo off', 'cd /d %s', '%s'); "
          "Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{CommandLine='cmd.exe /c %s'; CurrentDirectory='%s'} | Out-Null" % (a, b, PCB, out, bat, PCB, line, bat, PCB), 120)
    time.sleep(20); t0 = time.time(); errs = 0; like = ('--frames ' + fr, out); k = 0
    while True:
        k += 1
        if k % 3 == 1: pc_turn(True)
        try: n = pc_blenders(like); errs = 0
        except Exception:
            errs += 1; n = 1
            if errs > 20: raise RuntimeError('ПК перестал отвечать')
        if n == 0: return
        j = get(jid)
        if not j or j['state'] != 'running' or 'pc' not in j['devs'] or time.time() - t0 > 3 * 3600:
            try: pc_ps('Get-CimInstance Win32_Process | Where-Object { $_.Name -eq "blender.exe" -and $_.CommandLine -like "*--frames %s*" -and $_.CommandLine -like "*%s*" } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }' % (fr, out))
            except Exception: pass
            raise RuntimeError('остановлен')
        try: os.utime(mine)
        except OSError: pass
        time.sleep(15)


def pc_fetch(out, outp, a, b):
    names = ['%04d.png' % f for f in range(a, b + 1)]
    try: pc_run('%s "tar -cf - -C D:/Videos/stickmen/_build/%s %s" | tar -xf - --keep-newer-files -C "%s"' % (SSHPC, out, ' '.join(names), outp), 1800, shell=True)
    except Exception: pass
    return [n for n in names if not (os.path.exists(os.path.join(outp, n)) and os.path.getsize(os.path.join(outp, n)) > 0)]


def pc_worker(jid, rc, out, outp, jd, args):
    """поток задания: пока ПК выбран и свободен (ни одного Blender — чужой рендер не трогаем), берёт куски с конца очереди и считает их на ПК."""
    fails = 0; synced = False
    while True:
        try:
            j = get(jid)
            if not j or j['state'] != 'running' or not os.path.isdir(jd): pc_turn(False); return
            if 'pc' not in j['devs']: time.sleep(20); continue
            todo = sorted((k for k, v in marks(jd).items() if v[0] == 'todo'), reverse=True)
            if not todo: time.sleep(10); continue
            if not synced: log(jid, 'pc: файлы сцены на ПК —', pc_sync(rc)); synced = True      # заранее, пока ПК ещё занят
            if pc_blenders(): pc_turn(True); time.sleep(40); continue     # ПК занят (Мак) — встаём в очередь: Мак досчитает свой кусок и уступит
            pc_turn(True); time.sleep(20)
            if pc_blenders(): time.sleep(40); continue                    # между кусками чужого рендера ПК пуст пару секунд — не влезаем
            a, b = todo[0]; mine = os.path.join(jd, 'run_pc_%d_%d' % (a, b))
            try: os.replace(os.path.join(jd, 'todo_%d_%d' % (a, b)), mine)
            except OSError: continue
            try:
                log(jid, 'pc start', a, b); pc_render(jid, rc, out, args, a, b, mine)
                miss = pc_fetch(out, outp, a, b)
                if miss: raise RuntimeError('нет кадров: %d из %d (лог на ПК: %s\\%s_lapq.log)' % (len(miss), b - a + 1, PCB, out))
                os.replace(mine, os.path.join(jd, 'done_%d_%d' % (a, b))); log(jid, 'pc finished', a, b); fails = 0
                pc_turn(False); time.sleep(75)                               # теперь очередь Мака: даём ему взять ПК; если не нужен — возьмём снова
            except Exception as e:
                if os.path.exists(mine): os.replace(mine, os.path.join(jd, 'todo_%d_%d' % (a, b)))
                pc_turn(False)
                if str(e) == 'остановлен': log(jid, 'pc: кусок', a, b, 'остановлен'); continue
                fails += 1; log(jid, 'pc FAILED', a, b, e, 'попытка', fails)
                if fails >= 3: log(jid, 'pc: три сбоя подряд — этот ролик досчитают без ПК'); return
                time.sleep(60)
        except Exception as e:
            log(jid, 'pc:', e); time.sleep(90)


def log(jid, *a):
    os.makedirs(LOGS, exist_ok=True)
    with open(os.path.join(LOGS, 'lapq-%s.log' % jid), 'a', encoding='utf-8') as f: f.write(time.strftime('%H:%M:%S ') + ' '.join(str(x) for x in a) + '\n')


def run(jid, ctx):
    """одно задание от начала до готового видео (поток на ноутбуке)."""
    j = get(jid); film = j['film']; kind = renders.KIND[j['kind']]; d = os.path.join(DRAFTS, film); title = pipeline.title_of(d)
    try:
        rc = recipe(film)
        if not rc: raise RuntimeError('нет render.json — рецепт рендера записывает Аниматор')
        out = out_of(j, rc); outp = os.path.join(B, out); os.makedirs(outp, exist_ok=True); jd = os.path.join(LQ, jid); os.makedirs(jd, exist_ok=True)
        args = (rc.get(j['kind'] + '_args') or ('--res 40 --samples 6' if j['kind'] == 'draft' else '--samples 24')).split()
        want = need(j, rc); fails = {}; rounds = 0
        mk = marks(jd)
        if j.get('part') and not mk and not j.get('part_done'):          # «пересчитать исправленную часть черновика»: старые кадры этих мест — в _stale_frames, считаем только их
            n = 0; dst0 = os.path.join(B, '_stale_frames', out)
            for dd in [outp] + [x for x in glob.glob(os.path.join(outp, '*')) if os.path.isdir(x)]:
                for a, b in j['part']:
                    for fr in range(int(a), min(int(b), int(rc['end'])) + 1):
                        p = os.path.join(dd, '%04d.png' % fr)
                        if os.path.exists(p):
                            dst = os.path.join(dst0, os.path.relpath(dd, outp)); os.makedirs(dst, exist_ok=True); os.replace(p, os.path.join(dst, '%04d.png' % fr)); n += 1
            update(jid, part_done=1); log(jid, 'часть черновика по правкам:', j['part'], '— старых кадров убрано', n)
        if not mk:
            for a, b in chunks_of(want - frames_have(outp), int(j.get('ch') or CH[j['kind']])): open(os.path.join(jd, 'todo_%d_%d' % (a, b)), 'w').close()
        for (a, b), (st, who, f) in mk.items():                          # офис перезапускался посреди куска — свой кусок вернуть в очередь
            if st == 'run' and who in ('lap', 'pc'): os.replace(os.path.join(jd, f), os.path.join(jd, 'todo_%d_%d' % (a, b)))
        kill_stale(outp)
        threading.Thread(target=pc_worker, args=(jid, rc, out, outp, jd, args), daemon=True).start()
        log(jid, 'start', film, j['kind'], out, 'кадров', len(want), 'есть', len(frames_have(outp) & want))
        while True:
            j = get(jid)
            if not j or j['state'] != 'running': log(jid, 'остановлено'); shutil.rmtree(jd, ignore_errors=True); return
            json.dump({'film': film, 'kind': j['kind'], 'scene': rc['scene'], 'out': out, 'args': args, 'devs': j['devs'], 't': time.time()}, open(os.path.join(jd, 'job.json'), 'w'))
            mk = marks(jd); have = frames_have(outp) & want; update(jid, done=len(have))
            for (a, b), (st, who, f) in mk.items():                      # Мак взял кусок и пропал (выключили, занят) — кусок назад
                p = os.path.join(jd, f)
                if st == 'run' and who not in ('lap', 'pc') and (time.time() - os.path.getmtime(p) > STALE or (who not in j['devs'] and time.time() - os.path.getmtime(p) > 180)):
                    log(jid, 'кусок', a, b, 'у', who, 'завис — возвращаю'); os.replace(p, os.path.join(jd, 'todo_%d_%d' % (a, b)))
            todo = sorted(k for k, v in mk.items() if v[0] == 'todo')
            if todo:
                a, b = todo[0]; src = os.path.join(jd, 'todo_%d_%d' % (a, b)); mine = os.path.join(jd, 'run_lap_%d_%d' % (a, b))
                try: os.replace(src, mine)
                except OSError: continue                                 # кусок только что взял Мак
                if all(x in have for x in range(a, b + 1)): os.replace(mine, os.path.join(jd, 'done_%d_%d' % (a, b))); continue
                log(jid, 'lap start', a, b)
                with open(os.path.join(LOGS, 'lapq-%s.blender.log' % jid), 'ab') as lf:
                    p = subprocess.Popen([WINB, '-b', '-P', rc['scene'], '--', '--out', outp, '--render'] + args + ['--frames', '%d-%d' % (a, b)], cwd=B, stdout=lf, stderr=subprocess.STDOUT, creationflags=0x08000000)
                PROC[jid] = p
                while p.poll() is None:
                    time.sleep(3); jj = get(jid)
                    if not jj or jj['state'] != 'running':
                        subprocess.run(['taskkill', '/PID', str(p.pid), '/T', '/F'], capture_output=True); break
                    update(jid, done=len(frames_have(outp) & want))
                got = frames_have(outp)
                if all(x in got for x in range(a, b + 1)): os.replace(mine, os.path.join(jd, 'done_%d_%d' % (a, b))); log(jid, 'lap finished', a, b)
                else:
                    fails[(a, b)] = fails.get((a, b), 0) + 1; log(jid, 'lap FAILED', a, b, 'код', p.returncode, 'попытка', fails[(a, b)])
                    if os.path.exists(mine): os.replace(mine, os.path.join(jd, 'todo_%d_%d' % (a, b)))
                    if fails[(a, b)] >= TRIES: raise RuntimeError('кадры %d–%d не считаются: Blender падает (logs/lapq-%s.blender.log)' % (a, b, jid))
                continue
            if any(v[0] == 'run' for v in mk.values()): time.sleep(8); continue            # ждём кусок Мака
            miss = want - frames_have(outp)
            if not miss: break
            rounds += 1
            if rounds > TRIES: raise RuntimeError('после %d кругов нет %d кадров' % (TRIES, len(miss)))
            log(jid, 'не хватает кадров:', len(miss), '— круг', rounds)
            for f in os.listdir(jd):
                if f.startswith('done_'): os.remove(os.path.join(jd, f))
            for a, b in chunks_of(miss, int(j.get('ch') or CH[j['kind']])): open(os.path.join(jd, 'todo_%d_%d' % (a, b)), 'w').close()
        update(jid, state='assembling', done=len(want)); shutil.rmtree(jd, ignore_errors=True)
        if j.get('test'): update(jid, state='done', t_end=time.time(), note='проба очереди: кадры на месте'); log(jid, 'TEST OK'); return
        cmd = rc.get('assemble_' + j['kind']); t0 = time.time(); err = ''
        if cmd:
            cmd = re.sub(r'(^|&&\s*)python3 ', r'\1py -3.12 ', cmd).replace('{frames}', out)     # рецепт могли писать под Мак
            r = subprocess.run(cmd, shell=True, cwd=B, capture_output=True, timeout=3600, env=dict(os.environ, PYTHONUTF8='1'))
            err = '' if r.returncode == 0 else ((r.stderr or b'') + (r.stdout or b'')).decode('utf-8', 'replace')[-600:]
        res = os.path.join(d, 'draft.mp4') if j['kind'] == 'draft' else pipeline.final_mp4(d)
        if cmd and not err and res and os.path.exists(res) and os.path.getmtime(res) >= t0 - 5:
            update(jid, state='done', t_end=time.time(), result=os.path.relpath(res, V)); log(jid, 'готово', res)
            ctx['event'](f'Рендер: {kind} «{title}» готов и собран', 'done', desk='lap_edit'); return
        why = ('сборка командой из render.json не прошла:\n' + err) if cmd and err else ('после сборки нет видео' if cmd else 'в render.json нет команды сборки')
        anim = pipeline.status(d).get('desk') or 'lap_anim'
        ctx['dispatch']({'id': 'as%d' % (time.time() * 1000), 'desk': anim, 'film': film,
                         'text': f'Кадры ({kind}) «{title}» отрендерены: stickmen/_build/{out} ({len(want)} шт.). Но {why}\n'
                                 f'Собери {"stickmen/drafts/" + film + "/draft.mp4" if j["kind"] == "draft" else "финал в stickmen/final/"} по процессу '
                                 f'и поправь команду сборки в stickmen/drafts/{film}/render.json (py -3.12 …), чтобы дальше офис собирал сам.'})
        update(jid, state='done', t_end=time.time(), note='собирает ' + ctx['name'](anim))
    except Exception as e:
        shutil.rmtree(os.path.join(LQ, jid), ignore_errors=True)
        if not (j or {}).get('retry') and not (j or {}).get('test') and 'нет render.json' not in str(e):   # разовый сбой (текстура или файл заняты, Blender упал) — одна вторая попытка через RETRY_WAIT; готовые кадры остаются (владелец, 2026-11-28)
            update(jid, state='queued', retry=1, t_wait=time.time() + RETRY_WAIT, note='вторая попытка после ошибки: ' + str(e)[:240]); log(jid, 'ОШИБКА — будет вторая попытка', e)
            ctx['post']({'desk': 'lap_edit', 'role': 'bot', 'film': film, 'text': f'⚠️ Рендер ({kind}) «{title}» сорвался: {e}\nЧерез {RETRY_WAIT // 60} мин попробую ещё раз сам.'})
            return
        update(jid, state='failed', t_end=time.time(), note=str(e)[:300]); log(jid, 'ОШИБКА', e)
        ctx['post']({'desk': 'lap_edit', 'role': 'bot', 'film': film, 'text': f'⚠️ Рендер ({kind}) «{title}» не получился: {e}'})
        ctx['event'](f'Рендер: {kind} «{title}» — ошибка', 'info', desk='lap_edit')


def tick(ctx):
    """ноутбук, раз в ~15 с: идущее задание держать живым (после перезапуска офиса — продолжить), очередное — запустить."""
    q = load(); act = [j for j in q if j['state'] in ACTIVE]
    for j in act:
        t = THREADS.get(j['id'])
        if j['state'] == 'running' and not (t and t.is_alive()):
            t = threading.Thread(target=run, args=(j['id'], ctx), daemon=True); THREADS[j['id']] = t; t.start()
        if j['state'] == 'assembling' and not (t and t.is_alive()): update(j['id'], state='running')   # офис перезапустили на сборке — повторить её
    off = renders.dev_off('lap')                                        # render_off.json: ноутбук выключен из рендера до этого часа
    if off:
        for j in act:
            if j['state'] == 'running':                                 # идущий — на паузу: run() сам остановит свой Blender, готовые кадры остаются, после паузы досчитает остальное
                update(j['id'], state='queued', t_wait=off, note='пауза: рендер на ноутбуке выключен до ' + time.strftime('%H:%M', time.localtime(off)))
                ctx['event'](f'Рендер: «{pipeline.title_of(os.path.join(DRAFTS, j["film"]))}» на паузе до {time.strftime("%H:%M", time.localtime(off))} — ноутбук выключен из рендера', 'info', desk='lap_edit')
        return
    if act: return
    nx = next((j for j in sorted(q, key=lambda x: x.get('t_add', 0)) if j['state'] == 'queued' and j.get('t_wait', 0) < time.time() and recipe(j['film'])), None)
    if nx:
        update(nx['id'], state='running', t_start=time.time())
        ctx['event'](f'Рендер: {renders.KIND[nx["kind"]]} «{pipeline.title_of(os.path.join(DRAFTS, nx["film"]))}» начался ({renders.devs_text(nx["devs"])})', 'start', desk='lap_edit')


def view():
    out = []; n = 0
    for j in sorted(load(), key=lambda x: (x['state'] not in ACTIVE, x['state'] != 'queued', x.get('t_add', 0))):
        if j['state'] not in ACTIVE + ('queued',) and time.time() - j.get('t_end', 0) > 86400: continue
        rc = recipe(j['film']) or {}
        if j['state'] in ACTIVE + ('queued',): n += 1
        out.append({'id': j['id'], 'film': j['film'], 'title': pipeline.title_of(os.path.join(DRAFTS, j['film'])), 'node': 'lap', 'kind': j['kind'], 'devs': j['devs'],
                    'state': j['state'], 'pos': n if j['state'] in ACTIVE + ('queued',) else 0, 'done': j.get('done', 0), 'end': rc.get('end', 0), 'recipe': bool(rc),
                    't_add': j.get('t_add'), 't_start': j.get('t_start'), 't_end': j.get('t_end'), 'note': j.get('note', ''), 'tries': 0})
    return out


# ============================================================ Мак помогает (вызывается офисом Мака)
HELP = {'busy': False, 'next': 0.0, 'pulled': {}}
WQ = 'C:\\Videos\\stickmen\\_build\\_lapq'


def mac_busy():
    """Мак занят своими роликами: идёт задание его очереди, где он выбран, или уже работает Blender с рендером."""
    if any(j['state'] in renders.ACTIVE and 'mac' in j.get('devs', []) and not renders.is_lap(j['film']) and not (j.get('yield_lap') and 'mac' in j.get('yield_devs', ['mac'])) for j in renders.load()): return True
    r = subprocess.run(['pgrep', '-fl', 'Blender -b'], capture_output=True, text=True).stdout
    own = [' -P %s ' % (renders.recipe(j['film']) or {}).get('scene') for j in renders.load() if j['state'] in renders.ACTIVE and j.get('yield_lap')]   # сборка сцены лонга, который уступил, — не помеха
    return any(('--render' in ln or 'bakerender' in ln) and not any(s in ln for s in own) for ln in r.splitlines())


def help_tick(ctx, force=False):
    if HELP['busy'] or (time.time() < HELP['next'] and not force): return
    HELP['busy'] = True; threading.Thread(target=_help, args=(ctx, force), daemon=True).start()


def lap_final_waits():
    """машины (mac, pc), которых ждёт ФИНАЛ ноутбука: они выбраны в нём и есть свободные куски; ноутбук недоступен → None."""
    try: names = renders._ssh('cmd /c dir /b %s 2>nul' % WQ, 25).split()
    except Exception: return None
    want = set()
    for jid in names:
        try:
            job = json.loads(renders._ssh('cmd /c type %s\\%s\\job.json' % (WQ, jid), 25))
            if (job.get('kind') == 'final' or not pipeline.long_of(job.get('film', ''))) and any(re.fullmatch(r'todo_\d+_\d+', f) for f in renders._ssh('cmd /c dir /b %s\\%s' % (WQ, jid), 25).split()):   # 03.12.2026: и черновики шортов ноутбука — впереди лонгов (владелец: «почему он опять первым делает лонги»)
                want |= set(job.get('devs', [])) & {'mac', 'pc'}
        except Exception: continue
    return want


def yield_longs():
    """финал ноутбука важнее лонга (владелец, 2026-11-28: «пусть финалы ноутбука тоже будут на самых хай»): пока он идёт, Мак и ПК уходят
    с рендера лонга (Мак помогает ноутбуку сам, ПК ноутбук берёт по ssh); финал кончился — возвращаются. Машину, где Мак считает свой шорт, не трогаем."""
    act = [j for j in renders.load() if j['state'] in renders.ACTIVE and not renders.is_lap(j['film'])]
    longs_ = [j for j in act if pipeline.long_of(j['film'])]
    if not longs_: return
    want = lap_final_waits() or set()
    want = {d for d in want if not any(d in j.get('devs', []) and not pipeline.long_of(j['film']) for j in act)}
    for j in longs_:
        ctl = renders.ctl_of(j); off = [d for d in ('mac', 'pc') if d in want and d in j['devs']]
        if off:
            devs = [d for d in j['devs'] if d not in off]
            try: cur = json.load(open(ctl)).get('devs')
            except Exception: cur = None
            if cur != devs: json.dump({'devs': devs}, open(ctl, 'w'))                         # vqueue читает на ходу: куски этих машин вернутся в очередь лонга
            if not j.get('yield_lap') or j.get('yield_devs') != off:
                who = ' и '.join(renders.DEVS[d] for d in off)
                renders.update(j['id'], yield_lap=time.time(), yield_devs=off, note='%s помога%s финалу ноутбука' % (who, 'ют' if len(off) > 1 else 'ет'))
                print(time.strftime('%H:%M:%S'), 'lapq:', who, '— с лонга', j['film'], 'на финал ноутбука', flush=True)
        elif j.get('yield_lap'):
            json.dump({'devs': j['devs']}, open(ctl, 'w')); renders.update(j['id'], yield_lap=0, yield_devs=[], note='')
            print(time.strftime('%H:%M:%S'), 'lapq: машины вернулись к лонгу', j['film'], flush=True)


def reclaim():
    """офис Мака перезапустили посреди помощи — его куски run_mac_* остались бы «занятыми» на 50 мин (28.11: финал 526 стоял на 720/775).
    Помощник на Маке один, так что при старте офиса все run_mac_* — брошенные: вернуть в todo."""
    for jid in renders._ssh('cmd /c dir /b %s 2>nul' % WQ, 25).split():
        for f in renders._ssh('cmd /c dir /b %s\\%s' % (WQ, jid), 25).split():
            m = re.fullmatch(r'run_mac_(\d+)_(\d+)', f)
            if m:
                renders._ssh('cmd /c ren %s\\%s\\%s todo_%s_%s' % (WQ, jid, f, m[1], m[2]), 25)
                print(time.strftime('%H:%M:%S'), 'lapq: брошенный кусок Мака', jid, m[1], m[2], 'вернул в очередь', flush=True)


def _help(ctx, force=False):
    try:
        if not HELP.get('reclaimed'):
            try: reclaim(); HELP['reclaimed'] = True
            except Exception: pass                                          # ноутбук выключен — попробуем в следующий раз
        try: yield_longs()
        except Exception as e: print(time.strftime('%H:%M:%S'), 'lapq yield:', e, flush=True)
        if renders.dev_off('mac') or (not force and mac_busy()): HELP['next'] = time.time() + 60; return   # render_off.json: Мак не помогает
        try: names = renders._ssh('cmd /c dir /b %s 2>nul' % WQ, 25).split()
        except Exception: HELP['next'] = time.time() + 180; return          # ноутбук выключен
        for jid in names:
            jd = WQ + '\\' + jid
            try: job = json.loads(renders._ssh('cmd /c type %s\\job.json' % jd, 25))
            except Exception: continue
            if 'mac' not in job.get('devs', []): continue
            files = renders._ssh('cmd /c dir /b %s' % jd, 25).split()
            todo = sorted((f for f in files if re.fullmatch(r'todo_\d+_\d+', f)), key=lambda f: int(f.split('_')[1]), reverse=True)   # Мак берёт с конца, ноутбук с начала
            if not todo: continue
            a, b = [int(x) for x in todo[0].split('_')[1:]]; mine = 'run_mac_%d_%d' % (a, b)
            try: renders._ssh('cmd /c "ren %s\\%s %s && echo x> %s\\%s"' % (jd, todo[0], mine, jd, mine), 25)
            except Exception: continue                                      # кусок успел взять ноутбук
            out = job['out']; outp = os.path.join(B, out); os.makedirs(outp, exist_ok=True)
            try:
                if HELP['pulled'].get(jid) is None: renders.lap_pull(job['film']); HELP['pulled'] = {jid: time.time()}
                for f in range(a, b + 1):                                   # старые кадры того же номера на Маке не годятся (сцену могли править)
                    p = os.path.join(outp, '%04d.png' % f)
                    if os.path.exists(p): os.remove(p)
                blog = os.path.join(HERE, 'logs', 'lapq_help_blender.log'); t0_ = time.time()
                with open(blog, 'wb') as bl_:                                # вывод в файл: Popen с PIPE без чтения встал бы на полном буфере
                    pr_ = subprocess.Popen(['nice', '-n', '5', MACB, '-b', '-P', job['scene'], '--', '--out', outp, '--render'] + job['args'] + ['--frames', '%d-%d' % (a, b)],
                                           cwd=B, stdout=bl_, stderr=subprocess.STDOUT)
                    while pr_.poll() is None:                               # владелец 03.12.2026: «отключил Мак от рендера, но он всё ещё горячий» — кусок шёл до конца (до получаса)
                        time.sleep(20)
                        off_ = False
                        try: off_ = 'mac' not in json.loads(renders._ssh('cmd /c type %s\\job.json' % jd, 25)).get('devs', [])
                        except Exception: pass                              # ноутбук не ответил — не повод бросать кусок
                        if off_ or time.time() - t0_ > 4 * 3600:
                            pr_.terminate()
                            try: pr_.wait(30)
                            except Exception: pr_.kill(); pr_.wait()
                            raise RuntimeError('Мак сняли с ролика на сайте — кусок остановлен и возвращён' if off_ else 'кусок шёл дольше 4 ч')
                names_ = ['%04d.png' % f for f in range(a, b + 1)]
                if not all(os.path.exists(os.path.join(outp, n)) and os.path.getsize(os.path.join(outp, n)) > 0 for n in names_):
                    raise RuntimeError('кадры %d–%d на Маке не отрендерились: %s' % (a, b, open(blog, 'rb').read()[-300:].decode('utf-8', 'replace')))
                lst = os.path.join(HERE, 'logs', 'lapq_send.txt'); open(lst, 'w').write('\n'.join(names_) + '\n')
                r = subprocess.run('COPYFILE_DISABLE=1 tar -cf - -C "%s" -T "%s" | ssh -o BatchMode=yes %s "tar -xf - --keep-newer-files -C C:/Videos/stickmen/_build/%s"' % (outp, lst, renders.LAP_SSH, out),
                                   shell=True, capture_output=True, timeout=3600)
                if r.returncode: raise RuntimeError('кадры не ушли на ноутбук: ' + (r.stderr or b'').decode('utf-8', 'replace')[-200:])
                renders._ssh('cmd /c ren %s\\%s done_%d_%d' % (jd, mine, a, b), 25)
                print(time.strftime('%H:%M:%S'), 'lapq help:', job['film'], a, b, 'готово', flush=True); HELP['next'] = time.time() + 2
            except Exception as e:
                print(time.strftime('%H:%M:%S'), 'lapq help:', job.get('film'), a, b, 'не вышло —', e, flush=True); HELP['next'] = time.time() + 300
                try: renders._ssh('cmd /c ren %s\\%s todo_%d_%d' % (jd, mine, a, b), 25)
                except Exception: pass
            return
        HELP['next'] = time.time() + 30
    finally: HELP['busy'] = False
