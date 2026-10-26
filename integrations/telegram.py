"""Telegram-бот офиса: отправка сообщений владельцу и приём его команд. Пишет только в TELEGRAM_CHAT_ID и слушает только его.
  python3 integrations/telegram.py "текст"      отправить сообщение (проверка)
Настройки в ~/projects/office/.env: TELEGRAM_TOKEN, TELEGRAM_CHAT_ID."""
import json, os, ssl, sys, time, urllib.request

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


def call(method, _t=40, **params):
    rq = urllib.request.Request(f'https://api.telegram.org/bot{TOKEN}/{method}', data=json.dumps(params).encode(), headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(rq, timeout=_t, context=CTX) as r: return json.load(r)


def send(text, buttons=None):
    """Сообщение владельцу. buttons — список строк: станут кнопками-ответами под сообщением."""
    if not (TOKEN and CHAT): return None
    p = {'chat_id': CHAT, 'text': text[:4000], 'parse_mode': 'HTML', 'disable_web_page_preview': True}
    if buttons: p['reply_markup'] = {'inline_keyboard': [[{'text': b, 'callback_data': b[:60]}] for b in buttons]}
    for attempt in range(3):
        try: return call('sendMessage', **p)
        except Exception:
            time.sleep(3 * (attempt + 1))


def listen(handler):
    """Долгий опрос: команды и нажатия кнопок только от владельца → handler(text)."""
    offset = None
    while True:
        try:
            for u in call('getUpdates', _t=70, timeout=50, **({'offset': offset} if offset else {}))['result']:
                offset = u['update_id'] + 1
                msg = u.get('message') or {}; cb = u.get('callback_query') or {}
                chat = (msg.get('chat') or (cb.get('message') or {}).get('chat') or {}).get('id')
                if str(chat) != str(CHAT): continue                                   # чужим не отвечаем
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
