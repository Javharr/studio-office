"""Сотрудники офиса на Маке: чат с сайта (или из Telegram) → Claude Code. Запускается передатчиком (pusher.py) в отдельном потоке.
Каждые 4 с забирает с облака новые сообщения (/api/inbox) и запускает `claude -p` в папке сотрудника. У каждого стола своя очередь
и свой поток: разные сотрудники работают одновременно, задачи одного стола — по очереди (у каждого своя сессия — контекст сохраняется).
Ход работы и ответ шлёт обратно (/api/reply). Поменялся код офиса — дожидается, пока все закончат, и перезапускается сам.
Кто есть кто — staff.py. Статистика — stats.json, лента событий — events.json (их показывает сайт).
Нужно: Claude Code на Маке вошёл в аккаунт (`claude` → /login). Лимиты тратятся с этого аккаунта."""
import glob, json, os, queue, re, shutil, subprocess, sys, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
from staff import DESKS, MODELS, NEXT, HANDOFF_TO, TEAMS, VIDEOS as V
import pipeline

SESS = os.path.join(HERE, 'sessions.json'); AG = os.path.join(HERE, 'agents.json')
STATS = os.path.join(HERE, 'stats.json'); EVENTS = os.path.join(HERE, 'events.json'); ASKS = os.path.join(HERE, 'asks.json')
JOBS = os.path.join(HERE, 'jobs.json')   # задачи в работе — если офис упал посреди задачи, после запуска скажем об этом в чате
WHO = 'Сайт · Mac'
HANDOFF = re.compile(r'^\s*ПЕРЕДАТЬ:\s*(\w+)\s*\|\s*([\w-]+)\s*\|\s*(.+)$', re.M)
RENDERQ = re.compile(r'^\s*СПРОСИТЬ_РЕНДЕР:\s*([\w-]+)\s*\|\s*([^|\n]+?)\s*\|\s*(.+)$', re.M)
MACHINES = ['Mac + ПК + ноутбук', 'ПК + ноутбук', 'Mac + ПК', 'Только Mac', 'Только ПК', 'Только ноутбук']
DRAFTS = os.path.join(V, 'stickmen', 'drafts')
TIMEOUT = 45 * 60; TIMEOUT_LONG = {'animator': 90 * 60, 'animator2': 90 * 60}
# необратимое и «наружу» — только владелец в обычном чате
DENY = ['Bash(git push:*)', 'Bash(git reset --hard:*)', 'Bash(rm -rf:*)', 'Bash(rm -fr:*)', 'Bash(curl -X POST:*)', 'Bash(railway:*)', 'Bash(gh:*)',
        'Bash(sudo:*)', 'Bash(launchctl:*)', 'Bash(vrender stop:*)', 'WebFetch', 'mcp__computer-use__*']
lock = threading.Lock(); adv_lock = threading.Lock()
UPLOAD = None                                                           # передатчик ставит сюда загрузку картинки/видео в облако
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


def ask(post, d):
    """вопрос владельцу (кнопки на сайте) — запоминаем, чтобы прислать снова, если облако перезапустится."""
    post(d)
    with lock:
        a = [x for x in _load(ASKS, []) if not (x.get('desk') == d['desk'] and x.get('film') == d.get('film'))]
        a.append(d); json.dump(a[-30:], open(ASKS, 'w', encoding='utf-8'), ensure_ascii=False)


def answered(desk, film):
    with lock:
        a = _load(ASKS, []); b = [x for x in a if not (x.get('desk') == desk and (x.get('film') or '') == (film or ''))]
        if len(b) != len(a): json.dump(b, open(ASKS, 'w', encoding='utf-8'), ensure_ascii=False)


def repost(post):
    """облако перезапустилось (переписка пустая) — вернуть открытые вопросы (и их картинки/видео)."""
    for d in _load(ASKS, []):
        try:
            if d.get('media') and UPLOAD: UPLOAD(d['media'].split('&')[0])
            post(d)
        except Exception: pass


def notify(text, media=None):
    """вопрос или готовый результат → владельцу в Telegram (если бот настроен); media — путь к картинке/видео, придёт вместе с текстом."""
    try:
        sys.path.insert(0, os.path.join(HERE, 'integrations')); import telegram
        msg = text + '\n\nОтветь на сайте: https://studio-office-production.up.railway.app'
        telegram.send_media(media, msg) if media else telegram.send(msg)
    except Exception: pass


def busy(desk):
    m = [c for c in (_load(AG, {}).get(desk) or {}).values() if isinstance(c, dict) and time.time() - c.get('updated', 0) < 2400]
    return bool(m and m[0].get('status') == 'work')


def advance(post):
    """офис сам двигает ролик: готовы голоса → спросить Аниматора; готовы кадры → позвать владельца."""
    if not adv_lock.acquire(blocking=False): return                    # уже идёт в другом потоке
    try: _advance(post)
    finally: adv_lock.release()


def free(role, film=''):
    """свободный стол роли (Аниматор / Аниматор 2 …): не работает и не ждёт твоего ответа по другому ролику; все заняты — None."""
    asks = _load(ASKS, [])
    for k in TEAMS.get(role, (role,)):
        if k not in running and not busy(k) and not any(a.get('desk') == k and a.get('film') != film for a in asks): return k


def _advance(post):
    for d, ps in pipeline.films_in_work():
        f = os.path.basename(d); st = pipeline.status(d); title = pipeline.title_of(d)
        if ps['stage'] == 'озвучка' and st.get('script_ok') and st.get('desk') != 'voice' and st.get('asked') != 'voice' and free('voice', f):
            task = f'Голоса для «{title}»: сценарий stickmen/drafts/{f}/сценарий.md (реплики и подача — в нём)'
            ask(post, {'desk': 'voice', 'role': 'bot', 'text': f'📜 Сценарий «{title}» одобрен. Делать голоса?', 'ask': task, 'from': 'writer', 'film': f})
            pipeline.save_status(d, asked='voice'); event(f'Сценарист → Озвучка: сценарий «{title}» одобрен', 'handoff', desk='writer', to='voice')
            notify(f'📜 Сценарий «{title}» одобрен.\nОзвучка спрашивает: делать голоса?')
        elif ps['stage'] == 'сцена' and st.get('asked') not in TEAMS['animator']:
            who = free('animator', f)
            if not who: continue                                        # оба аниматора заняты — спросим, когда кто-то освободится
            task = f'Сцена и кадры-превью для «{title}»: сценарий stickmen/drafts/{f}/сценарий.md, голоса stickmen/drafts/{f}/golosa.wav'
            ask(post, {'desk': who, 'role': 'bot', 'text': f'🎙 Голоса для «{title}» готовы. Делать сцену и кадры-превью?', 'ask': task, 'from': 'voice', 'film': f})
            pipeline.save_status(d, asked=who); event(f'Озвучка → {name(who)}: голоса «{title}» готовы', 'handoff', desk='voice', to=who)
            notify(f'🎙 Голоса для «{title}» готовы.\n{name(who)} спрашивает: делать сцену и кадры-превью?')
        elif ps.get('needs_ok'):                                         # кадры-превью / черновое видео → показать владельцу, ждать «Ок»
            show_review(post, d, ps['review'], st, title)


REVIEW = {  # что показать: файл, вопрос, что будет после «Ок»
    'preview': ('preview_sheet.png', '🎬 Кадры-превью «{t}» готовы — посмотри.', 'Нажми «Ок» — сделаю черновое видео. Нужны правки — «Поправить».'),
    'draft': ('draft.mp4', '🎞 Черновое видео «{t}» готово — посмотри.', 'Нажми «Ок» — запущу финальный рендер. Нужны правки — «Поправить».'),
}


def show_review(post, d, kind, st, title):
    """кадры-превью или черновик → сообщение с картинкой/видео и кнопками «Ок / Поправить» в чат аниматора + Telegram. Каждую версию — один раз."""
    fn, q, after = REVIEW[kind]; path = os.path.join(d, fn); f = os.path.basename(d)
    mt = int(os.path.getmtime(path))
    if st.get('shown_' + kind) == mt: return
    who = st.get('desk') if st.get('desk') in TEAMS['animator'] else 'animator'
    url = '/file?p=' + os.path.relpath(path, V)
    try:
        if UPLOAD: UPLOAD(url)
    except Exception as e: print('upload:', e, flush=True)
    ask(post, {'desk': who, 'role': 'bot', 'text': q.format(t=title) + '\n' + after, 'ask': title, 'from': who, 'film': f,
               'review': kind, 'media': url + '&v=%d' % mt})
    pipeline.save_status(d, **{'shown_' + kind: mt})
    event(f'{name(who)}: {"кадры-превью" if kind == "preview" else "черновик"} «{title}» ждёт твой OK', 'ask', desk=who)
    notify(q.format(t=title) + '\n' + after, path)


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
Нельзя: git push, удаление без возврата, публикации, отправка данных владельца в чужие сервисы, сдача заданий за владельца — если это нужно,
напиши владельцу, чтобы он сделал это сам. Инструменты твоей роли (у Озвучки — AI Studio в Chrome) — можно.
Передать работу коллеге по офису — это не внешний сервис, а обычная часть процесса. В офисе отмечаться не нужно — это делает сайт.
Твоя роль: {rules}"""
    if studio: p += ("\nРаботай по CLAUDE.md и _docs проекта Videos. Кадры-превью — drafts/<ролик>/preview_sheet.png, черновое видео — drafts/<ролик>/draft.mp4: "
                     "офис сам покажет их владельцу (сайт + Telegram) с кнопками «Ок / Поправить».")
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
    if desk in MODELS: cmd += ['--model', MODELS[desk][0], '--effort', MODELS[desk][1]]
    if sid: cmd += ['--resume', sid]
    film = msg.get('film', '')
    answered(desk, film)
    if film and msg.get('kind') == 'take': set_film(film, desk=desk)            # ролик перешёл к этому столу
    if film and msg.get('kind') == 'ok': set_film(film, approved=True)          # владелец нажал «Ок» под кадрами-превью
    if film and msg.get('kind') == 'draft_ok': set_film(film, draft_ok=True)    # … под черновым видео
    mark(desk, 'work', msg['text'][:60]); event(f'{nm}: новая задача — {msg["text"][:70]}', 'start', desk=desk)
    t0 = time.time(); final, last_tool_post, handoffs, answer, renderq = None, 0, [], '', []
    try:
        pr = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)   # фоновый рендер переживёт перезапуск офиса
        killer = threading.Timer(TIMEOUT_LONG.get(desk, TIMEOUT), pr.kill); killer.start()
        for line in pr.stdout:
            try: ev = json.loads(line)
            except Exception: continue
            if ev.get('session_id'): sess[desk] = ev['session_id']
            if ev.get('type') == 'assistant':
                for b in (ev.get('message') or {}).get('content') or []:
                    if b.get('type') == 'text' and b.get('text', '').strip():
                        for to, f, task in HANDOFF.findall(b['text']):
                            if to in DESKS and to != desk: handoffs.append((to, '' if f == '-' else f, task.strip()))
                        renderq += RENDERQ.findall(b['text'])
                        shown = RENDERQ.sub('', HANDOFF.sub('', b['text'])).strip()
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
    if final is None: err = 'работа прервана (таймаут %d мин или сбой)' % (TIMEOUT_LONG.get(desk, TIMEOUT) // 60)
    elif final.get('is_error'):
        r = str(final.get('result') or final.get('subtype') or 'ошибка')
        err = 'Claude Code на Маке не вошёл в аккаунт — набери в Терминале: claude, затем /login' if 'login' in r.lower() else r
    post({'id': msg['id'], 'desk': desk, 'role': 'bot', 'text': ('⚠️ ' + err) if err else '✅ Готово.', 'final': True})
    if not err: stat(desk, time.time() - t0, msg['text']); event(f'{nm}: готово — {msg["text"][:70]}', 'done', desk=desk)
    if dept == 'studio':
        try: advance(post)
        except Exception as ex: print('advance:', ex, flush=True)
    for f, kind, what in renderq[-1:]:                                 # где рендерить — решает владелец, но только после «Ок»
        ps = pipeline.state(os.path.join(DRAFTS, f)) if os.path.isdir(os.path.join(DRAFTS, f)) else {}
        if ps.get('needs_ok'):
            post({'desk': desk, 'role': 'bot', 'text': '⏸ Где рендерить, спрошу после твоего «Ок» на ' + ('кадры-превью' if ps['review'] == 'preview' else 'черновое видео') + ' — они выше.'})
            continue
        ask(post, {'desk': desk, 'role': 'bot', 'text': f'🖥 Где рендерить {kind.strip()} «{f}»?\n{what.strip()}', 'ask': what.strip(), 'from': desk, 'film': f,
                   'options': MACHINES, 'render': kind.strip()})
        notify(f'🖥 {nm} спрашивает, где рендерить {kind.strip()} «{f}»: Mac, ПК или ноутбук.')
        event(f'{nm} спрашивает, где рендерить «{f}»', 'ask', desk=desk)
    for to, f, task in handoffs[-1:]:                                  # следующий сотрудник спрашивает «начинать?»
        to = next((k for r, team in TEAMS.items() if to in team for k in [free(r, f)] if k), to)   # двое на роль — свободному
        if f and not stage_ready(desk, f):
            post({'desk': desk, 'role': 'bot', 'text': f'⏸ Дальше не передаю: этап «{nm}» для {f} ещё не закончен (нет голосов).'}); continue
        if f and pipeline.status(os.path.join(DRAFTS, f)).get('asked') == to: continue      # офис уже спросил сам
        ask(post, {'desk': to, 'role': 'bot', 'text': f'📨 {nm} передал работу{f" ({f})" if f else ""}:\n{task}\n\nНачинать?', 'ask': task, 'from': desk, 'film': f})
        if f and os.path.isdir(os.path.join(DRAFTS, f)): pipeline.save_status(os.path.join(DRAFTS, f), asked=to)
        notify(f'📨 {nm} передал работу → {name(to)}: {task[:200]}\nНачинать?')
        event(f'{nm} → {name(to)}: {task[:60]}', 'handoff', desk=desk, to=to)
    mark(desk, 'idle')
    return answer or err


queues, running = {}, set()                                          # стол → очередь задач; столы, которые сейчас работают


def jobs(add=None, drop=None):
    with lock:
        j = _load(JOBS, {})
        if add: j[add['id']] = {'desk': add['desk'], 'text': add['text'][:80]}
        if drop: j.pop(drop, None)
        json.dump(j, open(JOBS, 'w', encoding='utf-8'), ensure_ascii=False)
        return j


def desk_loop(desk, q, post):
    while True:
        m = q.get(); running.add(desk)
        try: run_job(m, post)
        except Exception as e:
            print(time.strftime('%H:%M:%S'), 'job:', e, flush=True); mark(desk, 'idle')
            post({'id': m['id'], 'desk': desk, 'role': 'bot', 'text': '⚠️ Сбой: %s' % e, 'final': True})
        finally: running.discard(desk); jobs(drop=m['id'])


def dispatch(m, post):
    desk = m.get('desk')
    if desk not in queues:
        queues[desk] = queue.Queue(); threading.Thread(target=desk_loop, args=(desk, queues[desk], post), daemon=True).start()
    jobs(add=m)                                                         # запомнить до конца: упадём — скажем «напиши ещё раз»
    if desk in running or not queues[desk].empty():
        post({'id': m['id'], 'desk': desk, 'role': 'tool', 'text': f'⏳ {DESKS[desk][0] if desk in DESKS else desk}: сначала закончу прошлую задачу, эта — следующая.'})
    queues[desk].put(m)


def code_mtime():
    return max(os.path.getmtime(f) for f in glob.glob(os.path.join(HERE, '*.py')) + glob.glob(os.path.join(HERE, 'integrations', '*.py')))


def loop(get, post):
    last, code = 0, code_mtime()
    for mid, j in jobs().items():                                       # офис упал посреди задачи
        post({'id': mid, 'desk': j['desk'], 'role': 'bot', 'text': '⚠️ Офис на Маке перезапустился посреди этой задачи — напиши ещё раз, если она ещё нужна.', 'final': True})
        mark(j['desk'], 'idle'); jobs(drop=mid)
    while True:
        try:
            if code_mtime() != code:                                    # новый код: новых задач не берём, ждём всех и перезапускаемся
                if not running and all(q.empty() for q in queues.values()):
                    print(time.strftime('%H:%M:%S'), 'код обновился — перезапуск', flush=True)
                    os.execv(sys.executable, [sys.executable] + sys.argv)
            else:
                for m in get('/api/inbox') or []:
                    dispatch(m, post)
            if time.time() - last > 30:                                     # файлы могли появиться и без офиса (обычный чат)
                last = time.time(); advance(post)
        except Exception as e:
            print(time.strftime('%H:%M:%S'), 'worker:', e, flush=True)
        time.sleep(4)
