"""Секретарь: напоминания и новости из Canvas в Telegram. Запускается передатчиком (pusher.py) двумя потоками: loop() и commands().
  python3 integrations/secretary.py --once     один проход проверки (без ожидания)
  python3 integrations/secretary.py --digest   прислать сводку сейчас

Что присылает:
  · утром в 8:00 — сводку: дедлайны на неделю, новые оценки, непрочитанные сообщения;
  · за ~сутки и за 3 часа до дедлайна, если задание ещё не сдано; просроченное — один раз;
  · новые объявления курсов, сообщения в Canvas Inbox, оценки и комментарии.
Ночью (23:00–8:00) пишет только срочное (меньше 3 часов до дедлайна); остальное ждёт утренней сводки.
Команды в боте: /today, /deadlines, /grades, /news."""
import html, json, os, sys, threading, time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)                                                 # worker.py, staff.py
import canvas, telegram, remind

STATE = os.path.join(ROOT, 'secretary_state.json'); CACHE = os.path.join(ROOT, 'canvas_cache.json')
CHECK_EVERY = 15 * 60
lock = threading.Lock()
e = lambda s: html.escape(str(s or ''))


def load():
    try: return json.load(open(STATE, encoding='utf-8'))
    except Exception: return {}


def save(st): json.dump(st, open(STATE, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)


def local(iso): return datetime.fromisoformat(iso.replace('Z', '+00:00')).astimezone()


def fetch():
    data = {'deadlines': canvas.from_api(), 'inbox': canvas.inbox(), 'news': canvas.news(), 'grades': canvas.grades()}
    try:                                                                 # кэш для сайта (Учёба на карте, «Сегодня»)
        json.dump({'at': time.time(), 'deadlines': data['deadlines'], 'unread': sum(1 for m in data['inbox'] if m['unread']),
                   'inbox': data['inbox'][:5], 'news': data['news'][:5], 'grades': data['grades'][:6]}, open(CACHE, 'w', encoding='utf-8'), ensure_ascii=False)
    except Exception: pass
    return data


def deadline_line(d):
    t = local(d['due']); left = (t - datetime.now().astimezone()).total_seconds() / 3600
    when = t.strftime('%d.%m %H:%M') if left > 24 or left < 0 else ('сегодня ' if t.date() == datetime.now().date() else 'завтра ') + t.strftime('%H:%M')
    st = '🔴 просрочено' if d['overdue'] else '✅ сдано' if d['submitted'] else '⏳ не сдано' if d['submitted'] is False else '🏫 на занятии'
    return f"<b>{e(when)}</b> · {e(d['course'].split(' FA ')[0])} — {e(d['title'])}  {st}"


def digest(data, title='☀️ Доброе утро! Сводка на сегодня'):
    week = [d for d in data['deadlines'] if d['overdue'] or (local(d['due']) - datetime.now().astimezone()).days < 7]
    parts = [f'<b>{title}</b>']
    parts.append('<b>Дедлайны на неделю</b>\n' + ('\n'.join(deadline_line(d) for d in week) if week else 'нет 🎉'))
    unread = [m for m in data['inbox'] if m['unread']]
    if unread: parts.append(f'<b>Непрочитанных сообщений в Canvas: {len(unread)}</b>\n' + '\n'.join(f"✉️ {e(m['from'])}: {e(m['subject'])}" for m in unread[:5]))
    fresh = [g for g in data['grades'] if g['at'] and (datetime.now(timezone.utc) - datetime.fromisoformat(g['at'].replace('Z', '+00:00'))).days < 2]
    if fresh: parts.append('<b>Новые оценки</b>\n' + '\n'.join(f"📝 {e(g['course'].split(' FA ')[0])}: {e(g['title'])} — {e(canvas.num(g['grade']))}" + (f" из {g['of']:g}" if g['of'] else '') for g in fresh))
    return '\n\n'.join(parts)


def check(send_digest=False):
    with lock:
        st = load(); first = not st; data = fetch(); now = datetime.now().astimezone(); quiet = now.hour >= 23 or now.hour < 8
        seen = st.setdefault('seen', []); sent = st.setdefault('sent', []); held = st.setdefault('held', [])
        out = []                                                            # (urgent, text)
        # deadlines
        for d in data['deadlines']:
            if d['submitted'] is not False and not d['overdue']: continue
            key = d['course'] + '|' + d['title'] + '|' + d['due']; left = (local(d['due']) - now).total_seconds() / 3600
            if d['overdue'] and key + '|over' not in sent:
                out.append((False, f"🔴 <b>Просрочено, не сдано</b>\n{e(d['course'])}: {e(d['title'])}\nСрок был {local(d['due']):%d.%m %H:%M}" + (f"\n<a href=\"{e(d['url'])}\">Открыть в Canvas</a>" if d.get('url') else ''))); sent.append(key + '|over')
            elif 0 < left <= 3 and key + '|3h' not in sent:
                out.append((True, f"🔥 <b>Осталось меньше 3 часов!</b>\n{e(d['course'])}: {e(d['title'])}\nДо {local(d['due']):%H:%M}, ещё не сдано." + (f"\n<a href=\"{e(d['url'])}\">Открыть в Canvas</a>" if d.get('url') else ''))); sent += [key + '|3h', key + '|1d']
            elif 3 < left <= 26 and key + '|1d' not in sent:
                out.append((False, f"⏰ <b>Скоро дедлайн</b>\n{e(d['course'])}: {e(d['title'])}\nДо {local(d['due']):%d.%m %H:%M} (через {round(left)} ч), ещё не сдано." + (f"\n<a href=\"{e(d['url'])}\">Открыть в Canvas</a>" if d.get('url') else ''))); sent.append(key + '|1d')
        # news, inbox, grades — only what appeared after the first run
        for n in data['news']:
            k = 'news|' + (n['url'] or n['title'] or '') + (n['at'] or '')
            if k not in seen:
                seen.append(k)
                if not first: out.append((False, f"📢 <b>{e(n['course'].split(' FA ')[0])}</b>: {e(n['title'])}\n{e(n['text'][:500])}" + (f"\n<a href=\"{e(n['url'])}\">Открыть</a>" if n.get('url') else '')))
        for m in data['inbox']:
            k = 'inbox|' + (m['subject'] or '') + (m['at'] or '')
            if k not in seen:
                seen.append(k)
                if not first and m['unread']: out.append((False, f"✉️ <b>Сообщение в Canvas</b> от {e(m['from'])}\n<b>{e(m['subject'])}</b>" + (f" · {e(m['course'])}" if m['course'] else '') + f"\n{e(m['preview'])}"))
        for g in data['grades']:
            k = 'grade|' + (g['title'] or '') + (g['at'] or '') + str(len(g['comments']))
            if k not in seen:
                seen.append(k)
                if not first: out.append((False, f"📝 <b>Оценка</b> · {e(g['course'].split(' FA ')[0])}\n{e(g['title'])} — <b>{e(canvas.num(g['grade']))}</b>" + (f" из {g['of']:g}" if g['of'] else '') + (f"\n💬 {e(g['comments'][-1])}" if g['comments'] else '')))
        # send (quiet hours: only urgent; the rest goes into the morning digest)
        for urgent, text in out:
            if quiet and not urgent: held.append(text)
            else: telegram.send(text)
        today = now.strftime('%Y-%m-%d')
        if send_digest or (now.hour >= 8 and st.get('digest') != today and not first):
            telegram.send(digest(data)); st['digest'] = today
            for text in held[:10]: telegram.send(text)
            held.clear()
        if first: st['digest'] = today if now.hour >= 8 else ''
        st['seen'] = seen[-500:]; st['sent'] = sent[-500:]; st['checked'] = now.isoformat()
        save(st)
        return data


def loop():
    while True:
        try: check()
        except Exception as ex: print(time.strftime('%H:%M:%S'), 'secretary:', ex, flush=True)
        time.sleep(CHECK_EVERY)


def reminders_loop():
    while True:
        try:
            for r in remind.due():
                telegram.send(f"⏰ <b>Напоминание</b>\n{e(r['text'])}")
                try:
                    import worker; worker.event(f"Секретарь напомнил: {r['text'][:60]}", 'remind', desk='secretary')
                except Exception: pass
        except Exception as ex: print(time.strftime('%H:%M:%S'), 'reminders:', ex, flush=True)
        time.sleep(30)


CLOUD_POST = None                                                        # pusher передаёт сюда отправку в чат сайта


def ask_secretary(text):
    """обычная фраза в Telegram → Секретарь (Claude Code на Маке); ответ — в Telegram и в чат сайта."""
    import worker
    mid = 'tg%d' % (time.time() * 1000)
    def post(d):
        if CLOUD_POST:
            try: CLOUD_POST(d)
            except Exception: pass
        if d.get('role') == 'bot' and d.get('text') and not (d.get('final') and d['text'] == '✅ Готово.'): telegram.send(e(d['text']))
    if CLOUD_POST:
        try: CLOUD_POST({'desk': 'secretary', 'role': 'user', 'text': text + '  (из Telegram)'})
        except Exception: pass
    telegram.call('sendChatAction', chat_id=telegram.CHAT, action='typing')
    worker.run_job({'id': mid, 'desk': 'secretary', 'text': text}, post)


def handle(text):
    t = text.strip().lower()
    if t in ('/start', '/help'): telegram.send('Я Секретарь твоего офиса 🏢\n/today — сводка\n/deadlines — дедлайны на 2 недели\n/grades — оценки\n/news — объявления и сообщения\n\nИли пиши словами: «напомни завтра в 9 позвонить в деканат», «что у меня на неделе?»'); return
    if t in ('/today', 'сегодня', 'сводка'): telegram.send(digest(fetch(), '📋 Сводка')); return
    if t in ('/deadlines', 'дедлайны'):
        d = canvas.from_api(); telegram.send('<b>Дедлайны на 2 недели</b>\n' + ('\n'.join(deadline_line(x) for x in d) or 'нет 🎉')); return
    if t in ('/grades', 'оценки'):
        g = canvas.grades(); telegram.send('<b>Оценки за 2 недели</b>\n' + ('\n'.join(f"📝 {e(x['course'].split(' FA ')[0])}: {e(x['title'])} — {e(canvas.num(x['grade']))}" + (f" из {x['of']:g}" if x['of'] else '') for x in g if x['grade'] is not None) or 'нет')); return
    if t in ('/news', 'новости'):
        n = canvas.news(); m = canvas.inbox()[:5]
        telegram.send('<b>Объявления за 2 недели</b>\n' + ('\n'.join(f"📢 {local(x['at']):%d.%m} {e(x['course'].split(' FA ')[0])}: {e(x['title'])}" for x in n) or 'нет') +
                      '\n\n<b>Последние сообщения</b>\n' + '\n'.join(f"{'● ' if x['unread'] else ''}{local(x['at']):%d.%m} {e(x['from'])}: {e(x['subject'])}" for x in m)); return
    if t.startswith('/'): telegram.send('Не знаю такой команды. Есть /today, /deadlines, /grades, /news — или просто напиши словами.'); return
    threading.Thread(target=ask_secretary, args=(text,), daemon=True).start()


def commands(cloud_post=None):
    global CLOUD_POST; CLOUD_POST = cloud_post
    threading.Thread(target=reminders_loop, daemon=True).start()
    telegram.listen(handle)


if __name__ == '__main__':
    if '--digest' in sys.argv: check(send_digest=True)
    elif '--once' in sys.argv: check()
    else: threading.Thread(target=commands, daemon=True).start(); loop()
