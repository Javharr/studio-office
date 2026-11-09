#!/usr/bin/env python3
"""Снимок конвейера для ПМа: стадии роликов, что ждёт владельца, что готово к выпуску, выпуски по дням. Только чтение, без токенов."""
import collections, glob, os, subprocess, sys, time
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
import pipeline

rows = []
for d in sorted(glob.glob(os.path.join(pipeline.DRAFTS, '*'))):
    if not os.path.isdir(d): continue
    try: s = pipeline.state(d); st = pipeline.status(d)
    except Exception as e: print('ошибка', os.path.basename(d), e); continue
    rows.append((os.path.basename(d), pipeline.title_of(d), s, st))

short = lambda f: not pipeline.long_of(f)
def block(name, items):
    print(f'\n## {name}: {len(items)}')
    for x in items: print('-', x)

block('Ждут владельца', [f'{f} «{t}»: {s.get("next") or s["stage"]}' for f, t, s, st in rows if s.get('owner') == 'you' or s.get('needs_ok')])
block('В работе', [f'{f} «{t}»: {s["stage"]} → {s.get("owner") or "никто"}' for f, t, s, st in rows
                   if s['stage'] != 'готово' and s.get('owner') != 'you' and not s.get('needs_ok')])
def fresh(f):
    m = pipeline.final_mp4(os.path.join(pipeline.DRAFTS, f))
    return bool(m) and time.time() - os.path.getmtime(m) < 14 * 86400
block('Шортсы: финал за 14 дней, не отмечены выпущенными (сверить со Studio)', [f'{f} «{t}»' for f, t, s, st in rows if s['stage'] == 'готово' and short(f) and not st.get('published') and fresh(f)])
days = collections.Counter(time.strftime('%d.%m', time.localtime(st['published'])) for f, t, s, st in rows if st.get('published') and time.time() - st['published'] < 14 * 86400)
print('\n## Отметки «выпущен» по дням за 14 дней (могут быть неполными)'); print(', '.join(f'{k}: {v}' for k, v in sorted(days.items(), key=lambda x: x[0][3:] + x[0][:2])) or 'нет')
print('\n## Очередь рендера')
print('\n'.join(subprocess.run([sys.executable, os.path.join(HERE, 'renders.py'), 'list'], capture_output=True, text=True, timeout=20).stdout.splitlines()[:6]))
