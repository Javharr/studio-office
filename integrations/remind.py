"""Напоминания владельца (их присылает Секретарь в Telegram).
  python3 integrations/remind.py add "2026-10-28 09:00" "позвонить в деканат"
  python3 integrations/remind.py list
  python3 integrations/remind.py del 2
Время — местное. Хранятся в reminders.json в папке офиса."""
import json, os, sys, time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); FILE = os.path.join(ROOT, 'reminders.json')


def load():
    try: return json.load(open(FILE, encoding='utf-8'))
    except Exception: return []


def save(items): json.dump(items, open(FILE, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)


def upcoming():
    return sorted([r for r in load() if not r.get('done')], key=lambda r: r['at'])


def due():
    """напоминания, которым пора; помечает их отправленными."""
    items = load(); now = time.time(); out = []
    for r in items:
        if not r.get('done') and r['at'] <= now: r['done'] = 1; out.append(r)
    if out: save(items)
    return out


if __name__ == '__main__':
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'list'
    if cmd == 'add':
        when = datetime.strptime(sys.argv[2], '%Y-%m-%d %H:%M').timestamp(); items = load()
        items.append({'at': when, 'text': ' '.join(sys.argv[3:]), 'made': time.time()}); save(items)
        print('ok:', datetime.fromtimestamp(when).strftime('%d.%m %H:%M'), '—', ' '.join(sys.argv[3:]))
    elif cmd == 'del':
        up = upcoming(); r = up[int(sys.argv[2]) - 1]; items = [x for x in load() if x != r]; save(items); print('удалено:', r['text'])
    else:
        for i, r in enumerate(upcoming(), 1): print(i, datetime.fromtimestamp(r['at']).strftime('%d.%m %H:%M'), '—', r['text'])
