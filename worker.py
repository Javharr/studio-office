"""Чат с сайта → Claude Code на Маке. Запускается передатчиком (pusher.py) в отдельном потоке.
Каждые 4 с забирает с облака новые сообщения (/api/inbox), по очереди запускает `claude -p` в папке проекта
(у каждого стола своя сессия — контекст сохраняется), ход работы и ответ шлёт обратно (/api/reply).
Нужно: Claude Code на Маке вошёл в аккаунт (`claude` → /login). Лимиты тратятся с этого аккаунта."""
import json, os, shutil, subprocess, threading, time

HERE = os.path.dirname(os.path.abspath(__file__)); V = os.path.dirname(HERE)
SESS = os.path.join(HERE, 'sessions.json'); AG = os.path.join(HERE, 'agents.json')
NAMES = {'writer': 'Сценарист', 'voice': 'Озвучка', 'animator': 'Аниматор', 'editor': 'Монтажёр'}
WHO = 'Сайт · Mac'
TIMEOUT = 45 * 60
# необратимое и «наружу» — только владелец в обычном чате
DENY = ['Bash(git push:*)', 'Bash(git reset --hard:*)', 'Bash(rm -rf:*)', 'Bash(rm -fr:*)', 'Bash(curl -X POST:*)', 'Bash(railway:*)', 'Bash(gh:*)',
        'Bash(sudo:*)', 'Bash(launchctl:*)', 'Bash(vrender stop:*)', 'WebFetch', 'mcp__claude-in-chrome__*', 'mcp__computer-use__*']


def system_prompt(desk):
    return f"""Ты — сотрудник «{NAMES[desk]}» в офисе студии Blocky Life. Владелец пишет тебе с сайта студии (часто с телефона).
Работай по CLAUDE.md и _docs этого проекта, как обычный чат. Отвечай по-русски, коротко: что сделал, что дальше, что нужно от владельца.
Владелец не видит твой экран и файлы: превью сохраняй как drafts/<ролик>/preview_sheet.png — сайт сам покажет его в блоке «Ждёт тебя».
Долгое (рендер, Whisper по многим файлам) запускай в фоне (vrender / nohup) и сразу отвечай, не жди окончания.
Нельзя: git push, удаление без возврата, отправка чего-либо во внешние сервисы, публикации, остановка чужих рендеров —
если это нужно, напиши владельцу, чтобы он сделал это в обычном чате. В офисе отмечаться не нужно — это делает сайт."""


def _load(p, d):
    try: return json.load(open(p, encoding='utf-8'))
    except Exception: return d


def mark(desk, status, task=''):
    data = _load(AG, {}); dk = data.get(desk)
    if not isinstance(dk, dict) or 'status' in dk: dk = {}
    if status == 'idle': dk.pop(WHO, None)
    else: dk[WHO] = {'status': status, 'task': task, 'updated': time.time()}
    data[desk] = dk; json.dump(data, open(AG, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)


def short_tool(b):
    n = b.get('name', ''); i = b.get('input') or {}
    arg = i.get('command') or i.get('file_path') or i.get('pattern') or i.get('description') or ''
    return ('🔧 ' + n + (': ' + str(arg).replace('\n', ' ')[:90] if arg else ''))


def run_job(msg, post):
    desk = msg['desk']; sess = _load(SESS, {}); sid = sess.get(desk)
    exe = shutil.which('claude') or os.path.expanduser('~/.local/bin/claude')
    cmd = [exe, '-p', msg['text'], '--output-format', 'stream-json', '--verbose', '--permission-mode', 'auto',
           '--append-system-prompt', system_prompt(desk), '--disallowedTools', *DENY]
    if sid: cmd += ['--resume', sid]
    mark(desk, 'work', msg['text'][:60])
    final, last_tool_post = None, 0
    try:
        pr = subprocess.Popen(cmd, cwd=V, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        killer = threading.Timer(TIMEOUT, pr.kill); killer.start()
        for line in pr.stdout:
            try: ev = json.loads(line)
            except Exception: continue
            if ev.get('session_id'): sess[desk] = ev['session_id']
            if ev.get('type') == 'assistant':
                for b in (ev.get('message') or {}).get('content') or []:
                    if b.get('type') == 'text' and b.get('text', '').strip():
                        post({'id': msg['id'], 'desk': desk, 'role': 'bot', 'text': b['text'].strip()})
                    elif b.get('type') == 'tool_use' and time.time() - last_tool_post > 8:   # ход работы, не чаще раза в 8 с
                        post({'id': msg['id'], 'desk': desk, 'role': 'tool', 'text': short_tool(b)}); last_tool_post = time.time()
            elif ev.get('type') == 'result':
                final = ev
        pr.wait(); killer.cancel()
    except Exception as e:
        final = {'is_error': True, 'result': 'не запустился Claude Code: %s' % e}
    json.dump(sess, open(SESS, 'w', encoding='utf-8'), indent=1)
    err = None
    if final is None: err = 'работа прервана (таймаут %d мин или сбой)' % (TIMEOUT // 60)
    elif final.get('is_error'):
        r = str(final.get('result') or final.get('subtype') or 'ошибка')
        err = 'Claude Code на Маке не вошёл в аккаунт — набери в Терминале: claude, затем /login' if 'login' in r.lower() else r
    post({'id': msg['id'], 'desk': desk, 'role': 'bot', 'text': ('⚠️ ' + err) if err else '', 'final': True})
    mark(desk, 'idle')


def loop(get, post):
    while True:
        try:
            for m in get('/api/inbox') or []:
                run_job(m, post)
        except Exception as e:
            print(time.strftime('%H:%M:%S'), 'worker:', e, flush=True)
        time.sleep(4)
