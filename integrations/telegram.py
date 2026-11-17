"""Telegram-бот офиса: отправка сообщений владельцу и приём его команд. Пишет только в TELEGRAM_CHAT_ID и слушает только его.
  python3 integrations/telegram.py "текст"      отправить сообщение (проверка)
Настройки в ~/projects/office/.env: TELEGRAM_TOKEN, TELEGRAM_CHAT_ID."""
import io, json, os, ssl, sys, time, urllib.request, uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV = os.path.join(ROOT, '.env')
for line in open(ENV, encoding='utf-8') if os.path.exists(ENV) else []:
    if '=' in line and not line.startswith('#'):
        k, v = line.strip().split('=', 1); os.environ.setdefault(k, v)
try:
    import certifi; CTX = ssl.create_default_context(cafile=certifi.where())
except Exception:
    CTX = ssl.create_default_context(cafile='/etc/ssl/cert.pem') if os.path.exists('/etc/ssl/cert.pem') else ssl.create_default_context()
TOKEN = os.environ.get('TELEGRAM_TOKEN', ''); CHAT = os.environ.get('TELEGRAM_CHAT_ID', '')
EXTRA = [x.strip() for x in os.environ.get('TELEGRAM_EXTRA_IDS', '').split(',') if x.strip()]   # кому ещё открыт бот и мини-приложение (брат; 2026-11-15) — id через запятую в .env
ALLOWED = {str(CHAT)} | set(EXTRA)
OWNER = CHAT
# кому идут вопросы и видео студии (владелец, 2026-11-17: «включи обоим, и пусть видосы Мака приходят братику тоже»): владелец + брат.
# Личное (Canvas, напоминания Секретаря) — только владельцу: там send() без to.
TEAM = [x for i, x in enumerate([str(CHAT)] + EXTRA + [os.environ.get('TELEGRAM_NOTIFY_ID', '').strip()]) if x and x not in ([str(CHAT)] + EXTRA + [os.environ.get('TELEGRAM_NOTIFY_ID', '').strip()])[:i]]
ALLOWED |= set(TEAM)
UNKNOWN = os.path.join(ROOT, 'logs', 'tg_unknown.json')            # кто писал боту без доступа: {id: имя} — чтобы владелец мог добавить


def call(method, _t=40, **params):
    rq = urllib.request.Request(f'https://api.telegram.org/bot{TOKEN}/{method}', data=json.dumps(params).encode(), headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(rq, timeout=_t, context=CTX) as r: return json.load(r)


def send(text, buttons=None, to=None):
    """Сообщение владельцу (to=TEAM — всем, кто делает ролики). buttons — список строк: станут кнопками-ответами под сообщением."""
    if not (TOKEN and CHAT): return None
    if to and len(to) > 1:
        res = [send(text, buttons, [x]) for x in to]; return next((r for r in res if r), None)
    p = {'chat_id': (to or [CHAT])[0], 'text': text[:4000], 'parse_mode': 'HTML', 'disable_web_page_preview': True}
    if buttons: p['reply_markup'] = {'inline_keyboard': [[{'text': b, 'callback_data': b[:60]}] for b in buttons]}
    for attempt in range(3):
        try: return call('sendMessage', **p)
        except Exception as e:
            code = getattr(e, 'code', 0); print(time.strftime('%H:%M:%S'), 'telegram send (попытка %d):' % (attempt + 1), code or '', str(e)[:120], flush=True)
            if code == 400 and p.get('parse_mode'): p.pop('parse_mode')      # в тексте символы, которые Telegram принял за разметку (<, &) — отправить как простой текст
            else: time.sleep(3 * (attempt + 1))


def send_media(path, caption='', to=None):
    """картинка (как фото) или видео .mp4 владельцу с подписью; не вышло (нет файла, больше 50 МБ, сеть) — хотя бы текст."""
    if not (TOKEN and CHAT): return None
    if to and len(to) > 1:
        res = [send_media(path, caption, [x]) for x in to]; return next((r for r in res if r), None)
    chat_ = (to or [CHAT])[0]
    try:
        if path.lower().endswith('.mp4'):
            data = open(path, 'rb').read(); method, field, fname, ctype = 'sendVideo', 'video', 'draft.mp4', 'video/mp4'
            if len(data) > 49_000_000: raise ValueError('видео больше 50 МБ')
        elif path.lower().endswith(('.m4a', '.mp3')):                # звуковая дорожка (английская дорожка лонга)
            data = open(path, 'rb').read(); method, field, fname, ctype = 'sendAudio', 'audio', os.path.basename(path), 'audio/mp4' if path.lower().endswith('.m4a') else 'audio/mpeg'
            if len(data) > 49_000_000: raise ValueError('звук больше 50 МБ')
        else:
            from PIL import Image
            im = Image.open(path).convert('RGB'); im.thumbnail((2560, 2560)); buf = io.BytesIO(); im.save(buf, 'JPEG', quality=88)
            data = buf.getvalue(); method, field, fname, ctype = 'sendPhoto', 'photo', 'frames.jpg', 'image/jpeg'
        b = uuid.uuid4().hex; f = lambda k, v: f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
        body = (f('chat_id', chat_) + f('caption', caption[:1000]) + (f('supports_streaming', 'true') if field == 'video' else b'')
                + f'--{b}\r\nContent-Disposition: form-data; name="{field}"; filename="{fname}"\r\nContent-Type: {ctype}\r\n\r\n'.encode() + data + f'\r\n--{b}--\r\n'.encode())
        for attempt in range(4):                                         # сеть до Telegram рвётся (Broken pipe, таймауты) — повторить, а не сдаваться сразу
            try:
                rq = urllib.request.Request(f'https://api.telegram.org/bot{TOKEN}/{method}', data=body, headers={'Content-Type': 'multipart/form-data; boundary=' + b})
                with urllib.request.urlopen(rq, timeout=180, context=CTX) as r: return json.load(r)
            except Exception as e:
                print('telegram media (попытка %d):' % (attempt + 1), e, flush=True)
                if attempt == 3: raise
                time.sleep(10 * (attempt + 1))
    except Exception as e:
        print('telegram media:', e, flush=True); return send(caption + '\n\n⚠️ Видео не дошло (сеть) — посмотри его на сайте.', None, [chat_])


def listen(handler):
    """Долгий опрос: команды и нажатия кнопок только от владельца → handler(text)."""
    offset = None
    while True:
        try:
            for u in call('getUpdates', _t=70, timeout=50, **({'offset': offset} if offset else {}))['result']:
                offset = u['update_id'] + 1
                msg = u.get('message') or {}; cb = u.get('callback_query') or {}
                chat = (msg.get('chat') or (cb.get('message') or {}).get('chat') or {}).get('id')
                if str(chat) not in ALLOWED:                                          # чужим не отвечаем; запоминаем, кто стучался
                    try:
                        u_ = (msg.get('from') or cb.get('from') or {}); known = json.load(open(UNKNOWN, encoding='utf-8')) if os.path.exists(UNKNOWN) else {}
                        if chat and str(chat) not in known and len(known) < 50:
                            known[str(chat)] = {'name': (u_.get('first_name') or '')[:40], 't': int(time.time())}; json.dump(known, open(UNKNOWN, 'w', encoding='utf-8'), ensure_ascii=False)
                    except Exception: pass
                    continue
                if cb: call('answerCallbackQuery', callback_query_id=cb['id'])
                text = msg.get('text') or cb.get('data') or ''
                if text:
                    print(time.strftime('%H:%M:%S'), 'telegram команда:', text[:40], flush=True)
                    try: handler(text)
                    except Exception as e: send(f'⚠️ Не получилось: {e}')
        except Exception as ex:
            print(time.strftime('%H:%M:%S'), 'telegram:', ex, flush=True); time.sleep(10)


if __name__ == '__main__':
    print(send(' '.join(sys.argv[1:]) or 'Проверка связи ✅'))
