"""Офис — сайт-панель студии: кто из сотрудников (чатов Claude / скриптов) чем занят, рендер на трёх машинах, ролики по этапам.
Два режима:
  локально (Мак):   python3 server.py           → http://localhost:8770, данные собирает сам
  облако (Railway): OFFICE_MODE=cloud python3 server.py  → данные присылает Мак (pusher.py) на /api/push
Переменные облака: OFFICE_TOKEN — ключ передатчика (заголовок X-Office-Token); OFFICE_USER / OFFICE_PASS — вход на сайт (сессия в cookie на год).
Только чтение: показывает состояние, ничего не запускает. Сотрудники-чаты отмечаются через  python3 office.py …
"""
import json, os, re, subprocess, threading, time, glob, mimetypes, hmac
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, parse_qsl, unquote

HERE = os.path.dirname(os.path.abspath(__file__))
V = os.path.expanduser(os.environ.get('OFFICE_VIDEOS', '~/projects/Videos'))   # студия видео (отдел «Видео») — отдельный проект
B = os.path.join(V, 'stickmen', '_build')
DRAFTS = os.path.join(V, 'stickmen', 'drafts')
FINAL = os.path.join(V, 'stickmen', 'final')
VRENDER = os.path.join(V, '_shared', '_tools', 'vrender')
AGENTS = os.path.join(HERE, 'agents.json')
PORT = int(os.environ.get('PORT') or os.environ.get('OFFICE_PORT', 8770))
CLOUD = os.environ.get('OFFICE_MODE') == 'cloud'
TOKEN = os.environ.get('OFFICE_TOKEN', ''); USER = os.environ.get('OFFICE_USER', ''); PASS = os.environ.get('OFFICE_PASS', '')
import hashlib, gzip
SESSION = hmac.new(TOKEN.encode(), ('%s:%s' % (USER, PASS)).encode(), hashlib.sha256).hexdigest()   # смена пароля → все сессии недействительны
TG = {}                              # вход из мини-приложения Telegram: key — производный ключ проверки подписи (не токен бота), uid — владелец; присылает Мак с /api/push
FAILS = {}                           # ip → (число неудач, время) — притормаживаем подбор пароля
BLOBS = {}                            # облако: картинки, присланные Маком  путь → (тип, байты); порядок — от старых к новым
BLOBS_MAX = 80 * 1024 * 1024          # память Railway платная: больше — выкидываем самые старые (было до 400 файлов, с видео — сотни МБ)
MSGS = []                             # облако: чат с сотрудниками  {id, desk, role: user|bot|tool, text, t, state: queued|taken|done}
RESTORED = [False]; RESTORED_N = set()                    # переписку с Мака возвращаем один раз за запуск облака
from staff import DESKS as STAFF, DEPTS as STAFF_DEPTS, TEAMS, dept_desks
try: from staff import SHORT_COVERS, SHORT_AUTOCOVER
except ImportError: SHORT_COVERS, SHORT_AUTOCOVER = False, True
CHAT_DESKS = tuple(STAFF)
PUSHED = {'state': None, 'at': 0}
PUSHED_N = {}                         # второй офис (ноутбук): узел → {'state', 'at'}; Мак — в PUSHED как раньше
NODE_OF = lambda desk: 'lap' if str(desk or '').startswith('lap_') else 'mac'   # чей стол → какой машине отдать сообщение
BOOT = '%x' % int(time.time() * 1000)     # меняется при каждом перезапуске облака → Мак заново присылает открытые вопросы
DEVN = {'mac': 'Mac', 'pc': 'ПК', 'lap': 'ноутбук'}   # машины рендера
STALE = 40 * 60                      # чат не отмечался 40 мин → считаем, что отдыхает

# сотрудники по умолчанию (стол → кто); чаты переписывают статус через office.py
ROLES = [
    ('writer', 'Сценарист', 'идеи, сценарий, реплики'),
    ('voice', 'Озвучка', 'голоса, проверка Whisper'),
    ('animator', 'Аниматор', 'сцена в Blender, превью'),
    ('farm', 'Рендер-ферма', 'Mac · ПК · ноутбук'),
    ('editor', 'Монтажёр', 'сборка, коллаж, описание'),
    ('boss', 'Твой стол', 'ждёт твоего OK'),
]

state = {'render': None, 'render_at': 0}
lock = threading.Lock()


def sh(cmd, env=None, timeout=40):
    try:
        e = dict(os.environ, **(env or {}))
        return subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=timeout, env=e).stdout
    except Exception:
        return ''


def active_frames_dir():
    ds = [d for d in glob.glob(os.path.join(B, 'frames_*')) if os.path.isdir(d)]
    if not ds: return None
    return max(ds, key=os.path.getmtime)


def frames_total(name):
    """frames_pizza → END из pizza_timing.py (если есть)."""
    scene = name[len('frames_'):]
    for f in (os.path.join(B, scene + '_timing.py'), os.path.join(B, scene + '.py')):
        try:
            m = re.search(r'^END\s*=\s*(\d+)', open(f, encoding='utf-8').read(), re.M)
            if m: return int(m.group(1))
        except Exception:
            pass
    return None


def poll_render():
    """раз в ~45 с: кадры и «работает ли Blender» на Mac, ПК (winrender) и ноутбуке (laprender)."""
    while True:
        d = active_frames_dir()
        out = {'dir': None, 'total': None, 'machines': []}
        if d:
            name = os.path.basename(d); out['dir'] = name; out['total'] = frames_total(name)
            mac_n = len([f for f in os.listdir(d) if f.endswith('.png') and not f.startswith('._')])
            mac_run = subprocess.run(['pgrep', '-f', 'Blender -b -P'], capture_output=True).returncode == 0
            out['machines'].append({'id': 'mac', 'name': 'Mac', 'frames': mac_n, 'running': mac_run, 'online': True})
            for vh, label in (('win', 'ПК'), ('lap', 'Ноутбук')):
                s = sh([VRENDER, 'status', name], env={'VHOST': vh})
                m = re.search(r'win (\S+) frames \((\w*)\)', s)
                if m and m.group(1) != '?':
                    out['machines'].append({'id': vh, 'name': label, 'frames': int(m.group(1)), 'running': m.group(2) == 'running', 'online': True})
                else:
                    out['machines'].append({'id': vh, 'name': label, 'frames': 0, 'running': False, 'online': False})
        with lock:
            state['render'] = out; state['render_at'] = time.time()
        time.sleep(45)


DESK_STAGE = {'writer': ('сценарий', 1), 'lap_writer': ('сценарий', 1), 'labwriter': ('сценарий', 1), **{k: st for r, st in (('voice', ('озвучка', 2)), ('animator', ('анимация', 3)), ('reviewer', ('анимация', 3)), ('editor', ('монтаж', 4))) for k in TEAMS[r]}}


def film_status(d):
    """drafts/<ролик>/office.json — кто сейчас ведёт ролик: {"desk": "voice", "since": t, "approved": bool}. Пишет worker.py."""
    try: return json.load(open(os.path.join(d, 'office.json'), encoding='utf-8'))
    except Exception: return {}


DUR = {}


def _dur(p):
    """длительность видео (ffprobe; запоминаем по времени файла)."""
    k = (p, os.path.getmtime(p))
    if k not in DUR:
        try: DUR[k] = round(float(subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', p], capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=20).stdout), 1)
        except Exception: DUR[k] = 0
    return DUR[k]


def films():
    """ролики по папкам drafts/ и final/ → этап (по готовым файлам, pipeline.py)."""
    import pipeline
    res = []; LPUB = {}
    for i, d in enumerate(sorted([d for d in glob.glob(os.path.join(DRAFTS, '*')) if os.path.isdir(d) and not os.path.basename(d).startswith('_')], key=os.path.getmtime, reverse=True)):
        base = os.path.basename(d); st = pipeline.status(d) or {}
        mp4_ = pipeline.final_mp4(d) if i >= 12 else None
        fresh_ = bool(mp4_) and (time.time() - os.path.getmtime(mp4_) < 4 * 86400 or (not pipeline.long_of(base) and os.path.exists(os.path.join(d, 'office.json'))))   # готовый финал за 4 дня (старые 07–32 выпущены без отметки) или ролик офиса, который ещё не отмечен «Выпустил» — он не пропадает (2026-11-28: исчезли 148, 142, 141, 121)
        inwork_ = (os.path.exists(os.path.join(d, 'office.json')) or os.path.exists(os.path.join(d, '.later')) or pipeline.long_of(base)) and not mp4_   # эпизоды лонга — всегда (2026-11-06: «Команду» вытеснили новые шорты)
        lc_ = pipeline.long_of(base)                                    # эпизод лонга, который ещё не выпущен, — всегда, даже с финалом старше 4 дней (2026-11-13: у L01 пропали эпизоды 1–3)
        if lc_ and lc_ not in LPUB:
            import longs; ld_ = longs.find(lc_); LPUB[lc_] = bool(ld_ and pipeline.status(ld_).get('published'))
        if i >= 12 and not (lc_ and not LPUB[lc_]) and (st.get('published') or not (fresh_ or inwork_)):
            # старые — только выпущенные (для архива); готовые, те, что в работе, и «на потом» показываем всегда (их сдвигали новые сценарии — 2026-11-01)
            if st.get('published'): res.append({'id': base, 'title': pipeline.title_of(d), 'stage_i': 5, 'published': st['published']})
            continue
        ps = pipeline.state(d); f = pipeline.final_dir(d)
        item = {'id': base, 'title': pipeline.title_of(d), 'updated': os.path.getmtime(d), 'desk': st.get('desk', ''), 'since': st.get('since', 0), 'published': st.get('published', 0), 'want_anim': st.get('want_anim', ''), 'crew': st.get('crew') or {}, 'later': os.path.exists(os.path.join(d, '.later')), 'ai': os.path.exists(os.path.join(d, '.ai_director')), 'long': pipeline.long_of(base), **ps}
        if ps['stage_i'] <= 1 and not ps['taken']:                     # свободный сценарий — на странице «Ролики»
            try: item['script'] = open(os.path.join(d, 'сценарий.md'), encoding='utf-8').read()[:7000]
            except OSError: pass
            try: item['srev'] = os.path.getmtime(os.path.join(d, 'script_review.md')) >= os.path.getmtime(os.path.join(d, 'сценарий.md'))   # Ревьюер сценариев уже посмотрел эту версию
            except OSError: item['srev'] = False
        sheet = os.path.join(d, 'preview_sheet.png')
        if os.path.exists(sheet): item['sheet'] = '/file?p=%s&v=%d' % (os.path.relpath(sheet, V), os.path.getmtime(sheet)); item['sheet_t'] = os.path.getmtime(sheet)
        draft = os.path.join(d, 'draft.mp4')
        if os.path.exists(draft): item['draft'] = '/file?p=%s&v=%d' % (os.path.relpath(draft, V), os.path.getmtime(draft)); item['draft_t'] = os.path.getmtime(draft)
        if f:
            mp4 = pipeline.final_mp4(d)
            if mp4:
                item.update(video='/file?p=' + os.path.relpath(mp4, V), video_path=os.path.relpath(mp4, V), video_t=os.path.getmtime(mp4),
                            video_mb=round(os.path.getsize(mp4) / 1e6), video_dur=_dur(mp4))
        if f or ps['stage_i'] >= 4:                                     # коллаж и описание — у финала, иначе в черновиках (так клал Монтажёр)
            col = next(iter(sorted(glob.glob(os.path.join(f, '*collage*.jpg')) if f else []) or sorted(glob.glob(os.path.join(d, '*collage*.jpg')))), None)
            if col: item['collage'] = '/file?p=' + os.path.relpath(col, V)
            cv = os.path.join(f, 'cover.jpg') if f else ''
            if cv and os.path.exists(cv) and (SHORT_AUTOCOVER or item.get('long')): item['cover'] = '/file?p=%s&v=%d' % (os.path.relpath(cv, V), os.path.getmtime(cv))
            try:                                                        # обложки от Художника: выбрать прямо в карточке ролика (владелец 2026-11-19: «вот где выбрать»), как у лонгов
                cd_ = os.path.join(d, 'cover'); vs = sorted(glob.glob(os.path.join(cd_, 'v[0-9].jpg')))
                if vs and not item.get('long') and SHORT_COVERS:
                    item['covers'] = [{'n': int(os.path.basename(x)[1]), 'img': '/file?p=%s&v=%d' % (os.path.relpath(x, V), os.path.getmtime(x))} for x in vs]
                    cj, pk, md_ = (os.path.join(cd_, n_) for n_ in ('cover.jpg', '.pick', 'cover.md'))
                    ok_ = os.path.exists(cj) and os.path.exists(pk) and os.path.getmtime(cj) >= max(os.path.getmtime(x) for x in vs)
                    item['cover_pick'] = int(re.sub(r'\D', '', open(pk).read()) or 0) if ok_ else 0
                    item['cover_note'] = open(md_, encoding='utf-8').read().strip()[:1500] if os.path.exists(md_) else ''
                    item['cover_dir'] = os.path.relpath(cd_, V).replace(os.sep, '/')
            except Exception as e: print('covers:', base, e, flush=True)
            for p in ([os.path.join(f, 'описание.txt')] if f else []) + [os.path.join(d, 'описание.txt')]:
                if os.path.exists(p):
                    item['desc'] = open(p, encoding='utf-8').read().strip()[:3000]; break
        res.append(item)
    return res


def agents(render, flist):
    try:
        raw = json.load(open(AGENTS, encoding='utf-8'))
    except Exception:
        raw = {}
    now = time.time(); out = []
    for rid, name, desc in ROLES:
        a = {'id': rid, 'name': name, 'desc': desc, 'status': 'idle', 'task': '', 'who': ''}
        desk = raw.get(rid) or {}
        if 'status' in desk: desk = {desk.get('who') or 'чат': desk}            # старый формат: один чат на стол
        chats = sorted(((w, c) for w, c in desk.items() if isinstance(c, dict) and now - c.get('updated', 0) < STALE),
                       key=lambda wc: ({'wait': 0, 'work': 1}.get(wc[1].get('status'), 2), -wc[1].get('updated', 0)))
        if chats:                                                              # несколько чатов (аккаунты/устройства) за одним столом
            a['status'] = chats[0][1].get('status', 'idle'); a['task'] = chats[0][1].get('task', '')
            a['who'] = ', '.join(w for w, _ in chats); a['n'] = len(chats)
            a['chats'] = [{'who': w, 'status': c.get('status'), 'task': c.get('task', '')} for w, c in chats]
        if rid == 'farm' and render and render.get('machines'):
            run = [m for m in render['machines'] if m['running']]
            a['status'] = 'work' if run else 'idle'
            a['task'] = ('рендер ' + render['dir'][len('frames_'):]) if run else 'свободна'
        if rid == 'boss':
            waits = [f for f in flist if f.get('needs_ok')]
            asks = [x for x in out if x.get('status') == 'wait']
            if waits: a['status'] = 'wait'; a['task'] = 'проверить кадры: ' + waits[0]['title']
            elif asks: a['status'] = 'wait'; a['task'] = asks[0]['name'] + ': ' + asks[0]['task']
            else: a['task'] = 'всё проверено'
        out.append(a)
    return out


def PAGE():                          # читаем при каждом запросе (раньше был .read одного файла — со 2-го раза пусто)
    with open(os.path.join(HERE, 'index.html'), encoding='utf-8') as fh: return fh.read()
LOGIN = open(os.path.join(HERE, 'login.html'), encoding='utf-8').read()


def tg_ok(init):
    """initData мини-приложения: подпись Telegram верна, не старше суток, открыл владелец бота."""
    try:
        kv = dict(parse_qsl(init, keep_blank_values=True)); h = kv.pop('hash', '')
        if not (TG.get('key') and TG.get('uid') and USER and PASS and h): return False
        dcs = '\n'.join('%s=%s' % (k, kv[k]) for k in sorted(kv))
        good = hmac.new(bytes.fromhex(TG['key']), dcs.encode('utf-8'), hashlib.sha256).hexdigest()
        return (hmac.compare_digest(good, h) and time.time() - int(kv.get('auth_date', 0)) < 86400
                and str(json.loads(kv.get('user') or '{}').get('id')) in {str(TG['uid'])} | {str(x) for x in TG.get('uids') or []})
    except Exception: return False


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def send(self, code, body, ctype, etag=False):
        """etag=True — браузер хранит ответ и переспрашивает: не изменилось → 304 без тела; текст сжимается gzip (трафик облака платный)."""
        tag = '"%s"' % hashlib.md5(body).hexdigest()[:20] if etag and code == 200 else ''
        if tag and self.headers.get('If-None-Match') == tag:
            self.send_response(304); self.send_header('ETag', tag); self.send_header('Cache-Control', 'no-cache'); self.end_headers(); return
        gz = len(body) > 1024 and 'gzip' in self.headers.get('Accept-Encoding', '') and ctype.split(';')[0] in ('application/json', 'text/html', 'text/plain', 'image/svg+xml')
        if gz: body = gzip.compress(body, 6)
        self.send_response(code); self.send_header('Content-Type', ctype); self.send_header('Cache-Control', 'no-cache' if tag else 'no-store')
        if tag: self.send_header('ETag', tag)
        if gz: self.send_header('Content-Encoding', 'gzip'); self.send_header('Vary', 'Accept-Encoding')
        self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)

    def authed(self):
        if not CLOUD: return True
        if not (USER and PASS): return False                          # облако без логина/пароля — закрыто
        ck = re.search(r'office_s=([0-9a-f]+)', self.headers.get('Cookie', ''))
        return bool(ck) and hmac.compare_digest(ck.group(1), SESSION)

    def login_page(self, err=''):
        html = LOGIN.replace('{{err}}', err)
        self.send(200 if not err else 401, html.encode('utf-8'), 'text/html; charset=utf-8')

    def do_POST(self):
        u = urlparse(self.path)
        if u.path == '/login' and CLOUD:
            ip = self.headers.get('X-Forwarded-For', self.client_address[0]).split(',')[0].strip()
            n, t = FAILS.get(ip, (0, 0))
            if n >= 5 and time.time() - t < 300: return self.login_page('Слишком много попыток. Подожди 5 минут.')
            form = parse_qs(self.rfile.read(min(int(self.headers.get('Content-Length', 0)), 4096)).decode('utf-8', 'replace'))
            ok = USER and PASS and hmac.compare_digest(form.get('u', [''])[0].strip(), USER) and hmac.compare_digest(form.get('p', [''])[0], PASS)
            if not ok:
                FAILS[ip] = (n + 1, time.time()); time.sleep(1); return self.login_page('Неверный логин или пароль.')
            FAILS.pop(ip, None)
            self.send_response(303); self.send_header('Set-Cookie', 'office_s=%s; Max-Age=31536000; Path=/; HttpOnly; Secure; SameSite=Lax' % SESSION)
            self.send_header('Location', '/'); self.end_headers(); return
        if u.path == '/tg-auth' and CLOUD:                             # мини-приложение Telegram: вход по подписи initData, только владелец (2026-11-15)
            ip = self.headers.get('X-Forwarded-For', self.client_address[0]).split(',')[0].strip()
            n, t = FAILS.get(ip, (0, 0))
            if n >= 5 and time.time() - t < 300: return self.send(429, b'wait', 'text/plain')
            if tg_ok(self.rfile.read(min(int(self.headers.get('Content-Length', 0)), 8192)).decode('utf-8', 'replace')):
                self.send_response(200); self.send_header('Set-Cookie', 'office_s=%s; Max-Age=31536000; Path=/; HttpOnly; Secure; SameSite=None' % SESSION)
                self.send_header('Content-Length', '2'); self.end_headers(); self.wfile.write(b'ok'); return
            FAILS[ip] = (n + 1, time.time()); return self.send(403, b'forbidden', 'text/plain')
        if u.path == '/api/chat' and CLOUD:
            if not self.authed(): return self.send(401, b'login required', 'text/plain')
            d = json.loads(self.rfile.read(min(int(self.headers.get('Content-Length', 0)), 20000)) or b'{}')
            text = str(d.get('text', '')).strip()[:4000]; desk = d.get('desk'); film = re.sub(r'[^\w-]', '', str(d.get('film') or ''))[:80]
            if not text or desk not in CHAT_DESKS: return self.send(400, b'bad request', 'text/plain')
            for m in MSGS:                                                 # двойное нажатие: то же сообщение / тот же ролик уже в работе
                if m['desk'] == desk and m['role'] == 'user' and m['state'] != 'done' and (m['text'] == text or (film and m.get('film') == film)):
                    return self.send(200, json.dumps(m, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8')
            m = {'id': '%d%03d' % (time.time() * 1000, len(MSGS) % 1000), 'desk': desk, 'role': 'user', 'text': text, 't': time.time(), 'state': 'queued'}
            if film: m['film'] = film
            if d.get('kind') in ('take', 'ok', 'draft_ok', 'fix'): m['kind'] = d['kind']
            MSGS.append(m); del MSGS[:-600]
            return self.send(200, json.dumps(m, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8')
        if u.path == '/api/render' and CLOUD:                             # очередь рендера: поставить ролик / убрать задание (выполняет Мак)
            if not self.authed(): return self.send(401, b'login required', 'text/plain')
            d = json.loads(self.rfile.read(min(int(self.headers.get('Content-Length', 0)), 4000)) or b'{}')
            rq = {}
            if d.get('cancel'): rq = {'cancel': re.sub(r'[^\w]', '', str(d['cancel']))[:40]}; text = 'Рендер: убрать из очереди — ' + str(d.get('title') or '')[:80]
            elif d.get('later'):                                           # «На потом» / «Вернуть» на сценарии
                rq = {'later': re.sub(r'[^\w-]', '', str(d['later']))[:80], 'on': bool(d.get('on', True))}
                text = ('Сценарий на потом — ' if rq['on'] else 'Сценарий снова ждёт решения — ') + str(d.get('title') or rq['later'])[:80]
            elif d.get('tolap'):                                           # «💻 На ноутбук» на сценарии: ролик целиком уезжает во второй офис (переносит Мак)
                rq = {'tolap': re.sub(r'[^\w-]', '', str(d['tolap']))[:80]}; text = 'На ноутбук — ' + str(d.get('title') or rq['tolap'])[:80]
            elif d.get('drop'):                                            # «Не надо» на сценарии — в drafts/_otkaz/ (не удаляем)
                rq = {'drop': re.sub(r'[^\w-]', '', str(d['drop']))[:80]}; text = 'Сценарий не нужен — ' + str(d.get('title') or rq['drop'])[:80]
            elif isinstance(d.get('rollback'), dict):                      # «Откатить финал» в карточке: в готовом видео ошибка (владелец 2026-11-29)
                rb = d['rollback']; rq = {'rollback': re.sub(r'[^\w-]', '', str(rb.get('film') or ''))[:80], 'why': str(rb.get('text') or '').strip()[:1500]}
                text = 'Откатить финал — ' + str(d.get('title') or rq['rollback'])[:80] + ': ' + rq['why'][:300]
            elif d.get('del'):                                             # «Удалить ролик» в карточке: работу остановить, папку — в drafts/_otkaz/ (владелец 2026-11-19)
                rq = {'del': re.sub(r'[^\w-]', '', str(d['del']))[:80]}; text = 'Удалить ролик — ' + str(d.get('title') or rq['del'])[:80]
            elif isinstance(d.get('tg'), dict):                            # «📨 В Telegram» у видео в карточке (владелец 2026-12-01): прислать черновик / финал ещё раз
                tg = d['tg']; rq = {'tg': re.sub(r'[^\w-]', '', str(tg.get('film') or ''))[:80], 'kind': 'final' if tg.get('kind') == 'final' else 'draft'}
                text = ('Финал' if rq['kind'] == 'final' else 'Черновик') + ' в Telegram — ' + str(d.get('title') or rq['tg'])[:80]
            elif d.get('longen'):                                          # вкладка «Общий монтаж»: записать английскую дорожку лонга
                rq = {'longen': re.sub(r'[^\w-]', '', str(d['longen']))[:80]}; text = 'Лонг: английская дорожка — ' + str(d.get('title') or rq['longen'])[:80]
            elif d.get('longok'):                                          # вкладка «Лонг»: одобрить план / взять эпизод в работу
                rq = {'longok': re.sub(r'[^\w-]', '', str(d['longok']))[:80], 'what': 'plan' if d.get('what') == 'plan' else 'script'}
                text = ('Лонг: план одобрен — ' if rq['what'] == 'plan' else 'Лонг: эпизод в работу — ') + str(d.get('title') or rq['longok'])[:80]
            elif isinstance(d.get('assign'), dict):                        # «Аниматор: 1 / 2 / 3 / авто» на карточке ролика
                ag = d['assign']; rq = {'assign': {'film': re.sub(r'[^\w-]', '', str(ag.get('film') or ''))[:80], 'desk': re.sub(r'[^\w]', '', str(ag.get('desk') or ''))[:20]}}
                text = 'Аниматор для «%s»: %s' % (str(d.get('title') or rq['assign']['film'])[:80], rq['assign']['desk'] or 'авто')
            elif isinstance(d.get('setdevs'), dict):
                sd = d['setdevs']; rq = {'setdevs': {'id': re.sub(r'[^\w]', '', str(sd.get('id') or ''))[:40], 'devs': re.sub(r'[^a-z,]', '', str(sd.get('devs') or ''))[:20]}}
                text = 'Рендер: машины — ' + ' + '.join(DEVN.get(x, x) for x in rq['setdevs']['devs'].split(',') if x) + ' — ' + str(d.get('title') or '')[:80]
            elif isinstance(d.get('add'), dict):
                a = d['add']; film = re.sub(r'[^\w-]', '', str(a.get('film') or ''))[:80]; kind = 'final' if a.get('kind') == 'final' else 'draft'
                rq = {'add': {'film': film, 'kind': kind, 'devs': str(a.get('devs') or 'mac,pc,lap')[:40]}}
                if d.get('approve') in ('preview', 'draft'): rq['approve'] = d['approve']
                if a.get('part') and kind == 'draft': rq['add']['part'] = 1; rq.pop('approve', None)      # пересчитать исправленную часть черновика — это не одобрение
                text = f'Рендер: {"финал" if kind == "final" else "черновик"} «{film}» ({" + ".join(DEVN.get(x, x) for x in rq["add"]["devs"].split(","))}) — в очередь.'
            elif d.get('imp'):                                            # Мастерская: «Принять» улучшение 3D-дизайнера
                rq = {'imp': re.sub(r'[^\w.-]', '', str(d['imp']))[:80], 'act': d.get('act') if d.get('act') in ('go', 'no') else 'ok'}
                text = {'ok': 'Мастерская: принять — ', 'go': 'Мастерская: делай — ', 'no': 'Мастерская: не надо — '}[rq['act']] + str(d.get('title') or rq['imp'])[:80]
            elif d.get('pub'):                                            # «Выпустил на YouTube» → ролик уходит в архив (и обратно)
                film = re.sub(r'[^\w-]', '', str(d['pub']))[:80]; rq = {'pub': film, 'on': bool(d.get('on', True))}
                text = ('YouTube: выпущен — ' if rq['on'] else 'YouTube: вернуть из архива — ') + str(d.get('title') or film)[:80]
            elif d.get('sync'):                                           # внизу «Роликов»: «Обменяться сейчас» — библиотека Мак ↔ ноутбук (владелец 2026-11-29)
                rq = {'sync': 1}; text = 'Обменяться библиотекой Мак ↔ ноутбук сейчас'
            elif d.get('clean') in ('mac', 'lap'):                         # внизу «Роликов»: очистить кадры выпущенных роликов (финальные видео остаются)
                rq = {'clean': d['clean']}; text = 'Очистить кадры выпущенных роликов — ' + ('Ноутбук' if d['clean'] == 'lap' else 'Mac')
            if not rq: return self.send(400, b'bad request', 'text/plain')
            fid = rq.get('tg') or rq.get('later') or rq.get('drop') or rq.get('del') or rq.get('rollback') or rq.get('pub') or (rq.get('add') or {}).get('film') or (rq.get('assign') or {}).get('film')
            lapf = bool(fid) and any(f.get('id') == fid for pn in PUSHED_N.values() for f in (pn['state'] or {}).get('films') or []) or str(rq.get('cancel') or (rq.get('setdevs') or {}).get('id') or '').startswith('lr') or rq.get('clean') == 'lap'   # ролик ноутбука — команду выполняет его офис
            m = {'id': '%d%03d' % (time.time() * 1000, len(MSGS) % 1000), 'desk': 'lap_edit' if lapf else 'studio', 'role': 'user', 'text': text, 't': time.time(), 'state': 'queued', 'rq': rq}
            MSGS.append(m); del MSGS[:-600]
            return self.send(200, json.dumps(m, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8')
        if u.path == '/api/answer' and CLOUD:                             # «Да, начинай» / «Позже» на вопрос сотрудника
            if not self.authed(): return self.send(401, b'login required', 'text/plain')
            d = json.loads(self.rfile.read(min(int(self.headers.get('Content-Length', 0)), 4000)) or b'{}')
            for m in MSGS:
                if m['id'] == d.get('id') and m.get('ask') and m['ask'].get('state') == 'open':
                    ch = str(d.get('choice') or ''); rv = m['ask'].get('review')
                    rd = d.get('render') if isinstance(d.get('render'), dict) else None
                    if rv and ch == 'ok' and rd:                               # «Ок → черновик / сразу финал» + машины — сразу в очередь рендера (без Claude)
                        part = rv == 'draft' and rd.get('kind') == 'draft' and bool(rd.get('part'))      # «Да» на «пересчитать ту часть черновика, где были правки?»
                        m['ask']['state'] = 'ok'; kind = 'final' if (rd.get('kind') == 'final' or rv == 'draft') and not part else 'draft'; t = m['ask']['task']
                        if part:
                            devs = str(rd.get('devs') or 'mac,pc,lap')[:40]
                            MSGS.append({'id': '%d%03d' % (time.time() * 1000, len(MSGS) % 1000), 'desk': m['desk'], 'role': 'user', 't': time.time(), 'state': 'queued',
                                         'text': f'Черновик «{t}»: переделать исправленную часть ({" + ".join(DEVN.get(x, x) for x in devs.split(","))}) — в очередь.',
                                         'film': m['ask'].get('film', ''), 'rq': {'add': {'film': m['ask'].get('film', ''), 'kind': 'draft', 'devs': devs, 'part': 1}}})
                            continue
                        what = {'draft': 'черновик', 'final': 'финал'}[kind]; devs = str(rd.get('devs') or 'mac,pc,lap')[:40]
                        names = ' + '.join(DEVN.get(x, x) for x in devs.split(','))
                        MSGS.append({'id': '%d%03d' % (time.time() * 1000, len(MSGS) % 1000), 'desk': m['desk'], 'role': 'user', 't': time.time(), 'state': 'queued',
                                     'text': f'{"Кадры-превью" if rv == "preview" else "Черновик"} «{t}» — ок. Рендер: {what} ({names}) — в очередь.',
                                     'film': m['ask'].get('film', ''), 'kind': 'ok' if rv == 'preview' else 'draft_ok',
                                     'rq': {'add': {'film': m['ask'].get('film', ''), 'kind': kind, 'devs': devs}, 'approve': rv}})
                        continue
                    if rv and ch in ('ok', 'fix'):                             # кадры-превью / черновик: «Ок» или «Поправить»
                        m['ask']['state'] = ch
                        if ch == 'ok':
                            t = m['ask']['task']
                            text = (f'Кадры-превью «{t}» — ок. Дальше по процессу: черновое видео (спроси, где рендерить).' if rv == 'preview'
                                    else f'Черновик «{t}» — ок. Дальше финальный рендер (спроси, где рендерить).')
                            MSGS.append({'id': '%d%03d' % (time.time() * 1000, len(MSGS) % 1000), 'desk': m['desk'], 'role': 'user', 'text': text,
                                         't': time.time(), 'state': 'queued', 'film': m['ask'].get('film', ''), 'kind': 'ok' if rv == 'preview' else 'draft_ok'})
                        continue
                    if ch and ch in m['ask'].get('options', []):              # выбор машин для рендера → в очередь рендера офиса
                        m['ask']['state'] = 'yes'; m['ask']['choice'] = ch; kind = 'final' if 'финал' in (m['ask'].get('render') or '').lower() else 'draft'
                        MSGS.append({'id': '%d%03d' % (time.time() * 1000, len(MSGS) % 1000), 'desk': m['desk'], 'role': 'user',
                                     'text': f"Рендер ({m['ask'].get('render') or 'рендер'}) «{m['ask'].get('film', '')}» на: {ch} — в очередь.",
                                     't': time.time(), 'state': 'queued', 'film': m['ask'].get('film', ''),
                                     'rq': {'add': {'film': m['ask'].get('film', ''), 'kind': kind, 'devs': ch}}})
                        continue
                    m['ask']['state'] = 'yes' if d.get('yes') else 'no'
                    if d.get('yes'):
                        MSGS.append({'id': '%d%03d' % (time.time() * 1000, len(MSGS) % 1000), 'desk': m['desk'], 'role': 'user',
                                     'text': 'Да, начинай: ' + m['ask']['task'], 't': time.time(), 'state': 'queued',
                                     'film': m['ask'].get('film', ''), 'kind': 'take'})
            return self.send(200, b'ok', 'text/plain')
        if not CLOUD or not TOKEN or not hmac.compare_digest(self.headers.get('X-Office-Token', ''), TOKEN):
            return self.send(403, b'forbidden', 'text/plain')
        body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
        if u.path == '/api/inbox':                                     # Мак забирает новые сообщения
            req = json.loads(body or b'{}') or {}
            ack = set(req.get('ack') or [])                              # что Мак уже получил (прошлый ответ дошёл)
            now = time.time(); resend = 'ack' in req                     # старый передатчик не подтверждает — ему не повторяем (иначе задвоит)
            for m in MSGS:
                if m['id'] in ack and m['state'] == 'taken': m['state'] = 'working'
            # ответ мог потеряться по дороге (обрыв связи) — без подтверждения через 20 с отдаём сообщение ещё раз; Мак отсеет повтор по id
            node = self.headers.get('X-Office-Node') or 'mac'            # сообщения столам ноутбука забирает только ноутбук, остальное — Мак
            new = [m for m in MSGS if m['role'] == 'user' and NODE_OF(m['desk']) == node and (m['state'] == 'queued' or (resend and m['state'] == 'taken' and now - m.get('taken_at', 0) > 20))]
            for m in new: m['state'] = 'taken'; m['taken_at'] = now
            return self.send(200, json.dumps(new, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8')
        if u.path == '/api/reply':                                     # Мак присылает ход работы / ответ
            d = json.loads(body)
            for m in MSGS:
                if m['id'] == d.get('id') and d.get('final'):
                    m['state'] = 'done'
                    for o in MSGS:                                     # стол берёт задачи по очереди: более старая незакрытая — потерялась
                        if o['desk'] == m['desk'] and o['role'] == 'user' and o['state'] in ('taken', 'working') and o['t'] < m['t'] - 1: o['state'] = 'done'
            if d.get('close_ask'):                                         # кадры / черновик одобрены словами — карточка «Ок / Поправить» закрыта
                for o in MSGS:
                    if (o['desk'] == d.get('desk') and o.get('ask', {}).get('state') == 'open' and (o['ask'].get('film') == d['close_ask'] or d['close_ask'] == '*' and not o['ask'].get('film'))
                            and o['ask'].get('review') == d.get('review')): o['ask']['state'] = 'ok'
                return self.send(200, b'ok', 'text/plain')
            if d.get('ask') and any(o['desk'] == d.get('desk') and o.get('ask', {}).get('state') == 'open' and o['text'] == str(d.get('text', ''))[:8000] and o.get('media') == d.get('media') for o in MSGS):
                return self.send(200, b'ok', 'text/plain')                 # тот же вопрос уже висит
            if d.get('text'):
                m = {'id': '%d%03d' % (time.time() * 1000, len(MSGS) % 1000), 'desk': d.get('desk'), 'role': d.get('role', 'bot'),
                     'text': str(d['text'])[:8000], 't': time.time(), 'state': 'done', 'reply_to': d.get('id')}
                if d.get('final'): m['final'] = True
                if d.get('ask'):
                    m['ask'] = {'task': str(d['ask'])[:2000], 'from': d.get('from', ''), 'film': d.get('film', ''), 'state': 'open'}
                    if d.get('options'): m['ask']['options'] = [str(o)[:60] for o in d['options']][:8]; m['ask']['render'] = str(d.get('render', ''))[:30]
                    if d.get('review') in ('preview', 'draft'): m['ask']['review'] = d['review']
                    if d.get('yes_label'): m['ask']['labels'] = [str(d['yes_label'])[:40], str(d.get('no_label') or 'Позже')[:40]]   # свои подписи кнопок (у 3D-дизайнера — «Принять»)
                    for o in MSGS:                                         # тот же ролик уже ждёт ответа у этого стола — заменяем вопрос
                        if o['desk'] == m['desk'] and o.get('ask', {}).get('state') == 'open' and o['ask'].get('film') == m['ask']['film']:
                            o['ask']['state'] = 'replaced'
                if str(d.get('media', '')).startswith('/file?p='): m['media'] = str(d['media'])[:300]
                if d.get('film') and not d.get('ask'): m['film'] = re.sub(r'[^\w-]', '', str(d['film']))[:80]   # сообщение офиса про ролик
                MSGS.append(m)
                del MSGS[:-600]
            return self.send(200, b'ok', 'text/plain')
        if u.path == '/api/restore' and (self.headers.get('X-Office-Node') or 'mac') != 'mac':   # ноутбук возвращает переписку своих столов
            nd = self.headers.get('X-Office-Node')
            if nd not in RESTORED_N:
                RESTORED_N.add(nd); old = []
                for i, h in enumerate(json.loads(body)[-250:]):
                    if isinstance(h, dict) and NODE_OF(h.get('desk')) == nd and h.get('desk') in CHAT_DESKS and h.get('text'):
                        old.append({'id': 'h%s%d' % (nd, i), 'desk': h['desk'], 'role': 'user' if h.get('role') == 'user' else 'bot', 'text': str(h['text'])[:8000],
                                    't': float(h.get('t') or 0), 'state': 'done', **({'final': True} if h.get('final') else {}),
                                    **({'media': str(h['media'])[:300]} if str(h.get('media', '')).startswith('/file?p=') else {})})
                MSGS[:0] = old; MSGS.sort(key=lambda m: m['t'])
            return self.send(200, b'ok', 'text/plain')
        if u.path == '/api/restore':                                   # облако перезапустилось — Мак возвращает переписку
            if not RESTORED[0]:
                RESTORED[0] = True; old = []
                for i, h in enumerate(json.loads(body)[-250:]):
                    if isinstance(h, dict) and h.get('desk') in CHAT_DESKS and h.get('text'):
                        old.append({'id': 'h%d' % i, 'desk': h['desk'], 'role': 'user' if h.get('role') == 'user' else 'bot', 'text': str(h['text'])[:8000],
                                    't': float(h.get('t') or 0), 'state': 'done', **({'final': True} if h.get('final') else {}),
                                    **({'media': str(h['media'])[:300]} if str(h.get('media', '')).startswith('/file?p=') else {})})
                MSGS[:0] = sorted(old, key=lambda m: m['t'])
            return self.send(200, b'ok', 'text/plain')
        if u.path == '/api/enqueue':                                   # офис сам ставит задачу столу другой машины (Мак перенёс ролик → Озвучка ноутбука начинает)
            d = json.loads(body); desk = d.get('desk'); text = str(d.get('text') or '')[:4000]
            if desk not in CHAT_DESKS or not text: return self.send(400, b'bad request', 'text/plain')
            m = {'id': '%d%03d' % (time.time() * 1000, len(MSGS) % 1000), 'desk': desk, 'role': 'user', 'text': text, 't': time.time(), 'state': 'queued'}
            if d.get('film'): m['film'] = re.sub(r'[^\w-]', '', str(d['film']))[:80]
            if d.get('kind') in ('take', 'ok', 'draft_ok', 'fix'): m['kind'] = d['kind']
            if isinstance(d.get('rq'), dict): m['rq'] = d['rq']             # рендер ролика ноутбука → в общую очередь на Маке
            MSGS.append(m); del MSGS[:-600]; return self.send(200, b'ok', 'text/plain')
        if u.path == '/api/peer':                                      # одна машина хранит копию состояния другой: облако перезапустится при выключенном Маке — ноутбук вернёт его ролики на сайт
            nd = self.headers.get('X-Office-Node') or 'mac'
            other = PUSHED_N.get('lap') if nd == 'mac' else PUSHED
            return self.send(200, json.dumps({'state': (other or {}).get('state'), 'at': (other or {}).get('at', 0)}, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8')
        if u.path == '/api/push' and self.headers.get('X-Office-Backup'):   # копия состояния другой машины — только если своего от неё после перезапуска ещё не было
            bk = json.loads(body); who = self.headers.get('X-Office-Backup')
            if isinstance(bk.get('state'), dict):
                bk['state'].pop('_tg', None)
                if who == 'mac' and PUSHED['state'] is None: PUSHED['state'] = bk['state']; PUSHED['at'] = float(bk.get('at') or 0)
                elif who == 'lap' and 'lap' not in PUSHED_N: PUSHED_N['lap'] = {'state': bk['state'], 'at': float(bk.get('at') or 0)}
            return self.send(200, b'ok', 'text/plain')
        if u.path == '/api/push':
            st_ = json.loads(body); tg_ = st_.pop('_tg', None)
            if tg_: TG.update(tg_)
            nd = self.headers.get('X-Office-Node') or 'mac'
            if nd != 'mac': PUSHED_N[nd] = {'state': st_, 'at': time.time()}; return self.send(200, BOOT.encode(), 'text/plain')
            PUSHED['state'] = st_; PUSHED['at'] = time.time(); return self.send(200, BOOT.encode(), 'text/plain')
        if u.path == '/api/upload':
            p = parse_qs(u.query).get('p', [''])[0]
            if self.headers.get('Content-Type', '').startswith('video/'): return self.send(200, b'skip', 'text/plain')   # видео — только в Telegram
            BLOBS.pop(p, None); BLOBS[p] = (self.headers.get('Content-Type', 'image/jpeg'), body)
            while len(BLOBS) > 1 and sum(len(b[1]) for b in BLOBS.values()) > BLOBS_MAX: BLOBS.pop(next(iter(BLOBS)))
            return self.send(200, b'ok', 'text/plain')
        self.send(404, b'not found', 'text/plain')

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == '/logout':
            self.send_response(303); self.send_header('Set-Cookie', 'office_s=; Max-Age=0; Path=/'); self.send_header('Location', '/'); self.end_headers(); return
        if u.path == '/manifest.json': pass
        elif not self.authed():
            if u.path in ('/', '/index.html'): return self.login_page()
            return self.send(401, b'login required', 'text/plain')
        if u.path in ('/', '/index.html'):
            return self.send(200, PAGE().encode('utf-8'), 'text/html; charset=utf-8', etag=True)
        if u.path == '/api/state' and CLOUD:
            st = dict(PUSHED['state'] or {'agents': [], 'films': [], 'render': None})
            st['pushed_at'] = PUSHED['at']
            st['nodes'] = {'mac': PUSHED['at']}
            for nd, pn in PUSHED_N.items():                               # второй офис: его ролики, столы и задачи — поверх состояния Мака
                ns = pn['state'] or {}; st['nodes'][nd] = pn['at']; ids = {f['id'] for f in ns.get('films') or []}
                st['films'] = [f for f in st.get('films') or [] if f['id'] not in ids] + [dict(f, node=nd) for f in ns.get('films') or []]
                for k in ('desks', 'jobs', 'acc'):
                    st[k] = dict(st.get(k) or {}, **{d: v for d, v in (ns.get(k) or {}).items() if NODE_OF(d) == nd})
                st['takes'] = dict(st.get('takes') or {}, **(ns.get('takes') or {}))
                st['renders'] = (st.get('renders') or []) + [dict(j, node=nd) for j in ns.get('renders') or []]   # очередь рендера второго офиса — рядом с очередью Мака (ничего не выбрасываем: 17.11 так пропали с сайта рендеры 507 и 508)
                for f in st['films']:                                      # ролик второго офиса стоит в очереди рендера (своей или Мака) — карточка показывает очередь, а не «ход за Аниматором»
                    if f.get('node') == nd and not f.get('rjob'):
                        jr = next((j for j in st['renders'] if j.get('film') == f['id'] and j.get('pos')), None)
                        if jr: f['rjob'] = jr
                st['events'] = sorted((st.get('events') or []) + [dict(e, node=nd) for e in ns.get('events') or []], key=lambda e: e.get('t') or 0)[-40:]
            st['takes'] = dict(st.get('takes') or {}, **{m['film']: m['desk'] for m in MSGS if m['role'] == 'user' and m.get('kind') == 'take' and m.get('film') and m['state'] != 'done'})   # + ещё не дошедшие до Мака
            chat = {}
            for k in CHAT_DESKS:
                ms = [m for m in MSGS if m['desk'] == k]
                bots = [m for m in ms if m['role'] == 'bot' and (m.get('final') or m.get('ask'))]
                chat[k] = {'last_t': bots[-1]['t'] if bots else 0, 'last': (bots[-1]['text'][:140] if bots else ''),
                           'asks': sum(1 for m in ms if m.get('ask', {}).get('state') == 'open'),
                           'busy': any(m['role'] == 'user' and m['state'] != 'done' for m in ms)}
            st['chat'] = chat
            # страница «Ролики»: открытые вопросы по ролику (одобрить / поправить / где рендерить / начинать?), последний ответ, кто сейчас работает
            asks, last, work, cur = [], {}, {}, {}
            pats = [(f['id'], re.compile(r'\s+'.join(re.escape(w[:max(len(w) - 2, 2)]) + r'\w*' for w in f['title'].lower().split()), re.I))
                    for f in st.get('films') or [] if f.get('title') and not f.get('long')]
            COMMON = {'папа', 'мама', 'бабушка', 'бабушки', 'сын', 'кот', 'против', 'перед', 'новым', 'годом', 'сейчас', 'просто', 'когда', 'опять', 'семья'}
            for f in [x for x in (st.get('films') or []) if not x.get('long')]:   # (у эпизодов лонга короткие названия: «звук собран» ≠ «Собрание»)  и по одному главному слову: «Холодильника» → «Холодильник перед Новым годом»
                ws = [w for w in re.findall(r'\w+', (f.get('title') or '').lower()) if len(w) >= 5 and w not in COMMON]
                if ws: w = max(ws, key=len); pats.append((f['id'], re.compile(r'\b' + re.escape(w[:max(len(w) - 2, 4)]) + r'\w*', re.I)))
            def film_in(text):                                            # один сотрудник ведёт несколько роликов — ответ относим к ролику, который назван в тексте первым
                hits = [(mm.start(), fid) for fid, rx in pats for mm in [rx.search(text[:600])] if mm]
                return min(hits)[1] if hits else ''
            for m in MSGS:
                if m['role'] == 'user':
                    if m.get('film'): cur[m['desk']] = m['film']
                    if m['state'] != 'done' and m['desk'] not in work: work[m['desk']] = {'since': m['t'], 'step': '', 'film': m.get('film') or cur.get(m['desk'], '')}
                    continue
                if m['role'] == 'tool':
                    if m['desk'] in work and m['t'] >= work[m['desk']]['since']: work[m['desk']]['step'] = m['text'][:160]
                    continue
                a = m.get('ask')
                if m.get('film'): cur[m['desk']] = m['film']
                if a and a.get('state') == 'open' and a.get('film'):
                    asks.append({'id': m['id'], 'desk': m['desk'], 'film': a['film'], 'task': a['task'], 'review': a.get('review', ''), 'options': a.get('options', []),
                                 'text': m['text'][:1500], 'media': m.get('media', ''), 't': m['t']})
                elif not a and m['text'] != '✅ Готово.' and (m.get('film') or film_in(m['text']) or cur.get(m['desk'])):
                    last[m.get('film') or film_in(m['text']) or cur[m['desk']]] = {'desk': m['desk'], 'text': m['text'][:1500], 't': m['t'], 'media': m.get('media', '')}
            for k, j in (st.get('jobs') or {}).items():                  # Мак знает точно, кто работает (переписка могла прийти после перезапуска «сделанной»)
                if k not in work or not work[k].get('film'): work[k] = {'since': j.get('since') or 0, 'step': j.get('step', ''), 'film': j.get('film', '')}
                elif j.get('step'): work[k]['step'] = j['step']
                if k in chat: chat[k]['busy'] = True
            st['asks'], st['last'], st['work'] = asks, last, work
            dks = {k: dict(v) for k, v in (st.get('desks') or {}).items()}
            for k, v in dks.items():                                      # вопрос «начинать?» / работа над сообщением → статус сотрудника
                c = chat.get(k) or {}
                if c.get('busy'): v['status'] = 'work'
                elif c.get('asks') and v.get('status') != 'work': v['status'] = 'wait'; v['task'] = 'спрашивает: начинать?'
            st['desks'] = dks
            ags = [dict(a) for a in st.get('agents', [])]
            for a in ags:                                                  # вопрос «начинать?» → сотрудник ждёт тебя
                c = chat.get(a['id'])
                if c and c['asks'] and a['status'] != 'work': a['status'] = 'wait'; a['task'] = 'спрашивает: начинать?'
            if any(c['asks'] for c in chat.values()):
                for a in ags:
                    if a['id'] == 'boss': a['status'] = 'wait'; a['task'] = a['task'] if a['task'] != 'всё проверено' else 'сотрудник ждёт ответа'
            st['agents'] = ags
            # трафик облака платный: крупный блок, который у страницы уже есть (она присылает его отпечаток в ?have=), заново не шлём — только имя в _same
            have = dict(x.split(':', 1) for x in parse_qs(u.query).get('have', [''])[0].split(',') if ':' in x)
            parts, hs, same = [], {}, []
            for k, v in st.items():
                s = json.dumps(v, ensure_ascii=False)
                if len(s) > 2000:
                    hs[k] = hashlib.md5(s.encode('utf-8')).hexdigest()[:12]
                    if have.get(k) == hs[k]: same.append(k); continue
                parts.append(json.dumps(k) + ':' + s)
            parts += ['"_h":' + json.dumps(hs), '"_same":' + json.dumps(same)]
            return self.send(200, ('{' + ','.join(parts) + '}').encode('utf-8'), 'application/json; charset=utf-8', etag=True)
        if u.path == '/api/chat' and CLOUD:
            q = parse_qs(u.query); desk = q.get('desk', [''])[0]; dept = q.get('dept', [''])[0]
            desks = set(dept_desks(dept)) if dept in STAFF_DEPTS else {desk}
            ms = [m for m in MSGS if m['desk'] in desks][-150:]
            busy = any(m['role'] == 'user' and m['state'] != 'done' for m in ms)
            return self.send(200, json.dumps({'msgs': ms, 'busy': busy}, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8', etag=True)
        if u.path == '/file' and CLOUD:
            b = BLOBS.get(parse_qs(u.query).get('p', [''])[0])
            if not b: return self.send(404, b'not found', 'text/plain')
            rg = re.match(r'bytes=(\d*)-(\d*)', self.headers.get('Range', ''))
            if not rg or not b[0].startswith('video/'): return self.send(200, b[1], b[0], etag=True)
            n = len(b[1]); a = int(rg.group(1) or 0); z = min(int(rg.group(2) or n - 1), n - 1)   # видео на iPhone грузится кусками
            self.send_response(206); self.send_header('Content-Type', b[0]); self.send_header('Accept-Ranges', 'bytes'); self.send_header('Cache-Control', 'private, max-age=86400')
            self.send_header('Content-Range', 'bytes %d-%d/%d' % (a, z, n)); self.send_header('Content-Length', str(z - a + 1)); self.end_headers()
            self.wfile.write(b[1][a:z + 1]); return
        if u.path == '/api/state':
            with lock:
                render = state['render']; at = state['render_at']
            fl = films()
            body = {'time': time.time(), 'render': render, 'render_at': at, 'films': fl, 'agents': agents(render, fl)}
            return self.send(200, json.dumps(body, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8')
        if u.path == '/file':
            p = os.path.realpath(os.path.join(V, unquote(parse_qs(u.query).get('p', [''])[0])))
            ok = not CLOUD and p.startswith(os.path.realpath(os.path.join(V, 'stickmen')) + os.sep) and p.lower().endswith(('.png', '.jpg', '.mp4', '.m4a'))
            if not ok or not os.path.isfile(p): return self.send(404, b'not found', 'text/plain')
            return self.send(200, open(p, 'rb').read(), 'audio/mp4' if p.lower().endswith('.m4a') else mimetypes.guess_type(p)[0] or 'application/octet-stream')
        if u.path == '/manifest.json':
            m = {'name': 'Офис', 'short_name': 'Офис', 'start_url': '/', 'display': 'standalone', 'background_color': '#1d1b2e', 'theme_color': '#1d1b2e'}
            return self.send(200, json.dumps(m, ensure_ascii=False).encode('utf-8'), 'application/manifest+json')
        self.send(404, b'not found', 'text/plain')


def _j(name, d):
    try: return json.load(open(os.path.join(HERE, name), encoding='utf-8'))
    except Exception: return d


def staff_state(fl):
    """сотрудники для карты: статус, чем занят, сколько сделал, история."""
    marks = _j('agents.json', {}); stats = _j('stats.json', {}); now = time.time(); cv = _j('canvas_cache.json', {}); out = {}
    for k, (nm, dept, *_rest) in STAFF.items():
        m = [c for c in (marks.get(k) or {}).values() if isinstance(c, dict) and now - c.get('updated', 0) < STALE]
        s = stats.get(k, {}); st = m[0]['status'] if m else 'idle'; task = m[0].get('task', '') if m else ''
        out[k] = {'name': nm, 'dept': dept, 'status': st, 'task': task, 'done': s.get('done', 0),
                  'avg': round(s.get('secs', 0) / s['done']) if s.get('done') else 0, 'hist': s.get('hist', [])[-6:]}
    for f in sorted(fl, key=lambda f: -f.get('updated', 0)):                 # ролик ждёт сотрудника → «очередь» над его головой
        k = f.get('owner')
        if k in out and f['stage_i'] < 5 and out[k]['status'] == 'idle' and not out[k]['task'] and (f.get('taken') or f['stage_i'] >= 2):
            out[k]['task'] = 'очередь: %s «%s»' % (f['next'].lower(), f['title'])
    for f in fl:                                                             # кадры ждут OK → «жду» над тем аниматором, кто их делал
        k = f.get('desk') if f.get('desk') in TEAMS['animator'] else ('lanim' if f.get('long') else 'animator')
        if f.get('needs_ok') and k in out and out[k]['status'] != 'work':
            out[k].update(status='wait', task=('черновик «%s» ждёт OK' if f.get('review') == 'draft' else 'кадры «%s» ждут OK') % f['title'])
    dl = [d for d in cv.get('deadlines', []) if d.get('submitted') is False or d.get('overdue')]
    if dl and out['curator']['status'] == 'idle': out['curator']['task'] = 'дедлайн %s: %s' % (dl[0]['due'][8:10] + '.' + dl[0]['due'][5:7], dl[0]['title'][:30])
    return out


def live_jobs(fl):
    """кто на Маке сейчас работает (claude ещё не ответил или доделывает фоновое): стол → с какого времени, ролик, последний шаг.
    Сайт берёт это отсюда, а не только из переписки — переписка после перезапуска сайта приходит вся «сделанной»."""
    out = {}
    for e in _j('bg.json', {}).values():
        try:
            import plat
            if not plat.exists(int(e.get('pid', 0))): continue
        except Exception: continue
        film = e.get('film') or next((f['id'] for f in sorted(fl, key=lambda f: -(f.get('since') or 0)) if f.get('desk') == e['desk'] and f['stage_i'] < 5), '')
        step = ''
        try:
            with open(e['log'], 'rb') as fh:
                fh.seek(0, 2); fh.seek(max(0, fh.tell() - 400000)); tail = fh.read().decode('utf-8', 'replace').splitlines()
            for line in reversed(tail):
                if '"tool_use"' not in line: continue
                try: ev = json.loads(line)
                except Exception: continue
                b = next((x for x in reversed(ev.get('message', {}).get('content') or []) if x.get('type') == 'tool_use'), None)
                if b:
                    i = b.get('input') or {}; arg = i.get('action_summary') or i.get('description') or i.get('command') or i.get('file_path') or ''
                    step = (b.get('name', '').replace('mcp__claude-in-chrome__', 'Chrome: ') + (': ' + str(arg).replace('\n', ' ')[:110] if arg else '')); break
        except Exception: pass
        if e['desk'] not in out or e.get('t0', 0) > out[e['desk']]['since']:
            out[e['desk']] = {'since': e.get('t0', 0), 'film': film, 'step': step, 'bg': bool(e.get('answered'))}
    return out


def improves():
    """Мастерская 3D-дизайнера: _shared/_improve/<папка>/ — plan.md (+ example.png) → .go → note.md (+ before_after.png) → .ok (или .no); список на потом."""
    base = os.path.join(V, '_shared', '_improve'); out = []
    def imp_stage(fd):                                                  # как worker.imp_stage
        f = lambda n: os.path.exists(os.path.join(fd, n)); t = lambda n: os.path.getmtime(os.path.join(fd, n)) if f(n) else 0
        if f('.ok') or f('.no'): return 'ok' if f('.ok') else 'no'
        if f('.fix') and t('.fix') > max(t('note.md'), t('plan.md')): return 'work'
        return 'review' if f('note.md') else 'work' if f('.go') else 'plan' if f('plan.md') else ''
    for fd in sorted([d for d in glob.glob(os.path.join(base, '*')) if os.path.isdir(d)], key=os.path.getmtime, reverse=True)[:40]:
        slug = os.path.basename(fd); st = imp_stage(fd)
        if not st: continue
        fn = os.path.join(fd, 'note.md' if os.path.exists(os.path.join(fd, 'note.md')) else 'plan.md')
        try: body = open(fn, encoding='utf-8').read()
        except OSError: continue
        try: plan = open(os.path.join(fd, 'plan.md'), encoding='utf-8').read()[:6000] if fn.endswith('note.md') else ''
        except OSError: plan = ''
        names = ('example.png', 'plan.png') if st in ('plan', 'work') else ('before_after.png', 'preview.png')
        pic = next((os.path.join(fd, n) for n in names if os.path.exists(os.path.join(fd, n))), None) or next(iter(sorted(glob.glob(os.path.join(fd, '*.png')))), None)
        ok = os.path.join(fd, '.ok')
        fx = os.path.join(fd, '.fix')
        out.append({'id': slug, 'stage': st, 'fixing': st == 'work' and os.path.exists(fx) and os.path.getmtime(fx) > os.path.getmtime(fn), 'title': (body.strip().splitlines() or [slug])[0].lstrip('# ').strip(), 'note': body[:6000], 'plan': plan, 't': os.path.getmtime(fn),
                    'img': '/file?p=%s&v=%d' % (os.path.relpath(pic, V), os.path.getmtime(pic)) if pic else '',
                    'ok': os.path.getmtime(ok) if os.path.exists(ok) else 0, 'path': os.path.relpath(fd, V)})
    try: todo = open(os.path.join(base, 'todo.md'), encoding='utf-8').read()[:8000]
    except OSError: todo = ''
    try: asks = json.load(open(os.path.join(base, 'requests.json'), encoding='utf-8'))[-30:]
    except (OSError, ValueError): asks = []
    born = lambda fd: getattr(os.stat(fd), 'st_birthtime', os.path.getmtime(fd))
    free = sorted((born(os.path.join(base, i['id'])), i) for i in out)             # просьба → её карточка: правка — по папке в тексте, иначе первая новая папка после просьбы
    for a in sorted(asks, key=lambda a: a['t']):
        m = re.search(r'_shared/_improve/([\w.-]+)\)', a.get('text') or '')
        it = next((i for i in out if m and i['id'] == m.group(1)), None)
        if not it:
            it = next((i for b, i in free if b >= a['t'] - 60), None)
            if it: free = [x for x in free if x[1] is not it]
        if it: a['imp'] = it['id']; a['stage'] = it['stage']
    asks.sort(key=lambda a: a['t'])
    return {'items': out, 'todo': todo, 'asks': asks}


def takes():
    """«Берём в работу» нажато, стол ещё доделывает прошлое: {ролик: стол}. Из очереди на Маке — переживает перезапуск облака (пуш)."""
    try: js = json.load(open(os.path.join(HERE, 'jobs.json'), encoding='utf-8'))
    except (OSError, ValueError): return {}
    return {j['m']['film']: j['desk'] for j in js.values() if (j.get('m') or {}).get('kind') == 'take' and j['m'].get('film')}


def fxd(d):
    """fixed.md, записанный после просьбы о правке черновика, когда лист кадров не обновлялся → его текст (иначе '')."""
    try:
        import pipeline
        st = pipeline.status(d); p = os.path.join(d, 'fixed.md'); sh = os.path.join(d, 'preview_sheet.png'); t0 = st.get('fix_draft_t') or 0
        if not t0 or not os.path.exists(p) or os.path.getmtime(p) <= t0 or (os.path.exists(sh) and os.path.getmtime(sh) > t0): return ''
        return open(p, encoding='utf-8').read().strip()[:4000]
    except Exception: return ''


def fix_reply(d):
    """владелец попросил поправить, Аниматор ответил в чате и ничего не изменил (не нашёл / нужен скриншот) → его ответ. Без этого карточка писала
    «над правками никто не работает», а вопрос Аниматора владелец не видел (2026-11-21, «Беглец»: «будто бы лонги сломались»)."""
    try:
        import pipeline
        st = pipeline.status(d); t0 = max(st.get('fix_draft_t') or 0, (st.get('fix_t') or 0) if st.get('fix_by') == 'owner' else 0)
        if not t0 or not st.get('desk'): return ''
        if any(os.path.getmtime(x) > t0 + 120 for x in glob.glob(os.path.join(d, '*')) if not x.endswith('office.json')): return ''   # что-то уже переделано — идёт обычным путём
        best = ''; me = os.path.basename(d); cur = ''
        for m in _j('chat.json', []):
            if m.get('desk') != st['desk']: continue
            if m.get('role') == 'user':                                    # о каком ролике спросили стол: ответ про ДРУГОЙ ролик сюда не берём
                fm = re.search(r'drafts/([\w-]+)', str(m.get('text') or '')); cur = m.get('film') or (fm.group(1) if fm else ''); continue   # (01.12.2026: «Списыватель» показывал ответ про «Спящего»)
            if m.get('role') != 'bot' or float(m.get('t') or 0) < t0 or (cur and cur != me): continue
            if m.get('final'): return best
            if len(str(m.get('text') or '')) > 120: best = str(m['text']).strip()[:4000]
    except Exception as e: print('fix_reply:', d, e, flush=True)
    return ''


def stalled(fl, jobs):
    """ролик стоит, а на сайте «ход за Аниматором» (владелец 2026-11-13: «почему это не показывается?»): над ним никто не работает больше 2 часов —
    значит, ждёт владельца. Финал убрали из очереди → «поставить снова?»; правки не идут → «напиши, что делать» (+ разбор Аниматора, если есть)."""
    import pipeline
    now = time.time(); busy = {j.get('film') for j in jobs.values() if j.get('film')}; rq = _j('renders.json', [])
    jt = ' '.join(str(j.get('text') or (j.get('m') or {}).get('text') or '') for j in jobs.values())      # задание уже у стола (в работе или в очереди стола) — ролик не стоит
    fmt = lambda t: time.strftime('%d.%m в %H:%M', time.localtime(t))
    for f in fl:
        if os.environ.get('OFFICE_NODE') == 'lap' and f.get('stage') == 'рендер и сборка': continue   # ноутбук: очередь рендера — на Маке, отсюда её не видно
        if f.get('stage_i') != 4 or f.get('later') or f['id'] in busy or f.get('rjob') or f.get('checking') or f.get('queued') or f.get('needs_ok') or f.get('owner') == 'you': continue
        d = os.path.join(V, 'stickmen', 'drafts', f['id']); oj = os.path.join(d, 'office.json')
        if ('drafts/%s/' % f['id']) in jt: continue
        last = max([f.get('since') or 0] + [os.path.getmtime(x) for x in glob.glob(os.path.join(d, '*'))])   # любая свежая работа в папке: кадры, проверки, разборы
        rep = fix_reply(d) if 'на исправлении' in (f.get('stage') or '') else ''
        if any(x.get('film') == f['id'] and x.get('state') in ('queued', 'running', 'fetching', 'assembling') for x in rq) or (now - last < (600 if fxd(d) else 2 * 3600) and not rep): continue
        if f.get('stage') == 'рендер и сборка' and not os.path.exists(os.path.join(d, 'draft.mp4')) and not pipeline.status(d).get('draft_ok'):
            # кадры одобрены, черновика нет (владелец 2026-11-15: Попкорн сняли с черновика — карточка звала «Ок → финал»)
            c = max((x.get('t_end') or 0 for x in rq if x.get('film') == f['id'] and x.get('kind') == 'draft' and x.get('state') in ('cancelled', 'failed')), default=0)
            f.update(owner='you', needs_ok=True, review='preview',
                     stall=('Кадры одобрены, а черновик убрали из очереди рендера %s. Поставить снова или отложить?' % fmt(c)) if c else 'Кадры одобрены, но черновик не запущен. Поставить в очередь?')
        elif f.get('stage') == 'рендер и сборка':
            c = max((x.get('t_end') or 0 for x in rq if x.get('film') == f['id'] and x.get('kind') == 'final' and x.get('state') in ('cancelled', 'failed')), default=0)
            fj = max((x for x in rq if x.get('film') == f['id'] and x.get('kind') == 'final' and x.get('state') in ('cancelled', 'failed')), key=lambda x: x.get('t_end') or 0, default={})
            f.update(owner='you', needs_ok=True, review='draft',
                     stall=(('Финал не собрался %s: %s. Поставить финал снова?' % (fmt(c), (fj.get('note') or 'рендер упал')[:200])) if fj.get('state') == 'failed' else
                            ('Черновик одобрен, но финала нет в очереди рендера: его убрали %s. Поставить финал снова?' % fmt(c))) if c else 'Черновик одобрен, но финал не запущен. Поставить финал в очередь?')
        elif 'на исправлении' in (f.get('stage') or ''):
            np_ = os.path.join(d, 'правки_черновика.md'); note = open(np_, encoding='utf-8').read().strip()[:4000] if os.path.exists(np_) and os.path.getmtime(np_) >= last - 3 * 3600 else ''
            if fxd(d):                                                 # правки сделаны без новых кадров (звук, надписи) — лист не менялся, requeue_draft молчит; даём «Ок → финал» (01.12.2026, «Спящий»)
                f.update(owner='you', needs_ok=True, review='draft', stall_note=fxd(d), fix_redo=bool(pipeline.fixed_ranges(d)),   # 03.12: кнопка «переделать часть черновика» пропадала в этом состоянии («Чат с папой»)
                        
                         stall='Правки черновика сделаны %s — новый черновик не собирался, кадры-превью исправленных мест Аниматор не пересохранял. «Переделать часть черновика» — увидеть правки в видео, «Ок → финал» — сразу финал, или напиши, что ещё поправить. Что исправлено: %s' % (fmt(os.path.getmtime(os.path.join(d, 'fixed.md'))), ' • '.join(x.strip()[:160] for x in fxd(d).splitlines() if x.strip())[:900]))
            elif rep and not note: f.update(owner='you', stall='Аниматор посмотрел твою правку и ничего не менял — ждёт твоего ответа: ' + rep.split('\n')[0][:300] + ' Весь ответ — ниже, «Разбор Аниматора».', stall_note=rep)
            else: f.update(owner='you', stall='Над правками никто не работает с %s%s. Напиши, что делать: переделывать, отложить или убрать.' % (fmt(last), ' — Аниматор разобрал черновик и ждёт твоего ответа' if note else ''), stall_note=note)
            f['next'] = f['stall']


def snapshot():
    """локальное состояние целиком (для страницы и для pusher.py)."""
    with lock:
        render = state['render']; at = state['render_at']
    fl = films()
    try:
        import renders; rv = renders.view()                             # очередь рендера Мака
        if os.environ.get('OFFICE_NODE') == 'lap': import lapq; rv = lapq.view()   # у ноутбука — своя
        for f in fl:
            j = next((x for x in rv if x['film'] == f['id'] and x['pos']), None)
            if j: f['rjob'] = j
    except Exception as e: rv = []; print('renders:', e, flush=True)
    try:
        import sys; sys.path.insert(0, os.path.join(HERE, 'integrations')); import remind; rem = remind.upcoming()[:8]
    except Exception: rem = []
    cv = _j('canvas_cache.json', {})
    jobs = live_jobs(fl); desks = staff_state(fl)
    try: stalled(fl, jobs)
    except Exception as e: print('stalled:', e, flush=True)
    for k, j in jobs.items():                                           # живой процесс на Маке — «работает», даже если отметка старше 40 мин
        if k in desks and desks[k]['status'] != 'work': desks[k].update(status='work', task=desks[k]['task'] or ('ролик ' + j['film'] if j.get('film') else 'работает'))
    try:
        import longs; lg = [longs.info(ld) for ld in longs.projects()]
        for i in lg:                                                    # итог лонга — видео (в облаке оно уходит только в Telegram)
            v = i.pop('video')
            if v: i.update(video='/file?p=' + os.path.relpath(v, V), video_path=os.path.relpath(v, V), video_t=os.path.getmtime(v), video_mb=round(os.path.getsize(v) / 1e6), video_dur=_dur(v))
            e = i.pop('en', None)
            if e: i.update(en='/file?p=' + os.path.relpath(e, V) + '&v=%d' % os.path.getmtime(e), en_path=os.path.relpath(e, V), en_dur=_dur(e))
            cd_ = os.path.join(longs.LONGS, i['id'], 'cover'); vs = sorted(glob.glob(os.path.join(cd_, 'v[0-9].jpg')))   # обложки от Художника: выбрать прямо в карточке лонга
            if vs:
                i['covers'] = [{'n': int(os.path.basename(x)[1]), 'img': '/file?p=%s&v=%d' % (os.path.relpath(x, V), os.path.getmtime(x))} for x in vs]
                cj, pk, md_ = (os.path.join(cd_, n_) for n_ in ('cover.jpg', '.pick', 'cover.md'))
                ok_ = os.path.exists(cj) and os.path.exists(pk) and os.path.getmtime(cj) >= max(os.path.getmtime(x) for x in vs)
                i['cover_pick'] = int(re.sub(r'\D', '', open(pk).read()) or 0) if ok_ else 0
                i['cover_note'] = open(md_, encoding='utf-8').read().strip()[:1500] if os.path.exists(md_) else ''
            p = os.path.join(longs.LONGS, i['id'], 'описание.txt')
            if os.path.exists(p): i['desc'] = open(p, encoding='utf-8').read().strip()[:3000]
    except Exception as e: lg = []; print('longs:', e, flush=True)
    return {'time': time.time(), 'takes': takes(), 'longs': lg, 'render': render, 'render_at': at, 'films': fl, 'agents': agents(render, fl),
            'desks': desks, 'events': _j('events.json', [])[-30:], 'days': _j('stats.json', {}).get('_days', {}),
            'canvas': {k: cv.get(k) for k in ('at', 'deadlines', 'unread', 'inbox', 'news', 'grades')}, 'reminders': rem, 'renders': rv, 'jobs': jobs, 'improve': improves(), 'acc': accounts(),
            'sync': {k: v for k, v in _j('sync_state.json', {}).items() if k in ('t', 'qt', 'qerr', 'qrep', 'qrep_t')}}


def accounts():
    """какой аккаунт Claude у стола сейчас: 1 — основной, 2 — второй (как worker.acc_of: второй в лимите — лёгкие столы на основном)."""
    try: from staff import ACC2_DESKS
    except Exception: return {}
    lim = _j('acc_limit.json', {}).get('acc2', 0) > time.time()
    return {k: 2 if k in ACC2_DESKS and not (lim and not k.startswith(('animator', 'designer'))) else 1 for k in STAFF}


if __name__ == '__main__':
    if not CLOUD: threading.Thread(target=poll_render, daemon=True).start()
    print('офис: http://localhost:%d' % PORT)
    ThreadingHTTPServer(('0.0.0.0', PORT), H).serve_forever()
