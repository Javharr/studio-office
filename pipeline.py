"""Конвейер ролика: этап считается по ГОТОВЫМ ФАЙЛАМ (а не по тому, что написал сотрудник), отсюда — кто ходит следующим.
  сценарий.md → твой OK → голоса (golosa.wav) → сцена и кадры-превью (preview_sheet.png) → твой OK →
  черновое видео (draft.mp4) → твой OK → финальный рендер и сборка → final/*.mp4
drafts/<ролик>/office.json: desk — кому ролик отдан, script_ok / approved / draft_ok — сценарий / кадры / черновик одобрены,
asked — о чём уже спросили, shown_preview / shown_draft — какую версию кадров / черновика уже показали (чтобы не повторять).
Кадры-превью сначала проверяет Ревьюер (review.md: «ВЕРДИКТ: ОК / ПРАВКИ»): review_req — какую версию листа (mtime) ему отдали,
fix_sheet — эта версия ушла Аниматору на исправление (fix_by: owner — по твоему «Поправить», иначе Ревьюер), fix_draft — то же для черновика,
reviewed — проверена (или кругов уже 3) → показываем владельцу.
Если владелец одобрил словами в чате, сотрудник отмечает сам:
  python3 ~/projects/office/pipeline.py ok|frames-ok|draft-ok <папка ролика>   (сценарий | кадры-превью | черновик)
vrender start … --render из задачи офиса сначала спрашивает `pipeline.py can-render <ролик> <аргументы>`: без записанного «Ок» не рендерит."""
import glob, json, os, re, sys, time

from staff import TEAMS, VIDEOS as V

BIG = 10 ** 9   # между машинами не возим файлы крупнее 1 ГБ: 01.12.2026 три «бесконечных» wav по 20–34 ГБ в папке голосов №527 забили диски Мака и ПК


def shrun(cmd, timeout=None, **kw):
    """subprocess.run(shell=True) с настоящим пределом по времени. Обычный run по таймауту гасит только оболочку, а ssh и tar из конвейера
    остаются жить и пишут дальше (01.12.2026: 10 таких копирований на Маке и 16 на ноутбуке съели весь диск). Здесь гасим всё дерево."""
    import signal, subprocess
    win = os.name == 'nt'; kw.pop('shell', None)
    if kw.pop('capture_output', False): kw.setdefault('stdout', subprocess.PIPE); kw.setdefault('stderr', subprocess.PIPE)
    p = subprocess.Popen(cmd, shell=True, **({} if win else {'start_new_session': True}), **kw)
    try: o, e = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if win: subprocess.run(['taskkill', '/F', '/T', '/PID', str(p.pid)], capture_output=True)
        else:
            try: os.killpg(p.pid, signal.SIGKILL)
            except Exception: pass
        p.kill(); p.communicate(); raise
    return subprocess.CompletedProcess(cmd, p.returncode, o, e)
B = os.path.join(V, 'stickmen', '_build'); DRAFTS = os.path.join(V, 'stickmen', 'drafts'); FINAL = os.path.join(V, 'stickmen', 'final'); FINAL_LONGS = os.path.join(V, 'stickmen', 'final_longs')   # финалы эпизодов лонгов — отдельно от шортов (владелец 2026-11-09)
LONGS = os.path.join(V, 'stickmen', 'longs')                          # лонги: план и склейка; эпизоды — обычные ролики drafts/LNN_K_… (longs.py)
LONG_RE = re.compile(r'^(L\d+)_(\d+)_')


def long_of(f):
    """эпизод лонга: 'L01_2_Peremena' → 'L01'; шорт → ''."""
    m = LONG_RE.match(os.path.basename(str(f or '')).rstrip('/')); return m.group(1) if m else ''


def status(d):
    try: return json.load(open(os.path.join(d, 'office.json'), encoding='utf-8'))
    except Exception: return {}


def save_status(d, **kw):
    st = status(d); st.update(kw)
    crew = st.setdefault('crew', {})                                    # кто над роликом работал: роль → стол (для карточки на сайте)
    for k in ('desk', 'review_desk'):
        v = kw.get(k) or ''
        role = 'writer' if v in ('writer', 'lap_writer', 'labwriter') else next((r for r, ids in TEAMS.items() if v in ids), None) if v else None
        if role: crew[role] = v
    json.dump(st, open(os.path.join(d, 'office.json'), 'w', encoding='utf-8'), ensure_ascii=False, indent=1)


def voice_dir(key, after=0):
    """_build/voice_* с репликами этого ролика (по общим словам в названии; записаны после сценария — не спутать с прошлыми роликами)."""
    common = {'babushka', 'mama', 'papa', 'sdelal', 'gosti'}            # слишком общие слова в названиях
    words = {w for w in key.lower().split('_') if len(w) >= 5 and w not in common}; best = None
    for vd in glob.glob(os.path.join(B, 'voice_*')):
        if os.path.getmtime(vd) < after: continue
        n = len(words & {w for w in os.path.basename(vd)[6:].lower().split('_') if len(w) >= 5})
        if n and (not best or n > best[0]): best = (n, vd)
    return best[1] if best else None


def title_of(d):
    key = re.sub(r'^\d+_', '', os.path.basename(d))
    try:
        m = re.search(r'«([^»]+)»', open(os.path.join(d, 'сценарий.md'), encoding='utf-8').readline())
        if m: return m.group(1)
    except Exception: pass
    try: return re.search(r'«([^»]+)»', open(os.path.join(d, 'идея.md'), encoding='utf-8').readline()).group(1)   # сценария ещё нет (один Аниматор)
    except Exception: pass
    return key.replace('_', ' ')


def final_dir(d):
    key = re.sub(r'^\d+_', '', os.path.basename(d))
    for root in ((FINAL_LONGS, FINAL) if long_of(d) else (FINAL,)):     # FINAL у эпизода — на случай, если кто-то собрал по старому пути
        for f in glob.glob(os.path.join(root, '*')):
            if os.path.isdir(f) and re.sub(r'^\d+_', '', os.path.basename(f)) == key: return f
    return None


def described(fin):
    """Монтажёр закончил: в final/README.md есть строка про этот ролик (папка ролика в таблице)."""
    try: text = open(os.path.join(FINAL, 'README.md'), encoding='utf-8').read()
    except OSError: return False
    return bool(re.search(r'(^|[\s|/\\])' + re.escape(os.path.basename(fin)) + r'([\s|/\\]|$)', text, re.M))   # «\» — строки с ноутбука (Windows)


def final_mp4(d):
    fin = final_dir(d); v = glob.glob(os.path.join(fin, '*.mp4')) if fin else []
    return max(v, key=os.path.getmtime) if v else None


SOLO = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'solo_on')   # «один Аниматор — весь ролик» (владелец 2026-12-22): есть файл — новые шорты идут так


def is_solo(d): return os.path.exists(os.path.join(d, '.solo'))


def solo_fit(f):
    """подходит ли ролик: шорт Blocky Life без готовых голосов (лонги и Blocky Lab — прежним конвейером)."""
    f = os.path.basename(f or ''); d = os.path.join(DRAFTS, f)
    return bool(f) and os.path.exists(SOLO) and os.path.isdir(d) and bool(re.match(r'\d', f)) and not glob.glob(os.path.join(d, 'golosa*.wav')) and status(d).get('desk') not in TEAMS['voice']


def state(d):
    """этап ролика: stage, stage_i (0–5), owner — кто ходит сейчас (desk / 'you' / ''), next — что ему сделать."""
    st = status(d); fin = final_dir(d); key = re.sub(r'^\d+_', '', os.path.basename(d))
    golosa = glob.glob(os.path.join(d, 'golosa*.wav')); sheet = os.path.exists(os.path.join(d, 'preview_sheet.png'))
    out = {'taken': bool(st.get('desk')), 'approved': bool(st.get('approved'))}
    mp4 = final_mp4(d)
    rl = st.get('rolled') or 0; desc = bool(fin) and described(fin)     # rolled — владелец откатил финал (worker.rollback_final): прежняя строка в final/README не значит «готово»,
    if rl and desc:                                                     # пока новый финал не прошёл монтаж (finalize.json новее отката)
        fj = os.path.join(fin, 'finalize.json'); desc = os.path.exists(fj) and os.path.getmtime(fj) > rl
    if mp4 and (desc or time.time() - os.path.getmtime(mp4) > 86400
                or (long_of(d) and os.path.exists(os.path.join(fin, 'finalize.json')))):   # эпизод лонга — в final/README не пишем, готов после проверки    # старые ролики (до офиса) — готовы и без строки
        out.update(stage='готово', stage_i=5, owner='', next='')
    elif not mp4 and not long_of(d) and not rl and (st.get('published') or described(os.path.basename(d))):   # финал удалён с диска, а ролик выпущен / описан в README — он готов, а не «в рендере» (2026-11-22: на ноутбуке удалили выпущенные видео)
        out.update(stage='готово', stage_i=5, owner='', next='')
    elif mp4:                                                           # финал собран — Монтажёр: Whisper, коллаж, описание, строка в README
        who = st.get('desk') if st.get('desk') in TEAMS['editor'] else TEAMS['editor'][0]
        out.update(stage='монтаж: проверка и описание', stage_i=4, owner=who, next='Whisper, коллаж, описание и строка в final/README.md')
    elif st.get('approved') and os.path.exists(os.path.join(d, 'draft.mp4')) and not st.get('draft_ok'):
        if st.get('fix_draft') == int(os.path.getmtime(os.path.join(d, 'draft.mp4'))):   # ты попросил поправить — ждём новый черновик
            who = st.get('desk') if st.get('desk') in TEAMS['animator'] else TEAMS['animator'][0]
            out.update(stage='черновик на исправлении', stage_i=4, owner=who, next='Исправить черновик по твоим замечаниям', review='draft')
            sh = os.path.join(d, 'preview_sheet.png')
            if os.path.exists(sh) and st.get('draft_auto') == int(os.path.getmtime(sh)) and st.get('part_draft') == st.get('draft_auto'):
                out.update(next='Офис пересчитывает исправленную часть черновика')   # владелец ответил «Да» на «пересчитать часть с правками?»
            elif os.path.exists(sh) and st.get('draft_auto') == int(os.path.getmtime(sh)):   # правки сделаны, кадры исправленных мест показаны владельцу
                out.update(stage='правки черновика ждут OK', owner='you', next='Посмотреть кадры исправленных мест', needs_ok=True, fixed_sheet=True)
        else:
            dm = int(os.path.getmtime(os.path.join(d, 'draft.mp4')))
            if st.get('dreview_done') != dm and st.get('shown_draft') != dm:   # черновик сначала смотрит Ревьюер (лонги — с 2026-11-08, шорты — с 2026-11-11); уже показанный владельцу — не забирать
                out.update(stage='черновик на проверке', stage_i=4, owner=st.get('dreview_desk') or TEAMS['reviewer'][0], next='Посмотреть черновое видео до владельца', review='draft', dcheck=True)
            else:
                out.update(stage='черновик ждёт OK', stage_i=4, owner='you', next='Посмотреть черновое видео', needs_ok=True, review='draft')
    elif st.get('approved'):
        who = st.get('desk') if st.get('desk') in TEAMS['animator'] + TEAMS['editor'] else TEAMS['animator'][0]
        out.update(stage='рендер и сборка', stage_i=4, owner=who, next='Рендер и сборка')
    elif sheet:                                                         # кадры-превью: сначала Ревьюер, ошибки — Аниматору, потом владелец
        mt = int(os.path.getmtime(os.path.join(d, 'preview_sheet.png'))); anim = st.get('desk') if st.get('desk') in TEAMS['animator'] else TEAMS['animator'][0]
        if st.get('fix_sheet') == mt:                                   # ушли на исправление (Ревьюер или ты) — ждём новый лист
            out.update(stage='кадры на исправлении', stage_i=3, owner=anim, review='preview',
                       next='Исправить кадры по твоим замечаниям' if st.get('fix_by') == 'owner' else 'Исправить ошибки Ревьюера (review.md)')
            rq = os.path.join(d, 'checks', 'request.json')             # уже исправил и отдал офису проверки с новыми кадрами — кнопки «Исправить» нет, ждём итога
            if os.path.exists(rq) and os.path.getmtime(rq) > mt:
                try: dn = json.load(open(os.path.join(d, 'checks', 'done.json'), encoding='utf-8'))
                except (OSError, ValueError): dn = {}
                if dn.get('t_req') != os.path.getmtime(rq): out.update(stage='проверка', owner='', next='', checking=os.path.getmtime(rq))
        elif mt in (st.get('reviewed'), st.get('shown_preview')):
            out.update(stage='кадры ждут OK', stage_i=3, owner='you', next='Посмотреть кадры-превью', needs_ok=True, review='preview')
        else:
            out.update(stage='кадры на проверке', stage_i=3, owner=st.get('review_desk') if st.get('review_desk') in TEAMS.get('reviewer', ()) else TEAMS['reviewer'][0], next='Проверить кадры-превью', review='preview')
    elif is_solo(d) and not golosa:                                     # один Аниматор ведёт весь ролик: сценарий и голоса делает сам (worker.solo_tick)
        who = st.get('desk') if st.get('desk') in TEAMS['animator'] else ''
        out.update(stage='сценарий и голоса' if who else 'ждёт свободного Аниматора', stage_i=2, owner=who, next='Сценарий и голоса (ведёт весь ролик сам)' if who else '')
    elif golosa:
        who = st.get('desk') if st.get('desk') in TEAMS['animator'] else TEAMS['animator'][0]     # кто из аниматоров (свободного выбирает worker)
        out.update(stage='сцена', stage_i=3, owner=who, next='Делать сцену и кадры-превью')
        rq = os.path.join(d, 'checks', 'request.json')                 # заявка на проверки и превью — их гоняет офис (checkrun.py), Аниматор ждёт итога
        if os.path.exists(rq):
            try: dn = json.load(open(os.path.join(d, 'checks', 'done.json'), encoding='utf-8'))
            except (OSError, ValueError): dn = {}
            if dn.get('t_req') != os.path.getmtime(rq):
                out.update(stage='проверка', owner='', next='', checking=os.path.getmtime(rq))
    else:
        sc = os.path.join(d, 'сценарий.md'); after = os.path.getmtime(sc) - 3600 if os.path.exists(sc) else 0
        vd = voice_dir(key, after) if st.get('desk') or st.get('script_ok') else None   # реплики ищем только у роликов, отданных в работу
        lines = len(glob.glob(os.path.join(vd, 'line*.wav'))) if vd else 0
        if st.get('desk') in TEAMS['voice'] or st.get('script_ok') or lines:
            who = st.get('desk') if st.get('desk') in TEAMS['voice'] else TEAMS['voice'][0]
            out.update(stage='озвучка', stage_i=2, owner=who, next='Собрать golosa.wav' if lines else 'Сделать голоса')
            if lines: out.update(voice_dir=os.path.basename(vd), voice_lines=lines)
        elif os.path.exists(os.path.join(d, 'сценарий.md')):
            out.update(stage='сценарий — ждёт решения', stage_i=1, owner='', next='')   # написан, ты ещё не взял в работу
        else:
            out.update(stage='идея', stage_i=0, owner='', next='')
    out['needs_ok'] = out.get('needs_ok', False)
    return out


def can_render(d, args):
    """можно ли рендерить видео ролика: кадры-превью одобрены; финал (не черновик --res < 100) — ещё и черновик. Нельзя — текст почему."""
    ps = state(d); f = os.path.basename(d); t = title_of(d)
    m = re.search(r'--res\s+(\d+)', ' '.join(args)); draft = bool(m and int(m.group(1)) < 100)
    if ps.get('review') != 'preview' and (ps.get('review') != 'draft' or draft): return None   # черновик (в т. ч. после правок) — можно
    what, cmd, under = (('кадры-превью «%s» ещё не одобрены' % t, 'frames-ok', 'кадрами') if ps['review'] == 'preview'
                        else ('черновое видео «%s» ещё не одобрено' % t, 'draft-ok', 'черновиком'))
    return (f'⛔ Рендер не запущен: {what} владельцем.\n'
            f'Если он уже сказал «ок» / «рендер» словами — отметь: python3 ~/projects/office/pipeline.py {cmd} {f} и запусти снова.\n'
            f'Иначе дождись его «Ок» под {under} в чате.')


def films_in_work():
    """ролики, отданные в работу (есть office.json) и ещё не готовые."""
    out = []
    for d in sorted(glob.glob(os.path.join(DRAFTS, '*'))):
        if os.path.isdir(d) and not os.path.basename(d).startswith('_') and os.path.exists(os.path.join(d, 'office.json')):
            s = state(d)
            if s['stage_i'] < 5: out.append((d, s))
    return out


if __name__ == '__main__':
    OKS = {'ok': ('script_ok', 'сценарий — офис спросит Озвучку'), 'frames-ok': ('approved', 'кадры-превью — дальше черновое видео'),
           'draft-ok': ('draft_ok', 'черновик — дальше финальный рендер')}
    if len(sys.argv) == 3 and sys.argv[1] in OKS:                       # владелец одобрил словами в чате
        d = os.path.join(DRAFTS, os.path.basename(sys.argv[2].rstrip('/')))
        if not os.path.exists(os.path.join(d, 'сценарий.md')): sys.exit('нет такого ролика: ' + d)
        key, what = OKS[sys.argv[1]]; save_status(d, **{key: True, 'since': time.time()}); print('отмечено: «%s» одобрен %s' % (title_of(d), what))
    elif len(sys.argv) >= 3 and sys.argv[1] == 'can-render':           # vrender start … --render (из задачи офиса)
        d = os.path.join(DRAFTS, os.path.basename(sys.argv[2].rstrip('/')))
        why = can_render(d, sys.argv[3:]) if os.path.exists(os.path.join(d, 'office.json')) else None
        if why: sys.exit(why)
    else: sys.exit('python3 pipeline.py ok|frames-ok|draft-ok <папка ролика в stickmen/drafts>')


def fixed_ranges(d):
    """кадры исправленных мест из fixed.md Аниматора («(кадры 124–321)», «кадр 560») — если fixed.md свежее черновика. → [(a, b)], слитые, по возрастанию.
    Для «пересчитать ту часть черновика, где были правки» (владелец 2026-11-29)."""
    fx = os.path.join(d, 'fixed.md'); mp4 = os.path.join(d, 'draft.mp4')
    try:
        if os.path.exists(mp4) and os.path.getmtime(fx) <= os.path.getmtime(mp4): return []
        txt = open(fx, encoding='utf-8', errors='replace').read()
    except OSError: return []
    rs = []
    # 12.12 (191, четвёртый черновик из старых кадров): «кадры 227–348, 593–655, 691–728» — раньше бралось только первое 227–348; теперь весь список через «,» / «и»
    for m in re.finditer(r'кадр[а-я]*\s+(\d+(?:\s*[–—-]\s*\d+)?(?:\s*(?:,|и)\s*\d+(?:\s*[–—-]\s*\d+)?)*)', txt, re.I):
        for g in re.finditer(r'(\d+)(?:\s*[–—-]\s*(\d+))?', m.group(1)):
            a = int(g.group(1)); b = int(g.group(2) or a); rs.append((min(a, b), max(a, b)))
    out = []
    for a, b in sorted(rs):
        if out and a <= out[-1][1] + 1: out[-1] = (out[-1][0], max(out[-1][1], b))
        else: out.append((a, b))
    return out


def same_of(rs, end):
    """кадры ВНЕ исправленных мест — строкой для VSAME / render.json "same" ('1-123,322-477')."""
    out = []; a = 1
    for x, y in rs:
        if x > a: out.append('%d-%d' % (a, x - 1))
        a = max(a, y + 1)
    if a <= int(end): out.append('%d-%d' % (a, int(end)))
    return ','.join(out)
