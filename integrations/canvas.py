"""Canvas (WorldClassroom) → дедлайны для отдела «Учёба». Только чтение: ничего не сдаёт и не меняет.

  python3 integrations/canvas.py              ближайшие дедлайны (14 дней) + просроченное, по-русски
  python3 integrations/canvas.py --days 30    за 30 дней
  python3 integrations/canvas.py --json       то же в JSON (для офиса)
  python3 integrations/canvas.py --inbox      сообщения от преподавателей (Canvas Inbox)
  python3 integrations/canvas.py --news       объявления курсов за 14 дней
  python3 integrations/canvas.py --grades     новые оценки и комментарии за 14 дней
  python3 integrations/canvas.py --all        всё сразу (сводка для Секретаря); с --json — для офиса
Чтение ничего не меняет в Canvas: список сообщений не помечает их прочитанными.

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


def strip_html(t):
    t = re.sub(r'<br\s*/?>|</p>', '\n', t or ''); t = re.sub(r'<[^>]+>', '', t)
    return re.sub(r'\n{3,}', '\n\n', t.replace('&nbsp;', ' ').replace('&amp;', '&')).strip()


def courses_map():
    return {c['id']: (c.get('course_code') or c.get('name')) for c in get('/courses', {'enrollment_state': 'active', 'per_page': 100}) if isinstance(c, dict) and 'id' in c}


def inbox(limit=15):
    # Canvas Inbox: только список бесед — так сообщения не помечаются прочитанными
    out = []
    for c in get('/conversations', {'per_page': limit, 'scope': 'inbox'})[:limit]:
        out.append({'unread': c.get('workflow_state') == 'unread', 'subject': c.get('subject') or '(без темы)',
                    'from': ', '.join(p.get('name', '') for p in c.get('participants', [])[:2]),
                    'course': c.get('context_name'), 'at': c.get('last_message_at'), 'preview': (c.get('last_message') or '')[:300]})
    return out


def news(days=14):
    cm = courses_map(); start = (datetime.now(timezone.utc) - timedelta(days=days)).strftime('%Y-%m-%d')
    if not cm: return []
    out = []
    for a in get('/announcements', {'context_codes[]': [f'course_{i}' for i in cm], 'start_date': start, 'per_page': 50}):
        cid = int(str(a.get('context_code', 'course_0')).split('_')[-1])
        out.append({'course': cm.get(cid, ''), 'title': a.get('title'), 'at': a.get('posted_at'), 'author': (a.get('author') or {}).get('display_name'),
                    'text': strip_html(a.get('message'))[:600], 'url': a.get('html_url')})
    return sorted(out, key=lambda x: x['at'] or '', reverse=True)


def grades(days=14):
    since = datetime.now(timezone.utc) - timedelta(days=days); out = []
    for cid, code in courses_map().items():
        for sub in get(f'/courses/{cid}/students/submissions', {'student_ids[]': 'self', 'include[]': ['assignment', 'submission_comments'], 'per_page': 100}):
            g = parse_dt(sub.get('graded_at'))
            comments = [c for c in sub.get('submission_comments') or [] if parse_dt(c.get('created_at')) and parse_dt(c.get('created_at')) >= since]
            if (g and g >= since and sub.get('grade') is not None) or comments:
                a = sub.get('assignment') or {}
                out.append({'course': code, 'title': a.get('name'), 'grade': sub.get('grade'), 'of': a.get('points_possible'), 'at': sub.get('graded_at'),
                            'comments': [strip_html(c.get('comment'))[:300] for c in comments]})
    return sorted(out, key=lambda x: x['at'] or '', reverse=True)


def num(v):
    try: return f'{float(v):.2f}'.rstrip('0').rstrip('.')
    except (TypeError, ValueError): return str(v)


def when(iso):
    return datetime.fromisoformat(iso.replace('Z', '+00:00')).astimezone().strftime('%d.%m %H:%M') if iso else ''


def digest(res):
    parts = []
    if 'deadlines' in res: parts.append('ДЕДЛАЙНЫ\n' + human(res['deadlines']))
    if 'inbox' in res: parts.append('СООБЩЕНИЯ (Canvas Inbox)\n' + ('\n'.join(
        f"{'● ' if m['unread'] else '  '}{when(m['at'])}  {m['from']} — {m['subject']}" + (f"  [{m['course']}]" if m['course'] else '') for m in res['inbox']) or 'нет'))
    if 'news' in res: parts.append('ОБЪЯВЛЕНИЯ (14 дней)\n' + ('\n'.join(f"{when(n['at'])}  {n['course']}: {n['title']}" for n in res['news']) or 'нет'))
    if 'grades' in res: parts.append('ОЦЕНКИ И КОММЕНТАРИИ (14 дней)\n' + ('\n'.join(
        f"{when(g['at'])}  {g['course']}: {g['title']}" + (f" — {num(g['grade'])}" + (f" из {g['of']:g}" if g['of'] else '') if g['grade'] is not None else '') + (f"  «{g['comments'][0][:80]}»" if g['comments'] else '')
        for g in res['grades']) or 'нет'))
    return '\n\n'.join(parts)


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
        if any(k in sys.argv for k in ('--inbox', '--news', '--grades', '--all')):
            if not TOKEN: sys.exit('Для сообщений, объявлений и оценок нужен CANVAS_TOKEN (в ссылке-календаре их нет)')
            res, every = {}, '--all' in sys.argv
            if every: res['deadlines'] = from_api()
            if every or '--inbox' in sys.argv: res['inbox'] = inbox()
            if every or '--news' in sys.argv: res['news'] = news()
            if every or '--grades' in sys.argv: res['grades'] = grades()
            print(json.dumps(res, ensure_ascii=False, indent=1) if '--json' in sys.argv else digest(res)); sys.exit(0)
        items = from_api() if TOKEN else from_ics()
    except urllib.error.HTTPError as e:
        sys.exit(f'Canvas ответил {e.code}: ' + ('токен неверный или истёк' if e.code == 401 else 'нет доступа (вуз мог запретить токены)' if e.code == 403 else e.reason))
    print(json.dumps(items, ensure_ascii=False, indent=1) if '--json' in sys.argv else human(items))
