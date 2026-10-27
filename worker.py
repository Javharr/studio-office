"""Сотрудники офиса на Маке: чат с сайта (или из Telegram) → Claude Code. Запускается передатчиком (pusher.py) в отдельном потоке.
Каждые 4 с забирает с облака новые сообщения (/api/inbox), по очереди запускает `claude -p` в папке сотрудника
(у каждого своя сессия — контекст сохраняется), ход работы и ответ шлёт обратно (/api/reply).
Кто есть кто — staff.py. Статистика — stats.json, лента событий — events.json (их показывает сайт).
Нужно: Claude Code на Маке вошёл в аккаунт (`claude` → /login). Лимиты тратятся с этого аккаунта."""
import glob, json, os, re, shutil, subprocess, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
from staff import DESKS, NEXT, HANDOFF_TO, VIDEOS as V

SESS = os.path.join(HERE, 'sessions.json'); AG = os.path.join(HERE, 'agents.json')
STATS = os.path.join(HERE, 'stats.json'); EVENTS = os.path.join(HERE, 'events.json')
WHO = 'Сайт · Mac'
HANDOFF = re.compile(r'^\s*ПЕРЕДАТЬ:\s*(\w+)\s*\|\s*([\w-]+)\s*\|\s*(.+)$', re.M)
DRAFTS = os.path.join(V, 'stickmen', 'drafts')
TIMEOUT = 45 * 60
# необратимое и «наружу» — только владелец в обычном чате
DENY = ['Bash(git push:*)', 'Bash(git reset --hard:*)', 'Bash(rm -rf:*)', 'Bash(rm -fr:*)', 'Bash(curl -X POST:*)', 'Bash(railway:*)', 'Bash(gh:*)',
        'Bash(sudo:*)', 'Bash(launchctl:*)', 'Bash(vrender stop:*)', 'WebFetch', 'mcp__computer-use__*']
lock = threading.Lock()
name = lambda d: DESKS[d][0]


def _load(p, d):
    try: return json.load(open(p, encoding='utf-8'))
    except Exception: return d


def event(text, kind='info', **kw):
    """лента «Сейчас в офисе» (сайт показывает последние)."""
    with lock:
        ev = _load(EVENTS, []); ev.append(dict(t=time.time(), text=text, kind=kind, **kw)); json.dump(ev[-80:], open(EVENTS, 'w', encoding='utf-8'), ensure_ascii=False)


def stat(desk, secs, what):
    with lock:
        st = _load(STATS, {}); d = st.setdefault(desk, {'done': 0, 'secs': 0, 'hist': []}); day = time.strftime('%Y-%m-%d')
        d['done'] += 1; d['secs'] += secs; d['hist'] = (d['hist'] + [[time.time(), what[:120]]])[-12:]
        days = st.setdefault('_days', {}); days.setdefault(day, {}); dept = DESKS[desk][1]; days[day][dept] = days[day].get(dept, 0) + 1
        for k in sorted(days)[:-30]: days.pop(k)
        json.dump(st, open(STATS, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)


def set_film(film, **kw):
    """drafts/<ролик>/office.json — этап ролика для сайта."""
    d = os.path.join(DRAFTS, film)
    if not film or not os.path.isdir(d): return
    p = os.path.join(d, 'office.json'); st = _load(p, {}); st.update(kw); st['since'] = time.time()
    json.dump(st, open(p, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)


def stage_ready(desk, film):
    """можно ли передавать дальше: у озвучки должны быть голоса."""
    if desk == 'voice': return bool(glob.glob(os.path.join(DRAFTS, film, 'golosa*.wav')))
    return True


def system_prompt(desk):
    nm, dept, cwd, rules, _ = DESKS[desk]
    targets = HANDOFF_TO.get(desk) or ((NEXT[desk],) if desk in NEXT else ())
    studio = dept == 'studio'
    p = f"""Ты — сотрудник «{nm}» в личном офисе владельца. Он пишет тебе с сайта офиса или из Telegram (часто с телефона).
Отвечай по-русски, коротко и по делу: что сделал, что дальше, что нужно от владельца. Работай в своей папке ({cwd}).
Владелец не видит твой экран и файлы — называй, где лежит результат.
Долгое запускай в фоне (nohup) и сразу отвечай, не жди окончания.
Нельзя: git push, удаление без возврата, отправка чего-либо во внешние сервисы, публикации, сдача заданий за владельца — если это нужно,
напиши владельцу, чтобы он сделал это сам. В офисе отмечаться не нужно — это делает сайт.
Твоя роль: {rules}"""
    if studio: p += "\nРаботай по CLAUDE.md и _docs проекта Videos. Превью сохраняй как drafts/<ролик>/preview_sheet.png — сайт сам покажет его владельцу."
    if targets:
        p += f"""
Когда твой этап готов и дальше работает другой сотрудник ({', '.join(f'{t} — {name(t)}' for t in targets)}), последней строкой ответа напиши ровно:
ПЕРЕДАТЬ: <кому> | <{'папка ролика в stickmen/drafts' if studio else 'название задачи латиницей или -'}> | <коротко, что ему сделать>
Передавай, только если твой этап действительно закончен{' (у озвучки — есть golosa.wav в папке ролика)' if studio else ''}. Сайт сам спросит владельца «начинать?»."""
    return p


def mark(desk, status, task=''):
    with lock:
        data = _load(AG, {}); dk = data.get(desk)
        if not isinstance(dk, dict) or 'status' in dk: dk = {}
        if status == 'idle': dk.pop(WHO, None)
        else: dk[WHO] = {'status': status, 'task': task, 'updated': time.time()}
        data[desk] = dk; json.dump(data, open(AG, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)


def short_tool(b):
    n = b.get('name', ''); i = b.get('input') or {}
    arg = i.get('command') or i.get('file_path') or i.get('pattern') or i.get('description') or ''
    return ('🔧 ' + n + (': ' + str(arg).replace('\n', ' ')[:90] if arg else ''))


def run_job(msg, post):
    desk = msg['desk']
    if desk not in DESKS: return post({'id': msg['id'], 'desk': desk, 'role': 'bot', 'text': '⚠️ Нет такого сотрудника.', 'final': True})
    nm, dept, cwd, _, chrome = DESKS[desk]
    os.makedirs(cwd, exist_ok=True)
    sess = _load(SESS, {}); sid = sess.get(desk)
    exe = shutil.which('claude') or os.path.expanduser('~/.local/bin/claude')
    cmd = [exe, '-p', msg['text'], '--output-format', 'stream-json', '--verbose', '--permission-mode', 'auto',
           '--append-system-prompt', system_prompt(desk), '--disallowedTools', *(DENY + ([] if chrome else ['mcp__claude-in-chrome__*']))]
    cmd += ['--chrome'] if chrome else ['--no-chrome']
    if cwd != V and dept == 'studio': cmd += ['--add-dir', V]
    if sid: cmd += ['--resume', sid]
    film = msg.get('film', '')
    if film and msg.get('kind') == 'take': set_film(film, desk=desk)            # ролик перешёл к этому столу
    if film and msg.get('kind') == 'ok': set_film(film, approved=True)          # владелец одобрил кадры
    mark(desk, 'work', msg['text'][:60]); event(f'{nm}: новая задача — {msg["text"][:70]}', 'start', desk=desk)
    t0 = time.time(); final, last_tool_post, handoffs, answer = None, 0, [], ''
    try:
        pr = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        killer = threading.Timer(TIMEOUT, pr.kill); killer.start()
        for line in pr.stdout:
            try: ev = json.loads(line)
            except Exception: continue
            if ev.get('session_id'): sess[desk] = ev['session_id']
            if ev.get('type') == 'assistant':
                for b in (ev.get('message') or {}).get('content') or []:
                    if b.get('type') == 'text' and b.get('text', '').strip():
                        for to, f, task in HANDOFF.findall(b['text']):
                            if to in DESKS and to != desk: handoffs.append((to, '' if f == '-' else f, task.strip()))
                        shown = HANDOFF.sub('', b['text']).strip()
                        if shown: answer = shown; post({'id': msg['id'], 'desk': desk, 'role': 'bot', 'text': shown})
                    elif b.get('type') == 'tool_use' and time.time() - last_tool_post > 8:   # ход работы, не чаще раза в 8 с
                        post({'id': msg['id'], 'desk': desk, 'role': 'tool', 'text': short_tool(b)}); last_tool_post = time.time()
            elif ev.get('type') == 'result':
                final = ev
        pr.wait(); killer.cancel()
    except Exception as e:
        final = {'is_error': True, 'result': 'не запустился Claude Code: %s' % e}
    with lock:
        s2 = _load(SESS, {}); s2[desk] = sess.get(desk); json.dump(s2, open(SESS, 'w', encoding='utf-8'), indent=1)
    err = None
    if final is None: err = 'работа прервана (таймаут %d мин или сбой)' % (TIMEOUT // 60)
    elif final.get('is_error'):
        r = str(final.get('result') or final.get('subtype') or 'ошибка')
        err = 'Claude Code на Маке не вошёл в аккаунт — набери в Терминале: claude, затем /login' if 'login' in r.lower() else r
    post({'id': msg['id'], 'desk': desk, 'role': 'bot', 'text': ('⚠️ ' + err) if err else '✅ Готово.', 'final': True})
    if not err: stat(desk, time.time() - t0, msg['text']); event(f'{nm}: готово — {msg["text"][:70]}', 'done', desk=desk)
    if not err and desk == 'voice' and not handoffs:                    # озвучка закончила, но этап не закрыт — сказать прямо
        for d in sorted(glob.glob(os.path.join(DRAFTS, '*', 'office.json'))):
            if _load(d, {}).get('desk') == 'voice' and not glob.glob(os.path.join(os.path.dirname(d), 'golosa*.wav')):
                f = os.path.basename(os.path.dirname(d))
                post({'desk': desk, 'role': 'bot', 'text': f'⚠️ Этап не закрыт: в stickmen/drafts/{f}/ нет golosa.wav, поэтому Аниматор не получил работу. '
                                                          'Напиши мне «собери golosa.wav и передай Аниматору».'})
    for to, f, task in handoffs[-1:]:                                  # следующий сотрудник спрашивает «начинать?»
        if f and not stage_ready(desk, f):
            post({'desk': desk, 'role': 'bot', 'text': f'⏸ Дальше не передаю: этап «{nm}» для {f} ещё не закончен (нет голосов).'}); continue
        post({'desk': to, 'role': 'bot', 'text': f'📨 {nm} передал работу{f" ({f})" if f else ""}:\n{task}\n\nНачинать?', 'ask': task, 'from': desk, 'film': f})
        event(f'{nm} → {name(to)}: {task[:60]}', 'handoff', desk=desk, to=to)
    mark(desk, 'idle')
    return answer or err


def loop(get, post):
    while True:
        try:
            for m in get('/api/inbox') or []:
                run_job(m, post)
        except Exception as e:
            print(time.strftime('%H:%M:%S'), 'worker:', e, flush=True)
        time.sleep(4)
