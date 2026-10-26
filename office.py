"""Отметиться в офисе (для чатов Claude и скриптов).
  python3 _office/office.py work animator "сцена «Пицца»" [--who "чат 1"]
  python3 _office/office.py wait animator "кадры-превью ждут OK"
  python3 _office/office.py idle animator
Столы: writer, voice, animator, farm, editor, boss. Через 40 мин без отметки сотрудник считается отдыхающим."""
import json, os, sys, time
AG = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'agents.json')
if len(sys.argv) < 3 or sys.argv[1] not in ('work', 'wait', 'idle'):
    print(__doc__); sys.exit(1)
status, rid = sys.argv[1], sys.argv[2]
task = sys.argv[3] if len(sys.argv) > 3 and not sys.argv[3].startswith('--') else ''
who = sys.argv[sys.argv.index('--who') + 1] if '--who' in sys.argv else ''
try: data = json.load(open(AG, encoding='utf-8'))
except Exception: data = {}
data[rid] = {'status': status, 'task': task, 'who': who, 'updated': time.time()}
json.dump(data, open(AG, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
print('ok:', rid, status, task)
