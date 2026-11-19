"""Передатчик Мак → облачный офис (Railway). Раз в 30 с отправляет состояние и новые картинки (листы превью, коллажи).
  OFFICE_URL=https://….up.railway.app OFFICE_TOKEN=… python3 ~/projects/office/pusher.py
Обычно запускается сам при входе в систему (launchd, см. README). Настройки можно положить в ~/projects/office/.env (OFFICE_URL=…, OFFICE_TOKEN=…)."""
import io, json, os, sys, threading, time, urllib.request
from urllib.parse import parse_qs, urlparse, quote
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
env = os.path.join(HERE, '.env')
if os.path.exists(env):
    for line in open(env, encoding='utf-8'):
        if '=' in line and not line.startswith('#'):
            k, v = line.strip().split('=', 1); os.environ.setdefault(k, v)
import server                                            # те же сборщики, что и у локального сайта

URL = os.environ['OFFICE_URL'].rstrip('/'); TOKEN = os.environ['OFFICE_TOKEN']
NODE = os.environ.get('OFFICE_NODE', 'mac')               # mac | lap (второй офис на ноутбуке: только свои столы и ролики)
import ssl
try:
    import certifi; CTX = ssl.create_default_context(cafile=certifi.where())
except Exception:                                        # python.org-сборка без сертификатов → системные macOS
    CTX = ssl.create_default_context(cafile='/etc/ssl/cert.pem') if os.path.exists('/etc/ssl/cert.pem') else ssl.create_default_context()
sent = {}                                                # путь → mtime уже отправленной картинки
HIST = os.path.join(HERE, 'chat.json')                   # копия переписки: облако перезапустилось (пуш) — вернём её туда
hlock = threading.Lock()


def post(path, data, ctype, t=30, extra=None):
    rq = urllib.request.Request(URL + path, data=data, method='POST', headers={'Content-Type': ctype, 'X-Office-Token': TOKEN, 'X-Office-Node': NODE, **(extra or {})})
    with urllib.request.urlopen(rq, timeout=t, context=CTX) as r: return r.read()


def remember(m):
    """сообщение → chat.json (без хода работы и без вопросов с кнопками — те возвращает worker.repost)."""
    if not m.get('text') or m.get('role') == 'tool' or m.get('ask'): return
    with hlock:
        try: h = json.load(open(HIST, encoding='utf-8'))
        except Exception: h = []
        h.append({k: m[k] for k in ('desk', 'role', 'text', 'final', 'film', 'media') if m.get(k)} | {'t': m.get('t') or time.time()})
        json.dump(h[-300:], open(HIST, 'w', encoding='utf-8'), ensure_ascii=False)


def restore():
    """облако перезапустилось — вернуть переписку (облако примет её один раз за запуск)."""
    try:
        h = json.load(open(HIST, encoding='utf-8'))
        post('/api/restore', json.dumps(h[-250:], ensure_ascii=False).encode('utf-8'), 'application/json', 60)
    except Exception as e: print('restore:', e, flush=True)


ACK, GOT = [], []                                         # id, полученные в прошлый раз (подтверждаем облаку); уже записанные в историю


def api_get(path):                                        # для worker: забрать входящие (POST с токеном)
    res = json.loads(post(path, json.dumps({'ack': ACK}).encode() if path == '/api/inbox' else b'{}', 'application/json') or b'[]')
    if path == '/api/inbox':
        ACK[:] = [m['id'] for m in res]                   # подтвердим со следующим запросом; не дошло — облако пришлёт ещё раз
        for m in res:
            if m['id'] not in GOT: remember(m); GOT.append(m['id'])
        del GOT[:-500]
    return res


def api_reply(d):
    for i in range(3):
        try:
            r = post('/api/reply', json.dumps(d, ensure_ascii=False).encode('utf-8'), 'application/json'); remember(d); return r
        except Exception: time.sleep(2)


def api_enqueue(d):                                       # задача столу другой машины (перенос ролика на ноутбук)
    return post('/api/enqueue', json.dumps(d, ensure_ascii=False).encode('utf-8'), 'application/json')


def upload(url):
    """'/file?p=stickmen/…' → уменьшенный JPEG на облако (только если файл изменился)."""
    rel = parse_qs(urlparse(url).query)['p'][0]; full = os.path.join(server.V, rel)
    try: mt = os.path.getmtime(full)
    except OSError: return
    if sent.get(rel) == mt: return
    if full.lower().endswith('.mp4'): return              # видео на сайт не шлём (память Railway платная) — оно приходит в Telegram
    from PIL import Image
    im = Image.open(full).convert('RGB'); im.thumbnail((1400, 1400))
    buf = io.BytesIO(); im.save(buf, 'JPEG', quality=82)
    post('/api/upload?p=' + quote(rel), buf.getvalue(), 'image/jpeg'); sent[rel] = mt


BOOT = ['']
PEER = os.path.join(HERE, 'peer_state.json'); PEER_T = [0]; OTHER = 'lap' if NODE == 'mac' else 'mac'   # копия состояния второй машины (Мак ↔ ноутбук)


def peer_save():
    """раз в 5 мин: что облако знает о второй машине — к себе в файл (пустое не пишем: старую копию не затираем)."""
    if time.time() - PEER_T[0] < 300: return
    PEER_T[0] = time.time()
    try:
        r = json.loads(post('/api/peer', b'{}', 'application/json', 60) or b'{}')
        if isinstance(r.get('state'), dict) and r['state'].get('films') is not None:
            tmp = PEER + '.tmp'; json.dump(r, open(tmp, 'w', encoding='utf-8'), ensure_ascii=False); os.replace(tmp, PEER)
    except Exception as e: print(time.strftime('%H:%M:%S'), 'peer:', e, flush=True)


def peer_restore():
    """облако перезапустилось: вернуть ему последнее состояние второй машины (примет, только если та сама ещё не на связи)."""
    try:
        if os.path.exists(PEER): post('/api/push', open(PEER, 'rb').read(), 'application/json', 60, {'X-Office-Backup': OTHER})
    except Exception as e: print(time.strftime('%H:%M:%S'), 'peer restore:', e, flush=True)


def main():
    if NODE == 'mac': threading.Thread(target=server.poll_render, daemon=True).start()   # ферма рендера — только на Маке
    global worker
    import worker
    worker.UPLOAD = upload; worker.ENQUEUE = api_enqueue
    threading.Thread(target=worker.loop, args=(api_get, api_reply), daemon=True).start()   # чат с сайта → Claude Code
    if NODE == 'mac' and os.environ.get('TELEGRAM_TOKEN') and os.environ.get('CANVAS_TOKEN'):                 # Секретарь: Canvas → напоминания в Telegram
        sys.path.insert(0, os.path.join(HERE, 'integrations')); import secretary
        threading.Thread(target=secretary.loop, daemon=True).start(); threading.Thread(target=secretary.commands, args=(api_reply,), daemon=True).start()
    while True:
        try:
            st = server.snapshot()
            for f in st['films']:
                for k in ('video', 'draft'):             # видео — только свежие (3 дня) и не больше 40 МБ, остальные на сайте — путём к файлу
                    t = f.get(k + '_t') or 0
                    if f.get(k) and time.time() - t < 3 * 86400 and (f.get(k + '_mb') or 0) <= 40: upload(f[k]); f[k + '_up'] = True
                for k in ('sheet', 'collage', 'cover'):
                    if f.get(k): upload(f[k])
                for c_ in f.get('covers', []): upload(c_['img'])   # варианты обложки шорта (карточка ролика)
            for it in st.get('improve', {}).get('items', []):            # Мастерская: картинки «было / стало»
                if it.get('img'): upload(it['img'])
            for l_ in st.get('longs', []):                               # обложки лонгов (варианты Художника)
                for c_ in l_.get('covers', []): upload(c_['img'])
            if NODE == 'mac' and os.environ.get('TELEGRAM_TOKEN') and os.environ.get('TELEGRAM_CHAT_ID'):   # мини-приложение Telegram: облаку — производный ключ проверки подписи (сам токен не уходит) и id владельца
                import hmac, hashlib
                st['_tg'] = {'key': hmac.new(b'WebAppData', os.environ['TELEGRAM_TOKEN'].encode(), hashlib.sha256).hexdigest(), 'uid': os.environ['TELEGRAM_CHAT_ID'], 'uids': [x.strip() for x in os.environ.get('TELEGRAM_EXTRA_IDS', '').split(',') if x.strip()]}
            boot = (post('/api/push', json.dumps(st, ensure_ascii=False).encode('utf-8'), 'application/json') or b'').decode()
            if boot and boot != 'ok' and boot != BOOT[0]:                 # облако перезапустилось (или передатчик): картинки, переписку, открытые вопросы
                sent.clear(); BOOT[0] = boot
                for f in st['films']:
                    for k in ('sheet', 'collage', 'cover'):
                        if f.get(k): upload(f[k])
                    for c_ in f.get('covers', []): upload(c_['img'])
                for it in st.get('improve', {}).get('items', []):
                    if it.get('img'): upload(it['img'])
                for l_ in st.get('longs', []):
                    for c_ in l_.get('covers', []): upload(c_['img'])
                restore(); worker.repost(api_reply); peer_restore()
            peer_save()
        except Exception as e:
            print(time.strftime('%H:%M:%S'), 'push failed:', e, flush=True)
        time.sleep(30)


if __name__ == '__main__':
    main()
