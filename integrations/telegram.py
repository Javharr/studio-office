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


PEND = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'tg_pending.json')   # видео и кадры, которые не дошли: досылаем сами


def _pend_load():
    try: return json.load(open(PEND, encoding='utf-8'))
    except (OSError, ValueError): return []


def _pend_save(x):
    try: json.dump(x, open(PEND, 'w', encoding='utf-8'), ensure_ascii=False)
    except OSError as e: print('telegram pending:', e, flush=True)


def send_media(path, caption='', to=None, as_file=False):
    """картинка (как фото) или видео .mp4 владельцу с подписью; не вышло из-за сети — текст сразу, а сам файл офис досылает позже (retry_pending)."""
    if not (TOKEN and CHAT): return None
    if to and len(to) > 1:
        res = [send_media(path, caption, [x], as_file) for x in to]; return next((r for r in res if r), None)
    chat_ = (to or [CHAT])[0]
    try: return _media(path, caption, chat_, as_file=as_file)
    except Exception as e:
        print('telegram media:', e, flush=True)
        if os.path.exists(path) and 'больше 50' not in str(e):             # владелец 2026-11-17: «почему мне так и не скинули черновое лонга» — текст «не дошло» был тупиком
            q = [x for x in _pend_load() if not (x.get('path') == path and x.get('chat') == chat_)]
            q.append({'path': path, 'caption': caption, 'chat': chat_, 't': time.time(), 'tries': 0, 'mt': os.path.getmtime(path), 'as_file': as_file}); _pend_save(q[-40:])
            return send(caption + '\n\n⚠️ Видео пока не дошло (сеть) — дошлю сам, как только сеть вернётся.', None, [chat_])
        return send(caption + '\n\n⚠️ Видео не отправить: ' + str(e)[:80], None, [chat_])


def retry_pending():
    """досылка не дошедших видео и кадров: зовёт офис раз в несколько минут; 40 попыток (≈3 ч), потом честно говорит, что не смог."""
    q = _pend_load()
    if not q: return 0
    left = []; sent = 0
    for x in q:
        p_ = x.get('path', '')
        if not os.path.exists(p_) or os.path.getmtime(p_) != x.get('mt'): continue      # файла нет или он уже другой (новая версия уйдёт своей карточкой)
        try:
            _media(p_, '📎 Досылаю: ' + x.get('caption', ''), x['chat'], attempts=1, as_file=bool(x.get('as_file'))); sent += 1
            print(time.strftime('%H:%M:%S'), 'telegram: дослал', os.path.basename(os.path.dirname(p_)), os.path.basename(p_), flush=True)
        except Exception as e:
            x['tries'] = x.get('tries', 0) + 1
            if x['tries'] < 40: left.append(x)
            else: send('⚠️ Так и не смог отправить видео: ' + x.get('caption', '')[:200] + '\nФайл: ' + p_, None, [x['chat']])
    _pend_save(left); return sent


def _media(path, caption, chat_, attempts=4, as_file=False):
    if True:
        if as_file:                                                  # файлом, как есть: Telegram не пережимает (владелец 2026-11-23: «почему в плохом качестве, в сжатом» — готовое видео и обложка)
            data = open(path, 'rb').read(); method, field, ctype = 'sendDocument', 'document', 'application/octet-stream'
            fname = (os.path.basename(os.path.dirname(path)) + '_' if os.path.basename(path) in ('cover.jpg', 'final_collage.jpg') else '') + os.path.basename(path)
            fname = fname.encode('ascii', 'ignore').decode() or 'file' + os.path.splitext(path)[1]
            if len(data) > 49_000_000: raise ValueError('файл больше 50 МБ')
        elif path.lower().endswith('.mp4'):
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
        body = (f('chat_id', chat_) + f('caption', caption[:1000]) + (f('supports_streaming', 'true') if field == 'video' else f('disable_content_type_detection', 'true') if field == 'document' else b'')
                + f'--{b}\r\nContent-Disposition: form-data; name="{field}"; filename="{fname}"\r\nContent-Type: {ctype}\r\n\r\n'.encode() + data + f'\r\n--{b}--\r\n'.encode())
        for attempt in range(attempts):                                  # сеть до Telegram рвётся (Broken pipe, таймауты) — повторить, а не сдаваться сразу
            try:
                rq = urllib.request.Request(f'https://api.telegram.org/bot{TOKEN}/{method}', data=body, headers={'Content-Type': 'multipart/form-data; boundary=' + b})
                with urllib.request.urlopen(rq, timeout=180, context=CTX) as r: return json.load(r)
            except Exception as e:
                print('telegram media (попытка %d):' % (attempt + 1), e, flush=True)
                if attempt == attempts - 1: raise
                time.sleep(10 * (attempt + 1))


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
