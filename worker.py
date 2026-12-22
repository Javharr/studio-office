"""Сотрудники офиса на Маке: чат с сайта (или из Telegram) → Claude Code. Запускается передатчиком (pusher.py) в отдельном потоке.
Каждые 4 с забирает с облака новые сообщения (/api/inbox) и запускает `claude -p` в папке сотрудника. У каждого стола своя очередь
и свой поток: разные сотрудники работают одновременно, задачи одного стола — по очереди (у каждого своя сессия — контекст сохраняется).
Ход работы и ответ шлёт обратно (/api/reply). Вывод claude пишется в logs/<стол>-<id>.jsonl, офис читает его оттуда: ответил сотрудник —
стол свободен, даже если процесс ещё ждёт фоновую задачу (рендер, сторож); её продолжение тоже придёт в чат (bg.json — за кем следим,
переживает перезапуск офиса). Поменялся код офиса — дожидается, пока все закончат, и перезапускается сам.
Кто есть кто — staff.py. Статистика — stats.json, лента событий — events.json (их показывает сайт).
Нужно: Claude Code на Маке вошёл в аккаунт (`claude` → /login). Лимиты тратятся с этого аккаунта."""
import glob, json, os, queue, re, shutil, subprocess, sys, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
from staff import DESKS, MODELS, NEXT, HANDOFF_TO, TEAMS, VIDEOS as V, ACC2, ACC2_DESKS, SHORT_COVERS, LONG_ANIMS, SOLO as SOLO_RULES, VOICE as VOICE_RULES
import pipeline
import renders
import longs
import lapq
import plat
from staff import NODE, is_lap as staff_is_lap
STUDIO_DEPTS = ('studio', 'long', 'lap', 'lab')                               # комнаты, где делают ролики (ноутбук — та же студия, другая машина)
LAPNODE = NODE == 'lap'                                                # второй офис (ноутбук): только конвейер ролика — без Сценариста, ПМ, дизайнеров, обложек, лонгов и очереди рендера

SESS = os.path.join(HERE, 'sessions.json'); AG = os.path.join(HERE, 'agents.json')
STATS = os.path.join(HERE, 'stats.json'); EVENTS = os.path.join(HERE, 'events.json'); ASKS = os.path.join(HERE, 'asks.json')
PAUSED = os.path.join(HERE, 'paused.json')   # задачи, прерванные лимитом Claude: продолжим сами после сброса
JOBS = os.path.join(HERE, 'jobs.json')   # задачи в работе — если офис упал посреди задачи, после запуска скажем об этом в чате
LOGS = os.path.join(HERE, 'logs'); BG = os.path.join(HERE, 'bg.json')   # вывод claude по задачам; процессы, за которыми следим
BG_MAX = 8 * 3600                                                     # ответил, но ждёт фоновую задачу (рендер, сторож) — не дольше 8 ч
WHO = 'Сайт · ноутбук' if NODE == 'lap' else 'Сайт · Mac'
HANDOFF = re.compile(r'^\s*ПЕРЕДАТЬ:\s*(\w+)\s*\|\s*([\w-]+)\s*\|\s*(.+)$', re.M)
RENDERQ = re.compile(r'^\s*СПРОСИТЬ_РЕНДЕР:\s*([\w-]+)\s*\|\s*([^|\n]+?)\s*\|\s*(.+)$', re.M)
MACHINES = ['Mac + ПК + ноутбук', 'ПК + ноутбук', 'Mac + ПК', 'Только Mac', 'Только ПК', 'Только ноутбук']
DRAFTS = os.path.join(V, 'stickmen', 'drafts')
TIMEOUT = 45 * 60; TIMEOUT_LONG = {k: 90 * 60 for k in TEAMS['animator']}
# необратимое и «наружу» — только владелец в обычном чате
DENY = ['Bash(git push:*)', 'Bash(git reset --hard:*)', 'Bash(rm -rf:*)', 'Bash(rm -fr:*)', 'Bash(curl -X POST:*)', 'Bash(railway:*)', 'Bash(gh:*)',
        'Bash(sudo:*)', 'Bash(launchctl:*)', 'Bash(vrender stop:*)', 'WebFetch', 'mcp__computer-use__*']
lock = threading.Lock(); adv_lock = threading.Lock()
ENQUEUE = None                                                          # передатчик: поставить задачу столу другой машины (ноутбук)
LAP_SSH = os.environ.get('OFFICE_LAP_SSH', 'laprender'); LAP_V = 'C:/Videos'   # второй офис: как до него добраться и где там проект
UPLOAD = None                                                           # передатчик ставит сюда загрузку картинки/видео в облако
PROCS = {}                                                              # pid → Popen процессов claude, запущенных этим офисом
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


def notify_ready(d, title):
    """ролик готов полностью → в Telegram комплект для выкладки: финальное видео, обложка и описание (владелец 2026-11-23:
    «чтобы в телеграм отправлялся финал видео готовых, его превью и описание»). Описание — отдельным сообщением, чтобы копировалось одним нажатием."""
    try:
        import html
        fin = pipeline.final_dir(d); mp4 = pipeline.final_mp4(d)
        cv = next((x for x in ([os.path.join(fin, 'cover.jpg')] + sorted(glob.glob(os.path.join(fin, '*collage*.jpg'))) if fin else []) if os.path.exists(x)), None)
        desc = next((open(x, encoding='utf-8').read().strip() for x in ([os.path.join(fin, 'описание.txt')] if fin else []) + [os.path.join(d, 'описание.txt')] if os.path.exists(x)), '')
        head = f'✅ «{title}» готов полностью. Можно выкладывать.'
        if not mp4 or pipeline.long_of(d): return notify(head)                 # лонги: финальные видео в Telegram не шлём (владелец 2026-11-23) — только текст
        notify(head + f'\n🎬 Финальное видео — {duration(mp4):.0f} с, {os.path.getsize(mp4) / 1e6:.0f} МБ, файлом без сжатия.', mp4, as_file=True)
        sys.path.insert(0, os.path.join(HERE, 'integrations')); import telegram
        if cv: telegram.send_media(cv, f'🖼 Обложка «{title}»' + ('' if os.path.basename(cv) == 'cover.jpg' else ' (коллаж — отдельной обложки нет)'), telegram.TEAM, as_file=True)
        if desc: telegram.send(f'📝 Описание «{html.escape(title)}» — нажми на текст, чтобы скопировать:\n\n<code>{html.escape(desc[:3500])}</code>', None, telegram.TEAM)
        print(time.strftime('%H:%M:%S'), 'telegram: комплект готового ролика |', title, '| обложка' if cv else '| без обложки', '| описание' if desc else '| без описания', flush=True)
    except Exception as e: print(time.strftime('%H:%M:%S'), 'telegram (готовый ролик): ошибка —', e, flush=True)


def set_film(film, **kw):
    """drafts/<ролик>/office.json — этап ролика для сайта."""
    d = os.path.join(DRAFTS, film)
    if not film or not os.path.isdir(d): return
    p = os.path.join(d, 'office.json'); st = _load(p, {})
    if kw.get('draft_ok') and not st.get('draft_ok'): kw = dict(kw, final_due=time.time())   # черновик одобрен — ждём финал в очереди (final_lost)
    st.update(kw); st['since'] = time.time()
    json.dump(st, open(p, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)


def published(film):
    return bool(film) and bool(pipeline.status(os.path.join(DRAFTS, os.path.basename(film))).get('published'))


def ask(post, d):
    """вопрос владельцу (кнопки на сайте) — запоминаем, чтобы прислать снова, если облако перезапустится."""
    if published(d.get('film')): return                               # ролик уже на YouTube — спрашивать не о чем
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
        if published(d.get('film')): answered(d['desk'], d['film']); continue
        try:
            if d.get('media') and UPLOAD: UPLOAD(d['media'].split('&')[0])
            post(d)
        except Exception: pass


def notify(text, media=None, as_file=False):
    """вопрос или готовый результат → владельцу в Telegram (если бот настроен); media — путь к картинке/видео, придёт вместе с текстом."""
    try:
        sys.path.insert(0, os.path.join(HERE, 'integrations')); import telegram
        msg = text + '\n\nОтветь на сайте: https://studio-office-production.up.railway.app'
        r = telegram.send_media(media, msg, telegram.TEAM, as_file) if media else telegram.send(msg, None, telegram.TEAM)   # владельцу и брату
        print(time.strftime('%H:%M:%S'), 'telegram:', 'ушло' if r and r.get('ok') else 'НЕ ушло', '|', text[:60].replace('\n', ' '), '|', os.path.basename(media) if media else '', flush=True)
    except Exception as e: print(time.strftime('%H:%M:%S'), 'telegram: ошибка —', e, flush=True)


def busy(desk):
    m = [c for c in (_load(AG, {}).get(desk) or {}).values() if isinstance(c, dict) and time.time() - c.get('updated', 0) < 2400]
    return bool(m and m[0].get('status') == 'work')


def finalize_film(d, f, title, who, mp4, post):
    """монтаж без Claude (finalize.py): Whisper против реплик, коллаж, описание, строка в README. Монтажёра зовём, только если что-то не так."""
    try:
        r = subprocess.run([sys.executable, os.path.join(HERE, 'finalize.py'), d], capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=1200)
        res = json.loads((r.stdout.strip().splitlines() or ['{}'])[-1])
    except Exception as e: res = {'ok': False, 'problems': ['finalize.py: %s' % e]}
    fin = os.path.dirname(mp4); rel = os.path.relpath(fin, V)
    if res.get('ok'):
        try: desc = open(os.path.join(fin, 'описание.txt'), encoding='utf-8').read().strip()
        except OSError: desc = ''
        post({'desk': who, 'role': 'bot', 'film': f, 'text': f'✅ «{title}»: Whisper узнал все реплики ({res.get("lines")}), коллаж и описание готовы ({rel}).\n\n{desc}'})
        event(f'Монтаж «{title}» — готово (без Claude)', 'done', desk=who)
        return
    dispatch({'id': 'ed%d' % (time.time() * 1000), 'desk': who, 'film': f, 'kind': 'take',
              'text': f'Финал «{title}» собран: {os.path.relpath(mp4, V)}. Офис уже сделал автоматически: коллаж, описание.txt, whisper.txt ({rel}). '
                      f'Но есть проблема: ' + '; '.join(res.get('problems') or ['?']) + '. Разберись только с ней (послушай реплику / поправь описание), '
                      f'потом допиши строку в stickmen/final/README.md (папка {os.path.basename(fin)}).'}, post)


def api_refresh():
    """справочник библиотеки _shared/API.md — пересобрать, если код библиотеки новее (Аниматоры ищут там, а не grep по коду)."""
    api = os.path.join(V, '_shared', 'API.md'); t = os.path.getmtime(api) if os.path.exists(api) else 0
    src = [os.path.join(V, 'stickmen', '_build', n) for n in ('blocky_lib.py', 'blocky_fx.py', 'ui_icons.py')] + \
          glob.glob(os.path.join(V, '_shared', '*', '*.py')) + glob.glob(os.path.join(V, '_shared', '*', '*', 'паспорт.md'))
    if any(os.path.getmtime(f) > t for f in src if os.path.exists(f) and '_tools' not in f):
        subprocess.run([sys.executable, os.path.join(V, '_shared', '_tools', 'make_api.py')], capture_output=True, timeout=120)


def check_runner(post):
    """Аниматор положил drafts/<ролик>/checks/request.json — офис сам гоняет все проверки и кадры-превью (checkrun.py, без Claude)
    и будит Аниматора ОДИН раз с итогом: ожидание очереди машин не стоит токенов."""
    for rq in glob.glob(os.path.join(DRAFTS, '*', 'checks', 'request.json')):
        ck = os.path.dirname(rq); d = os.path.dirname(ck); film = os.path.basename(d)
        if time.time() - os.path.getmtime(rq) < 20: continue                # ещё пишет
        t_req = os.path.getmtime(rq); run_p = os.path.join(ck, 'run.json'); done_p = os.path.join(ck, 'done.json')
        done = _load(done_p, {}); run = _load(run_p, {})
        if done.get('t_req') == t_req:
            if done.get('told'): continue
            anim = renders.anim_of(film); title = pipeline.title_of(d); rel = os.path.relpath(d, V)
            lines = '\n'.join('• ' + x for x in done.get('summary') or []) or '• (проверки не запускались)'
            rnd_p = os.path.join(ck, 'rounds.json'); ran = bool(done.get('summary') or done.get('stills') or done.get('motion'))
            rnd = _load(rnd_p, {}).get('n', 0) + ran                     # сцена так и не запустилась (очередь, тайм-аут) — это не круг проверок (02.12)
            if ran: json.dump({'n': rnd, 't': time.time()}, open(rnd_p, 'w'))
            rnd = max(rnd, 1)
            last_round = rnd >= 2
            how = (f'Это {rnd}-й круг проверок — ПОСЛЕДНИЙ. Исправь только ОБЯЗАТЕЛЬНОЕ (заметно зрителю): персонаж сквозь мебель / другого персонажа '
                   f'(строки CLIP с частями тела), обрезанный краем кадра ГЛАВНЫЙ герой шутки (FRAMECUT) и грубые находки движения (SIT / FOOT / PHYSCUT ГРУБО, список выше). Остальные находки (предмет мелковат, лицо в профиль, '
                   f'двери, мелкие касания предметов) — НЕ гоняй по кругу: перечисли, что осталось, в {rel}/fixes_left.md. Потом скопируй checks/sheet.png в preview_sheet.png '
                   f'(свой *_sheet.py не пиши), проверь render.json и закончи ответ — офис отдаст Ревьюеру и владельцу. Новый request.json НЕ клади (только если поправил обязательное и нужны новые кадры: '
                   f'тогда "only_stills": true — офис заодно сам перепроверит движение и физику).' if last_round else
                   f'Это {rnd}-й круг проверок (всего их 2). ОБЯЗАТЕЛЬНО исправь: персонаж сквозь мебель / другого персонажа (CLIP с частями тела) и обрезанный '
                   f'краем кадра главный герой шутки (FRAMECUT), грубые находки движения и физики (SIT / FOOT / PHYSCUT ГРУБО, список выше). Остальное — подсказки: поправь, что быстро и заметно, не добивайся нуля. Потом положи request.json заново.')
            gross = done.get('gross') or []
            gtxt = ('\n‼️ Движение и физика — грубых %d (ОБЯЗАТЕЛЬНО исправить, Ревьюер по кадрам их не видит и получит этот список):\n' % len(gross)
                    + '\n'.join('  ' + x for x in gross[:12]) + ('\n  … ещё %d — checks/gross.txt' % (len(gross) - 12) if len(gross) > 12 else '')
                    + '\nТак задумано (прыжок, падение, гэг) — не правь, а запиши в сцене SIT_OK / FOOT_OK / PHYS_OK с кадрами и одной строкой причины в fixes_left.md.') if gross else ''
            errs = '\n'.join('⚠️ ' + x for x in done.get('errors') or [])
            try: oldv = [x.strip() for x in open(os.path.join(ck, 'allcheck.log'), encoding='utf-8', errors='replace') if x.startswith('OLDVER')]
            except OSError: oldv = []
            if oldv: gtxt += ('\n‼️ СТАРЫЕ ВЕРСИИ — %d (владелец 2026-11-13: «почему новые видео из старых персонажей»; ОБЯЗАТЕЛЬНО заменить на v2 до кадров владельцу, '
                              'после замены посмотреть пересечения новых деталей):\n' % len(oldv) + '\n'.join('  ' + x for x in oldv[:14])
                              + '\nСценарий сам просит прежнюю версию — строка в сцене «# V2_OK: имя» и причина в fixes_left.md.')
            dispatch({'id': 'ck%d' % (time.time() * 1000), 'desk': anim, 'film': film, 'kind': 'take', 'text':
                f'Офис прогнал проверки и кадры-превью «{title}» (заявка {rel}/checks/request.json, {(done.get("t1", 0) - done.get("t0", 0)) / 60:.0f} мин):\n'
                f'• пересечения (--clipcheck): кадров с касаниями {done.get("clip")}\n{lines}\n'
                f'• кадров-превью: {done.get("stills", 0)} → {rel}/stills/' + (f'; лист уже собран: {rel}/checks/sheet.png' if done.get('sheet') else '')
                + (f'; render.json — черновик от офиса, проверь' if done.get('render_json') else '') + f'{gtxt}\n{errs}\n'
                f'Подробности — {rel}/checks/allcheck.log (строки CLIP, FRAMECUT, PROPCUT, ACTCUT, FACECUT, PHYSCUT, DOOR, SIT, FOOT, OLDVER, LIVE, LOOP) и отчёты *.json там же. '
                f'{how} Сам vstill не запускай и не жди. Всё обязательное чисто уже сейчас — сразу: посмотри checks/sheet.png и скопируй его в preview_sheet.png (свой *_sheet.py не пиши; подписи — "labels" в request.json), проверь render.json, '
                f'закончи ответ (офис отдаст Ревьюеру).'}, post)
            done['told'] = time.time(); json.dump(done, open(done_p, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
            event(f'Офис: проверки и превью «{title}» готовы → {name(anim)}', 'handoff', desk='studio', to=anim)
            continue
        if run.get('t_req') == t_req and run.get('pid') and pid_alive(run['pid']): continue      # уже гоняет (переживает перезапуск офиса)
        if run.get('t_req') == t_req:                                    # гонял и умер без итога — не крутим по кругу, сообщим Аниматору
            json.dump({'t_req': t_req, 't0': run.get('t', 0), 't1': time.time(), 'errors': ['checkrun.py упал — см. checks/checkrun.out']},
                      open(done_p, 'w', encoding='utf-8'), ensure_ascii=False); continue
        if run.get('pid') and run.get('t_req') != t_req and pid_alive(run['pid']):               # заявка новее, а старый прогон ещё в очереди — снять, чтобы не занимал её дважды
            try: plat.kill(run['pid'], tree=True)
            except Exception as e: print(time.strftime('%H:%M:%S'), 'checkrun kill:', e, flush=True)
        anim = renders.anim_of(film)
        pr = subprocess.Popen([sys.executable, os.path.join(HERE, 'checkrun.py'), d], cwd=HERE, **plat.NEWGRP,
                              env=dict(os.environ, OFFICE_DESK=anim, OFFICE_FILM=film), stdout=open(os.path.join(ck, 'checkrun.out'), 'w'), stderr=subprocess.STDOUT)
        PROCS[pr.pid] = pr; json.dump({'t_req': t_req, 'pid': pr.pid, 't': time.time()}, open(run_p, 'w'))
        event(f'Офис: гоняю проверки и превью «{pipeline.title_of(d)}» за {name(anim)}', 'start', desk='studio')


def advance(post):
    """офис сам двигает ролик: готовы голоса → спросить Аниматора; готовы кадры → позвать владельца."""
    if not adv_lock.acquire(blocking=False): return                    # уже идёт в другом потоке
    try: _advance(post)
    finally: adv_lock.release()


ACC_LIM = os.path.join(HERE, 'acc_limit.json')                         # {'acc2': время сброса} — второй аккаунт упёрся в лимит


def acc2_limited():
    return _load(ACC_LIM, {}).get('acc2', 0) > time.time()


def acc_of(desk):
    """на каком аккаунте Claude запускать стол: второй — для ACC2_DESKS; пока он в лимите, Ревьюеры / Монтажёры / Сценарист — на основном
    (без Ревьюера ролики встанут), а Аниматор 3 и дизайнеры ждут сброса."""
    if desk not in ACC2_DESKS: return 'main'
    if acc2_limited() and not desk.startswith(('animator', 'designer')): return 'main'
    return 'acc2'


def free(role, film=''):
    """свободный стол роли (Аниматор / Аниматор 2 …): не работает и не ждёт твоего ответа по другому ролику; все заняты — None."""
    asks = _load(ASKS, []); lg = bool(pipeline.long_of(film)); ok = []
    for k in TEAMS.get(role, (role,)):
        if role == 'animator' and (k in LONG_ANIMS) != lg: continue      # эпизоды лонга — только Аниматору лонгов, шорты — только остальным
        if k in ACC2_DESKS and acc_of(k) == 'acc2' and acc2_limited(): continue   # его аккаунт в лимите — новых роликов не даём
        if k not in running and not busy(k) and not any(a.get('desk') == k and a.get('film') != film for a in asks): ok.append(k)
    if len(ok) < 2: return ok[0] if ok else None
    load = {k: 0 for k in ok}                                            # свободных несколько — тому, кто ведёт меньше незаконченных роликов (2026-11-16: на ноутбуке все три ролика достались одному Аниматору)
    for d in glob.glob(os.path.join(DRAFTS, '*', 'office.json')):
        try:
            k = _load(d, {}).get('desk')
            if k in load and os.path.basename(os.path.dirname(d)) != film and pipeline.state(os.path.dirname(d)).get('stage') != 'готово': load[k] += 1
        except Exception: pass
    return min(ok, key=lambda k: load[k])


def _advance(post):
    for a in _load(ASKS, []):                                           # кадры / черновик одобрены словами (pipeline.py frames-ok …) — карточку закрыть
        fd = os.path.join(DRAFTS, a.get('film') or '-')
        if a.get('review') and os.path.isdir(fd):
            ps = pipeline.state(fd)
            if not (ps['needs_ok'] and ps.get('review') == a['review']):
                post({'desk': a['desk'], 'close_ask': a['film'], 'review': a['review']}); answered(a['desk'], a['film'])
        elif a.get('options') and os.path.isdir(fd) and pipeline.state(fd).get('review') == 'preview':   # «где рендерить» до одобрения кадров — убрать
            post({'desk': a['desk'], 'close_ask': a['film'], 'review': None}); answered(a['desk'], a['film'])
    fw = list(pipeline.films_in_work())
    staff_ = set(TEAMS['voice']) | set(TEAMS['animator']) | set(TEAMS.get('reviewer', ())) | set(TEAMS['editor'])
    active = [os.path.basename(d) for d, ps in fw if not pipeline.long_of(d) and 2 <= ps['stage_i'] <= 4 and ps['stage'] not in ('монтаж: проверка и описание', 'готово')
              and (pipeline.status(d).get('desk') in staff_ or pipeline.status(d).get('asked') in staff_)]
    for d, ps in fw:
        f = os.path.basename(d); st = pipeline.status(d); title = pipeline.title_of(d)
        if ps['stage'] == 'озвучка' and st.get('script_ok') and not LAPNODE and pipeline.solo_fit(f):   # новый шорт → одному Аниматору целиком (solo_tick)
            solo_mark(f); continue
        if ps['stage'] == 'озвучка' and st.get('script_ok') and st.get('desk') not in TEAMS['voice'] and st.get('asked') not in TEAMS['voice']:
            if pipeline.long_of(f):                                     # эпизод лонга: план одобрен, эпизоды по порядку, не больше LONG_ACTIVE за раз
                if not long_turn(f, fw): continue
            elif len(active) >= MAX_ACTIVE: continue                     # уже MAX_ACTIVE роликов в работе — сценарий ждёт, пока один дойдёт до финала (лимиты Claude)
            else: active.append(f)
            who = free('voice', f)
            if not who: continue                                        # все озвучщики заняты — спросим, когда кто-то освободится
            task = f'Голоса для «{title}»: сценарий stickmen/drafts/{f}/сценарий.md (реплики и подача — в нём)'
            ask(post, {'desk': who, 'role': 'bot', 'text': f'📜 Сценарий «{title}» одобрен. Делать голоса?', 'ask': task, 'from': 'writer', 'film': f})
            pipeline.save_status(d, asked=who); event(f'Сценарист → {name(who)}: сценарий «{title}» одобрен', 'handoff', desk='writer', to=who)
            notify(f'📜 Сценарий «{title}» одобрен.\n{name(who)} спрашивает: делать голоса?')
        elif (ps['stage'] == 'озвучка' and st.get('desk') in TEAMS['voice'] and time.time() - st.get('since', 0) > 300
              and st.get('voice_retry', 0) < 2 and idle(st['desk']) and not busy(st['desk']) and not held(st['desk'])
              and not any(x.get('desk') == st['desk'] for x in _load(PAUSED, []))   # стол ждёт сброса лимита Claude — не плодить повторы
              and not any(a.get('film') == f for a in _load(ASKS, []))):  # Озвучка закончил, а golosa.wav нет (сбой AI Studio и т. п.) — повторить сам
            who = st['desk']; n = st.get('voice_retry', 0) + 1
            pipeline.save_status(d, voice_retry=n, since=time.time())
            post({'desk': who, 'role': 'bot', 'film': f, 'text': f'🔁 Голоса для «{title}» так и не готовы — пробую ещё раз ({n}/2).'})
            dispatch({'id': 'vr%d' % (time.time() * 1000), 'desk': who, 'film': f, 'kind': 'take',
                      'text': f'Голоса для «{title}» не готовы: прошлая попытка закончилась без golosa.wav. Сделай голоса заново по сценарию '
                              f'stickmen/drafts/{f}/сценарий.md. Если AI Studio показывает окна «Welcome» и т. п. — закрой их и продолжай.'}, post)
            event(f'{name(who)}: голоса «{title}» — повтор {n}/2', 'handoff', desk=who, to=who)
        elif ps['stage'] == 'сцена' and st.get('desk') not in TEAMS['animator']:   # голоса готовы → Аниматор начинает сам, без вопроса
            who = st.get('want_anim') if st.get('want_anim') in TEAMS['animator'] and (st['want_anim'] in LONG_ANIMS) == bool(pipeline.long_of(f)) else free('animator', f)   # владелец выбрал Аниматора на карточке
            if not who: continue                                        # все аниматоры заняты — начнёт первый освободившийся
            if st.get('asked') in TEAMS['animator']:                    # старая карточка «Делать сцену?» — убрать
                post({'desk': st['asked'], 'close_ask': f, 'review': None}); answered(st['asked'], f)
            src = st.get('desk') if st.get('desk') in TEAMS['voice'] else TEAMS['voice'][0]
            pipeline.save_status(d, asked=who, desk=who)
            post({'desk': who, 'role': 'bot', 'film': f, 'text': f'🎙 Голоса для «{title}» готовы — начинаю сцену и кадры-превью.'})
            dispatch({'id': 'an%d' % (time.time() * 1000), 'desk': who, 'film': f, 'kind': 'take',
                      'text': f'Голоса для «{title}» готовы. Делай сцену и кадры-превью: сценарий stickmen/drafts/{f}/сценарий.md, голоса stickmen/drafts/{f}/golosa.wav.'}, post)
            event(f'{name(src)} → {name(who)}: голоса «{title}» готовы, начал сцену', 'handoff', desk=src, to=who)
        elif ps.get('review') == 'preview' and not ps.get('needs_ok'):   # новые кадры-превью → сначала Ревьюер
            check_frames(post, d, st, title)
        elif ps['stage'] == 'черновик на исправлении':                   # правки черновика сделаны, а черновик заново не поставлен — офис ставит сам
            requeue_draft(post, d, st, title)
            fix_no_stills(post, d, pipeline.status(d), title)
        elif ps.get('dcheck'):                                           # черновик сначала смотрит Ревьюер (лонги — 2026-11-08, шорты — 2026-11-11)
            check_long_draft(post, d, st, title)
        elif ps.get('needs_ok') and not ps.get('fixed_sheet'):           # кадры-превью / черновое видео → показать владельцу, ждать «Ок»
            show_review(post, d, ps['review'], st, title)
        mp4 = pipeline.final_mp4(d)
        if mp4 and ps['stage_i'] == 4:                                  # финал собран → показать видео; Монтажёру — проверка и описание
            show_final(post, d, mp4, st, title)
            st = pipeline.status(d)
            if st.get('desk') not in TEAMS['editor']:                     # финал собран → Монтажёр начинает сам, без вопроса (с 2026-10-28)
                who = st.get('asked') if st.get('asked') in TEAMS['editor'] and idle(st['asked']) else free('editor', f)
                if who:
                    if st.get('asked') in TEAMS['editor']:                # старая карточка «Сделать проверку…?» — убрать
                        post({'desk': st['asked'], 'close_ask': f, 'review': None}); answered(st['asked'], f)
                    src = st.get('desk') or 'animator'
                    pipeline.save_status(d, asked=who, desk=who)
                    post({'desk': who, 'role': 'bot', 'film': f, 'text': f'🎬 Финал «{title}» собран — проверка Whisper, коллаж и описание (автоматически).'})
                    threading.Thread(target=finalize_film, args=(d, f, title, who, mp4, post), daemon=True).start()
                    event(f'{name(src)} → {name(who)}: финал «{title}» собран, начал проверку и описание', 'handoff', desk=src, to=who)
    try: autopilot(post)                                                # ночной режим ПМ — и на ноутбуке (свои ролики, своя очередь рендера; 2026-11-19)
    except Exception as e: print(time.strftime('%H:%M:%S'), 'autopilot:', e, flush=True)
    for d in glob.glob(os.path.join(DRAFTS, '*')):                      # Монтажёр дописал строку в README → ролик готов полностью (и на ноутбуке: раньше стояло после «только Мак», и комплект в Telegram с ноутбука не уходил — 2026-11-28)
        st = pipeline.status(d) if os.path.isdir(d) else {}
        if st.get('shown_final') and not st.get('told_done') and pipeline.state(d)['stage_i'] == 5:
            title = pipeline.title_of(d); pipeline.save_status(d, told_done=True); mp4_ = pipeline.final_mp4(d)
            if LAPNODE and not (mp4_ and os.path.getmtime(mp4_) > 1795806000): continue   # старые готовые ролики ноутбука (до 28.11) — только отметить, не слать пачкой
            event(f'«{title}» готов полностью: видео, проверка и описание', 'done', desk=RENDER_DESK if LAPNODE else 'editor')
            threading.Thread(target=notify_ready, args=(d, title), daemon=True).start()
    if LAPNODE: return                                                  # дальше — только Мак: дизайнеры, лонги, обложки
    try: solo_tick(post)
    except Exception as e: print(time.strftime('%H:%M:%S'), 'solo:', e, flush=True)
    designer(post)
    try: director_tick(post)
    except Exception as e: print(time.strftime('%H:%M:%S'), 'director:', e, flush=True)
    try: scout_tick(post)
    except Exception as e: print(time.strftime('%H:%M:%S'), 'scout:', e, flush=True)
    try: lessons()
    except Exception as e: print(time.strftime('%H:%M:%S'), 'lessons:', e, flush=True)
    long_glue(post); check_long_montage(post); long_en(post)
    try: covers(post)
    except Exception as e: print(time.strftime('%H:%M:%S'), 'covers:', e, flush=True)


LONG_ACTIVE = 1                             # лонги: свой Аниматор, по одному эпизоду за раз В КАЖДОМ лонге (с 2026-11-21 разные лонги — параллельно) (бонус к шортам, владелец 2026-11-01)
GLUING = set()


def long_turn(f, fw):
    """можно ли начинать эпизод лонга: план одобрен, ни один другой эпизод ЭТОГО ЖЕ лонга не на озвучке / сцене (≥ LONG_ACTIVE; эпизод на черновике/правках не мешает — владелец 2026-11-08), все предыдущие эпизоды этого лонга готовы или в работе."""
    ld = longs.find(pipeline.long_of(f))
    if not ld or not pipeline.status(ld).get('plan_ok'): return False
    lg_ = pipeline.long_of(f)                                           # счёт — внутри СВОЕГО лонга: разные лонги идут одновременно (владелец 2026-11-21: «это же два разных лонга… если разные то можно»)
    busy_ = [os.path.basename(d) for d, ps in fw if pipeline.long_of(d) == lg_ and os.path.basename(d) != f and 2 <= ps['stage_i'] <= 3
             and (pipeline.status(d).get('desk') or pipeline.status(d).get('asked'))]
    if len(busy_) >= LONG_ACTIVE: return False
    k = int(pipeline.LONG_RE.match(f).group(2))
    return all(pipeline.state(d)['stage_i'] >= 2 for kk, d in longs.episodes(ld) if kk < k)


def long_glue(post):
    """все эпизоды лонга готовы → склеить в один ролик (без Claude), показать владельцу."""
    for ld in longs.projects():
        try: i = longs.info(ld)
        except Exception: continue
        if not i['plan_ok'] or not i['ready'] or ld in GLUING: continue
        mt = max(os.path.getmtime(pipeline.final_mp4(d)) for _, d in longs.episodes(ld))
        if i['video'] and os.path.getmtime(i['video']) > mt: continue   # уже склеен (и эпизоды не пересобирали)
        GLUING.add(ld); threading.Thread(target=_glue, args=(ld, i, post), daemon=True).start()


def _glue(ld, i, post):
    try:
        post({'desk': 'lanim', 'role': 'bot', 'text': f'🎞 Все {i["n"]} эпизодов лонга «{i["title"]}» готовы — склеиваю в один ролик.'})
        out = longs.glue(ld); rel = os.path.relpath(out, V); url = '/file?p=' + rel; sec = duration(out)
        try:
            if UPLOAD: UPLOAD(url)
        except Exception as e: print('upload:', e, flush=True)
        text = (f'🎬 Лонг «{i["title"]}» готов — {sec // 60:.0f} мин {sec % 60:.0f} с, {os.path.getsize(out) / 1e6:.0f} МБ.\nФайл: {rel}'
                + ('\nОписание — stickmen/longs/%s/описание.txt' % os.path.basename(ld) if os.path.exists(os.path.join(ld, 'описание.txt')) else ''))
        post({'desk': 'lanim', 'role': 'bot', 'text': text, 'media': url + '&v=%d' % os.path.getmtime(out)})
        event(f'Лонг «{i["title"]}» склеен', 'done', desk='lanim'); notify(text)       # склеенный лонг — только текст, видео в Telegram не шлём (владелец 2026-11-23)
    except Exception as e:
        post({'desk': 'lanim', 'role': 'bot', 'text': f'⚠️ Склейка лонга «{i["title"]}» не вышла: {e}'})
    finally: GLUING.discard(ld)


def long_en_ask(ld, post):
    """кнопка «Английская дорожка» на вкладке «Общий монтаж»: Озвучка записывает EN-реплики всех эпизодов и сводит audio_en.wav; файл для YouTube офис соберёт сам (long_en)."""
    t = longs.title(ld); b = os.path.basename(ld); code = b.split('_')[0]; state, have = longs.en_state(ld)
    if state == 'ready': return f'Английская дорожка лонга «{t}» уже готова: stickmen/longs/{b}/{os.path.basename(longs.en_file(ld))}.'
    if state == 'recorded': return f'Английская дорожка лонга «{t}» записана для всех эпизодов — собираю файл.'
    eps = longs.episodes(ld); n = longs.planned(ld) or len(eps)
    if len(eps) < n or any(not os.path.exists(os.path.join(d, 'golosa.wav')) for _, d in eps):
        return f'Английскую дорожку «{t}» пока рано: русские голоса есть не у всех эпизодов (длина английских реплик меряется по русским).'
    who = next((k for k in TEAMS['voice'] if idle(k)), TEAMS['voice'][0]); jid = 'le%d' % (time.time() * 1000)
    todo = ', '.join(os.path.basename(d) for (_, d), p in zip(eps, longs.en_parts(ld)) if not p)
    pipeline.save_status(ld, en_req=time.time(), en_desk=who, en_job=jid)
    dispatch({'id': jid, 'desk': who, 'text':
              f'Английская дорожка лонга «{t}» (владелец нажал кнопку на сайте): основная дорожка русская, английская — вторая, для YouTube (Studio → Языки → Дублировать). '
              f'Нужны эпизоды: {todo}. Порядок и приёмы — _docs/05_голоса_и_звук.md, абзац «английская дорожка всего лонга», образец — stickmen/_build/l01_en/ (STATUS.md, lines.json, dialogs.json). '
              f'1) Рабочая папка stickmen/_build/{code.lower()}_en/: lines.json из «## Реплики EN» сценариев (голоса — те же, что у русских реплик). '
              f'2) Запись: сначала python3 _shared/_tools/en_gen.py (API, 10 запросов в день), остальное — AI Studio диалогами по 10 блоков, все блоки и только потом один Run; нарезка и проверка — _shared/_tools/en_cut.py. '
              f'Голос не ускорять и не менять тон; реплика не длиннее русской или хотя бы не наезжает на следующую. Готовые — stickmen/_build/voice_<эпизод>/en/lineN.wav. '
              f'3) Сведение каждого эпизода: python3 stickmen/_build/lNN_K_mix.py <папка>/audio_en.wav --lang en, где <папка> — stickmen/final_longs/<эпизод>/, а если финала ещё нет — stickmen/drafts/<эпизод>/. '
              f'Длина audio_en.wav должна совпасть с русским миксом; talk.json и русские файлы не трогать. '
              f'4) Проверка: python3 _shared/_tools/whisper_check.py <audio_en.wav> --lang en — все реплики распознаны. '
              f'Итоговый файл stickmen/longs/{b}/…_en.m4a офис соберёт сам, когда audio_en.wav будет у всех эпизодов. В конце напиши коротко: сколько реплик, что отдать владельцу на слух.'}, post)
    event(f'Лонг «{t}»: английская дорожка — в работу', 'handoff', desk='lanim', to=who)
    return f'🇬🇧 Английская дорожка лонга «{t}»: {name(who)} записывает реплики (готово эпизодов {have} из {n}). Файл появится на вкладке «Общий монтаж».'


def long_en(post):
    """у всех эпизодов есть audio_en.wav, а <Имя>_en.m4a нет или старее → собрать (без Claude) и показать владельцу."""
    for ld in longs.projects():
        try:
            if ld in GLUING or longs.en_state(ld)[0] != 'recorded': continue
            st = pipeline.status(ld); mt = int(max(os.path.getmtime(p) for p in longs.en_parts(ld)))
            if st.get('en_fail') == mt: continue                        # эта версия дорожек уже не собралась — ждём новых файлов
            t = longs.title(ld)
            try: en = longs.glue_en(ld)
            except Exception as e:
                pipeline.save_status(ld, en_fail=mt); post({'desk': st.get('en_desk') or 'voice', 'role': 'bot', 'text': f'⚠️ Английская дорожка лонга «{t}» не собралась: {e}'}); continue
            sec = duration(en); rel = os.path.relpath(en, V)
            text = (f'🇬🇧 Английская дорожка лонга «{t}» готова — {sec // 60:.0f} мин {sec % 60:.0f} с.\nФайл: {rel}\nYouTube Studio → Языки → Дублировать → загрузить этот файл. Основная дорожка остаётся русской.'
                    + ('' if longs.glued(ld) else '\nЛонг ещё не склеен: после склейки файл пересоберётся и сверится с длиной видео.'))
            pipeline.save_status(ld, en_done=mt, en_req=0)
            post({'desk': st.get('en_desk') or 'voice', 'role': 'bot', 'text': text}); event(f'Лонг «{t}»: английская дорожка готова', 'done', desk=st.get('en_desk') or 'voice'); notify(text, en)
        except Exception as e: print('long_en:', e, flush=True)


CSTATE = os.path.join(HERE, 'cover_state.json')
SHORT_COVERS_FROM = 1794942000          # 2026-11-18 00:00 (+05): шорты, собранные с этого дня, офис сам отдаёт Художнику обложек; более ранние — только по просьбе владельца


def covers(post):
    """Художник обложек (стол cover): <папка лонга или ролика>/cover/sheet.jpg (варианты с номерами) → владельцу в чат; cover.jpg (выбранная) → «готова».
    Лонг, у которого готовы все эпизоды, кроме одного, а обложки нет, — сам просит обложку у Художника (один раз)."""
    cs = _load(CSTATE, {}); cs.setdefault('shown', []); cs.setdefault('asked', []); now = time.time()
    def save(): json.dump(cs, open(CSTATE, 'w', encoding='utf-8'), ensure_ascii=False)
    S_ = os.path.join(V, 'stickmen')
    if not SHORT_COVERS:                                                # обложки шортов выключены (владелец 2026-11-21) — снять висящие вопросы «выбери вариант»
        for a_ in [x for x in _load(ASKS, []) if x.get('desk') == 'cover' and x.get('film') and os.path.isdir(os.path.join(DRAFTS, x['film'])) and not pipeline.long_of(os.path.join(DRAFTS, x['film']))]:
            post({'desk': 'cover', 'close_ask': a_['film'], 'review': a_.get('review')}); answered('cover', a_['film'])
    for fd in sorted(glob.glob(os.path.join(S_, 'longs', '*', 'cover')) + (glob.glob(os.path.join(S_, 'drafts', '*', 'cover')) if SHORT_COVERS else [])):
        par = os.path.dirname(fd); lg = os.path.basename(os.path.dirname(par)) == 'longs'
        title = longs.title(par) if lg else pipeline.title_of(par)
        for name in ('sheet.jpg', 'cover.jpg'):
            p = os.path.join(fd, name)
            if not os.path.exists(p) or now - os.path.getmtime(p) < 45: continue          # ещё пишет
            mt = int(os.path.getmtime(p)); rel = os.path.relpath(p, V); key = '%s:%d' % (rel, mt)
            if key in cs['shown']: continue
            url = '/file?p=' + rel
            try:
                if UPLOAD: UPLOAD(url)
            except Exception as e: print('upload:', e, flush=True)
            if name == 'sheet.jpg':
                md_ = os.path.join(fd, 'cover.md'); note = open(md_, encoding='utf-8').read().strip()[:1200] if os.path.exists(md_) else ''
                text = f'🖼 Обложка «{title}» — варианты.\n\n{note}\n\nВыбери кнопкой в карточке ролика на странице «Ролики» — или напиши здесь «беру 1» (2, 3) либо что поправить.'
            else: text = f'✅ Обложка «{title}» готова: {rel}'
            msg = {'desk': 'cover', 'role': 'bot', 'text': text, 'media': url + '&v=%d' % mt, 'film': os.path.basename(par)}
            if name == 'sheet.jpg': ask(post, msg)                     # варианты ждут ответа: после перезапуска облака офис пришлёт их снова (repost)
            else: answered('cover', os.path.basename(par)); post(msg)
            notify(text.split('\n')[0] + (' Выбери кнопкой в карточке ролика (страница «Ролики») или ответь в чате Художника обложек.' if name == 'sheet.jpg' else ''), p)
            event(f'Художник обложек: «{title}» — ' + ('варианты ждут тебя' if name == 'sheet.jpg' else 'обложка готова'), 'ask' if name == 'sheet.jpg' else 'done', desk='cover')
            cs['shown'].append(key); del cs['shown'][:-200]; save()
    for ld in longs.projects():                                                           # лонг почти готов, обложки нет → задача Художнику
        cid = os.path.basename(ld)
        if cid in cs['asked'] or os.path.isdir(os.path.join(ld, 'cover')) or not idle('cover'): continue
        try: i = longs.info(ld)
        except Exception: continue
        if not i['plan_ok'] or not i['n'] or i['done'] < i['n'] - 1 or i.get('published'): continue
        cs['asked'].append(cid); save()
        dispatch({'id': 'cv%d' % (time.time() * 1000), 'desk': 'cover',
                  'text': f'Сделай обложку для лонга «{i["title"]}» (stickmen/longs/{cid}/, план — план.md; эпизоды: {", ".join(i["eps"])}; кадры эпизодов — '
                          f'stickmen/_build/<out из render.json эпизода>/). Формат 1280×720. Три разные идеи → stickmen/longs/{cid}/cover/ (v1.jpg, v2.jpg, v3.jpg, cover.md, sheet.jpg) — как в твоих правилах.'}, post)
        event(f'Лонг «{i["title"]}»: обложка — в работу', 'handoff', desk='lanim', to='cover')
        break
    if not SHORT_COVERS or not idle('cover') or NODE != 'mac': return                       # стол Художника (Chrome, подписка Google) — только на Маке
    for mp4 in sorted(glob.glob(os.path.join(S_, 'final', '*', '*.mp4')), key=os.path.getmtime):   # новый готовый шорт без обложки Художника → задача (владелец, 2026-11-18: «хотелось бы, чтобы шортсы тоже» — ИИ-обложки не только лонгам)
        if os.path.getmtime(mp4) < SHORT_COVERS_FROM or now - os.path.getmtime(mp4) < 120: continue      # старые ролики не трогаем; свежий финал ещё дописывается
        film = os.path.basename(os.path.dirname(mp4)); d = os.path.join(DRAFTS, film); cid = 'short:' + film
        if cid in cs['asked'] or not os.path.isdir(d) or os.path.isdir(os.path.join(d, 'cover')) or pipeline.long_of(d): continue
        try:
            if pipeline.state(d).get('stage') != 'готово' or published(film) or yt_out(film.split('_')[0]): continue
        except Exception: continue
        title = pipeline.title_of(d); cs['asked'].append(cid); save()
        dispatch({'id': 'cv%d' % (time.time() * 1000), 'desk': 'cover', 'film': film,
                  'text': f'Сделай обложку для шорта «{title}» (stickmen/drafts/{film}/ — сценарий.md и render.json; финал — stickmen/final/{film}/; чистые кадры рендера — '
                          f'stickmen/_build/<out из render.json>/). Формат 1080×1920 (9:16). Три разные идеи → stickmen/drafts/{film}/cover/ (v1.jpg, v2.jpg, v3.jpg, cover.md, sheet.jpg) — '
                          f'все три — ТОЛЬКО из кадров ролика, без ИИ (владелец 19.11: «в шортсах лучше без ИИ превью»): три разные идеи, крупные планы — своей копией сцены. Автообложка из кадра уже лежит в stickmen/final/{film}/cover.jpg — сделай заметно лучше неё.'}, post)
        event(f'Шорт «{title}»: обложка — в работу', 'handoff', desk='editor', to='cover')
        break


def cover_pick(cp, post):
    """владелец выбрал вариант обложки: vN.jpg → cover.jpg (у шорта ещё и в final/<папка>/cover.jpg), отметка .pick."""
    n = cp.group(1); fd = os.path.join(V, cp.group(2)); src = os.path.join(fd, 'v%s.jpg' % n); par = os.path.dirname(fd)
    if not os.path.exists(src): post({'desk': 'cover', 'role': 'bot', 'text': f'⚠️ Варианта {n} нет в {cp.group(2)}.'}); return
    dst = os.path.join(fd, 'cover.jpg'); shutil.copyfile(src, dst); open(os.path.join(fd, '.pick'), 'w').write(n)
    fin = os.path.join(V, 'stickmen', 'final', os.path.basename(par))
    if '/drafts/' in fd and os.path.isdir(fin): shutil.copyfile(src, os.path.join(fin, 'cover.jpg'))
    lg = os.path.basename(os.path.dirname(par)) == 'longs'; title = longs.title(par) if lg else pipeline.title_of(par)
    cs = _load(CSTATE, {}); cs.setdefault('shown', []).append('%s:%d' % (os.path.relpath(dst, V), int(os.path.getmtime(dst)))); json.dump(cs, open(CSTATE, 'w', encoding='utf-8'), ensure_ascii=False)
    answered('cover', os.path.basename(par)); url = '/file?p=' + os.path.relpath(dst, V)
    try:
        if UPLOAD: UPLOAD(url)
    except Exception as e: print('upload:', e, flush=True)
    post({'desk': 'cover', 'role': 'bot', 'text': f'✅ Обложка «{title}»: выбран вариант {n}. Файл: {os.path.relpath(dst, V)}', 'media': url + '&v=%d' % os.path.getmtime(dst)})
    event(f'Обложка «{title}»: выбран вариант {n}', 'done', desk='cover')


def check_long_montage(post):
    """лонг склеен → Ревьюер смотрит весь ролик (монтаж, стыки, звук). Итог — на вкладке «Общий монтаж», решает владелец. Один круг на версию склейки."""
    for ld in longs.projects():
        v = longs.glued(ld)
        if not v or ld in GLUING: continue
        st = pipeline.status(ld); mt = int(os.path.getmtime(v)); rv = os.path.join(ld, 'review_long.md'); t = longs.title(ld); b = os.path.basename(ld)
        if st.get('greview_done') == mt or time.time() - mt < 60: continue
        rvd = st.get('greview_desk') if st.get('greview_desk') in TEAMS['reviewer'] else None
        fresh = os.path.exists(rv) and os.path.getmtime(rv) >= st.get('greview_t', 0)
        if st.get('greview_req') != mt or (not fresh and st.get('greview_job') not in jobs() and rvd and idle(rvd) and time.time() - st.get('greview_t', 0) > 300):
            tries = st.get('greview_tries', 0) + 1 if st.get('greview_req') == mt else 1
            if tries > 2: pipeline.save_status(ld, greview_done=mt); continue   # Ревьюер не отвечает — пусть смотрит владелец
            who = next((k for k in ([rvd] if rvd else []) + list(TEAMS['reviewer']) if idle(k)), None)
            if not who: continue
            cuts, s = [], 0
            for k, d in longs.episodes(ld):
                cuts.append(f'эпизод {k} начинается на {int(s // 60)}:{int(s % 60):02d}'); s += duration(pipeline.final_mp4(d))
            jid = 'rl%d' % (time.time() * 1000); rel = os.path.relpath(v, V); rrv = os.path.relpath(rv, V)
            pipeline.save_status(ld, greview_req=mt, greview_t=time.time(), greview_tries=tries, greview_job=jid, greview_desk=who)
            post({'desk': who, 'role': 'bot', 'text': f'🔍 Лонг «{t}» склеен — смотрю весь ролик до владельца.'})
            dispatch({'id': jid, 'desk': who, 'text':
                      f'Общий ревью монтажа лонга «{t}»: посмотри склейку целиком до владельца — {rel}, план stickmen/longs/{b}/план.md. Стыки: ' + '; '.join(cuts) + '. '
                      f'Видео не открыть глазами — нарежь кадры: ffmpeg -i {rel} -vf fps=1,scale=480:-1 /tmp/rl_{b}/%04d.png и смотри по порядку (листами), на стыках — чаще. '
                      f'Звук — python3 _shared/_tools/whisper_check.py на этот файл. Эпизоды по отдельности уже проверены, ищи то, что видно только в целом: '
                      f'стыки между эпизодами (обрыв, чёрный кадр, скачок громкости, музыка рвётся), сюжет читается подряд, повторы, затянутые места, один персонаж выглядит по-разному, предмет из прошлого эпизода пропал. '
                      f'Итог — {rrv}: первая строка «ВЕРДИКТ: ОК» или «ВЕРДИКТ: ПРАВКИ», дальше список с мм:сс и что не так. Только заметное зрителю.'}, post)
            event(f'Лонг «{t}»: общий монтаж — на проверку', 'handoff', desk='lanim', to=who)
            continue
        if not fresh or not idle(rvd or TEAMS['reviewer'][0]): continue
        text = open(rv, encoding='utf-8').read().strip(); pipeline.save_status(ld, greview_done=mt)
        msg = f'🔍 Общий монтаж лонга «{t}» проверен: ' + ('есть правки' if re.search(r'ВЕРДИКТ:\s*ПРАВК', text, re.I) else 'ошибок нет') + '. Итог — вкладка «Общий монтаж» в разделе «Лонг».'
        post({'desk': rvd or TEAMS['reviewer'][0], 'role': 'bot', 'text': msg}); notify(msg)
        event(f'Лонг «{t}»: общий монтаж проверен', 'done', desk=rvd or TEAMS['reviewer'][0])


MAX_ACTIVE = 3                                                       # роликов в работе одновременно (озвучка → финал); владелец, 2026-10-31
DSTATE = os.path.join(HERE, 'designer_state.json'); IMPROVE = os.path.join(V, '_shared', '_improve')
NO_NEXT = os.path.exists(os.path.join(HERE, 'designer.nonext'))     # 3D-дизайнеры доделывают начатое, новых предложений сами не берут (владелец, 2026-10-31)


def imp_stage(fd):
    """улучшение 3D-дизайнера: plan (предложение ждёт «Делай») → work (делает) → review («было / стало» ждёт «Принять») → ok; no — «Не надо»."""
    f = lambda n: os.path.exists(os.path.join(fd, n)); t = lambda n: os.path.getmtime(os.path.join(fd, n)) if f(n) else 0
    if f('.ok'): return 'ok'
    if f('.no'): return 'no'
    if f('.fix') and t('.fix') > max(t('note.md'), t('plan.md')): return 'work'   # «✎ Поправить» — переделывает, пока не перепишет note.md / plan.md
    return 'review' if f('note.md') else 'work' if f('.go') else 'plan' if f('plan.md') else ''


def pick_designer(slug=''):
    """кому из 3D-дизайнеров отдать задачу: тот, кто вёл это улучшение (если свободен), иначе свободный, иначе с самой короткой очередью."""
    ids = [d for d in TEAMS.get('designer', ()) if d in DESKS] or ['designer']
    own = (_load(DSTATE, {}).get('owner') or {}).get(slug) if slug else None
    if own in ids and idle(own): return own
    free = [d for d in ids if idle(d) and not busy(d)]
    if free: return free[0]
    if own in ids: return own
    return min(ids, key=lambda d: (d in running) + (queues[d].qsize() if d in queues else 0))


def designer(post):
    """3D-дизайнер, по шагам — каждый одобряет владелец во вкладке «Мастерская»:
    новые «Повторяется: …» из отчётов Ревьюера → ему задача ПРЕДЛОЖИТЬ (plan.md: ошибка, примеры, причина, что сделать) → «👍 Делай» (.go) → делает →
    «было / стало» (note.md + before_after.png) → «✅ Принять» (.ok) → правило в _docs. Пока владелец не ответил — новых задач не даём (12 ч)."""
    if 'designer' not in DESKS: return
    ds = _load(DSTATE, {}); now = time.time()
    for k in ('shown', 'seen', 'accepted', 'go', 'no'): ds.setdefault(k, [])
    ds.setdefault('owner', {})
    def to(slug):                                                       # свободный дизайнер (тот, кто вёл улучшение, — если свободен); запоминаем
        d = pick_designer(slug); ds['owner'][slug] = d; save(); return d
    save = lambda: json.dump(ds, open(DSTATE, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    def title_of(fd, slug):
        for n in ('note.md', 'plan.md'):
            try: return open(os.path.join(fd, n), encoding='utf-8').readline().lstrip('# ').strip() or slug
            except OSError: pass
        return slug
    for fd in sorted(d for d in glob.glob(os.path.join(IMPROVE, '*')) if os.path.isdir(d)):     # ответы владельца (метки от кнопок Мастерской)
        slug = os.path.basename(fd); st = imp_stage(fd); title = title_of(fd, slug); rel = os.path.relpath(fd, V)
        if st == 'ok' and slug not in ds['accepted']:
            ds['accepted'].append(slug); save()
            post({'desk': 'designer', 'close_ask': '*', 'review': None}); answered('designer', '')
            try: open(os.path.join(fd, 'note.md'), 'a', encoding='utf-8').write('\n\nСтатус: принято (%s)\n' % time.strftime('%Y-%m-%d'))
            except OSError: pass
            dispatch({'id': 'da%d' % (now * 1000), 'desk': to(slug), 'kind': 'take',
                      'text': f'Владелец принял улучшение «{title}» ({rel}). Допиши правило в _docs (03 — сцены; библиотека — README папок), чтобы Аниматоры и Ревьюер '
                              f'им пользовались («Статус: принято» в note.md офис уже дописал). '
                              + ('Новое из todo.md НЕ бери — владелец сам скажет, когда (не мешать Аниматорам и беречь лимиты).' if NO_NEXT else
                                 'Потом возьми следующее из _shared/_improve/todo.md и подготовь по нему ПРЕДЛОЖЕНИЕ (plan.md) — делать начнёшь только после «Делай».')}, post)
            event(f'Владелец принял улучшение «{title}»', 'done', desk='designer')
        elif os.path.exists(os.path.join(fd, '.go')) and slug not in ds['go']:
            ds['go'].append(slug); save()
            dispatch({'id': 'dg%d' % (now * 1000), 'desk': to(slug), 'kind': 'take',
                      'text': f'Владелец одобрил предложение «{title}» ({rel}/plan.md) — делай. Готово — положи туда же before_after.png (было | стало) и note.md '
                              f'(первая строка «# Название»; что сделано, как пользоваться). Старые сцены и идущие рендеры не ломай.'}, post)
            event(f'Владелец: «{title}» — делай', 'handoff', desk='designer', to='designer')
        elif st == 'no' and slug not in ds['no']:
            ds['no'].append(slug); save()
            dispatch({'id': 'dn%d' % (now * 1000), 'desk': to(slug), 'kind': 'take',
                      'text': f'Владелец сказал «не надо» на предложение «{title}» ({rel}). Ничего по нему не делай, убери из _shared/_improve/todo.md. '
                              + ('Новое из todo.md НЕ бери — владелец сам скажет, когда.' if NO_NEXT else 'Возьми следующее из todo.md и подготовь по нему ПРЕДЛОЖЕНИЕ (plan.md).')}, post)
            event(f'Владелец: «{title}» — не надо', 'info', desk='designer')
    for fd in sorted(d for d in glob.glob(os.path.join(IMPROVE, '*')) if os.path.isdir(d)):     # новое предложение / готовое «было / стало» → владельцу
        slug = os.path.basename(fd); st = imp_stage(fd)
        if st not in ('plan', 'review'): continue
        fn = os.path.join(fd, 'plan.md' if st == 'plan' else 'note.md'); key = '%s:%s:%d' % (st, slug, os.path.getmtime(fn))
        if key in ds['shown'] or (st == 'review' and slug in ds['shown']) or now - os.path.getmtime(fn) < 60: continue   # уже показали / ещё пишет
        names = ('example.png', 'plan.png') if st == 'plan' else ('before_after.png', 'preview.png')
        pics = [os.path.join(fd, n) for n in names if os.path.exists(os.path.join(fd, n))] or sorted(glob.glob(os.path.join(fd, '*.png')))
        title = title_of(fd, slug); url = '/file?p=' + os.path.relpath(pics[0], V) if pics else ''
        if st == 'review' and not pics:                                 # «готово» без картинки «было / стало» владельцу не показываем (03.12.2026: собака, монстры, школа v3 — «и где же фотки все»)
            if slug not in ds.setdefault('nopic', []) and now - os.path.getmtime(fn) > 300:
                ds['nopic'].append(slug); save(); d_ = to(slug)
                dispatch({'id': 'dp%d' % (now * 1000), 'desk': d_, 'text': f'В улучшении «{title}» ({os.path.relpath(fd, V)}) есть note.md, но нет before_after.png — владелец открыл карточку без картинки. '
                          'Собери before_after.png (было | стало, одни и те же виды; для нескольких ассетов — по ряду на каждый) из готовых рендеров и положи в эту папку. '
                          'Больше ничего не меняй. Впредь note.md пиши только ПОСЛЕ того, как before_after.png лежит в папке.'}, post)
            continue
        if url and UPLOAD:
            try: UPLOAD(url)
            except Exception as e: print('upload:', e, flush=True)
        what = ('💡 Предложение: {t}\n\nЧто за ошибка, откуда берётся и что сделать — во вкладке «Мастерская»: «👍 Делай», «✎ Поправить» или «Не надо».' if st == 'plan'
                else '🧰 Улучшение готово: {t}\n\nПосмотри «было / стало» и прими во вкладке «Мастерская».').format(t=title)
        post({'desk': 'designer', 'role': 'bot', 'media': url, 'text': what})
        notify(what.split('\n')[0] + ' — открой вкладку «Мастерская».', pics[0] if pics else None)
        event(f'3D-дизайнер: {"предложение" if st == "plan" else "улучшение"} «{title}» ждёт тебя', 'ask', desk='designer')
        ds['shown'].append(key); ds['shown_t'] = now; save()
        return
    if os.path.exists(os.path.join(HERE, 'designer.off')): return       # выключен (designer.off) — сам задач из проверок не берёт; твои кнопки работают
    pending = any(imp_stage(d) in ('plan', 'work', 'review') for d in glob.glob(os.path.join(IMPROVE, '*')) if os.path.isdir(d))
    new = []
    for rv in sorted(glob.glob(os.path.join(DRAFTS, '*', 'review*.md'))):
        try: lines = open(rv, encoding='utf-8').read().splitlines()
        except OSError: continue
        for ln in lines:
            ln = ln.strip()
            if ln.startswith('Повторяется') and ln[:200] not in ds['seen'] and ln not in (x[1] for x in new): new.append((os.path.basename(os.path.dirname(rv)), ln))
    own = [(x.get('film', ''), 'ВЛАДЕЛЕЦ (%s): %s' % (x.get('what', ''), ' '.join((x.get('text') or '').split())[:400])) for x in _load(OFIX, []) if now - x.get('t', 0) < 14 * 86400]
    own = [(f, ln) for f, ln in own if ln[:200] not in ds['seen']]; new = own + new      # правки владельца — первыми: это то, что дошло до него мимо всех проверок
    if (new and any(idle(d) and not busy(d) for d in TEAMS.get('designer', ('designer',))) and now - ds.get('last', 0) > 24 * 3600
            and not (pending and now - ds.get('shown_t', 0) < 12 * 3600)):    # ждёт твоего ответа в Мастерской (не ответил — через 12 ч)
        ds['seen'] += [ln[:200] for _, ln in new]; ds['last'] = now; save()
        task = ('Ошибки в роликах — строки «ВЛАДЕЛЕЦ» это правки, которые владелец сам писал по конкретным роликам (их пропустили и Аниматор, и Ревьюер), остальные — «Повторяется» Ревьюера:\n'
                + '\n'.join(f'- {ln} ({f})' for f, ln in new[:40]) +
                '\n\nПРАВКИ ВЛАДЕЛЬЦА ГЛАВНЕЕ (он 2026-11-15: «исправления идут только по одиночным роликам, а не в общем»): Аниматор уже чинит их в СВОЁМ ролике — твоя работа, '
                'чтобы та же ошибка не вышла в СЛЕДУЮЩИХ. По каждой правке владельца спроси себя: откуда она берётся в общих инструментах (кукла, комната, проп, помощник blocky_lib, '
                'проверка allcheck, правило Ревьюера или Сценариста)? Ошибка одного ролика, которую мог бы поймать инструмент, — уже общая. В plan.md напиши, какие правки владельца '
                'это предложение закрывает.\n\nСгруппируй их (с тем, что уже в _shared/_improve/todo.md) и выбери самую частую / заметную зрителю. Пока НИЧЕГО не меняй — подготовь ПРЕДЛОЖЕНИЕ '
                '(папка _shared/_improve/<дата>_<имя>/plan.md + example.png). Остальное — списком в todo.md.')
        post({'desk': 'designer', 'role': 'bot', 'text': f'🔁 Ревьюер нашёл {len(new)} повторяющихся ошибок — готовлю предложение, что с ними сделать.'})
        dispatch({'id': 'ds%d' % (now * 1000), 'desk': pick_designer(), 'text': task}, post)
        event(f'Ревьюер → 3D-дизайнер: {len(new)} повторяющихся ошибок', 'handoff', desk='reviewer', to='designer')


def director_tick(post):
    """ИИ-директор (владелец 2026-12-05): будим стол director, когда у его роликов (метка .ai_director) что-то изменилось, роликов меньше двух
    или прошло 3 ч. Включён, пока есть файл _pm/director/on. Не чаще раза в час и только когда стол свободен."""
    if 'director' not in DESKS or not os.path.exists(os.path.join(V, '_pm', 'director', 'on')): return
    sp = os.path.join(HERE, 'director_state.json'); st = _load(sp, {}); now = time.time()
    if now - st.get('last', 0) < 300 or 'director' in running or held('director'): return
    sig = []
    for d in sorted(glob.glob(os.path.join(V, 'stickmen', 'drafts', '*', '.ai_director'))):   # не films_in_work: сценарий до «берём» там не виден
        d = os.path.dirname(d); ps = pipeline.state(d)
        if ps.get('stage_i', 0) >= 5 or os.path.exists(os.path.join(d, '.postponed')): continue   # .postponed — ролик отложен владельцем (11.12: №185)
        if not os.path.exists(os.path.join(d, 'office.json')) and os.path.exists(os.path.join(d, 'script_review.md')): ps['needs_ok'] = True   # сценарий проверен — ждёт его решения
        mt = [int(os.path.getmtime(p)) for p in (os.path.join(d, n) for n in ('script_review.md', 'review.md', 'review_draft.md', 'viewer.md', 'draft.mp4', 'preview_sheet.png')) if os.path.exists(p)]
        sig.append([os.path.basename(d), ps.get('stage'), bool(ps.get('needs_ok')), ps.get('review'), mt])
    prev = {x[0]: x for x in st.get('sig') or []}
    gate = any(x[2] and prev.get(x[0]) != x for x in sig)   # 11.12: сам этот ролик изменился и ждёт решения. Было «ждёт любой + изменился любой»: отложенный №185 вечно ждал, и директора будило каждое изменение у остальных (22 обхода в день)
    #             # ролик дошёл до его решения (сценарий, кадры, черновик) — не держим час (владелец 2026-12-05: «а чё он стоит?»)
    if not gate and now - st.get('last', 0) < 3600: return              # остальное — не чаще раза в час (токены)
    if sig == st.get('sig') and len(sig) >= 5 and now - st.get('last', 0) < 3 * 3600: return
    if sig == st.get('sig') and now - st.get('last', 0) < 3600: return          # роликов меньше двух, но идея уже у Сценариста — ждём час
    st.update(last=now, sig=sig); json.dump(st, open(sp, 'w', encoding='utf-8'), ensure_ascii=False)
    dispatch({'id': 'dr%d' % (now * 1000), 'desk': 'director', 'text': 'Обход ИИ-директора. Прочитай _docs/13_ии_директор.md и _pm/director/состояние.md, '
              'сделай следующий шаг по каждому своему ролику (`python3 _shared/_tools/director.py list`). Сейчас у тебя роликов в работе: %d из 5; цель владельца (13.12) — 2 готовых шорта в день: меньше пяти — бери новую идею.' % len(sig)}, post)


def scout_tick(post):
    """Разведчик (владелец 2026-12-08): держит запас из 5 карточек идей для ИИ-директора (_docs/14_разведчик.md). Включён, пока есть файл _pm/scout/on.
    Будим, когда в запасе меньше 5 (карточка без строки «РЕШЕНИЕ ДИРЕКТОРА»), не чаще раза в 2 ч, с 9 до 23."""
    if 'scout' not in DESKS or not os.path.exists(os.path.join(V, '_pm', 'scout', 'on')): return
    sp = os.path.join(HERE, 'scout_state.json'); st = _load(sp, {}); now = time.time()
    if not 9 <= time.localtime(now).tm_hour < 23 or now - st.get('last', 0) < 2 * 3600 or 'scout' in running or held('scout'): return
    cd = os.path.join(V, '_pm', 'scout', 'карточки'); have = 0
    for f in os.listdir(cd) if os.path.isdir(cd) else []:
        try: have += f.endswith('.md') and 'РЕШЕНИЕ ДИРЕКТОРА' not in open(os.path.join(cd, f), encoding='utf-8').read()
        except OSError: pass
    if have >= 5: return                                                # Озвучку не ждём: тест 08.12 — оба работали в Chrome одновременно, каждый в своей вкладке
    st.update(last=now); json.dump(st, open(sp, 'w', encoding='utf-8'), ensure_ascii=False)
    dispatch({'id': 'sc%d' % (now * 1000), 'desk': 'scout', 'text': 'Заход Разведчика: в запасе %d из 5 карточек — добери %d и остановись. Прочитай _docs/14_разведчик.md: '
              'сначала свои авторы (scout.py channels → scan), потом лента Shorts, только смотреть. В конце — короткий отчёт.' % (have, 5 - have)}, post)


def autopilot(post):
    """владелец спит (autopilot.json {"until": время}): кадры-превью ШОРТОВ, дошедшие до «ждёт тебя», одобряет ПМ → черновое видео в очередь рендера
    (владелец 2026-11-14: «пусть „Ждёт тебя“ отвечает он… черновые пусть он, финальные я сам»). Без Claude. Черновик потом смотрит Ревьюер, финал — только владелец.
    Не трогает: лонги, «на потом», лист старше сцены (кадры ещё не пересняты), ролик со старыми версиями (v2check)."""
    ap = _load(os.path.join(HERE, 'autopilot.json'), {})
    pmd = RENDER_DESK if LAPNODE else 'pm'; nlog = os.path.join(V, '_pm', 'ночь_ноут.md' if LAPNODE else 'ночь.md'); rq_ = lapq if LAPNODE else renders   # ноутбук: свой чат, свой журнал, своя очередь
    if time.time() > ap.get('until', 0):
        if ap.get('until') and not ap.get('reported'):                  # режим кончился — утренний список владельцу (Telegram + чат ПМ), один раз
            try: rows = [x.strip() for x in open(nlog, encoding='utf-8') if x.strip()]
            except OSError: rows = []
            t0 = ap.get('t0', ap['until'] - 11 * 3600); yr = time.strftime('%Y')
            mine = [x for x in rows if time.mktime(time.strptime(yr + ' ' + x[:11], '%Y %d.%m %H:%M')) >= t0 - 60]
            wait = [(pipeline.title_of(d), ps['stage']) for d, ps in pipeline.films_in_work() if ps.get('needs_ok')]
            txt = (('💻 Ноутбук. ' if LAPNODE else '☀️ Доброе утро. ') + 'Пока ты спал, ПМ одобрил кадры и отправил в черновик: %d.\n' % len(mine) + '\n'.join('• ' + x[13:] for x in mine[:20])
                   + ('\n\nЖдёт тебя сейчас (%d):\n' % len(wait) + '\n'.join('• «%s» — %s' % w for w in wait[:15]) if wait else '\n\nСейчас от тебя ничего не ждёт.')
                   + '\n\nНочной режим выключен — дальше кадры одобряешь ты.')
            ap['reported'] = time.time(); json.dump(ap, open(os.path.join(HERE, 'autopilot.json'), 'w'), ensure_ascii=False)
            post({'desk': pmd, 'role': 'bot', 'text': txt}); notify(txt)
        return
    for d, ps in list(pipeline.films_in_work()):
        f = os.path.basename(d)
        if pipeline.long_of(d) or not (ps.get('needs_ok') and ps.get('review') == 'preview'): continue
        sheet = os.path.join(d, 'preview_sheet.png'); st = pipeline.status(d)
        if not os.path.exists(sheet): continue
        mt = os.path.getmtime(sheet)
        if LAPNODE and not os.path.exists(os.path.join(d, 'render.json')):   # ноутбук: без рецепта рендера черновик не поставить — один раз напомнить Аниматору и ждать
            if time.time() - mt > 600 and st.get('auto_rj') != int(mt) and not st.get('later'):
                set_film(f, auto_rj=int(mt)); a_ = renders.anim_of(f)
                dispatch({'id': 'rj%d' % (time.time() * 1000), 'desk': a_, 'film': f, 'kind': 'take',
                          'text': f'ПМ (владелец спит) готов одобрить кадры «{pipeline.title_of(d)}», но у ролика нет рецепта рендера stickmen/drafts/{f}/render.json — '
                                  'без него черновик не поставить в очередь. Запиши render.json (как в прошлых роликах) и ничего больше не меняй.'}, post)
            continue
        if time.time() - mt < 120 or st.get('later') or st.get('auto_skip') == int(mt): continue
        why = ''
        try: scene = json.load(open(os.path.join(d, 'checks', 'request.json'), encoding='utf-8')).get('scene') or ''
        except (OSError, ValueError): scene = ''
        sp = os.path.join(V, 'stickmen', '_build', os.path.basename(scene)) if scene else ''
        if sp and os.path.exists(sp):
            if os.path.getmtime(sp) > mt + 60: why = 'сцена менялась после листа кадров — жду новые кадры'
            else:
                r = subprocess.run([sys.executable, os.path.join(V, '_shared', '_tools', 'v2check.py'), sp], capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=30)
                old = [x for x in r.stdout.splitlines() if x.startswith('OLDVER')]
                if old: why = 'в сцене старые версии (%d) — вернул Аниматору' % len(old)
        title = pipeline.title_of(d); anim = renders.anim_of(f)
        if why:
            set_film(f, auto_skip=int(mt))
            post({'desk': pmd, 'role': 'bot', 'film': f, 'text': f'🌙 ПМ (пока владелец спит): кадры «{title}» не одобрил — {why}.'})
            if 'старые' in why:
                dispatch({'id': 'ap%d' % (time.time() * 1000), 'desk': anim, 'film': f, 'kind': 'take',
                          'text': f'ПМ не одобрил кадры «{title}»: в сцене {os.path.basename(sp)} старые версии кукол / вещей / комнат:\n' + '\n'.join(old[:12])
                                  + '\nЗамени на v2 (_docs/АНИМАТОРУ.md, «Только версии v2») и отдай на новые кадры.'}, post)
            continue
        rv = os.path.join(d, 'review.md'); verdict = ''
        try: verdict = open(rv, encoding='utf-8').readline().strip()
        except OSError: pass
        set_film(f, approved=True, auto_ok='pm'); answered(anim, f)
        j, n = rq_.add(f, 'draft', rq_.parse_devs(''))
        post({'desk': anim, 'close_ask': f, 'review': 'preview'})
        post({'desk': pmd, 'role': 'bot', 'film': f, 'text': f'🌙 ПМ (пока владелец спит): кадры «{title}» одобрил → черновое видео в очереди рендера, №{n}. '
              + (f'Ревьюер: {verdict}. ' if verdict else '') + 'Черновик посмотрит Ревьюер, финал — за владельцем.'})
        event(f'ПМ одобрил кадры «{title}» → черновик в очереди №{n}', 'handoff', desk='pm', to=RENDER_DESK)
        try: open(nlog, 'a', encoding='utf-8').write('%s  %s — кадры одобрены, черновик №%d в очереди. %s\n' % (time.strftime('%d.%m %H:%M'), title, n, verdict))
        except OSError: pass


def lessons():
    """уроки Аниматора без Claude: раз в сутки свежие «Повторяется: …» из отчётов Ревьюера → в конец _docs/УРОКИ_АНИМАТОРА.md
    (раздел «Новое от Ревьюера», последние 15). Аниматор читает файл перед каждой сценой (владелец 2026-11-14: «чтобы с каждым видео делали быстрее и лучше»)."""
    fn = os.path.join(V, '_docs', 'УРОКИ_АНИМАТОРА.md'); stp = os.path.join(HERE, 'lessons_state.json'); st = _load(stp, {})
    if time.time() - st.get('t', 0) < 24 * 3600 or not os.path.exists(fn): return
    rows = []
    for rv in sorted(glob.glob(os.path.join(DRAFTS, '*', 'review*.md')), key=os.path.getmtime):
        try: lines = open(rv, encoding='utf-8').read().splitlines()
        except OSError: continue
        for ln in lines:
            ln = ln.strip()
            if ln.startswith('Повторяется') and time.time() - os.path.getmtime(rv) < 7 * 86400:
                rows.append('- %s: %s' % (os.path.basename(os.path.dirname(rv)).split('_')[0], ln.split(':', 1)[-1].strip()[:240]))
    for x in _load(OFIX, []):                                           # правки владельца за 7 дней — их видят все Аниматоры, а не только автор ролика
        if time.time() - x.get('t', 0) < 7 * 86400:
            rows.append('- ВЛАДЕЛЕЦ, %s (%s): %s' % ((x.get('film') or '').split('_')[0], x.get('what', ''), ' '.join((x.get('text') or '').split())[:260]))
    src = open(fn, encoding='utf-8').read(); mark = '<!-- AUTO'
    if mark not in src: return
    head = src[:src.index(mark)] + src[src.index(mark):].split('\n', 1)[0] + '\n'
    uniq = list(dict.fromkeys(rows))[-25:]
    open(fn, 'w', encoding='utf-8').write(head + '\n'.join(uniq) + ('\n' if uniq else ''))
    json.dump({'t': time.time(), 'n': len(uniq)}, open(stp, 'w'))


def duration(path):
    try: return float(subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', path], capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=20).stdout)
    except Exception: return 0


def show_final(post, d, mp4, st, title):
    """финал собран → сообщение с видео в чат того, кто вёл ролик, + Telegram. Каждую версию — один раз."""
    mt = int(os.path.getmtime(mp4))
    if st.get('shown_final') == mt or time.time() - mt < 20: return     # (ещё пишется — подождём)
    who = st.get('desk') if st.get('desk') in DESKS else TEAMS['animator'][0]; rel = os.path.relpath(mp4, V); url = '/file?p=' + rel
    try:
        if UPLOAD: UPLOAD(url)
    except Exception as e: print('upload:', e, flush=True)
    sec = duration(mp4); size = os.path.getsize(mp4) / 1e6
    text = (f'🎬 Финал «{title}» собран — {sec:.0f} с, {size:.0f} МБ.\nФайл: {rel}\n'
            + ('Монтажёр делает проверку Whisper, коллаж и описание.' if who in TEAMS['editor'] else 'Дальше Монтажёр: проверка Whisper, коллаж, описание.'))
    post({'desk': who, 'role': 'bot', 'text': text, 'film': os.path.basename(d), 'media': url + '&v=%d' % mt})
    pipeline.save_status(d, shown_final=mt)
    event(f'{name(who)}: финал «{title}» собран', 'done', desk=who)
    notify(text)                                                        # только текст: видео здесь уходило сжатым (sendVideo) и без описания; полный комплект файлом шлёт notify_ready, когда ролик готов (владелец 2026-11-28)


ROUNDS = 3                                                            # кругов «Ревьюер → Аниматор» до показа владельцу


def idle(desk):
    """стол ничего не делает: нет задачи, очереди и недоделанной задачи, подхваченной после перезапуска офиса."""
    return (desk not in running and (desk not in queues or queues[desk].empty())
            and not any(x['desk'] == desk and not x.get('answered') and pid_alive(x['pid']) for x in bg().values()))


def draft_fix(post, d, f, title, anim, rvd, mt, body):
    """замечания Ревьюера по черновику → Аниматору (черновик на исправлении)."""
    pipeline.save_status(d, fix_draft=mt, fix_draft_t=time.time(), draft_auto=None)   # → «черновик на исправлении»: Аниматор правит, офис покажет владельцу кадры исправленных мест
    dispatch({'id': 'fd%d' % (time.time() * 1000), 'desk': anim, 'film': f,
              'text': f'🔍 Ревьюер посмотрел черновик «{title}» и нашёл недочёты (stickmen/drafts/{f}/review_draft.md):\n{body[:3500]}\n\n'
                      f'Исправь, пересними кадры-превью ТОЛЬКО исправленных мест (stills + preview_sheet.png), черновик заново не рендери — '
                      f'офис покажет владельцу черновик и кадры исправлений. В конце перезапиши stickmen/drafts/{f}/fixed.md: по строке на каждую правку «секунда (кадры) — что было → что стало», коротко, без путей — этот список владелец увидит на карточке.'}, post)
    post({'desk': anim, 'role': 'bot', 'film': f, 'text': f'🔍 Ревьюер вернул черновик «{title}» на исправление:\n{body[:1500]}'})
    event(f'{name(rvd or TEAMS['reviewer'][0])} → {name(anim)}: черновик «{title}» — на исправление', 'handoff', desk=rvd or TEAMS['reviewer'][0], to=anim)


def len_note(d, f, draft=False):
    """длина шорта (владелец 2026-11-21: «видео слишком короткие стали… по 18–19 секунд») — строка для Ревьюера: готовый шорт 22–25 с, не длиннее 27.
    Длина — у черновика по draft.mp4, у кадров-превью по render.json (end / 30). Сценарии старше 21.11 только называем, без ПРАВОК; лонги — пусто."""
    try:
        if pipeline.long_of(d): return ''
        if draft: sec = duration(os.path.join(d, 'draft.mp4'))
        else: sec = json.load(open(os.path.join(d, 'render.json'), encoding='utf-8')).get('end', 0) / 30.0
        if not sec: return ''
        new = os.path.getmtime(os.path.join(d, 'сценарий.md')) >= LEN_FROM
        if sec < LEN_MIN - 0.3: why = ('короче %d с — ПРАВКИ «длина»: добрать шуткой или реакцией из сценария, не паузами' % LEN_MIN) if new else 'сценарий написан до 21.11 — за длину не возвращай'
        elif sec > LEN_MAX + 0.3: why = 'длиннее %d с — ПРАВКИ «длина»: что вычеркнуть' % LEN_MAX
        else: why = 'в норме'
        return ' ДЛИНА: %s %.1f с (шорт 22–25 с, не короче %d и не длиннее %d; владелец 21.11) — %s. ' % ('черновик' if draft else 'сцена по render.json', sec, LEN_MIN, LEN_MAX, why)
    except Exception as e: print('len_note:', f, e, flush=True); return ''


def loop_seam_note(d, f):
    """стык петли на черновике шорта (Videos/_shared/_tools/loopseam.py) — строки для Ревьюера; старые ролики (сценарий с «Призыв:», сцена начата до 19.11) и лонги — пусто."""
    try:
        if pipeline.long_of(d): return ''
        if re.search(r'^\W*Призыв', open(os.path.join(d, 'сценарий.md'), encoding='utf-8').read(), re.M): return ''
        stem = os.path.splitext(json.load(open(os.path.join(d, 'render.json'), encoding='utf-8')).get('scene', ''))[0]; g = {}
        exec(open(os.path.join(V, '_shared', '_tools', 'live_old_scenes.py'), encoding='utf-8').read(), g); key = lambda n: (re.match(r'_?([a-z]+\d+)', n) or [n, n])[1]
        if not stem or stem in g.get('OLD', ()) or key(stem) in {key(n) for n in g.get('OLD', ())}: return ''
        out = subprocess.run([sys.executable, os.path.join(V, '_shared', '_tools', 'loopseam.py'), os.path.join(d, 'draft.mp4'), '--out', os.path.join(d, 'checks')],
                             capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=180).stdout.strip()
        if not out: return ''
        return (f'СТЫК ПЕТЛИ (владелец 19.11: «зритель не должен понять, что он сначала начал смотреть»; офис проверил сам, лист — stickmen/drafts/{f}/checks/loop_seam.jpg, посмотри его: картинка по обе стороны красной черты одна и та же, кроме надписи-темы; в последнюю секунду герои не переезжают в позу на глазах): '
                + ' | '.join(ln[:300] for ln in out.splitlines()) + ' — строка LOOP ГРУБО = ПРАВКИ «петля» первой строкой (если в сцене нет `# LOOP_OK: …`). ')
    except Exception as e: print('loopseam:', f, e, flush=True); return ''


SOLO_MAX = 3                                                            # роликов «один Аниматор» сразу; пока ни один не дошёл до черновика — 1


def solo_mark(f):
    d = os.path.join(DRAFTS, os.path.basename(f)); open(os.path.join(d, '.solo'), 'a').close()
    pipeline.save_status(d, script_ok=True, since=time.time())


def solo_tick(post):
    """один Аниматор ведёт шорт целиком (владелец 2026-12-22). Метка — файл .solo в папке ролика; новые шорты получают её, пока есть файл solo_on.
    Шаг 1 — сценарий и голоса, шаг 2 — сцена и кадры (двумя задачами: одна не влезает в таймаут). Замолчал — напоминаем до 3 раз, потом пишем владельцу."""
    films = [(d, ps) for d, ps in pipeline.films_in_work() if pipeline.is_solo(d) and not os.path.exists(os.path.join(d, '.postponed')) and not os.path.exists(os.path.join(d, '.later'))]
    proven = any(pipeline.status(os.path.dirname(p)).get('shown_draft') for p in glob.glob(os.path.join(DRAFTS, '*', '.solo')))
    now = time.time(); act = 0; wait = []
    for d, ps in films:
        f = os.path.basename(d); st = pipeline.status(d); who = st.get('desk'); title = pipeline.title_of(d)
        if who not in TEAMS['animator']:
            if ps['stage_i'] < 4: wait.append((d, f, st, title))
            continue
        if ps['stage_i'] < 4 and not ps.get('needs_ok'): act += 1
        if ps['stage'] not in ('сценарий и голоса', 'сцена'): continue
        if not idle(who) or held(who) or checks_pending(d) or any(x['desk'] == who and pid_alive(x['pid']) for x in bg().values()) or any(x.get('desk') == who for x in _load(PAUSED, [])): continue
        step = 2 if ps['stage'] == 'сцена' else 1
        if step == 2 and st.get('solo_step') != 2:                      # голоса готовы → сразу сцена
            g = max(glob.glob(os.path.join(d, 'golosa*.wav')), key=os.path.getmtime)
            if now - os.path.getmtime(g) > 30: solo_send(post, d, f, title, who, 2)
        elif now - max(st.get('solo_t', 0), st.get('since', 0)) > 900:
            n = st.get('solo_try', 0) + 1
            if n <= 3: solo_send(post, d, f, title, who, step, n)
            elif not st.get('solo_stop'):
                pipeline.save_status(d, solo_stop=True); event(f'{name(who)}: «{title}» стоит — три напоминания не помогли', 'info', desk=who)
                notify(f'⚠️ «{title}» стоит на этапе «{ps["stage"]}»: {name(who)} не закончил после трёх напоминаний.')
    for d, f, st, title in wait:
        if act >= (SOLO_MAX if proven else 1): break
        w = st.get('want_anim'); who = (w if idle(w) else None) if w in TEAMS['animator'] and w not in LONG_ANIMS else free('animator', f)
        if not who or held(who): continue
        act += 1; pipeline.save_status(d, desk=who, asked=who, since=now)
        solo_send(post, d, f, title, who, 1)
        event(f'{name(who)} взял «{title}» целиком: сценарий, голоса, сцена, проверка', 'handoff', desk=who, to=who)


def solo_send(post, d, f, title, who, step, n=0):
    pipeline.save_status(d, solo_step=step, solo_t=time.time(), solo_try=n)
    p = f'stickmen/drafts/{f}/'
    if step == 1:
        have = os.path.exists(os.path.join(d, 'сценарий.md'))
        t = (f'Ты ведёшь ролик «{title}» целиком, один. Прочитай _docs/15_один_аниматор.md. ШАГ 1 из 2 — сценарий и голоса. '
             + (f'Сценарий уже одобрен: {p}сценарий.md — реплики и историю не меняй, продумай по нему кадры. ' if have else f'Идея: {p}идея.md. Напиши {p}сценарий.md. ')
             + f'Запиши голоса, проверь Whisper и сохрани {p}golosa.wav. Есть golosa.wav — закончи ответ: сцену офис поручит тебе следующим сообщением.')
    else:
        t = (f'«{title}», ШАГ 2 из 2 — сцена (_docs/15_один_аниматор.md): сценарий {p}сценарий.md, голоса {p}golosa.wav. Построй сцену, посмотри её сам и отдай кадры-превью, render.json и сборку. '
             'Ревьюера на кадрах нет — ты последний, кто их проверяет до показа.')
    if n: t = f'Продолжи с места, где остановился (напоминание {n} из 3): посмотри, что уже есть в {p} и в stickmen/_build, готовое не переделывай. ' + t
    post({'desk': who, 'role': 'bot', 'film': f, 'text': ('🔁 Продолжаю' if n else '🎬 Веду целиком') + f' «{title}»: ' + ('сценарий и голоса.' if step == 1 else 'сцена и кадры.')})
    dispatch({'id': 'so%d' % (time.time() * 1000), 'desk': who, 'film': f, 'kind': 'take', 'text': t}, post)


def self_check(post, d, st, title, anim, mt):
    """самопроверка Аниматора (владелец 2026-12-22, проба «меньше кругов правок»): первый черновик шорта он сам смотрит по кадрам ДО Ревьюера и чинит.
    Один раз на ролик. True — можно отдавать Ревьюеру. Выключить: файл selfcheck_off рядом с worker.py. Итог Аниматора — drafts/<ролик>/self_check.md."""
    f = os.path.basename(d); sc = os.path.join(d, 'self_check.md')
    if os.path.exists(os.path.join(HERE, 'selfcheck_off')) or st.get('dreview_req') or st.get('fix_draft'): return True   # ролик уже был у Ревьюера / на правках — как раньше
    if st.get('self_done'):                                             # проверил; были правки — ждём новый черновик (не дольше 12 ч)
        return st.get('self_wait') != mt or time.time() - st.get('self_done', 0) > 43200
    if not st.get('self_t'):
        if not idle(anim): return time.time() - mt > 7200               # Аниматор занят другим: ждём до 2 ч, потом сразу Ревьюеру
        jid = 'sc%d' % (time.time() * 1000); pipeline.save_status(d, self_t=time.time(), self_job=jid)
        post({'desk': anim, 'role': 'bot', 'film': f, 'text': f'👀 Черновик «{title}» готов — сначала смотрю его сам по кадрам.'})
        dispatch({'id': jid, 'desk': anim, 'film': f, 'text':
                  f'САМОПРОВЕРКА ЧЕРНОВИКА «{title}» — до Ревьюера, один раз. Цель — поймать самому всё, за что ролик вернули бы на круг.\n'
                  f'1) python3 _shared/_tools/viewer_frames.py stickmen/drafts/{f}/draft.mp4 — открой листы viewer/flow_*.jpg подряд (все), крупные close_* — на планах с вещами и лицами; действия (берёт, падает, летит) нарежь гуще: ffmpeg fps=10.\n'
                  f'2) На каждом плане проверь глазами: рука или вещь сквозь тело / мебель; вещь висит, прыгает, пропадает; ноги не на опоре, едут; герой обрезан, мелкий, спиной на своей реплике; лицо закрыто; движение рывком или замер дольше 2,5 с; надпись на лице или оборвана; первый кадр — понятный конфликт; петля и хвост после панча; действие понятно без сценария.\n'
                  f'3) Грубое и заметное зрителю исправь сразу в сцене (мелочи — одной строкой в fixes_left.md), пересними stills исправленных мест и посмотри их; потом stickmen/drafts/{f}/fixed.md: «0:05 (кадры 169–173) — что было → что стало».\n'
                  f'4) Итог — stickmen/drafts/{f}/self_check.md: первая строка «САМОПРОВЕРКА: ЧИСТО» или «САМОПРОВЕРКА: ИСПРАВЛЕНО», дальше что нашёл, с секундами. Рендер сам не ставь: офис пересчитает исправленные кадры и отдаст черновик Ревьюеру.'}, post)
        event(f'{name(anim)}: сам смотрит черновик «{title}» до Ревьюера', 'handoff', desk=anim)
        return False
    fresh = os.path.exists(sc) and os.path.getmtime(sc) >= st['self_t']
    if not fresh or not idle(anim):                                     # ещё смотрит; молчит больше 3 ч и свободен — не держим ролик
        if idle(anim) and time.time() - st['self_t'] > 10800: pipeline.save_status(d, self_done=time.time(), self_wait=0); return True
        return False
    fixed = bool(re.search(r'САМОПРОВЕРКА:\s*ИСПРАВЛ', open(sc, encoding='utf-8', errors='replace').read(), re.I))
    pipeline.save_status(d, self_done=time.time(), self_wait=mt if fixed else 0)
    if not fixed: event(f'{name(anim)}: сам проверил черновик «{title}» — чисто', 'done', desk=anim); return True
    prs = pipeline.fixed_ranges(d)
    if LAPNODE: lapq.add(f, 'draft', None, part=[list(r) for r in (prs or [(1, 10 ** 6)])])
    else: renders.add(f, 'draft', None, **({'same': pipeline.same_of(prs, (renders.recipe(f) or {}).get('end') or prs[-1][1])} if prs else {}))
    event(f'{name(anim)}: нашёл и исправил ошибки в черновике «{title}» — пересчёт', 'handoff', desk=anim)
    return False


def check_long_draft(post, d, st, title):
    """черновик эпизода лонга → Ревьюер смотрит видео до владельца (на видео недочёты видно лучше, чем на кадрах). Один круг на версию.
    ПРАВКИ → Аниматору (дальше как правки черновика: кадры исправленных мест → владельцу). ОК → True: показать черновик владельцу с заметкой."""
    f = os.path.basename(d); mp4 = os.path.join(d, 'draft.mp4'); mt = int(os.path.getmtime(mp4)); rv = os.path.join(d, 'review_draft.md')
    lg = bool(pipeline.long_of(f)); kind = 'эпизода лонга' if lg else 'шорта'
    anim = st.get('desk') if st.get('desk') in TEAMS['animator'] else ('lanim' if lg else TEAMS['animator'][0])
    if st.get('dreview_done') == mt: return True
    if time.time() - mt < 60: return False                              # видео ещё пишется
    if not lg and not self_check(post, d, st, title, anim, mt): return False   # шорт: сначала Аниматор сам
    rvd = st.get('dreview_desk') if st.get('dreview_desk') in TEAMS['reviewer'] else None
    if st.get('dreview_req') != mt or (st.get('dreview_job') not in jobs() and rvd and idle(rvd) and not any(x.get('desk') == rvd for x in _load(PAUSED, []))
                                       and not (os.path.exists(rv) and os.path.getmtime(rv) >= st.get('dreview_t', 0)) and time.time() - st.get('dreview_t', 0) > 300):
        tries = st.get('dreview_tries', 0) + 1 if st.get('dreview_req') == mt else 1
        if tries > 2: pipeline.save_status(d, dreview_done=mt); return True   # Ревьюер не отвечает — пусть смотрит владелец
        who = next((k for k in ([rvd] if rvd else []) + list(TEAMS['reviewer']) if idle(k)), None)
        if not who: return False
        jid = 'rd%d' % (time.time() * 1000)
        pipeline.save_status(d, dreview_req=mt, dreview_t=time.time(), dreview_tries=tries, dreview_job=jid, dreview_desk=who)
        post({'desk': who, 'role': 'bot', 'film': f, 'text': f'🔍 Черновик {kind} «{title}» готов — смотрю видео до владельца.'})
        dispatch({'id': jid, 'desk': who, 'film': f, 'text':
                  f'Посмотри ЧЕРНОВОЕ ВИДЕО {kind} «{title}» до владельца: stickmen/drafts/{f}/draft.mp4, сценарий stickmen/drafts/{f}/сценарий.md. '
                  f'Видео не открыть глазами — нарежь кадры: ffmpeg -i draft.mp4 -vf fps=2,scale=480:-1 /tmp/rd_{f}/%04d.png и смотри по порядку (листами); '
                  f'звук — python3 _shared/_tools/whisper_check.py на draft.mp4 (реплики на месте, по сценарию, без наложений и тишины). '
                  f'СНАЧАЛА ЛОМАНЫЕ КАДРЫ (владелец 15.11: «смотришь камеру, а поломки не видишь»): до монтажа и звука пройди кадры глазами зрителя и выпиши всё, что выглядит как глюк '
                  f'(полосы, клетка, градиентные или пустые квадраты, чёрные / белые пятна, модель без текстуры, подошвы или изнанка в камеру, вещь сквозь вещь) и каждое действие с предметом, которое не понять без сценария '
                  f'(кладёт в рюкзак — вещь входит в ОТКРЫТЫЙ рюкзак; берёт — предмет в кулаке). Сцены с действием (берёт, кладёт, надевает, падает) нарежь отдельно гуще и крупнее: '
                  f'ffmpeg -ss <с> -t <длина> -i draft.mp4 -vf fps=6 /tmp/rd_{f}/act_%04d.png, без уменьшения; мелкую поломку сверь с полным кадром stickmen/drafts/{f}/stills/. '
                  f'Каждая поломка и каждое нечитаемое действие — ПРАВКИ с секундой, первыми в списке, раньше замечаний по камере и звуку. '
                  f'Ищи то, что видно только в движении: рывки и телепорты, персонаж замер или дрожит, предмет пропал/появился, сквозь мебель и людей на переходах, '
                  f'обрезанный герой, монтаж (план слишком длинный, скачок камеры), рот/реакция не к той реплике, тишина или обрыв звука. '
                  + ('' if lg else 'Шорт: первая секунда — понятный хук (кто, где, что), последние 2–3 с — панч, без затянутых пауз. '
                                    'МОНТАЖ (владелец 13.11: «главное — монтаж хороший»): первый кадр — конфликт крупным планом, не спокойная вводная сцена; камера живая на каждом плане (наезд, резкий наезд на ключевом слове, тряска на ударе); '
                                    'планы до 2,5 с, статичного дольше 3 с нет; звук на каждой склейке и гэге, короткая тишина перед панчем; ключевая фраза крупной надписью. НАДПИСИ: тема ролика вверху с первого кадра; каждую надпись нарежь отдельным кадром в полном размере, прочитай буква за буквой и выпиши в отчёт — оборвана, с опечаткой, срезана краем, мелькает меньше 1 с, ниже 0,75 кадра → ПРАВКИ. Нет чего-то из этого — ПРАВКИ с секундой. '
                                    f'ЭПИЧНЫЙ МОНТАЖ (с 03.12): прочитай stickmen/drafts/{f}/checks/montage.txt (строка «МОНТАЖ: …» набора montage.py) — файла нет у шорта, начатого после 03.12, или «самый длинный отрезок без акцента» больше 3 с → ПРАВКИ с секундой; приём без повода в сценарии (вспышка или хлёст просто так) — тоже ПРАВКИ. ')
                  + loop_seam_note(d, f) + len_note(d, f, True) +
                  f'Итог — stickmen/drafts/{f}/review_draft.md: первая строка «ВЕРДИКТ: ОК» или «ВЕРДИКТ: ПРАВКИ», дальше список с секундами (мм:сс) и что не так. Только заметное зрителю.'}, post)
        event(f'{name(anim)} → {name(who)}: черновик «{title}» на проверку', 'handoff', desk=anim, to=who)
        return False
    if not (os.path.exists(rv) and os.path.getmtime(rv) >= st.get('dreview_t', 0)) or not idle(rvd or TEAMS['reviewer'][0]): return False
    text = open(rv, encoding='utf-8').read().strip(); body = text.split('\n', 1)[1].strip() if '\n' in text else ''
    pipeline.save_status(d, dreview_done=mt)
    if re.search(r'ВЕРДИКТ:\s*ПРАВК', text, re.I):
        draft_fix(post, d, f, title, anim, rvd, mt, body); return False
    event(f'{name(rvd or TEAMS['reviewer'][0])}: черновик «{title}» проверен — ошибок нет', 'done', desk=rvd or TEAMS['reviewer'][0])
    return True


def fixed_list(d, mp4):
    """что исправлено — для карточки владельцу (владелец 2026-11-14: «почему во всех видео не пишется про исправленные места»).
    fixed.md Аниматора (свежее черновика); нет — что нашёл Ревьюер в review_draft.md (строки «- …» до «Сделано» / «Мелочи»)."""
    fx = os.path.join(d, 'fixed.md'); rv = os.path.join(d, 'review_draft.md'); rows, head = [], ''
    if os.path.exists(fx) and os.path.getmtime(fx) > os.path.getmtime(mp4):
        rows = [x.strip().lstrip('-•* ').strip() for x in open(fx, encoding='utf-8', errors='replace') if x.strip() and not x.startswith('#')]; head = 'Что исправлено:'
    elif os.path.exists(rv):
        for x in open(rv, encoding='utf-8', errors='replace').read().splitlines()[1:]:
            if re.match(r'\s*(Сделано|Мелочи|Проверено)', x): break
            if x.strip(): rows.append(x.strip().lstrip('-•* ').strip())      # Ревьюер пишет и без «-» («00:21–00:23: …») — берём каждую строку (2026-11-16: карточка без списка недочётов)
        head = 'Что нашёл Ревьюер (Аниматор список исправлений не записал):'
    rows = [r if len(r) <= 220 else r[:217] + '…' for r in rows[:8]]
    return ('\n\n' + head + '\n' + '\n'.join('• ' + r for r in rows) + '\n') if rows else ''


def fix_no_stills(post, d, st, title):
    """Аниматор поправил СЦЕНУ после просьбы о правке черновика (сцена новее черновика, есть fixed.md), а кадры исправленных мест не пересохранил —
    владелец открывал карточку без картинки (03.12.2026, «Чат с папой»: «так он даже кадры не показал»). Один раз на правку возвращаем ему работу."""
    f = os.path.basename(d); t0 = st.get('fix_draft_t') or 0; fx = os.path.join(d, 'fixed.md'); sheet = os.path.join(d, 'preview_sheet.png'); mp4 = os.path.join(d, 'draft.mp4')
    if not t0 or st.get('fix_nudge') == t0 or not os.path.exists(fx) or not os.path.exists(mp4): return
    tf = os.path.getmtime(fx)
    if tf <= t0 or time.time() - tf < 600 or (os.path.exists(sheet) and os.path.getmtime(sheet) > t0): return
    rc = renders.recipe(f) or {}; sc = os.path.join(V, 'stickmen', '_build', rc.get('scene') or '-')
    if not os.path.exists(sc) or os.path.getmtime(sc) <= os.path.getmtime(mp4): return          # сцену не трогал (звук, надписи, сборка) — кадры не нужны
    anim = st.get('desk') if st.get('desk') in TEAMS['animator'] else TEAMS['animator'][0]
    if not idle(anim) or any(x.get('desk') == anim and x.get('film') in (None, '', f) for x in bg().values()): return
    pipeline.save_status(d, fix_nudge=t0)
    rs = ', '.join('%d–%d' % r for r in pipeline.fixed_ranges(d) if r != (1, 1)) or 'смотри fixed.md'
    dispatch({'id': 'fn%d' % (time.time() * 1000), 'desk': anim, 'film': f,
              'text': f'Ты поправил черновик «{title}» в сцене ({rc.get("scene")}), но кадры-превью исправленных мест не пересохранил — владелец видит карточку без картинки. '
                      f'Пересними кадры исправленных мест (кадры {rs}; по 2–3 кадра на место) из текущей сцены и пересохрани stickmen/drafts/{f}/preview_sheet.png. '
                      'Сцену и реплики не меняй, рендер черновика и финала не запускай — офис покажет кадры владельцу сам.'}, post)
    event(f'Офис → {name(anim)}: «{title}» — правки сделаны без кадров, верни кадры исправленных мест', 'handoff', desk='studio', to=anim)


def requeue_draft(post, d, st, title):
    """владелец попросил поправить черновик → Аниматор пересохранил кадры-превью исправленных мест и закончил → показываем ЭТИ кадры владельцу
    (черновик заново не рендерим — владелец 2026-11-07: «зачем время тратить, пусть покажет превью тех частей»). «Ок» → сразу финал, «Поправить» → снова Аниматору."""
    f = os.path.basename(d); sheet = os.path.join(d, 'preview_sheet.png'); mp4 = os.path.join(d, 'draft.mp4')
    if not (os.path.exists(sheet) and os.path.exists(mp4)): return
    mt = int(os.path.getmtime(sheet)); anim = st.get('desk') if st.get('desk') in TEAMS['animator'] else TEAMS['animator'][0]
    if mt <= os.path.getmtime(mp4) or st.get('draft_auto') == mt or st.get('fix_draft_sheet') == mt or time.time() - mt < 120 or not idle(anim): return
    if mt <= st.get('fix_draft_t', 0) or any(x.get('desk') == anim and x.get('film') in (None, '', f) for x in bg().values()) or any(x.get('desk') == anim for x in _load(PAUSED, [])): return   # лист старше самой просьбы о правке / Аниматор ещё работает в фоне или на паузе по лимиту (2026-11-16: карточка «правки готовы» со старыми кадрами)
    # ↑ 2026-11-21: фоновая работа того же Аниматора над ДРУГИМ роликом карточку не держит (L04·2 ждал, пока Аниматор лонгов пишет L04·3)
    rq = os.path.join(d, 'checks', 'request.json')                     # Аниматор ещё переснимает кадры через офис — подождать итога
    if os.path.exists(rq):
        try: dn = json.load(open(os.path.join(d, 'checks', 'done.json'), encoding='utf-8'))
        except (OSError, ValueError): dn = {}
        if dn.get('t_req') != os.path.getmtime(rq) or os.path.getmtime(rq) > mt: return
    if os.path.exists(os.path.join(d, '.ai_director')):                 # ролик ИИ-директора: лист правок смотрит он (director.py redo / draft-ok), владельца не спрашиваем
        pipeline.save_status(d, draft_auto=mt); return
    url = '/file?p=' + os.path.relpath(sheet, V)
    try:
        if UPLOAD: UPLOAD(url)
    except Exception as e: print('upload:', e, flush=True)
    q = f'🛠 Правки черновика «{title}» готовы — кадры исправленных мест.' + fixed_list(d, mp4) + (' Недочёты в видео нашёл Ревьюер (review_draft.md).' if st.get('dreview_done') == st.get('fix_draft') else ''); after = 'Переделать ту часть черновика, где были правки? «Да» — переделаю только её и покажу новый черновик. «Нет» — сразу финал. Нужны ещё правки — «Поправить».'
    ask(post, {'desk': anim, 'role': 'bot', 'text': q + '\n' + after, 'ask': title, 'from': anim, 'film': f, 'review': 'draft', 'media': url + '&v=%d' % mt})
    pipeline.save_status(d, draft_auto=mt)
    event(f'{name(anim)}: правки черновика «{title}» ждут твой OK', 'ask', desk=anim)
    notify(q + '\n' + after, sheet)
    if st.get('dreview_done') == st.get('fix_draft'): notify(f'🎬 «{title}»: черновик до правок. Владелец его ещё не видел: недочёты нашёл Ревьюер.', mp4)   # на сайте видео не играет, только Telegram


def motion_note(d, f):
    """Ревьюер видит только стоп-кадры: движение и физику за него меряют автопроверки (checks/gross.txt, пишет checkrun.py)."""
    g = os.path.join(d, 'checks', 'gross.txt'); sc = None
    try: sc = os.path.join(V, 'stickmen', '_build', json.load(open(os.path.join(d, 'render.json'), encoding='utf-8')).get('scene', ''))
    except (OSError, ValueError): pass
    if not os.path.exists(g):
        return ' Автопроверок движения (посадка, ступни, физика) у этого ролика нет — напиши это в review.md отдельной строкой.'
    lines = open(g, encoding='utf-8').read().strip().splitlines(); n = len(lines) - 1
    stale = sc and os.path.isfile(sc) and os.path.getmtime(sc) > os.path.getmtime(g) + 60
    out = f' Движение и физика (ты их на кадрах не видишь) — stickmen/drafts/{f}/checks/gross.txt: грубых {n}.'
    if n: out += ' Каждая грубая строка — это ПРАВКИ, если её нет в fixes_left.md с понятной причиной «так задумано»: ' + ' | '.join(x[:160] for x in lines[1:5]) + (' …' if n > 4 else '')
    if stale: out += ' ВНИМАНИЕ: сцену меняли ПОСЛЕ этих проверок — вердикт ПРАВКИ «перезапустить проверки» (request.json с "only_stills": true их прогонит).'
    return out


def check_frames(post, d, st, title):
    """новые кадры-превью → Ревьюер проверяет их до владельца. ПРАВКИ → Аниматору на исправление (без владельца), ОК → показать владельцу.
    Каждую версию листа (mtime) — один раз; после ROUNDS кругов кадры видит владелец с замечаниями."""
    f = os.path.basename(d); sheet = os.path.join(d, 'preview_sheet.png'); rv = os.path.join(d, 'review.md'); mt = int(os.path.getmtime(sheet))
    anim = st.get('desk') if st.get('desk') in TEAMS['animator'] else TEAMS['animator'][0]
    if st.get('fix_sheet') == mt:                                       # ушло Аниматору на исправление — ждём новый лист
        if (st.get('fix_by') != 'owner' and st.get('fix_job') not in jobs() and idle(anim) and not any(x['desk'] == anim for x in bg().values())
                and not any(x.get('desk') == anim for x in _load(PAUSED, []))   # стол на паузе по лимиту Claude — правка ещё впереди, старый лист владельцу не показывать
                and not checks_pending(d)                                # проверки и кадры после правки ещё в очереди офиса (владелец, 2026-11-16: «почему показывает, если недочёты не исправлены»)
                and time.time() - st.get('fix_t', 0) > 600): pipeline.save_status(d, reviewed=mt, fix_sheet=None)   # не пересохранил — решает владелец
        return
    if time.time() - mt < 30 or not idle(anim): return                  # аниматор ещё пишет кадры
    if pipeline.is_solo(d):                                             # один Аниматор: кадры проверил сам, Ревьюер — один раз, на черновике
        pipeline.save_status(d, reviewed=mt); event(f'{name(anim)}: кадры «{title}» готовы, проверил сам', 'done', desk=anim); return
    n = len(glob.glob(os.path.join(d, 'stills', '*.png'))); rvd = st.get('review_desk') if st.get('review_desk') in TEAMS['reviewer'] else TEAMS['reviewer'][0]
    if st.get('review_req') != mt or (st.get('review_job') not in jobs() and idle(rvd) and not fresh(rv, st) and time.time() - st.get('review_t', 0) > 120):
        who = next((k for k in [rvd] + list(TEAMS['reviewer']) if idle(k)), None)   # тот же Ревьюер (помнит прошлый круг) или свободный
        if not who: return                                              # все Ревьюеры заняты — подождём
        tries = st.get('review_tries', 0) + 1 if st.get('review_req') == mt else 1   # проверка потерялась (офис перезапускался) — ещё раз
        rounds = st.get('review_rounds', 0) + (st.get('review_req') != mt)
        if tries > 2: pipeline.save_status(d, reviewed=mt); return      # Ревьюер не отвечает — пусть смотрит владелец
        jid = 'rv%d' % (time.time() * 1000)
        pipeline.save_status(d, review_req=mt, review_t=time.time(), review_rounds=rounds, review_tries=tries, review_job=jid, review_desk=who)
        post({'desk': who, 'role': 'bot', 'film': f, 'text': f'🔍 Новые кадры-превью «{title}» (кадров: {n}, делал {name(anim)}) — проверяю'
              + (f' (круг {rounds} из {ROUNDS}).' if rounds > 1 else '.')})
        dispatch({'id': jid, 'desk': who, 'film': f, 'text': f'Проверь кадры-превью «{title}» (делал {name(anim)}): кадры в stickmen/drafts/{f}/stills/ ({n} шт.), '
                  f'лист stickmen/drafts/{f}/preview_sheet.png, сценарий stickmen/drafts/{f}/сценарий.md. Итог — stickmen/drafts/{f}/review.md '
                  f'(первая строка «ВЕРДИКТ: ОК» или «ВЕРДИКТ: ПРАВКИ»).' + motion_note(d, f) + len_note(d, f) + (' Это исправленная версия — проверь, что прошлые ошибки ушли, и всё заново.' if rounds > 1 else '')}, post)
        event(f'{name(anim)} → {name(who)}: кадры «{title}» на проверку', 'handoff', desk=anim, to=who)
        return
    if not fresh(rv, st) or not idle(rvd): return                       # ещё проверяет
    text = open(rv, encoding='utf-8').read().strip()
    if re.search(r'ВЕРДИКТ:\s*ПРАВК', text, re.I) and st.get('review_rounds', 1) < ROUNDS:
        body = text.split('\n', 1)[1].strip() if '\n' in text else ''; jid = 'fx%d' % (time.time() * 1000)
        pipeline.save_status(d, fix_sheet=mt, fix_job=jid, fix_t=time.time(), fix_by='reviewer')
        dispatch({'id': jid, 'desk': anim, 'film': f,
                  'text': f'🔍 Ревьюер нашёл ошибки в кадрах-превью «{title}» (stickmen/drafts/{f}/review.md):\n{body[:3500]}\n\n'
                          f'Исправь всё, пересохрани stills и preview_sheet.png — Ревьюер проверит снова, потом кадры увидит владелец.'}, post)
        post({'desk': anim, 'role': 'bot', 'film': f, 'text': f'🔍 Ревьюер вернул кадры «{title}» на исправление:\n{body[:1500]}'})
        event(f'{name(rvd)} → {name(anim)}: кадры «{title}» — на исправление', 'handoff', desk=rvd, to=anim)
    else:                                                               # ОК (или кругов хватит) — дальше show_review покажет владельцу с заметками
        pipeline.save_status(d, reviewed=mt)
        event(f'{name(rvd)}: кадры «{title}» проверены' + (' — ошибок нет' if 'ПРАВК' not in text.split('\n', 1)[0].upper() else ', ошибки остались — решает владелец'), 'done', desk=rvd)


OFIX = os.path.join(HERE, 'owner_fixes.json')                           # правки владельца по роликам — общий источник уроков (владелец 2026-11-15: «исправления только по одиночным роликам, а не в общем»)


def owner_fix_log(film, what, text):
    """правка владельца уходит Аниматору этого ролика — и сюда: её увидят все Аниматоры (УРОКИ_АНИМАТОРА.md) и 3D-дизайнер (чинит причину в общих инструментах)."""
    try:
        with lock:
            xs = _load(OFIX, []); t = re.sub(r'^\s*Поправь (кадры|черновик)[^:]*:\s*', '', text or '').strip()
            if len(t) < 8 or any(x.get('text') == t[:1500] and x.get('film') == film for x in xs): return
            xs.append({'t': time.time(), 'film': film, 'what': what, 'text': t[:1500]}); json.dump(xs[-200:], open(OFIX, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    except Exception as e: print(time.strftime('%H:%M:%S'), 'owner_fix_log:', e, flush=True)


def owner_fix(film, what):
    """ты попросил поправить кадры / черновик → ролик «на исправлении» у Аниматора, пока он не сохранит новую версию (старую не показываем)."""
    d = os.path.join(DRAFTS, film or '-'); p = os.path.join(d, 'preview_sheet.png' if what == 'кадры' else 'draft.mp4')
    if not film or not os.path.exists(p): return
    mt = int(os.path.getmtime(p))
    if what == 'кадры': pipeline.save_status(d, fix_sheet=mt, fix_by='owner', fix_t=time.time())
    else:                                                               # повторное «Поправить»: снять «ждёт OK», показать владельцу только новый лист, не прежний
        sh = os.path.join(d, 'preview_sheet.png')
        pipeline.save_status(d, fix_draft=mt, fix_draft_t=time.time(), draft_auto=None, fix_draft_sheet=int(os.path.getmtime(sh)) if os.path.exists(sh) else None)


def fresh(rv, st):
    """review.md написан после того, как Ревьюеру отдали эту версию листа."""
    return os.path.exists(rv) and os.path.getmtime(rv) >= st.get('review_t', 0)


def checks_pending(d):
    """Аниматор отдал офису заявку на проверки и кадры (checks/request.json), а итога по ней ещё нет."""
    rq = os.path.join(d, 'checks', 'request.json')
    if not os.path.exists(rq): return False
    try: dn = json.load(open(os.path.join(d, 'checks', 'done.json'), encoding='utf-8'))
    except (OSError, ValueError): dn = {}
    return dn.get('t_req') != os.path.getmtime(rq)


def review_note(d, st):
    """что сказал Ревьюер про показанную версию — строка к сообщению владельцу."""
    rv = os.path.join(d, 'review.md')
    if not st.get('review_req') or not fresh(rv, st): return '' if not st.get('review_req') else '\n🔍 Ревьюер: проверка не пришла — посмотри внимательно.'
    text = open(rv, encoding='utf-8').read().strip(); rest = text.split('\n', 1)[1].strip() if '\n' in text else ''
    if re.search(r'ВЕРДИКТ:\s*ПРАВК', text, re.I): return f'\n🔍 Ревьюер после {st.get("review_rounds", 1)} кругов всё ещё видит ошибки:\n{rest[:1200]}'
    return '\n🔍 Ревьюер проверил все кадры: ошибок нет.' + (f'\n{rest[:800]}' if rest else '')


REVIEW = {  # что показать: файл, вопрос, что будет после «Ок»
    'preview': ('preview_sheet.png', '🎬 Кадры-превью «{t}» готовы — посмотри.', 'Нажми «Ок» — сделаю черновое видео. Нужны правки — «Поправить».'),
    'draft': ('draft.mp4', '🎞 Черновое видео «{t}» готово — посмотри.', 'Нажми «Ок» — запущу финальный рендер. Нужны правки — «Поправить».'),
}


def show_review(post, d, kind, st, title):
    """кадры-превью или черновик → сообщение с картинкой/видео и кнопками «Ок / Поправить» в чат аниматора + Telegram. Каждую версию — один раз."""
    fn, q, after = REVIEW[kind]; path = os.path.join(d, fn); f = os.path.basename(d)
    mt = int(os.path.getmtime(path))
    if kind == 'preview' and st.get('fix_by') == 'reviewer' and checks_pending(d) and os.path.getmtime(os.path.join(d, 'checks', 'request.json')) > mt:
        # Аниматор уже правит по замечаниям Ревьюера, новые кадры в очереди офиса — старый лист владельцу не показываем (и убираем, если показали раньше)
        pipeline.save_status(d, fix_sheet=mt, reviewed=None, shown_preview=None); who = st.get('desk') if st.get('desk') in TEAMS['animator'] else TEAMS['animator'][0]
        answered(who, f); post({'desk': who, 'close_ask': f, 'review': 'preview'}); return
    if kind == 'draft' and st.get('shown_draft') == mt and st.get('fix_draft') != mt and st.get('dreview_late') != mt:
        rv = os.path.join(d, 'review_draft.md')                          # Ревьюер ответил ПОСЛЕ показа (был на паузе по лимиту) и нашёл недочёты — забрать карточку, отдать Аниматору
        if os.path.exists(rv) and os.path.getmtime(rv) >= st.get('dreview_t', 0) and os.path.getmtime(rv) > mt:
            text = open(rv, encoding='utf-8').read().strip(); who = st.get('desk') if st.get('desk') in TEAMS['animator'] else TEAMS['animator'][0]
            pipeline.save_status(d, dreview_late=mt)
            if re.search(r'ВЕРДИКТ:\s*ПРАВК', text, re.I):
                answered(who, f); post({'desk': who, 'close_ask': f, 'review': 'draft'}); pipeline.save_status(d, shown_draft=None)
                draft_fix(post, d, f, title, who, st.get('dreview_desk'), mt, text.split('\n', 1)[1].strip() if '\n' in text else ''); return
    if st.get('shown_' + kind) == mt: return
    if os.path.exists(os.path.join(d, '.ai_director')):                 # ролик ИИ-директора: кадры, черновик и финал решает он (director.py) — владельцу кнопку не шлём (владелец 2026-12-07: «пусть ИИ-директор финал тоже делает»)
        pipeline.save_status(d, **{'shown_' + kind: mt}); return
    who = st.get('desk') if st.get('desk') in TEAMS['animator'] else TEAMS['animator'][0]
    url = '/file?p=' + os.path.relpath(path, V)
    try:
        if UPLOAD: UPLOAD(url)
    except Exception as e: print('upload:', e, flush=True)
    note = review_note(d, st) if kind == 'preview' else ''
    if kind == 'draft' and st.get('dreview_done') == mt and os.path.exists(os.path.join(d, 'review_draft.md')):   # что сказал Ревьюер о видео
        rt = open(os.path.join(d, 'review_draft.md'), encoding='utf-8').read().strip()
        note = '\n🔍 Ревьюер посмотрел видео: ' + ('ошибок нет.' if 'ПРАВК' not in rt.split('\n', 1)[0].upper() else 'были недочёты, исправлены (кадры — после «Поправить»).')
    ask(post, {'desk': who, 'role': 'bot', 'text': q.format(t=title) + note + '\n' + after, 'ask': title, 'from': who, 'film': f,
               'review': kind, 'media': url + '&v=%d' % mt})
    pipeline.save_status(d, **{'shown_' + kind: mt}, **({'review_rounds': 0} if kind == 'preview' else {}))   # после правок владельца — снова с 1-го круга
    event(f'{name(who)}: {"кадры-превью" if kind == "preview" else "черновик"} «{title}» ждёт твой OK', 'ask', desk=who)
    notify(q.format(t=title) + note + '\n' + after, path)


def stage_ready(desk, film):
    """можно ли передавать дальше: у озвучки должны быть голоса."""
    if desk in TEAMS['voice']: return bool(glob.glob(os.path.join(DRAFTS, film, 'golosa*.wav')))
    return True


def system_prompt(desk):
    nm, dept, cwd, rules, _ = DESKS[desk]
    targets = HANDOFF_TO.get(desk) or ((NEXT[desk],) if desk in NEXT else ())
    studio = dept in STUDIO_DEPTS                                  # «Лонг» — комната той же студии
    p = f"""Ты — сотрудник «{nm}» в личном офисе владельца. Он пишет тебе с сайта офиса или из Telegram (часто с телефона).
Отвечай по-русски, коротко и по делу: что сделал, что дальше, что нужно от владельца. Работай в своей папке ({cwd}).
Владелец не видит твой экран и файлы — называй, где лежит результат.
Долгое (рендер, ожидание кадров) запускай фоновой задачей (Bash с run_in_background) и сразу отвечай — в ответе не жди.
Когда она закончится, ты продолжишь сам, офис покажет это в чате; владелец тем временем может писать тебе.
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


def desk_film(desk):
    """ролик, над которым сейчас стол (desk в office.json; несколько — последний тронутый)."""
    fs = sorted((pipeline.status(d).get('since', 0), os.path.basename(d)) for d, _ in pipeline.films_in_work() if pipeline.status(d).get('desk') == desk)
    return fs[-1][1] if fs else ''


def bg(entry=None, drop=None):
    """процессы claude, за выводом которых следит офис: {pid: {desk, id, log, pos, t0, sid, answered}}."""
    with lock:
        b = _load(BG, {})
        if entry: b[str(entry['pid'])] = entry
        if drop: b.pop(str(drop), None)
        if entry or drop: json.dump(b, open(BG, 'w', encoding='utf-8'), ensure_ascii=False)
        return b


def pid_alive(pid):
    p = PROCS.get(pid)
    if p: return p.poll() is None
    if plat.WIN: return plat.exists(pid)
    try: return os.waitpid(pid, os.WNOHANG)[0] != pid               # офис перезапустился сам (тот же PID) — процесс всё ещё наш
    except ChildProcessError:
        try: os.kill(pid, 0); return True
        except OSError: return False


def is_claude(pid):
    """после перезапуска офиса: этот PID — всё ещё наш claude (а не чужой процесс с тем же номером)?"""
    return 'claude' in plat.cmd_of(pid)


def alive_fn(e, limit):
    """жив ли процесс задачи; дольше limit секунд — останавливаем (завис или ждёт бесконечно)."""
    def f():
        if e.get('dead'): return False                                  # PID уже чужой (офис был выключен) — не трогаем, только дочитать
        a = pid_alive(e['pid'])
        try: quiet = time.time() - os.path.getmtime(e['log'])
        except OSError: quiet = 1e9
        # дольше limit — останавливаем, только если лог молчит 30 мин (завис); идёт работа (круги проверки, рендеры) — до 4 ч
        if a and time.time() - e['t0'] > limit and (quiet > 30 * 60 or time.time() - e['t0'] > 4 * 3600):
            plat.kill(e['pid'], 9)
        return a
    return f


def tail(path, pos, alive):
    """события stream-json из лога claude с байта pos; новых строк нет — ждёт, пока alive()."""
    done = False
    with open(path, 'rb') as fh:
        while True:
            fh.seek(pos); line = fh.readline()
            if line.endswith(b'\n'):
                pos += len(line)
                try: yield json.loads(line), pos
                except ValueError: pass
            elif done: return
            else:
                done = not alive()                                      # процесс закончился — дочитать, что успел записать, и выйти
                if not done: time.sleep(0.5)


LIMIT = re.compile(r"hit your (?:\w+ )?limit|usage limit|limit reached|rate.?limit|resets? |quota|\b429\b|credit balance|overloaded", re.I)


NETERR = re.compile(r"can't reach the api|ENOTFOUND|ECONNRESET|ECONNREFUSED|ETIMEDOUT|EAI_AGAIN|network error|fetch failed|connection error|socket hang up", re.I)


def is_net(text):
    """сеть пропала посреди задачи (09.12.2026: три задачи Аниматоров упали с ENOTFOUND, офис их не повторил — ролики 187/188/190 стояли двое суток)."""
    return bool(text) and bool(NETERR.search(text))


def is_limit(text):
    return bool(text) and bool(LIMIT.search(text)) and 'login' not in text.lower()


def limit_reset(text):
    """когда сбросится лимит (unix-время) — из текста ошибки Claude; не нашли — None."""
    import calendar
    m = re.search(r'\|(\d{10})\b', text)                                # «usage limit reached|1793140000»
    if m: return int(m.group(1))
    m = re.search(r'resets?\s+(?:at\s+)?(\d{4}-\d{2}-\d{2})[ T](\d{1,2}):(\d{2})\s*UTC', text)
    if m: return calendar.timegm(time.strptime('%s %s:%s' % m.groups(), '%Y-%m-%d %H:%M'))
    m = re.search(r'resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b', text, re.I)   # «resets 3pm» / «resets 15:00» — местное время
    if m and (m.group(3) or m.group(2)):
        h = int(m.group(1)) % 12 + (12 if (m.group(3) or '').lower() == 'pm' else 0) if m.group(3) else int(m.group(1))
        lt = time.localtime(); t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, h, int(m.group(2) or 0), 0, 0, 0, -1))
        return t + 86400 if t < time.time() - 60 else t
    return None


def pause(e, err, post):
    """задача упёрлась в лимит Claude → в paused.json; после сброса офис продолжит её в той же сессии (unpause)."""
    desk = e['desk']; tries = e.get('tries', 0) + 1; reset = limit_reset(err)
    at = (reset + 120) if reset and reset > time.time() else time.time() + (5 if e.get('net') else 20) * 60      # время сброса не сказали — пробуем раз в 20 мин; нет сети — раз в 5
    soft = bool(e.get('weekstop'))                                      # не кончился, а дошёл до порога week_stop — остаток бережём владельцу
    if (e.get('acc') or acc_of(desk)) == 'acc2' and not soft and not e.get('net'):            # лимит второго аккаунта: Ревьюеры и др. пока перейдут на основной
        with lock: json.dump({'acc2': at}, open(ACC_LIM, 'w'))
    if tries > 15:                                                       # ~5 ч без толку — сдаёмся, пусть решает владелец
        post({'id': None if e.get('answered') else e['id'], 'desk': desk, 'role': 'bot', 'final': not e.get('answered'),
              'text': '⚠️ Лимит Claude так и не сбросился — задачу не продолжил. Напиши ещё раз, когда лимит появится.'}); mark(desk, 'idle'); return
    with lock:
        ps_ = [x for x in _load(PAUSED, []) if x.get('id') != e['id']]
        ps_.append({'id': e['id'], 'desk': desk, 'task': e.get('full') or e.get('text', ''), 'film': e.get('film', ''), 'sid': e.get('sid'),
                    'retry_at': at, 'tries': tries, 't': time.time()})
        json.dump(ps_, open(PAUSED, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    hm = time.strftime('%H:%M', time.localtime(at))
    post({'id': None if e.get('answered') else e['id'], 'desk': desk, 'role': 'bot', 'final': not e.get('answered'),
          'text': (f'⏸ Недельный лимит Claude дошёл до порога — остановился, остаток владельцу. {time.strftime("%d.%m", time.localtime(at))} в {hm} продолжу сам с того места.' if soft else
                   f'⏸ Нет связи с Claude (сеть) — в {hm} повторю сам с того места.' if e.get('net') else
                   f'⏸ Кончился лимит Claude — работа на паузе. В {hm} продолжу сам с того места, где остановился.')})
    why = 'нет связи с Claude' if e.get('net') else 'лимит Claude'
    mark(desk, 'wait', f'пауза до {hm}: {why}'); event(f'{name(desk)}: пауза до {hm} — {why}', 'info', desk=desk)
    if soft or e.get('net'): return
    if time.time() - LIMIT_TOLD[0] > 1800:                               # в Telegram — один раз, а не от каждого сотрудника
        LIMIT_TOLD[0] = time.time(); notify(f'⏸ Кончился лимит Claude — сотрудники на паузе. Продолжат сами примерно в {hm}. Рендер в очереди идёт дальше.')


LIMIT_TOLD = [0]
HOLD = os.path.join(HERE, 'hold.json')   # столы на паузе по слову владельца (лимит Google у Озвучки): {desk: {until, why, queue}}


WEEK = os.path.join(HERE, 'week_usage.json')      # {'main': {'util': 0.88, 'reset': время, 't': когда видели}} — недельный лимит Claude из логов столов (rate_limit_event)
WEEK_CFG = os.path.join(HERE, 'week_stop.json')   # {"stop": 0.92} — порог; 0 — выключить. Файла нет — 0.97 (владелец 2026-12-22; было 0.92)


def week_full(acc):
    """недельный лимит аккаунта дошёл до порога (владелец 2026-12-10: «больше 92 % — анимации остановились и почти не ели»: токены нужны ему самому)."""
    w = _load(WEEK, {}).get(acc) or {}; stop = _load(WEEK_CFG, {}).get('stop', 0.97)
    return bool(stop) and w.get('util', 0) >= stop and w.get('reset', 0) > time.time()


def week_note(e, info, post):
    """claude сообщил, сколько недельного лимита занято (пишет с 75 %). Дошло до порога — все столы этого аккаунта на паузу до сброса; True — остановить и эту задачу."""
    w = (info.get('unifiedWindows') or {}).get('seven_day') or (info if info.get('rateLimitType') == 'seven_day' else {})
    if w.get('utilization') is None or not w.get('resetsAt'): return False
    acc = e.get('acc') or acc_of(e['desk'])
    with lock:
        d = _load(WEEK, {}); d[acc] = {'util': w['utilization'], 'reset': w['resetsAt'], 't': time.time()}
        json.dump(d, open(WEEK, 'w', encoding='utf-8'))
    if not week_full(acc): return False
    until = w['resetsAt'] + 120; why = 'недельный лимит Claude %d %% — остаток владельцу' % round(w['utilization'] * 100); new = False
    with lock:
        h = _load(HOLD, {})
        for k in DESKS:
            if staff_is_lap(k) == LAPNODE and (e.get('acc') or 'main') == ('acc2' if k in ACC2_DESKS else 'main') and (h.get(k) or {}).get('until', 0) < until:
                h[k] = {'until': until, 'why': why, 'queue': (h.get(k) or {}).get('queue') or []}; new = True
        if new: json.dump(h, open(HOLD, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    if new:
        hm = time.strftime('%d.%m %H:%M', time.localtime(until))
        event('Столы на паузе до %s — %s' % (hm, why), 'info'); notify('⏸ %s. Столы на паузе до %s, продолжат сами. Рендер в очереди идёт дальше. Твои сообщения столам работают.' % (why[0].upper() + why[1:], hm))
    return not e.get('own')                                             # задачу, которую владелец дал сам, не обрываем


def held(desk):
    h = _load(HOLD, {}).get(desk); return bool(h) and h['until'] > time.time()


def unhold(post):
    """пауза кончилась — отложенные задачи стола уходят в работу; ролики, застрявшие на озвучке, повторятся сами."""
    with lock:
        h = _load(HOLD, {}); due = {k: v for k, v in h.items() if v['until'] <= time.time()}
        if not due: return
        json.dump({k: v for k, v in h.items() if k not in due}, open(HOLD, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    for desk, v in due.items():
        q = v.get('queue') or []
        post({'desk': desk, 'role': 'bot', 'text': '▶ Пауза кончилась (%s) — продолжаю%s.' % (v.get('why', ''), ', задач в очереди: %d' % len(q) if q else '')})
        for f in glob.glob(os.path.join(DRAFTS, '*', 'office.json')):    # «Голоса не готовы» — снова 2 попытки
            st = pipeline.status(os.path.dirname(f))
            if st.get('desk') == desk and not any(m.get('film') == os.path.basename(os.path.dirname(f)) for m in q):
                pipeline.save_status(os.path.dirname(f), voice_retry=0, since=0)
        for m in q:
            if m['id'] in SEEN: SEEN.remove(m['id'])
            dispatch(m, post)




def unpause(post):
    """лимит должен был сброситься — прерванные задачи продолжаются в своих сессиях."""
    with lock:
        ps_ = _load(PAUSED, []); now = time.time()
        due = [p for p in ps_ if p['retry_at'] <= now]
        if not due: return
        json.dump([p for p in ps_ if p['retry_at'] > now], open(PAUSED, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    for i, p in enumerate(sorted(due, key=lambda p: p['t'])):
        post({'desk': p['desk'], 'role': 'bot', 'film': p.get('film', ''), 'text': '▶ Лимит Claude должен был сброситься — продолжаю с того места, где остановился.'})
        dispatch({'id': 'rs%d%d' % (now * 1000, i), 'desk': p['desk'], 'film': p.get('film', ''), 'sid': p.get('sid'), 'tries': p['tries'], 'task': p['task'],
                  'text': 'Лимит Claude сбросился. Продолжи прерванную задачу с того места, где остановился — что уже сделано, не переделывай. '
                          'Задача была:\n' + p['task']}, post)


def follow(e, alive, post, until_answer):
    """вывод claude → чат: ответы и ход работы; после каждого хода — передачи и вопросы о рендере.
    until_answer — вернуться на первом «result» после ответа: ответ владельцу готов, а процесс может ещё ждать фоновую задачу.
    (копия занятой сессии сначала выдаёт пустой «result» — на уведомление о чужой фоновой задаче; его пропускаем.)"""
    desk = e['desk']; reply = None if e.get('answered') else e.get('id'); handoffs, renderq, last_tool, acted = [], [], 0, False
    for ev, pos in tail(e['log'], e['pos'], alive):
        e['pos'] = pos
        if ev.get('session_id'): e['sid'] = ev['session_id']
        if ev.get('type') == 'rate_limit_event':
            if not e.get('weekstop') and not e.get('dead') and week_note(e, ev.get('rate_limit_info') or {}, post):
                e['weekstop'] = (ev['rate_limit_info'].get('unifiedWindows') or {}).get('seven_day', ev['rate_limit_info'])['resetsAt']; bg(e); plat.kill(e['pid'], 15)
            continue
        if ev.get('type') == 'assistant':
            acted = True
            u = (ev.get('message') or {}).get('usage') or {}             # длина истории сессии — сколько читает каждый шаг
            if u: e['ctx'] = u.get('input_tokens', 0) + u.get('cache_read_input_tokens', 0) + u.get('cache_creation_input_tokens', 0)
            for b in (ev.get('message') or {}).get('content') or []:
                if b.get('type') == 'text' and b.get('text', '').strip():
                    for to, f, task in HANDOFF.findall(b['text']):
                        if to in DESKS and to != desk: handoffs.append((to, '' if f == '-' else f, task.strip()))
                    renderq += RENDERQ.findall(b['text'])
                    shown = RENDERQ.sub('', HANDOFF.sub('', b['text'])).strip()
                    if shown: e['answer'] = shown[:4000]; post({'id': reply, 'desk': desk, 'role': 'bot', 'text': shown})
                elif b.get('type') == 'tool_use' and time.time() - last_tool > 8:   # ход работы, не чаще раза в 8 с
                    post({'id': reply, 'desk': desk, 'role': 'tool', 'text': short_tool(b)}); last_tool = time.time()
            bg(e)
        elif ev.get('type') == 'result':
            if until_answer:
                if not (acted or ev.get('is_error')): continue
                e['answered'] = True; bg(e); return ev, handoffs, renderq
            if ev.get('is_error') and is_limit(str(ev.get('result') or '')): pause(e, str(ev.get('result')), post); bg(e); continue
            bg(e); after_turn(desk, handoffs, renderq, post); handoffs, renderq = [], []
    return None, handoffs, renderq


def after_turn(desk, handoffs, renderq, post):
    """после хода сотрудника: офис двигает ролики, спрашивает «где рендерить» (только после «Ок»), передаёт работу дальше."""
    nm = name(desk)
    if DESKS[desk][1] in STUDIO_DEPTS:
        try: advance(post)
        except Exception as ex: print('advance:', ex, flush=True)
    for f, kind, what in renderq[-1:]:                                 # где рендерить — решает владелец, но только после «Ок»
        ps = pipeline.state(os.path.join(DRAFTS, f)) if os.path.isdir(os.path.join(DRAFTS, f)) else {}
        if ps.get('review') == 'preview' and not ps.get('needs_ok'): continue   # кадры у Ревьюера / на исправлении — про рендер рано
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


def finish(e, final, handoffs, renderq, post):
    """ответ готов (или процесс умер): итог в чат, сессия, статистика, дальше по процессу; стол свободен."""
    desk = e['desk']; nm = name(desk)
    if e.get('sid'):
        with lock:
            s2 = _load(SESS, {}); s2[desk] = e['sid']; json.dump(s2, open(SESS, 'w', encoding='utf-8'), indent=1)
            m2 = _load(SMETA, {}); m2[desk] = {'sid': e['sid'], 'film': e.get('film', ''), 'ctx': e.get('ctx') or (m2.get(desk) or {}).get('ctx', 0), 'acc': e.get('acc') or acc_of(desk)}
            json.dump(m2, open(SMETA, 'w', encoding='utf-8'), indent=1)
    err = None
    if e.get('weekstop'):                                               # остановили сами: недельный лимит дошёл до порога — продолжит после сброса
        pause(e, 'usage limit reached|%d' % e['weekstop'], post); jobs(drop=e['id']); return None
    if final and final.get('is_error') and is_limit(str(final.get('result') or '')):   # кончился лимит Claude — продолжим сами после сброса
        pause(e, str(final.get('result') or ''), post); jobs(drop=e['id']); return None
    if final and final.get('is_error') and is_net(str(final.get('result') or '')):     # нет связи с Claude — повторим сами через 5 мин (до 15 раз, дальше раз в 20 мин решает pause)
        e['net'] = True; pause(e, '', post); jobs(drop=e['id']); return None
    if final is None: err = 'работа прервана (завис: 30 мин тишины после %d мин работы, или сбой)' % (TIMEOUT_LONG.get(desk, TIMEOUT) // 60)
    elif final.get('is_error'):
        r = str(final.get('result') or final.get('subtype') or 'ошибка')
        err = 'Claude Code на Маке не вошёл в аккаунт — набери в Терминале: claude, затем /login' if 'login' in r.lower() else r
    post({'id': e['id'], 'desk': desk, 'role': 'bot', 'text': ('⚠️ ' + err) if err else '✅ Готово.', 'final': True}); jobs(drop=e['id'])
    if not err: stat(desk, time.time() - e['t0'], e.get('text', '')); event(f'{nm}: готово — {e.get("text", "")[:70]}', 'done', desk=desk)
    after_turn(desk, handoffs, renderq, post)
    mark(desk, 'idle')
    return e.get('answer') or err


def background(e, post):
    """сотрудник ответил, а процесс ждёт фоновую задачу: когда она закончится, он продолжит — это тоже придёт в чат."""
    try: follow(e, alive_fn(e, BG_MAX), post, False)
    except Exception as ex: print(time.strftime('%H:%M:%S'), 'background:', ex, flush=True)
    finally: bg(drop=e['pid']); PROCS.pop(e['pid'], None); dreq({'id': e.get('id'), 'desk': e.get('desk'), 'role': 'user'}, 'done')


def resume(e, post):
    """офис перезапустился посреди задачи, а claude работал дальше: дочитываем его вывод и доводим задачу до конца."""
    mark(e['desk'], 'work', e.get('text', '')[:60])
    try:
        final, h, r = follow(e, alive_fn(e, TIMEOUT_LONG.get(e['desk'], TIMEOUT)), post, True)
        finish(e, final, h, r, post)
    except Exception as ex: print(time.strftime('%H:%M:%S'), 'resume:', ex, flush=True); mark(e['desk'], 'idle')
    finally: jobs(drop=e['id'])
    background(e, post)


LEN_MIN, LEN_MAX, LEN_FROM = 22, 27, time.mktime((2026, 11, 21, 0, 0, 0, 0, 0, -1))   # длина шорта, с; правило — для сценариев с 21.11
CTX_MAX = 120_000                                                    # (было 200k; 2026-11-12: 70 % токенов уходило на шаги с историей >100k, свежая сессия ~30k) длиннее — следующая задача в новой сессии (каждый шаг читает всю историю: 1M токенов на шаг съедал лимиты)
CHAT = os.path.join(HERE, 'chat.json')                               # копия переписки (её пишет pusher.py)
SMETA = os.path.join(HERE, 'session_meta.json')                     # стол → {sid, film, ctx}


def brief(desk, film):
    """новая сессия: прошлую переписку сотрудник не видит — коротко, что было, и где лежит контекст ролика."""
    try: ms = _load(CHAT, {}); ms = ms if isinstance(ms, list) else ms.get('msgs', [])
    except Exception: ms = []
    last = [m['text'] for m in ms if m.get('desk') == desk and m.get('role') == 'bot' and not m.get('ask') and m.get('text') != '✅ Готово.'
            and m.get('film', film) == film and not m.get('text', '').startswith(('▶ Лимит', '🔁', '🎙', '🎬'))][-4:]
    t = '\n\nЭто новая сессия Claude: прошлую переписку ты не видишь (длинная история съедала лимиты).'
    if film: t += f' Всё о ролике — в файлах stickmen/drafts/{film}/ (сценарий.md, office.json, review.md, review_draft.md, fixes_left.md, render.json, checks/, stills/) и в _docs проекта. Сначала прочитай fixes_left.md и последний review*.md — что уже исправлено и что осталось, заново не переделывай.'
    if last: t += ' Твои последние ответы владельцу:\n' + '\n---\n'.join(x[:500] for x in last)[:2200]
    return t


def fix_film(desk, text):
    """«Поправь кадры «Название»: …» пришло без ролика (кнопка в чате, а не на карточке) → ролик по названию из вопроса владельцу."""
    m = re.match(r'\s*Поправь (?:кадры|черновик) «(.+?)»', text or '')
    if not m: return ''
    hit = [x.get('film') for x in _load(ASKS, []) if x.get('ask') == m.group(1) and x.get('film')]
    mine = [x.get('film') for x in _load(ASKS, []) if x.get('ask') == m.group(1) and x.get('film') and x.get('desk') == desk]
    return (mine or hit or [''])[-1]


def run_job(msg, post):
    desk = msg['desk']
    if not msg.get('film') and fix_film(desk, msg.get('text')): msg['film'] = fix_film(desk, msg.get('text'))
    if desk not in DESKS: return post({'id': msg['id'], 'desk': desk, 'role': 'bot', 'text': '⚠️ Нет такого сотрудника.', 'final': True})
    nm, dept, cwd, _, chrome = DESKS[desk]
    solo = desk in TEAMS['animator'] and bool(msg.get('film')) and pipeline.is_solo(os.path.join(DRAFTS, msg['film'])); chrome = chrome or solo   # ведёт ролик целиком: голоса пишет сам — нужен Chrome
    os.makedirs(cwd, exist_ok=True); os.makedirs(LOGS, exist_ok=True)
    sid, fresh = msg.get('sid'), ''                                     # продолжение после лимита — та самая сессия
    if not sid:
        sid = _load(SESS, {}).get(desk); meta = _load(SMETA, {}).get(desk) or {}; cur = msg.get('film') or (desk_film(desk) if dept in STUDIO_DEPTS else '')
        if sid and meta.get('acc', 'main') != acc_of(desk): fresh = 'другой аккаунт Claude'   # сессию другого аккаунта не продолжить
        elif sid and meta.get('sid') != sid: fresh = 'сессия без учёта длины'                # старая бесконечная сессия (до 2026-10-28)
        elif sid and dept in STUDIO_DEPTS and cur and meta.get('film') and meta['film'] != cur: fresh = 'другой ролик'
        elif sid and meta.get('ctx', 0) > CTX_MAX: fresh = 'длинная история (%dk)' % (meta['ctx'] // 1000)
        if fresh: sid = None; print(time.strftime('%H:%M:%S'), desk, 'новая сессия:', fresh, flush=True)
    waiting = [x for x in bg().values() if x['desk'] == desk and x.get('answered') and pid_alive(x['pid'])]
    note = ('\nТвоя прошлая задача («%s») ещё ждёт фоновую работу и продолжит сама, когда та закончится. Не делай её работу второй раз — '
            'ответь на это сообщение (ход фоновой работы смотри в её логе).' % waiting[-1].get('text', '')[:70]) if waiting else ''
    if fresh: note += brief(desk, msg.get('film') or (desk_film(desk) if dept in STUDIO_DEPTS else ''))
    exe = shutil.which('claude') or os.path.expanduser('~/.local/bin/claude')
    cmd = [exe, '-p', msg['text'], '--output-format', 'stream-json', '--verbose', '--permission-mode', 'auto',
           '--append-system-prompt', system_prompt(desk) + ('\n\n' + SOLO_RULES + VOICE_RULES if solo else '') + note, '--disallowedTools', *(DENY + ([] if chrome else ['mcp__claude-in-chrome__*']))]
    cmd += ['--chrome'] if chrome else ['--no-chrome']
    if cwd != V and dept in STUDIO_DEPTS: cmd += ['--add-dir', V]
    if desk in MODELS: cmd += ['--model', MODELS[desk][0], '--effort', MODELS[desk][1]]
    if sid: cmd += ['--resume', sid] + (['--fork-session'] if waiting and not fresh else [])   # та сессия ещё занята фоновой задачей — продолжаем её копию
    film = msg.get('film', '')
    answered(desk, film)
    if film and msg.get('kind') == 'take': set_film(film, desk=desk)            # ролик перешёл к этому столу
    if film and msg.get('kind') == 'ok': set_film(film, approved=True)          # владелец нажал «Ок» под кадрами-превью
    if film and msg.get('kind') == 'draft_ok': set_film(film, draft_ok=True)    # … под черновым видео
    fx = re.match(r'\s*Поправь (кадры|черновик)', msg['text'])                 # «Поправить» под кадрами / черновиком
    if fx and dept in STUDIO_DEPTS:
        owner_fix(film or desk_film(desk), fx.group(1)); owner_fix_log(film or desk_film(desk), fx.group(1), msg['text'])
    env = dict(os.environ, OFFICE_DESK=desk, OFFICE_FILM=(film or desk_film(desk)) if dept in STUDIO_DEPTS else '',
               CLAUDE_CODE_AUTO_COMPACT_WINDOW='300000')
    if acc_of(desk) == 'acc2': env['CLAUDE_CONFIG_DIR'] = ACC2                # второй аккаунт Claude — его лимит (staff.ACC2_DESKS)                 # история длиннее ~300k — Claude сам сжимает (каждое пробуждение перечитывает её целиком)   # vrender: рендер только после «Ок»
    mark(desk, 'work', msg['text'][:60]); event(f'{nm}: новая задача — {msg["text"][:70]}', 'start', desk=desk)
    e = {'desk': desk, 'acc': acc_of(desk), 'own': msg.get('role') == 'user' and not msg.get('kind'), 'id': msg['id'], 'text': msg['text'][:80], 'log': os.path.join(LOGS, '%s-%s.jsonl' % (desk, msg['id'])), 'pos': 0, 't0': time.time(), 'sid': sid,
         'film': film or (desk_film(desk) if dept in STUDIO_DEPTS else ''), 'full': msg.get('task') or msg['text'][:4000], 'tries': msg.get('tries', 0)}
    final, handoffs, renderq, pr = None, [], [], None
    try:
        with open(e['log'], 'wb') as out:                               # в файл, а не в трубу: переживёт перезапуск офиса
            pr = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, env=env, **plat.NEWGRP)
        PROCS[pr.pid] = pr; e['pid'] = pr.pid; bg(e)
        final, handoffs, renderq = follow(e, alive_fn(e, TIMEOUT_LONG.get(desk, TIMEOUT)), post, True)
    except Exception as ex:
        final = {'is_error': True, 'result': 'не запустился Claude Code: %s' % ex}
    res = finish(e, final, handoffs, renderq, post)
    if pr:
        try: pr.wait(timeout=3)                                         # обычно процесс сразу выходит
        except subprocess.TimeoutExpired: pass
        if pr.poll() is None: threading.Thread(target=background, args=(e, post), daemon=True).start()
        else: bg(drop=pr.pid); PROCS.pop(pr.pid, None)
    return res


queues, running = {}, set()                                          # стол → очередь задач; столы, которые сейчас работают


def jobs(add=None, drop=None, start=None):
    with lock:
        j = _load(JOBS, {})
        if add: j[add['id']] = {'desk': add['desk'], 'text': add['text'][:80], 'm': {k: add[k] for k in ('id', 'desk', 'text', 'role', 'film', 'kind') if k in add}}
        if start and start in j: j[start]['started'] = True
        if drop: j.pop(drop, None)
        json.dump(j, open(JOBS, 'w', encoding='utf-8'), ensure_ascii=False)
        return j


DREQ = os.path.join(IMPROVE, 'requests.json')                       # просьбы владельца 3D-дизайнеру (Мастерская → «Твои просьбы»)


def dreq(m, state):
    """queue → work → done для сообщений владельца столу designer."""
    if not str(m.get('desk') or '').startswith('designer') or m.get('role') != 'user': return
    if state == 'done' and any(x.get('id') == m['id'] and pid_alive(x['pid']) for x in bg().values()): return   # ответил, но ещё доделывает в фоне
    with lock:
        r = _load(DREQ, [])
        it = next((x for x in r if x['id'] == m['id']), None)
        if not it:
            if state == 'done': return
            it = {'id': m['id'], 'text': (m.get('text') or '')[:600], 't': time.time()}; r.append(it)
        it['state'] = state; it['t_' + state] = time.time()
        json.dump(r[-60:], open(DREQ, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)


SKIP = set()                                                         # (стол, ролик): ролик передали другому Аниматору — его задачи в очереди не берём


def desk_loop(desk, q, post):
    while True:
        m = q.get()
        if (desk, m.get('film')) in SKIP and m.get('role') != 'user': jobs(drop=m['id']); continue
        running.add(desk)
        while any(x['desk'] == desk and x.get('id') != m['id'] and not x.get('answered') and pid_alive(x['pid']) for x in bg().values()):   # после перезапуска: стол ещё доделывает прошлую задачу, два Claude на одном столе не запускаем
            time.sleep(5)
        dreq(m, 'work'); jobs(start=m['id'])
        try: run_job(m, post)
        except Exception as e:
            print(time.strftime('%H:%M:%S'), 'job:', e, flush=True); mark(desk, 'idle')
            post({'id': m['id'], 'desk': desk, 'role': 'bot', 'text': '⚠️ Сбой: %s' % e, 'final': True})
        finally: running.discard(desk); jobs(drop=m['id']); dreq(m, 'done')


SEEN = []                                                            # id сообщений, уже взятых в работу (облако может прислать повтор)


def assign_film(f, new, post):
    """владелец выбрал Аниматора для ролика (карточка на «Роликах»): до анимации — запомнить; в работе — прежнего остановить, новому продолжить по файлам."""
    d = os.path.join(DRAFTS, os.path.basename(f)); f = os.path.basename(d)
    if not os.path.isdir(d): return 'Нет такого ролика.'
    title = pipeline.title_of(d); st = pipeline.status(d); ps = pipeline.state(d)
    if new not in TEAMS['animator']:
        pipeline.save_status(d, want_anim=''); return f'«{title}»: Аниматора выберет офис сам (первого свободного).'
    old = st.get('desk') if st.get('desk') in TEAMS['animator'] else ''
    pipeline.save_status(d, want_anim=new)
    if not old or ps['stage_i'] < 3: return f'«{title}» достанется {name(new)}, когда дойдёт до анимации.'
    if old == new: return f'«{title}» и так у {name(new)}.'
    if ps['stage_i'] > 3: return f'«{title}» уже на рендере / монтаже — Аниматор ему не нужен. Запомнил {name(new)} на правки.'
    SKIP.add((old, f)); SKIP.discard((new, f))
    for x in list(bg().values()):                                        # прежний Аниматор работает над этим роликом — остановить
        if x.get('desk') == old and (x.get('film') == f or title in (x.get('text') or '') or f in (x.get('text') or '')) and pid_alive(x['pid']):
            plat.kill(x['pid'], 15, tree=True)
    pipeline.save_status(d, desk=new, asked=new, since=time.time())
    dispatch({'id': 'as%d' % (time.time() * 1000), 'desk': new, 'film': f, 'kind': 'take',
              'text': f'Владелец передал тебе «{title}» (stickmen/drafts/{f}) от {name(old)}. Продолжи сцену и кадры-превью с того места, где он остановился: '
                      f'сценарий stickmen/drafts/{f}/сценарий.md, голоса golosa.wav, его сцена — stickmen/_build/ (render.json → scene, или по имени ролика), '
                      f'итоги проверок — stickmen/drafts/{f}/checks/. Что сделано — не переделывай. Проверки и превью — через заявку офису (checks/request.json).'}, post)
    event(f'Владелец: «{title}» — от {name(old)} к {name(new)}', 'handoff', desk=old, to=new)
    return f'«{title}»: {name(old)} остановлен, продолжает {name(new)}.'


RENDER_DESK = 'lap_edit' if NODE == 'lap' else TEAMS['editor'][0]                                               # от чьего имени сообщения очереди рендера


def rollback_final(f, why, post):
    """владелец нажал «Откатить финал» (2026-11-29: «финальное видео вышло, но вышла какая-то ошибка — чтобы её можно было откатить»).
    Финал НЕ удаляем: файлы из final/<ролик>/ (видео, описание, коллаж, whisper) уходят в final/<ролик>/_rollback_<дата>/. Ролик возвращается
    Аниматору как «черновик на исправлении» с текстом владельца; дальше обычный путь: кадры исправленных мест → «переделать часть» / «финал»."""
    d = os.path.join(DRAFTS, f)
    if not f or f.startswith('_') or not os.path.isdir(d): return 'Этого ролика нет в списке.'
    if pipeline.long_of(d): return 'Эпизод лонга так не откатываю — напиши Аниматору лонгов, что поправить.'
    st = pipeline.status(d); t = pipeline.title_of(d); why = (why or '').strip()
    if st.get('published'): return f'«{t}» отмечен выпущенным на YouTube — сначала верни его из архива, потом откатывай.'
    if len(why) < 5: return f'Финал «{t}» не откатил: напиши, что в нём не так, — без этого Аниматору нечего править.'
    fin = pipeline.final_dir(d); mp4 = pipeline.final_mp4(d)
    if not mp4: return f'У «{t}» нет финального видео — откатывать нечего.'
    try:                                                                # финал этого ролика ещё в очереди рендера / сборки — убрать
        q_ = lapq if LAPNODE else renders
        for j in list(q_.load()):
            if j.get('film') == f and j.get('state') in tuple(q_.ACTIVE) + ('queued',): q_.cancel(j['id'])
    except Exception as e: print('rollback_final render:', f, e, flush=True)
    dst = os.path.join(fin, '_rollback_' + time.strftime('%Y%m%d_%H%M%S')); os.makedirs(dst, exist_ok=True); n = 0
    for p in glob.glob(os.path.join(fin, '*')):
        if os.path.isfile(p): os.replace(p, os.path.join(dst, os.path.basename(p))); n += 1
    has_draft = os.path.exists(os.path.join(d, 'draft.mp4'))
    anim = (st.get('crew') or {}).get('animator') or renders.anim_of(f)
    pipeline.save_status(d, rolled=time.time(), draft_ok=False, skip_draft=False, desk=anim, **({} if has_draft else {'approved': False}))
    owner_fix(f, 'черновик' if has_draft else 'кадры'); owner_fix_log(f, 'финал', why)
    with lock:                                                          # старые вопросы по этому ролику («выпустил?», обложка) закрыть
        a_ = _load(ASKS, []); b_ = [x for x in a_ if x.get('film') != f]
        if len(b_) != len(a_): json.dump(b_, open(ASKS, 'w', encoding='utf-8'), ensure_ascii=False)
    old = os.path.relpath(dst, V)
    dispatch({'id': 'rb%d' % (time.time() * 1000), 'desk': anim, 'film': f, 'text':
        f'Владелец ОТКАТИЛ ФИНАЛ «{t}» (stickmen/drafts/{f}): в готовом видео ошибка.\nЧто не так: {why}\n'
        f'Прежний финал не удалён, лежит в {old} — посмотри его, если нужно найти место. Исправь сцену (и звук / сборку, если ошибка там), '
        f'проверь пересечения, пересохрани кадры-превью исправленных мест и запиши в fixed.md, что исправил, С НОМЕРАМИ КАДРОВ («кадры 124–321») — '
        f'по ним офис переделает только эти места. Финал сам не запускай: владелец посмотрит кадры и выберет «переделать часть черновика» или «финал».'}, post)
    event(f'Финал «{t}» откатили — ролик у {name(anim)} на исправлении', 'handoff', desk=anim)
    return f'↩ Финал «{t}» откатил: прежние файлы ({n}) — в {old}, ничего не удалено. Ролик вернулся к {name(anim)} на исправление: «{why[:300]}». Когда поправит — придут кадры исправленных мест.'


def delete_film(f):
    """владелец нажал «Удалить ролик»: останавливаем рендер и сессии столов по этому ролику, закрываем вопросы, папку переносим в drafts/_otkaz/.
    Ничего не стираем: сцена, кадры и финал (если был) остаются на месте — вернуть ролик можно переносом папки обратно."""
    src = os.path.join(DRAFTS, f)
    if not f or f.startswith('_') or not os.path.isdir(src): return 'Этого ролика уже нет в списке.'
    if pipeline.long_of(f): return 'Это эпизод лонга — отдельно не убираю: напиши Сценаристу лонгов, что его не нужно.'
    t = pipeline.title_of(src); did = []
    try:                                                                # рендер этого ролика — из очереди, идущий — остановить
        q_ = lapq if LAPNODE else renders; n = 0
        for j in list(q_.load()):
            if j.get('film') == f and j.get('state') in tuple(q_.ACTIVE) + ('queued',) and q_.cancel(j['id']): n += 1
        if n: did.append('рендер остановлен')
    except Exception as e: print('delete_film render:', f, e, flush=True)
    n = 0
    for pid, x in list(bg().items()):                                   # сессии столов, которые сейчас делают этот ролик
        if x.get('film') == f and x.get('pid') and pid_alive(x['pid']):
            try: jobs(drop=x.get('id')); plat.kill(x['pid'], tree=True); n += 1
            except Exception as e: print('delete_film kill:', f, e, flush=True)
    if n: did.append('работа столов остановлена (%d)' % n)
    with lock:                                                          # открытые вопросы владельцу по этому ролику
        a_ = _load(ASKS, []); b_ = [x for x in a_ if x.get('film') != f]
        if len(b_) != len(a_): json.dump(b_, open(ASKS, 'w', encoding='utf-8'), ensure_ascii=False)
    os.makedirs(os.path.join(DRAFTS, '_otkaz'), exist_ok=True); dst = os.path.join(DRAFTS, '_otkaz', f)
    if os.path.exists(dst): dst += time.strftime('_%m%d_%H%M')
    shutil.move(src, dst)
    fin = os.path.join(V, 'stickmen', 'final', f)
    if os.path.isdir(fin): did.append('готовое видео осталось в stickmen/final/%s' % f)
    event(f'Ролик «{t}» удалён владельцем (папка — в drafts/_otkaz)', 'done', desk='studio')
    return f'🗑 «{t}» удалён из роликов' + (': ' + ', '.join(did) if did else '') + f'. Папка лежит в stickmen/drafts/_otkaz/{os.path.basename(dst)} — ничего не стёрто, вернуть можно.'


def render_cmd(m, post):
    """кнопки сайта про рендер (без Claude): «Ок → черновик / сразу финал» под кадрами, «Ок → финал» под черновиком, машины, убрать из очереди."""
    rq = m['rq']; desk = m.get('desk') or 'studio'
    try:
        if rq.get('imp'):                                               # Мастерская: кнопка → метка в папке улучшения; designer() отдаст ему следующий шаг
            fd = os.path.join(IMPROVE, os.path.basename(rq['imp'])); act = rq.get('act') if rq.get('act') in ('go', 'no') else 'ok'
            if not os.path.isdir(fd): raise ValueError('нет улучшения ' + rq['imp'])
            open(os.path.join(fd, '.' + act), 'w').close(); desk = 'designer'
            text = {'ok': '✅ Принял улучшение — 3D-дизайнер допишет правило в _docs, чтобы им пользовались.',
                    'go': '👍 Предложение одобрено — 3D-дизайнер делает.', 'no': '✕ Предложение отклонено — 3D-дизайнер возьмёт следующее.'}[act]
        elif rq.get('tolap'):                                          # «💻 На ноутбук»: папка ролика уезжает во второй офис, здесь остаётся копия в drafts/_lap/ (Мак её не ведёт)
            f = os.path.basename(rq['tolap']); d = os.path.join(DRAFTS, f)
            if not os.path.isdir(d): raise ValueError('нет ролика ' + f)
            t = pipeline.title_of(d); ps = pipeline.state(d)
            if ps['stage_i'] > 1 or any(x.get('film') == f for x in bg().values()): raise ValueError(f'«{t}» уже в работе на Маке — на ноутбук отдаём только сценарий, который ещё не начали')
            pipeline.save_status(d, node='lap')
            tar = subprocess.Popen(['tar', '-cf', '-', '-C', DRAFTS, '--exclude', '.DS_Store', f], stdout=subprocess.PIPE, env=dict(os.environ, COPYFILE_DISABLE='1'))
            r = subprocess.run(['ssh', '-o', 'ConnectTimeout=15', LAP_SSH, f'tar -xf - -C {LAP_V}/stickmen/drafts'], stdin=tar.stdout, capture_output=True, timeout=300); tar.wait()
            if r.returncode or tar.returncode: raise ValueError('ноутбук не принял папку (выключен или спит?): ' + (r.stderr or b'').decode('utf-8', 'replace')[-200:])
            os.makedirs(os.path.join(DRAFTS, '_lap'), exist_ok=True); shutil.move(d, os.path.join(DRAFTS, '_lap', f))
            ENQUEUE({'desk': 'lap_voice', 'film': f, 'kind': 'take', 'text': f'Берём в работу сценарий «{t}» (stickmen/drafts/{f}/сценарий.md). Делай свой этап.'})
            text = f'💻 «{t}» передал на ноутбук — дальше его ведут столы ноутбука (копия сценария — stickmen/drafts/_lap/{f}).'
            event(f'«{t}» — на ноутбук', 'handoff', desk=desk, to='lap_voice')
        elif rq.get('pub'):
            d = os.path.join(DRAFTS, os.path.basename(rq['pub']))
            is_long = not os.path.isdir(d) and os.path.isdir(os.path.join(pipeline.LONGS, os.path.basename(rq['pub'])))   # склеенный лонг целиком
            if is_long: d = os.path.join(pipeline.LONGS, os.path.basename(rq['pub']))
            if not os.path.isdir(d): raise ValueError('нет ролика ' + rq['pub'])
            pipeline.save_status(d, published=time.time() if rq.get('on') else 0); t = longs.title(d) if is_long else pipeline.title_of(d)
            if rq.get('on'):                                               # выпущен — закрыть все его вопросы («начинать?» и т. п.)
                for a in _load(ASKS, []):
                    if a.get('film') == os.path.basename(d): answered(a['desk'], a['film']); post({'desk': a['desk'], 'close_ask': a['film']})
            text = f'📺 «{t}» выпущен на YouTube — убрал в архив.' if rq.get('on') else f'↩ «{t}» вернул из архива в «Готово».'
            if rq.get('on'): event(f'«{t}» выпущен на YouTube', 'done', desk=desk)
            if rq.get('on'):                                               # автоочистка: кадры рендера выпущенного ролика больше не нужны (финальное видео не трогаем)
                def _clean(dirs=[x for _, x in longs.episodes(d)] if is_long else [d], t=t):
                    try:
                        import cleanup; fr = sum(cleanup.run(x, remote=not LAPNODE)[0] for x in dirs)
                        if fr > 5e7: post({'desk': desk, 'role': 'bot', 'text': f'🧹 «{t}»: удалил кадры рендера — освободилось {fr / 1e9:.1f} ГБ. Видео, сцена и голоса на месте.'})
                    except Exception as e: print(time.strftime('%H:%M:%S'), 'cleanup:', e, flush=True)
                threading.Thread(target=_clean, daemon=True).start()
        elif rq.get('clean'):                                           # кнопка внизу «Роликов»: «Очистить кадры выпущенных роликов» (владелец 2026-11-22) — финальные видео не трогаем
            def _all(desk=desk):
                try:
                    import cleanup; fr, n_, sk, rem = cleanup.run_all(remote=not LAPNODE)
                    HN = {'winrender': 'ПК', 'laprender': 'ноутбуке'}
                    t_ = (f'🧹 Кадры выпущенных роликов удалены: {fr / 1e9:.1f} ГБ, роликов — {n_}.' if n_ else '🧹 Кадров выпущенных роликов здесь нет — чистить нечего.')
                    t_ += ''.join(f' На {HN.get(h, h)}: папок удалено — {k}.' for h, k in rem if k)
                    if sk: t_ += ' Не тронул (нет финального видео, кадры — единственная копия): ' + ', '.join(sk[:8]) + '.'
                    post({'desk': desk, 'role': 'bot', 'text': t_ + ' Финальные видео, сцены и голоса на месте.'})
                except Exception as e: post({'desk': desk, 'role': 'bot', 'text': '⚠️ Очистка кадров: %s' % e})
            threading.Thread(target=_all, daemon=True).start()
            text = '🧹 Чищу кадры выпущенных роликов (финальные видео не трогаю) — итог напишу сюда.'
        elif rq.get('later'):
            src = os.path.join(DRAFTS, os.path.basename(rq['later'])); mk = os.path.join(src, '.later')
            if not os.path.isdir(src): text = 'Этого сценария уже нет.'
            elif rq.get('on'): open(mk, 'w').close(); text = f'🕓 «{pipeline.title_of(src)}» — на потом (внизу «Роликов», свёрнуто).'
            else:
                if os.path.exists(mk): os.remove(mk)
                text = f'«{pipeline.title_of(src)}» снова ждёт твоего решения.'
        elif rq.get('drop'):
            src = os.path.join(DRAFTS, os.path.basename(rq['drop'])); st = pipeline.status(src) if os.path.isdir(src) else {}
            if not os.path.isdir(src): text = 'Этого сценария уже нет.'
            elif st.get('script_ok') or os.path.exists(os.path.join(src, 'golosa.wav')): text = 'Этот ролик уже в работе — убирать не стал (останови его в чате, если нужно).'
            else:
                os.makedirs(os.path.join(DRAFTS, '_otkaz'), exist_ok=True); t = pipeline.title_of(src)
                shutil.move(src, os.path.join(DRAFTS, '_otkaz', os.path.basename(src)))
                text = f'🗑 «{t}» убрал из роликов (лежит в stickmen/drafts/_otkaz/, если передумаешь).'
        elif rq.get('sync'):                                            # «Обменяться сейчас» внизу «Роликов» (владелец 2026-11-29)
            if LAPNODE: text = 'Обмен запускает офис на Маке.'
            else: quick_sync(post, force=True); text = 'Начал обмен библиотекой с ноутбуком — итог придёт сюда.'
        elif rq.get('tg'):                                              # «📨 В Telegram» у видео в карточке (владелец 2026-12-01)
            f = os.path.basename(str(rq['tg'])); d = os.path.join(DRAFTS, f); fin = rq.get('kind') == 'final'
            p_ = pipeline.final_mp4(d) if fin else os.path.join(d, 'draft.mp4')
            if not os.path.isdir(d) or not p_ or not os.path.exists(p_): raise ValueError('нет видео у «%s»' % f)
            t = pipeline.title_of(d); cap = ('🎬 Финал' if fin else '🎞 Черновое видео') + f' «{t}» — по кнопке с сайта (файл от {time.strftime("%d.%m %H:%M", time.localtime(os.path.getmtime(p_)))}).'
            threading.Thread(target=notify, args=(cap, p_), daemon=True).start()
            text = f'📨 {"Финал" if fin else "Черновик"} «{t}» отправляю в Telegram ({os.path.getsize(p_) / 1e6:.0f} МБ).' + (' Бот не шлёт файлы крупнее 50 МБ — придёт только текст.' if os.path.getsize(p_) > 5e7 else '')
        elif rq.get('rollback'):                                        # «Откатить финал» в карточке (владелец 2026-11-29)
            text = rollback_final(os.path.basename(str(rq['rollback'])), str(rq.get('why') or ''), post)
        elif rq.get('del'):                                             # «Удалить ролик» в карточке (владелец 2026-11-19): работу остановить, папку — в drafts/_otkaz/
            text = delete_film(os.path.basename(str(rq['del'])))
        elif rq.get('longen'):                                          # вкладка «Общий монтаж»: «Английская дорожка»
            ld = longs.find(rq['longen'])
            if not ld: raise ValueError('нет лонга ' + rq['longen'])
            text = long_en_ask(ld, post); desk = pipeline.status(ld).get('en_desk') or 'voice'
        elif rq.get('longok'):                                          # вкладка «Лонг»: «Одобрить план» / «Берём в работу» эпизод
            if rq.get('what') == 'plan':
                ld = longs.find(rq['longok'])
                if not ld: raise ValueError('нет лонга ' + rq['longok'])
                pipeline.save_status(ld, plan_ok=True, since=time.time()); t = longs.title(ld); desk = 'lwriter'
                dispatch({'id': 'lp%d' % (time.time() * 1000), 'desk': 'lwriter', 'kind': 'take',
                          'text': f'Владелец одобрил план лонга «{t}» (stickmen/longs/{os.path.basename(ld)}/план.md). Пиши сценарии ВСЕХ эпизодов по своим правилам.'}, post)
                text = f'✅ План лонга «{t}» одобрен — Сценарист лонгов пишет сценарии эпизодов.'
            else:
                d = os.path.join(DRAFTS, os.path.basename(rq['longok']))
                if not os.path.exists(os.path.join(d, 'сценарий.md')) or not pipeline.long_of(d): raise ValueError('нет эпизода ' + rq['longok'])
                pipeline.save_status(d, script_ok=True, since=time.time()); desk = 'lwriter'
                text = f'✅ Эпизод «{pipeline.title_of(d)}» взят в работу — офис начнёт его, когда дойдёт очередь (эпизоды по порядку, по одному).'
        elif rq.get('assign'):
            text = assign_film(rq['assign'].get('film', ''), rq['assign'].get('desk', ''), post)
        elif rq.get('setdevs'):
            j = (lapq if LAPNODE else renders).set_devs(rq['setdevs'].get('id', ''), renders.parse_devs(rq['setdevs'].get('devs', '')))
            text = (f'🖥 «{pipeline.title_of(os.path.join(DRAFTS, j["film"]))}»: рендерят {renders.devs_text(j["devs"])}.' if j else 'Машины не поменял: задания уже нет или не выбрана ни одна.')
        elif rq.get('cancel'):
            j = (lapq if LAPNODE else renders).cancel(rq['cancel'])
            text = f'🗑 Убрал из очереди рендера: {renders.KIND[j["kind"]]} «{pipeline.title_of(os.path.join(DRAFTS, j["film"]))}».' if j else 'Этого задания в очереди уже нет.'
        else:
            a = rq['add']; f = os.path.basename(str(a.get('film', ''))); kind = 'final' if a.get('kind') == 'final' else 'draft'; d = os.path.join(DRAFTS, f)
            if not LAPNODE and (renders.is_lap(f) or not os.path.isdir(d)): renders.lap_pull(f); d = renders.fdir(f)   # на Маке ролика нет — он написан на ноутбуке (номера с 500): забрать оттуда   # ролик ноутбука: забрать свежую сцену и рецепт, рендер — в общей очереди
            if not os.path.isdir(d): raise ValueError('нет ролика ' + f)
            part = bool(a.get('part')) and kind == 'draft'; prs = pipeline.fixed_ranges(d) if part else []; pn = ''     # «Да» на «пересчитать ту часть черновика, где были правки?»
            if part:
                set_film(f, part_draft=pipeline.status(d).get('draft_auto'))
                pn = (' Переделываю только исправленные места: кадры ' + ', '.join('%d–%d' % r for r in prs) + '; остальной черновик остаётся.') if prs else ' В fixed.md нет номеров кадров — переделываю всё, что старше правок.'
            if LAPNODE:                                                    # ноутбук: одобрение отмечаем здесь, сам рендер — в общую очередь на Маке
                if rq.get('approve') == 'preview': set_film(f, approved=True, **({'draft_ok': True, 'skip_draft': True} if kind == 'final' else {}))
                if rq.get('approve') == 'draft': set_film(f, draft_ok=True)
                answered(desk, f)
                if not os.path.exists(os.path.join(d, 'render.json')): raise ValueError(f'у «{pipeline.title_of(d)}» ещё нет render.json — Аниматор ноутбука должен записать рецепт')
                jq, n = lapq.add(f, kind, lapq.parse_devs(a.get('devs') or ''), **({'part': [list(r) for r in (prs or [(1, 10 ** 6)])]} if part else {}))     # ноутбук — хозяин своих роликов (2026-11-17): своя очередь, сам считает и склеивает; Мак помогает, если выбран
                post({'id': m['id'], 'desk': desk, 'role': 'bot', 'film': f, 'final': True,
                      'text': f'🖥 {renders.KIND[kind].capitalize()} «{pipeline.title_of(d)}» — в очереди рендера ноутбука, №{n} ({renders.devs_text(jq["devs"])}). '
                              + ('Мак подключится, когда освободится от своих роликов.' if 'mac' in jq['devs'] else 'Считает только ноутбук.') + pn})
                event(f'Рендер: {renders.KIND[kind]} «{pipeline.title_of(d)}» в очереди ноутбука №{n}', 'handoff', desk=desk); return
            if rq.get('approve') == 'preview': set_film(f, approved=True, **({'draft_ok': True, 'skip_draft': True} if kind == 'final' else {}))
            if rq.get('approve') == 'draft': set_film(f, draft_ok=True)
            answered(desk, f)
            j, n = renders.add(f, kind, renders.parse_devs(a.get('devs') or ''), **({'same': pipeline.same_of(prs, (renders.recipe(f) or {}).get('end') or prs[-1][1])} if part and prs else {}))
            t = pipeline.title_of(d); where = renders.devs_text(j['devs'])
            text = (f'🖥 {renders.KIND[kind].capitalize()} «{t}» — в очереди рендера, №{n} ({where}). '
                    + ('Начну сразу, как машины освободятся.' if n == 1 else 'Начну после тех, кто впереди.')
                    + ('' if renders.recipe(f) else f' Рецепта рендера (render.json) ещё нет — его запишет {name(renders.anim_of(f))}.') + pn)
            event(f'Рендер: {renders.KIND[kind]} «{t}» в очереди №{n}', 'handoff', desk=RENDER_DESK)
    except Exception as e: text = '⚠️ Очередь рендера: %s' % e
    if rq.get('add') or rq.get('cancel') or rq.get('setdevs'): desk = RENDER_DESK
    if rq.get('tg') or rq.get('assign') or rq.get('drop') or rq.get('later') or rq.get('del') or rq.get('rollback') or rq.get('sync'): desk = 'studio'                # рендер и сборку ведёт офис — подписываем Монтажёром (этап «монтаж»), а не Аниматором
    post({'id': m['id'], 'desk': desk, 'role': 'bot', 'text': text, 'final': True})


def final_lost(post):
    """черновик одобрен, а финал в очередь не встал (29.11.2026: «Столица Франции?!» — офис ноутбука перезапустился в момент одобрения,
    карточка сутки висела на «рендер и сборка»). Через 10 минут ставим финал сами и пишем владельцу. Отменённый или упавший финал не трогаем:
    метка final_due снимается, как только задание хоть раз попало в очередь."""
    Q = lapq if LAPNODE else renders
    for d, s in pipeline.films_in_work():
        st = pipeline.status(d); due = st.get('final_due') or 0; f = os.path.basename(d)
        if not due: continue
        if not st.get('draft_ok') or s.get('stage') != 'рендер и сборка' or any(j.get('film') == f and j.get('kind') == 'final' and (j.get('t_add') or 0) >= due - 5 for j in Q.load()):
            set_film(f, final_due=0); continue
        if time.time() - due < 600 or st.get('later') or os.path.exists(os.path.join(d, '.later')) or not os.path.exists(os.path.join(d, 'render.json')): continue
        j, n = Q.add(f, 'final'); set_film(f, final_due=0); t = pipeline.title_of(d)
        text = f'🖥 Черновик «{t}» одобрен {time.strftime("%d.%m в %H:%M", time.localtime(due))}, а финал в очередь рендера не встал. Поставил сам — №{n} ({renders.devs_text(j["devs"])}).'
        print(time.strftime('%H:%M:%S'), 'final_lost:', f, flush=True)
        post({'id': 'fl%d' % (time.time() * 1000), 'desk': RENDER_DESK, 'role': 'bot', 'film': f, 'final': True, 'text': text})
        event(f'Рендер: финал «{t}» потерялся после одобрения — офис поставил его в очередь №{n}', 'handoff', desk=RENDER_DESK); notify(text)


def dispatch(m, post):
    if staff_is_lap(m.get('desk')) != LAPNODE and not m.get('rq') and ENQUEUE:   # задача столу другой машины (рендер ролика ноутбука упал → его Аниматору) — через облако
        ENQUEUE({k: m[k] for k in ('desk', 'text', 'film', 'kind') if m.get(k)}); return
    if m['id'] in SEEN or m['id'] in jobs(): return
    SEEN.append(m['id']); del SEEN[:-500]
    t_ = (m.get('text') or '').lower()
    if m.get('desk') in ('writer', 'lap_writer') and m.get('role') == 'user' and re.search(r'иде[яиюей]', t_) and not re.search(r'сценари|пиши \d|напиши', t_):
        m = dict(m, text=m['text'] + '\n\n[Офис: это просьба об ИДЕЯХ, не о сценариях. Ответь СПИСКОМ в чате: название, хук первой секунды, суть в 2–3 строки. '
                         'НИКАКИХ папок и файлов в stickmen/drafts — владелец сам выберет, какие писать. Сначала прочитай _pm/что_залетает.md; у каждой идеи последняя строка «Опора: …».]')
    if m.get('desk') == 'labwriter' and m.get('role') == 'user' and re.search(r'иде[яиюей]', t_) and not re.search(r'сценари|пиши \d|напиши', t_):
        m = dict(m, text=m['text'] + '\n\n[Офис: это просьба об ИДЕЯХ для Blocky Lab, не о сценариях. Ответь СПИСКОМ в чате: вопрос «What if …?» с переводом, первый кадр, ступени опыта, панч, '
                         '«Источник: …». НИКАКИХ папок и файлов в stickmen/drafts — владелец сам выберет, какие писать. Сначала прочитай third_channel/ОФИС.md.]')
    fx = str(m.get('desk') or '').startswith('designer') and re.match(r'Поправь .*?\(_shared/_improve/([\w.-]+)\)', m.get('text') or '')
    if fx and os.path.isdir(os.path.join(IMPROVE, fx.group(1))):
        open(os.path.join(IMPROVE, fx.group(1), '.fix'), 'w').close()   # Мастерская: карточка → «переделывает»
        own = (_load(DSTATE, {}).get('owner') or {}).get(fx.group(1))
        if own in DESKS and own != m.get('desk'): m = dict(m, desk=own)  # правку — тому, кто делал это улучшение
    cp = m.get('desk') == 'cover' and re.match(r'\s*Беру (\d)\s*\((stickmen/(?:longs|drafts)/[\w.-]+/cover)\)', m.get('text') or '')
    if cp: return cover_pick(cp, post)                                  # кнопка «Выбрать N» в карточке лонга — копируем сами, без Claude
    if not LAPNODE and m.get('kind') == 'take' and m.get('desk') in TEAMS['voice'] and pipeline.solo_fit(m.get('film')):   # «Берём в работу» → не Озвучке, а одному Аниматору целиком
        solo_mark(m['film'])
        return post({'id': m['id'], 'desk': m['desk'], 'role': 'bot', 'final': True, 'film': m['film'], 'text': f'🎬 «{pipeline.title_of(os.path.join(DRAFTS, m["film"]))}» целиком ведёт один Аниматор: голоса, сцена, проверка. Возьмёт первый свободный.'})
    if m.get('rq'): return render_cmd(m, post)                          # рендер — сразу, без Claude
    desk = m.get('desk')
    if held(desk) and (m.get('kind') or m.get('role') != 'user'):     # стол на паузе: задачи офиса откладываем (твои сообщения в чат — идут)
        with lock:
            h = _load(HOLD, {}); h[desk].setdefault('queue', []).append({k: v for k, v in m.items() if k != 'state'})
            json.dump(h, open(HOLD, 'w', encoding='utf-8'), ensure_ascii=False, indent=1); until = h[desk]['until']
        post({'id': m['id'], 'desk': desk, 'role': 'bot', 'final': True, 'film': m.get('film', ''),
              'text': '⏸ %s на паузе до %s (%s) — возьму эту задачу сам после.' % (DESKS[desk][0], time.strftime('%d.%m %H:%M', time.localtime(until)), h[desk].get('why', ''))})
        return
    if desk not in queues:
        queues[desk] = queue.Queue(); threading.Thread(target=desk_loop, args=(desk, queues[desk], post), daemon=True).start()
    dreq(m, 'queue')
    jobs(add=m)                                                         # запомнить до конца: упадём — скажем «напиши ещё раз»
    if desk in running or not queues[desk].empty():
        post({'id': m['id'], 'desk': desk, 'role': 'tool', 'text': f'⏳ {DESKS[desk][0] if desk in DESKS else desk}: сначала закончу прошлую задачу, эта — следующая.'})
    queues[desk].put(m)


PM_STATE = os.path.join(HERE, 'pm_state.json'); PM_HOUR = 9             # ПМ: план дня готовится утром, готовый файл уходит владельцу


def pm_tick(post):
    """утром просим ПМа составить план; когда _pm/план_дня.md обновился и ПМ закончил — присылаем план владельцу в Telegram."""
    s = _load(PM_STATE, {}); day = time.strftime('%Y-%m-%d'); plan = os.path.join(V, '_pm', 'план_дня.md')
    save = lambda: json.dump(s, open(PM_STATE, 'w', encoding='utf-8'), ensure_ascii=False)
    if s.get('day') != day and time.localtime().tm_hour >= PM_HOUR and idle('pm'):
        s.update(day=day, t=time.time()); save()
        dispatch({'id': 'pm%d' % (time.time() * 1000), 'desk': 'pm', 'text': 'Составь план на сегодня: _pm/план_дня.md и запись в _pm/журнал.md (правила в твоей роли).'}, post)
    elif s.get('t') and s.get('sent') != s.get('day') and os.path.exists(plan) and os.path.getmtime(plan) >= s['t'] and idle('pm'):
        s['sent'] = s.get('day'); save()
        notify('📋 План ПМа на сегодня\n\n' + open(plan, encoding='utf-8').read().strip()[:3500]); event('ПМ: план дня готов', 'done', desk='pm')
    hot = os.path.join(V, '_pm', 'что_залетает.md')                  # сводка ПМа обновилась — Сценарист видит это в своём чате (владелец 2026-11-15)
    if os.path.exists(hot) and int(os.path.getmtime(hot)) != s.get('hot') and idle('pm'):
        s['hot'] = int(os.path.getmtime(hot)); save(); txt = open(hot, encoding='utf-8').read()
        m_ = re.search(r'## Что писать на этой неделе\n(.*?)(?:\n## |\Z)', txt, re.S)
        post({'desk': 'writer', 'role': 'bot', 'text': '📈 ПМ обновил сводку «Что залетает» (_pm/что_залетает.md) — идеи и сценарии строю по ней.\n\n' + ((m_.group(1).strip() if m_ else txt.strip())[:1500])})
    pm_remind(post, s, save, plan, day)


YT_FEED = 'https://www.youtube.com/feeds/videos.xml?channel_id=UCgIxoTj8SFZI1PvKIh6_Uyw'; _YT = {'t': 0, 'titles': None}


def _norm(t):
    return ' '.join(re.sub(r'[^\w ]+', ' ', re.sub(r'#\w+', ' ', t.lower().replace('ё', 'е'))).split())


def yt_titles():
    """названия последних роликов канала из публичной ленты YouTube (раз в 10 мин; лента бывает недоступна — тогда None)."""
    if time.time() - _YT['t'] < 600: return _YT['titles']
    _YT['t'] = time.time()
    try:
        import urllib.request, html
        x = urllib.request.urlopen(urllib.request.Request(YT_FEED, headers={'User-Agent': 'Mozilla/5.0'}), timeout=15).read().decode('utf-8', 'ignore')
        ts = [_norm(html.unescape(t)) for t in re.findall(r'<entry>.*?<title>([^<]*)</title>', x, re.S)]
        _YT['titles'] = set(ts) if ts else None
    except Exception: _YT['titles'] = None
    return _YT['titles']


def yt_out(num):
    """ролик уже на канале? по первой строке stickmen/final/<num>_*/описание.txt. Нашёл — сам ставит отметку «выпущен»."""
    ts = yt_titles(); fin = glob.glob(os.path.join(V, 'stickmen', 'final', num + '_*', 'описание.txt'))
    if not ts or not fin: return False
    t = _norm(open(fin[0], encoding='utf-8').readline())
    if not t or t not in ts: return False
    d = os.path.join(DRAFTS, os.path.basename(os.path.dirname(fin[0])))
    if os.path.isdir(d) and not pipeline.status(d).get('published'): pipeline.save_status(d, published=time.time())
    return True


def pm_remind(post, s, save, plan, day):
    """ПМ напоминает владельцу: пора выкладывать ролик. Время и ролик — из строк плана дня «1. **12:00 — 105 «Название»**».
    В назначенное время — напоминание в Telegram и в чат ПМа; через 45 мин ещё одно, если ролик не отмечен «выпущен». Позже 3 ч — молчим."""
    if s.get('sent') != day or not os.path.exists(plan) or time.strftime('%Y-%m-%d', time.localtime(os.path.getmtime(plan))) != day: return
    done = s.get('reminded') if s.get('rday') == day else {}
    now = time.localtime(); mins = now.tm_hour * 60 + now.tm_min
    for hh, mm, num, title in re.findall(r'^\s*\d+\.\s*\*{0,2}(\d{1,2}):(\d{2})\s*[—–-]\s*(\d+)\s*«(.+?)»', open(plan, encoding='utf-8').read(), re.M):
        late = mins - (int(hh) * 60 + int(mm)); key = '%s:%s %s' % (hh, mm, num); n = done.get(key, 0)
        if late < 0 or late > 180 or n >= 2 or (n == 1 and late < 45): continue
        fd = next((os.path.basename(x) for x in glob.glob(os.path.join(DRAFTS, num + '_*'))), '')
        if fd and published(fd) or yt_out(num): continue                 # отмечен на сайте или уже есть в ленте канала
        fin = glob.glob(os.path.join(V, 'stickmen', 'final', num + '_*'))
        text = ('⏰ Пора выкладывать' if n == 0 else '⏰ Напоминаю: по плану уже должен выйти') + f' ролик {num} «{title}» (по плану {hh}:{mm}).'
        text += (f'\nФайлы: stickmen/final/{os.path.basename(fin[0])}/' if fin else '\nФинала в stickmen/final/ не нашёл — проверь, готов ли ролик.')
        text += '\nВыложил — нажми «▶ Выпустил на YouTube» на сайте, и я больше не напомню.'
        done[key] = n + 1; s.update(rday=day, reminded=done); save()
        post({'desk': 'pm', 'role': 'bot', 'text': text, **({'film': fd} if fd else {})}); notify(text); event(f'ПМ: пора выкладывать {num} «{title}»', 'info', desk='pm')
        return                                                          # по одному напоминанию за проход


def lap_code():
    """код офиса → на ноутбук (C:/office); не в сети — не страшно, уйдёт при следующем изменении."""
    try:
        files = [os.path.relpath(f, HERE) for f in glob.glob(os.path.join(HERE, '*.py')) + glob.glob(os.path.join(HERE, 'integrations', '*.py'))]
        subprocess.run('COPYFILE_DISABLE=1 tar -cf - %s | ssh -o BatchMode=yes -o ConnectTimeout=8 %s "tar -xf - -C C:/office"' % (' '.join(files), LAP_SSH),
                       shell=True, cwd=HERE, capture_output=True, timeout=120)
        subprocess.run('COPYFILE_DISABLE=1 tar -cf - _docs CLAUDE.md "_pm/что_залетает.md" | ssh -o BatchMode=yes -o ConnectTimeout=8 %s "tar -xf - -C C:/Videos"' % LAP_SSH,
                       shell=True, cwd=V, capture_output=True, timeout=120)   # что читает Сценарист ноутбука: правила студии, сводка ПМ, список выпущенного
    except Exception as e: print(time.strftime('%H:%M:%S'), 'код на ноутбук:', e, flush=True)


SYNC_HOUR = 22; SYNC_STATE = os.path.join(HERE, 'sync_state.json'); SYNCING = [0]


def night_sync(post):
    """вечерний обмен Мак ↔ ноутбук (sync_lap.py), раз в сутки после SYNC_HOUR; ноутбук не в сети — снова через 15 мин, до конца суток."""
    st = _load(SYNC_STATE, {}); day = time.strftime('%Y-%m-%d')
    if time.localtime().tm_hour < SYNC_HOUR or st.get('day') == day or SYNCING[0] or time.time() - st.get('tried', 0) < 900: return
    SYNCING[0] = 1
    def go():
        try:
            import sync_lap; rep = sync_lap.run()
            json.dump(dict(_load(SYNC_STATE, {}), day=day, t=time.time(), rep=rep, qt=time.time(), qerr=''), open(SYNC_STATE, 'w', encoding='utf-8'), ensure_ascii=False)
            try: os.remove(os.path.join(HERE, 'lessons_state.json'))       # правки с ноутбука — сразу в уроки Аниматоров
            except OSError: pass
            text = '🔄 Вечерний обмен Мак ↔ ноутбук: ' + ('\n• ' + '\n• '.join(rep) if rep else 'всё одинаковое, обновлять нечего.')
            post({'desk': 'studio', 'role': 'bot', 'text': text}); event('Вечерний обмен Мак ↔ ноутбук — готово', 'done', desk='studio')
        except ConnectionError:
            json.dump(dict(st, tried=time.time()), open(SYNC_STATE, 'w', encoding='utf-8'))
        except Exception as e:
            json.dump(dict(st, tried=time.time()), open(SYNC_STATE, 'w', encoding='utf-8')); print(time.strftime('%H:%M:%S'), 'обмен с ноутбуком:', e, flush=True)
        finally: SYNCING[0] = 0
    threading.Thread(target=go, daemon=True).start()


QSYNC_EVERY = 600


def quick_sync(post, force=False):
    """обмен библиотекой (персонажи, локации, вещи, третий канал) Мак ↔ ноутбук — каждые 10 мин и по кнопке «Обменяться сейчас» (владелец 2026-11-29).
    В чат пишет, только когда что-то переехало (или по кнопке)."""
    st = _load(SYNC_STATE, {})
    if SYNCING[0] or (not force and time.time() - st.get('qtried', 0) < QSYNC_EVERY):
        if force: post({'desk': 'studio', 'role': 'bot', 'text': '🔄 Обмен уже идёт — итог придёт сюда.'})
        return
    SYNCING[0] = 1
    def go():
        st = _load(SYNC_STATE, {}); st['qtried'] = time.time()
        try:
            import sync_lap; rep = sync_lap.run(quick=True)
            st['qt'] = time.time(); st['qerr'] = ''
            if rep: st['qrep'] = rep; st['qrep_t'] = time.time()
            if rep or force:
                post({'desk': 'studio', 'role': 'bot', 'text': '🔄 Обмен библиотекой Мак ↔ ноутбук: ' + ('\n• ' + '\n• '.join(rep) if rep else 'всё одинаковое, обновлять нечего.')})
        except ConnectionError:
            st['qerr'] = 'ноутбук не в сети'
            if force: post({'desk': 'studio', 'role': 'bot', 'text': '🔄 Обмен не получился: ноутбук не в сети. Попробую сам, когда появится.'})
        except Exception as e:
            st['qerr'] = str(e)[:200]; print(time.strftime('%H:%M:%S'), 'обмен библиотекой:', e, flush=True)
            if force: post({'desk': 'studio', 'role': 'bot', 'text': '🔄 Обмен не получился: ' + str(e)[:300]})
        finally:
            try: json.dump(dict(_load(SYNC_STATE, {}), **{k: st[k] for k in ('qtried', 'qt', 'qerr', 'qrep', 'qrep_t') if k in st}), open(SYNC_STATE, 'w', encoding='utf-8'), ensure_ascii=False)
            except Exception: pass
            SYNCING[0] = 0
    threading.Thread(target=go, daemon=True).start()


def code_mtime():
    return max(os.path.getmtime(f) for f in glob.glob(os.path.join(HERE, '*.py')) + glob.glob(os.path.join(HERE, 'integrations', '*.py')))


def recover(post):
    """после запуска офиса: задачи и фоновые процессы claude, которые жили без него."""
    live = bg()
    for e in live.values():                                             # после перезапуска: процессы claude, которые жили без офиса
        if not is_claude(e['pid']): e['dead'] = True                    # PID уже чужой — только дочитать лог
    for mid, j in jobs().items():                                       # офис упал / перезапустился посреди задачи
        e = next((x for x in live.values() if x.get('id') == mid), None)
        if e and e.get('answered'): jobs(drop=mid); continue            # ответ уже был — дальше ждёт фоновая задача (ниже)
        if e:                                                           # claude продолжал работать — доведём задачу до конца
            threading.Thread(target=resume, args=(e, post), daemon=True).start(); continue
        if j.get('m') and not j.get('started'):                         # ещё стояла в очереди — просто ставим обратно
            jobs(drop=mid); dispatch(j['m'], post); continue
        post({'id': mid, 'desk': j['desk'], 'role': 'bot', 'text': '⚠️ Офис на Маке перезапустился посреди этой задачи — напиши ещё раз, если она ещё нужна.', 'final': True})
        mark(j['desk'], 'idle'); jobs(drop=mid)
    for e in live.values():
        if e.get('answered'): threading.Thread(target=background, args=(e, post), daemon=True).start()
        elif e.get('id') not in jobs(): bg(drop=e['pid'])
    for f in glob.glob(os.path.join(LOGS, '*.jsonl')):                  # старые логи — 3 дня
        if time.time() - os.path.getmtime(f) > 3 * 86400 and not any(x['log'] == f for x in live.values()): os.remove(f)


def loop(get, post):
    last, rlast, plast, tglast, code = 0, 0, 0, 0, code_mtime()
    recover(post)
    while True:
        try:
            if code_mtime() != code and not renders.STEP and not LAPNODE: lap_code()   # новый код — и второму офису (он перезапустится сам)
            if code_mtime() != code and not renders.STEP:               # новый код: сразу перезапуск (задачи подхватит recover), не посреди «забрать кадры / собрать»
                print(time.strftime('%H:%M:%S'), 'код обновился — перезапуск', flush=True)
                plat.restart()
            for m in get('/api/inbox') or []:
                dispatch(m, post)
            if time.time() - last > 30:                                     # файлы могли появиться и без офиса (обычный чат)
                last = time.time(); advance(post)
                try:
                    if not LAPNODE: pm_tick(post)
                except Exception as e: print(time.strftime('%H:%M:%S'), 'pm:', e, flush=True)
                try:
                    if not LAPNODE: night_sync(post); quick_sync(post)
                except Exception as e: print(time.strftime('%H:%M:%S'), 'sync:', e, flush=True)
                try: api_refresh()
                except Exception as e: print(time.strftime('%H:%M:%S'), 'api:', e, flush=True)
                try: final_lost(post)
                except Exception as e: print(time.strftime('%H:%M:%S'), 'final_lost:', e, flush=True)
                try: check_runner(post)
                except Exception as e: print(time.strftime('%H:%M:%S'), 'checks:', e, flush=True)
            if time.time() - tglast > 270:                                  # видео, которое не дошло в Telegram из-за сети, досылаем сами
                tglast = time.time()
                try:
                    sys.path.insert(0, os.path.join(HERE, 'integrations')); import telegram; telegram.retry_pending()
                except Exception as e: print(time.strftime('%H:%M:%S'), 'telegram retry:', e, flush=True)
            if time.time() - plast > 60: plast = time.time(); unpause(post); unhold(post)   # лимит Claude сбросился — продолжить прерванное
            if time.time() - rlast > 15:                                    # очередь рендера: у Мака своя (renders), у ноутбука своя (lapq); Мак ещё и помогает ноутбуку, когда выбран и свободен
                rlast = time.time(); ctx_ = {'post': post, 'dispatch': lambda m: dispatch(m, post), 'notify': notify, 'event': event, 'name': name}
                if LAPNODE: lapq.tick(ctx_)
                else: renders.tick(ctx_); lapq.help_tick(ctx_)
        except Exception as e:
            print(time.strftime('%H:%M:%S'), 'worker:', e, flush=True)
        time.sleep(4)
