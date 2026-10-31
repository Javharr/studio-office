"""checkrun — проверки и кадры-превью ролика БЕЗ Claude: Аниматор кладёт заявку и заканчивает ответ, офис гоняет, будит его один раз с итогом
(ожидание очереди Мака / ноутбука / ПК не стоит токенов).
Заявка — stickmen/drafts/<ролик>/checks/request.json:
  {"scene": "bul.py", "stills": "1,30,98,140", "res": 50, "samples": 12, "args": "--props … --acts …" (по желанию), "checks": true, "only_stills": false}
usage: python3 checkrun.py <папка ролика>   (запускает worker.check_runner; итог — checks/done.json, логи — checks/allcheck.log, checks/stills.log)"""
import json, os, re, subprocess, sys, time

V = os.path.expanduser('~/projects/Videos'); B = os.path.join(V, 'stickmen', '_build'); VS = os.path.join(V, '_shared', '_tools', 'vstill.py')
d = os.path.abspath(sys.argv[1]); ck = os.path.join(d, 'checks'); film = os.path.basename(d)
rq_path = os.path.join(ck, 'request.json'); t_req = os.path.getmtime(rq_path); rq = json.load(open(rq_path, encoding='utf-8'))
rel = lambda p: os.path.relpath(p, B)
scene = os.path.basename(str(rq.get('scene', '')))
extra = str(rq.get('args') or '').split()
done = {'t_req': t_req, 't0': time.time(), 'scene': scene, 'summary': [], 'clip': None, 'stills': 0, 'errors': []}


def run(cmd, log):
    with open(log, 'w', encoding='utf-8') as f:
        r = subprocess.run([sys.executable, '-u', VS] + cmd, cwd=B, stdout=f, stderr=subprocess.STDOUT, timeout=3 * 3600)
    return r.returncode, open(log, encoding='utf-8', errors='replace').read()


try:
    if not os.path.exists(os.path.join(B, scene)): raise FileNotFoundError('нет сцены stickmen/_build/%s' % scene)
    if rq.get('checks', True) and not rq.get('only_stills'):
        code, txt = run([scene, '--clipcheck', '--dbg', '../../_shared/_tools/allcheck.py', '--out', rel(ck)] + extra
                        + (['--stills', str(rq['stills'])] if rq.get('stills') and rq.get('checks_on_stills') else []), os.path.join(ck, 'allcheck.log'))
        done['summary'] = [ln.replace('ALLCHECK ', '', 1) for ln in txt.splitlines() if ln.startswith('ALLCHECK ') and 'отчёты' not in ln]
        m = re.search(r'CLIP frames with hits: (\d+)', txt); done['clip'] = int(m.group(1)) if m else None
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
except Exception as e:
    done['errors'].append(str(e)[:400])
done['t1'] = time.time()
json.dump(done, open(os.path.join(ck, 'done.json'), 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
