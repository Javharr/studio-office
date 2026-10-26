"""Canvas (WorldClassroom) → дедлайны для отдела «Учёба». Только чтение: ничего не сдаёт и не меняет.

  python3 integrations/canvas.py              ближайшие дедлайны (14 дней) + просроченное, по-русски
  python3 integrations/canvas.py --days 30    за 30 дней
  python3 integrations/canvas.py --json       то же в JSON (для офиса)

Настройки в ~/projects/office/.env:
  CANVAS_URL=https://worldclassroom.webster.edu   адрес Canvas
  CANVAS_TOKEN=…                                  Account → Settings → New Access Token (видно «сдано / не сдано»)
  или CANVAS_ICS=https://…                        Calendar → Calendar Feed (запасной: только даты, без статуса сдачи)
"""
import json, os, re, ssl, sys, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.dirname(HERE)
for line in open(os.path.join(ROOT, '.env'), encoding='utf-8') if os.path.exists(os.path.join(ROOT, '.env')) else []:
    if '=' in line and not line.startswith('#'):
        k, v = line.strip().split('=', 1); os.environ.setdefault(k, v)
try:
    import certifi; CTX = ssl.create_default_context(cafile=certifi.where())
except Exception:
    CTX = ssl.create_default_context(cafile='/etc/ssl/cert.pem') if os.path.exists('/etc/ssl/cert.pem') else ssl.create_default_context()

BASE = os.environ.get('CANVAS_URL', '').rstrip('/'); TOKEN = os.environ.get('CANVAS_TOKEN', ''); ICS = os.environ.get('CANVAS_ICS', '')
arg = lambda k, d: sys.argv[sys.argv.index(k) + 1] if k in sys.argv else d
DAYS = int(arg('--days', 14))


def get(path, params=None):
    """GET с постраничной загрузкой (Link: rel="next")."""
    url = path if path.startswith('http') else BASE + '/api/v1' + path + ('?' + urllib.parse.urlencode(params or {}, doseq=True) if params else '')
    out = []
    while url:
        rq = urllib.request.Request(url, headers={'Authorization': 'Bearer ' + TOKEN, 'Accept': 'application/json'})
        with urllib.request.urlopen(rq, timeout=30, context=CTX) as r:
            data = json.loads(r.read()); link = r.headers.get('Link', '')
        if not isinstance(data, list): return data
        out += data
        m = re.search(r'<([^>]+)>;\s*rel="next"', link); url = m.group(1) if m else None
    return out


def parse_dt(s):
    return datetime.fromisoformat(s.replace('Z', '+00:00')) if s else None


def from_api():
    now = datetime.now(timezone.utc); horizon = now + timedelta(days=DAYS); items = []
    courses = get('/courses', {'enrollment_state': 'active', 'per_page': 100})
    for c in courses:
        if not isinstance(c, dict) or 'id' not in c: continue
        for a in get(f"/courses/{c['id']}/assignments", {'include[]': 'submission', 'per_page': 100, 'order_by': 'due_at'}):
            due = parse_dt(a.get('due_at'))
            if not due: continue
            sub = a.get('submission') or {}
            online = not set(a.get('submission_types') or ['none']) <= {'none', 'on_paper', 'not_graded'}   # «none»: на занятии / за участие — онлайн не сдаётся
            submitted = bool(sub.get('submitted_at')) or sub.get('workflow_state') in ('submitted', 'graded')
            overdue = online and due < now and not submitted and not sub.get('excused')
            if (now <= due <= horizon) or overdue:
                items.append({'course': c.get('course_code') or c.get('name'), 'title': a.get('name'), 'due': due.isoformat(),
                              'submitted': submitted if online else None, 'online': online, 'overdue': overdue, 'points': a.get('points_possible'),
                              'url': a.get('html_url'), 'grade': sub.get('grade')})
    return sorted(items, key=lambda x: x['due'])


def from_ics():
    with urllib.request.urlopen(ICS, timeout=30, context=CTX) as r: text = r.read().decode('utf-8', 'replace')
    text = re.sub(r'\r?\n[ \t]', '', text)                             # склеить перенесённые строки
    now = datetime.now(timezone.utc); horizon = now + timedelta(days=DAYS); items = []
    for ev in text.split('BEGIN:VEVENT')[1:]:
        f = dict(re.findall(r'^([A-Z-]+)(?:;[^:]*)?:(.*)$', ev, re.M))
        d = f.get('DTSTART', '')
        try: due = datetime.strptime(d[:15], '%Y%m%dT%H%M%S').replace(tzinfo=timezone.utc) if 'T' in d else datetime.strptime(d[:8], '%Y%m%d').replace(tzinfo=timezone.utc)
        except ValueError: continue
        if now <= due <= horizon:
            title = f.get('SUMMARY', '').replace('\\,', ',')
            course = re.search(r'\[([^\]]+)\]\s*$', title)
            items.append({'course': course.group(1) if course else '', 'title': re.sub(r'\s*\[[^\]]+\]\s*$', '', title), 'due': due.isoformat(),
                          'submitted': None, 'overdue': False, 'points': None, 'url': f.get('URL')})
    return sorted(items, key=lambda x: x['due'])


def human(items):
    if not items: return f'На ближайшие {DAYS} дней дедлайнов нет.'
    out = []; local = datetime.now().astimezone().tzinfo
    for it in items:
        due = datetime.fromisoformat(it['due']).astimezone(local)
        st = ('ПРОСРОЧЕНО, не сдано' if it['overdue'] else 'сдано' if it['submitted'] else 'не сдано' if it['submitted'] is False
              else 'на занятии' if it.get('online') is False else '')
        out.append(f"{due:%d.%m %H:%M}  {it['course']}: {it['title']}" + (f"  — {st}" if st else ''))
    return '\n'.join(out)


if __name__ == '__main__':
    if not BASE and not ICS: sys.exit('Нет CANVAS_URL/CANVAS_TOKEN (или CANVAS_ICS) в ~/projects/office/.env')
    try:
        items = from_api() if TOKEN else from_ics()
    except urllib.error.HTTPError as e:
        sys.exit(f'Canvas ответил {e.code}: ' + ('токен неверный или истёк' if e.code == 401 else 'нет доступа (вуз мог запретить токены)' if e.code == 403 else e.reason))
    print(json.dumps(items, ensure_ascii=False, indent=1) if '--json' in sys.argv else human(items))
