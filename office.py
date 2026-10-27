"""Отметиться в офисе (для чатов Claude и скриптов).
  python3 ~/projects/office/office.py work animator "сцена «Пицца»" --acc <email аккаунта Claude> --dev Mac
  python3 ~/projects/office/office.py wait animator "кадры-превью ждут OK" --acc … --dev …
  python3 ~/projects/office/office.py idle animator --acc … --dev …
Столы: writer, voice, voice2, animator, animator2, animator3, editor, editor2, editor3, reviewer, reviewer2, reviewer3 (farm и boss офис считает сам).
За одним столом может сидеть несколько чатов (разные аккаунты / устройства) — каждый отмечается своим --acc/--dev.
--acc: email аккаунта превращается в короткое имя по OFFICE_ACCOUNTS из ~/projects/office/.env («почта=Имя,почта=Имя»), иначе — часть до @.
С ПК/ноутбука: ssh mac 'python3 ~/projects/office/office.py …'.
Через 40 мин без отметки чат считается ушедшим."""
import json, os, sys, time
HERE = os.path.dirname(os.path.abspath(__file__)); AG = os.path.join(HERE, 'agents.json')
if len(sys.argv) < 3 or sys.argv[1] not in ('work', 'wait', 'idle'):
    print(__doc__); sys.exit(1)
opt = lambda k: sys.argv[sys.argv.index(k) + 1] if k in sys.argv else ''
status, rid = sys.argv[1], sys.argv[2]
task = sys.argv[3] if len(sys.argv) > 3 and not sys.argv[3].startswith('--') else ''
acc = opt('--acc').strip().lower(); dev = opt('--dev').strip()
names = {}
try:
    for line in open(os.path.join(HERE, '.env'), encoding='utf-8'):
        if line.startswith('OFFICE_ACCOUNTS='):
            for pair in line.strip().split('=', 1)[1].split(','):
                if '=' in pair: k, v = pair.split('=', 1); names[k.strip().lower()] = v.strip()
except OSError:
    pass
label = names.get(acc) or (acc.split('@')[0] if acc else '')
who = ' · '.join(x for x in (label, dev) if x) or opt('--who') or 'чат'
try: data = json.load(open(AG, encoding='utf-8'))
except Exception: data = {}
desk = data.get(rid)
if not isinstance(desk, dict) or 'status' in desk: desk = {}           # старый формат (один чат на стол)
if status == 'idle': desk.pop(who, None)
else: desk[who] = {'status': status, 'task': task, 'updated': time.time()}
data[rid] = desk
json.dump(data, open(AG, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
print('ok:', rid, status, task, '—', who)
