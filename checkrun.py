"""checkrun — проверки и кадры-превью ролика БЕЗ Claude: Аниматор кладёт заявку и заканчивает ответ, офис гоняет, будит его один раз с итогом
(ожидание очереди Мака / ноутбука / ПК не стоит токенов).
Заявка — stickmen/drafts/<ролик>/checks/request.json:
  {"scene": "bul.py", "stills": "1,30,98,140", "res": 50, "samples": 12, "args": "--props … --acts …" (по желанию), "checks": true, "only_stills": false}
usage: python3 checkrun.py <папка ролика>   (запускает worker.check_runner; итог — checks/done.json, логи — checks/allcheck.log, checks/stills.log)"""
import json, os, re, subprocess, sys, time

V = os.path.expanduser(os.environ.get('OFFICE_VIDEOS', '~/projects/Videos')); B = os.path.join(V, 'stickmen', '_build'); VS = os.path.join(V, '_shared', '_tools', 'vstill.py')
d = os.path.abspath(sys.argv[1]); ck = os.path.join(d, 'checks'); film = os.path.basename(d)
rq_path = os.path.join(ck, 'request.json'); t_req = os.path.getmtime(rq_path); rq = json.load(open(rq_path, encoding='utf-8'))
rel = lambda p: os.path.relpath(p, B).replace(os.sep, '/')
WINB = r'C:\Program Files\Blender Foundation\Blender 5.2\blender.exe'
scene = os.path.basename(str(rq.get('scene', '')))
extra = str(rq.get('args') or '').split()
done = {'t_req': t_req, 't0': time.time(), 'scene': scene, 'summary': [], 'clip': None, 'stills': 0, 'errors': []}


def run(cmd, log):
    with open(log, 'w', encoding='utf-8') as f:
        # ноутбук (второй офис): Blender прямо здесь; Мак — через vstill (раздаёт свободным машинам)
        full = [WINB, '-b', '-P', cmd[0], '--'] + cmd[1:] if os.name == 'nt' else [sys.executable, '-u', VS] + cmd
        r = subprocess.run(full, cwd=B, **({'creationflags': 0x00004000} if os.name == 'nt' else {}),   # ноутбук: проверки — с пониженным приоритетом, рендер общей очереди важнее
                           stdout=f, stderr=subprocess.STDOUT, timeout=3 * 3600)
    return r.returncode, open(log, encoding='utf-8', errors='replace').read()


def gross_of(txt):
    """грубые находки движения и физики: Ревьюер на стоп-кадрах их не видит, поэтому они идут ему списком (2026-11-10)"""
    return [ln.strip()[:300] for ln in txt.splitlines() if re.match(r'(SIT|FOOT|PHYSCUT|LIVE|LOOP) +ГРУБО', ln)]


MOTION = 'phys,arm,held,door,sit,foot,live,loop'
try:
    if not os.path.exists(os.path.join(B, scene)): raise FileNotFoundError('нет сцены stickmen/_build/%s' % scene)
    if rq.get('only_stills') and rq.get('checks', True):               # последние правки: полный круг не нужен, но движение и физику перепроверяем всегда
        code, txt = run([scene, '--clipcheck', '--dbg', '../../_shared/_tools/allcheck.py', '--only', MOTION, '--out', rel(ck)] + extra, os.path.join(ck, 'motion.log'))
        done['motion'] = [ln.replace('ALLCHECK ', '', 1) for ln in txt.splitlines() if ln.startswith('ALLCHECK ') and 'отчёты' not in ln and 'ALLCHECK_END' not in ln]
        m = re.search(r'CLIP frames with hits: (\d+)', txt); done['clip'] = int(m.group(1)) if m else None
        done['gross'] = gross_of(txt) if 'ALLCHECK ИТОГ' in txt else None
    if rq.get('checks', True) and not rq.get('only_stills'):
        code, txt = run([scene, '--clipcheck', '--dbg', '../../_shared/_tools/allcheck.py', '--out', rel(ck)] + extra
                        + (['--stills', str(rq['stills'])] if rq.get('stills') and rq.get('checks_on_stills') else []), os.path.join(ck, 'allcheck.log'))
        done['summary'] = [ln.replace('ALLCHECK ', '', 1) for ln in txt.splitlines() if ln.startswith('ALLCHECK ') and 'отчёты' not in ln]
        m = re.search(r'CLIP frames with hits: (\d+)', txt); done['clip'] = int(m.group(1)) if m else None
        done['gross'] = gross_of(txt)
        if 'ALLCHECK ИТОГ' not in txt or code:                          # одна проверка упала — allcheck пишет это в итог и идёт дальше; превью всё равно делаем
            done['errors'].append('проверка не дошла до конца (код %s) — см. checks/allcheck.log: %s' % (code, txt[txt.rfind('Traceback'):][:400] if 'Traceback' in txt else ''))
    if rq.get('stills') and not done['errors']:
        out = os.path.join(d, 'stills')
        code, txt = run([scene, '--stills', str(rq['stills']), '--res', str(rq.get('res', 50)), '--samples', str(rq.get('samples', 12)), '--out', rel(out)] + extra,
                        os.path.join(ck, 'stills.log'))
        want = [int(x) for x in str(rq['stills']).split(',') if x.strip().isdigit()]
        fresh = {fn for dp, _, fs in os.walk(out) for fn in fs if fn.startswith('still_') and os.path.getmtime(os.path.join(dp, fn)) >= done['t0'] - 5}   # и в подпапке вида (bot/…)
        done['stills'] = sum(1 for f in want if 'still_%04d.png' % f in fresh)
        if code or done['stills'] < len(want): done['errors'].append('кадров-превью %d из %d (код %s) — см. checks/stills.log' % (done['stills'], len(want), code))
    if done['stills']:                                                   # лист кадров — сам (Аниматору только посмотреть и скопировать в preview_sheet.png)
        src_dir = os.path.join(d, 'stills')
        try:
            import pipeline; fixing = pipeline.state(d).get('stage') in ('черновик на исправлении', 'правки черновика ждут OK')
        except Exception: fixing = False
        if fixing and rq.get('stills'):                                  # правки черновика: на листе ТОЛЬКО заново снятые кадры (старые путали владельца, 2026-11-08)
            import shutil; src_dir = os.path.join(ck, 'fixed_stills'); shutil.rmtree(src_dir, ignore_errors=True); os.makedirs(src_dir)
            for dp, _, fs in os.walk(os.path.join(d, 'stills')):
                for fn in fs:
                    if fn in fresh and fn.startswith('still_'): shutil.copy2(os.path.join(dp, fn), os.path.join(src_dir, fn))
        r = subprocess.run([sys.executable, os.path.join(V, '_shared', '_tools', 'sheet.py'), src_dir, os.path.join(ck, 'sheet.png'),
                            '--labels', json.dumps(rq.get('labels') or {}, ensure_ascii=False)], capture_output=True, text=True, encoding='utf-8', errors='replace')
        done['sheet'] = os.path.exists(os.path.join(ck, 'sheet.png')) and r.returncode == 0
    rj = os.path.join(d, 'render.json')                                  # рецепт рендера — черновик, если Аниматор ещё не писал
    if not os.path.exists(rj):
        stem = os.path.splitext(scene)[0]; src = open(os.path.join(B, scene), encoding='utf-8', errors='replace').read()
        m = re.search(r'^ALLCHECK_END (\d+)', open(os.path.join(ck, 'allcheck.log'), encoding='utf-8', errors='replace').read() if os.path.exists(os.path.join(ck, 'allcheck.log')) else '', re.M) \
            or re.search(r'^END\s*=\s*(\d+)', src, re.M); asm = stem + '_assemble.py' if os.path.exists(os.path.join(B, stem + '_assemble.py')) else None
        if m and asm:
            json.dump({'scene': scene, 'end': int(m.group(1)), 'out': 'frames_' + stem, 'sub': '', 'draft_args': '--res 40 --samples 6', 'final_args': '--samples 24',
                       'assemble_draft': 'python3 %s {frames} %s_mix.wav ../drafts/%s/draft.mp4' % (asm, stem, film),
                       'assemble_final': 'python3 %s {frames} %s_mix.wav ../final/%s/%s.mp4 --upscale' % (asm, stem, film, film.split('_', 1)[1] if '_' in film else film),
                       'auto': 'черновик от офиса — проверь sub, микс и команды сборки'}, open(rj, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
            done['render_json'] = 'черновик'
except Exception as e:
    done['errors'].append(str(e)[:400])
try:                                                                     # для Ревьюера: что нашли автопроверки движения после ПОСЛЕДНИХ правок сцены
    if done.get('gross') is not None:
        with open(os.path.join(ck, 'gross.txt'), 'w', encoding='utf-8') as f:
            f.write('Автопроверки движения и физики, сцена %s, %s. Грубых: %d\n' % (scene, time.strftime('%d.%m %H:%M'), len(done['gross'])) + '\n'.join(done['gross']) + '\n')
except Exception as e: done['errors'].append('gross.txt: %s' % e)
done['t1'] = time.time()
json.dump(done, open(os.path.join(ck, 'done.json'), 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
