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
import ssl
try:
    import certifi; CTX = ssl.create_default_context(cafile=certifi.where())
except Exception:                                        # python.org-сборка без сертификатов → системные macOS
    CTX = ssl.create_default_context(cafile='/etc/ssl/cert.pem') if os.path.exists('/etc/ssl/cert.pem') else ssl.create_default_context()
sent = {}                                                # путь → mtime уже отправленной картинки


def post(path, data, ctype):
    rq = urllib.request.Request(URL + path, data=data, method='POST', headers={'Content-Type': ctype, 'X-Office-Token': TOKEN})
    with urllib.request.urlopen(rq, timeout=30, context=CTX) as r: return r.read()


def api_get(path):                                        # для worker: забрать входящие (POST с токеном)
    return json.loads(post(path, b'{}', 'application/json') or b'[]')


def api_reply(d):
    for i in range(3):
        try: return post('/api/reply', json.dumps(d, ensure_ascii=False).encode('utf-8'), 'application/json')
        except Exception: time.sleep(2)


def upload(url):
    """'/file?p=stickmen/…' → уменьшенный JPEG на облако (только если файл изменился)."""
    rel = parse_qs(urlparse(url).query)['p'][0]; full = os.path.join(server.V, rel)
    try: mt = os.path.getmtime(full)
    except OSError: return
    if sent.get(rel) == mt: return
    from PIL import Image
    im = Image.open(full).convert('RGB'); im.thumbnail((1400, 1400))
    buf = io.BytesIO(); im.save(buf, 'JPEG', quality=82)
    post('/api/upload?p=' + quote(rel), buf.getvalue(), 'image/jpeg'); sent[rel] = mt


BOOT = ['']


def main():
    threading.Thread(target=server.poll_render, daemon=True).start()
    global worker
    import worker
    threading.Thread(target=worker.loop, args=(api_get, api_reply), daemon=True).start()   # чат с сайта → Claude Code
    if os.environ.get('TELEGRAM_TOKEN') and os.environ.get('CANVAS_TOKEN'):                 # Секретарь: Canvas → напоминания в Telegram
        sys.path.insert(0, os.path.join(HERE, 'integrations')); import secretary
        threading.Thread(target=secretary.loop, daemon=True).start(); threading.Thread(target=secretary.commands, args=(api_reply,), daemon=True).start()
    while True:
        try:
            st = server.snapshot()
            for f in st['films']:
                f.pop('video', None)                     # видео не гоняем в облако (тяжёлые)
                for k in ('sheet', 'collage'):
                    if f.get(k): upload(f[k])
            boot = (post('/api/push', json.dumps(st, ensure_ascii=False).encode('utf-8'), 'application/json') or b'').decode()
            if boot and boot != 'ok' and boot != BOOT[0]:                 # облако перезапустилось (или передатчик) — вернуть открытые вопросы
                worker.repost(api_reply); BOOT[0] = boot
        except Exception as e:
            print(time.strftime('%H:%M:%S'), 'push failed:', e, flush=True)
        time.sleep(30)


if __name__ == '__main__':
    main()
