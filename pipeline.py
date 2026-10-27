"""Конвейер ролика: этап считается по ГОТОВЫМ ФАЙЛАМ (а не по тому, что написал сотрудник), отсюда — кто ходит следующим.
  сценарий.md → твой OK → голоса (golosa.wav) → сцена и кадры-превью (preview_sheet.png) → твой OK →
  черновое видео (draft.mp4) → твой OK → финальный рендер и сборка → final/*.mp4
drafts/<ролик>/office.json: desk — кому ролик отдан, script_ok / approved / draft_ok — сценарий / кадры / черновик одобрены,
asked — о чём уже спросили, shown_preview / shown_draft — какую версию кадров / черновика уже показали (чтобы не повторять).
Если владелец одобрил словами в чате, сотрудник отмечает сам:
  python3 ~/projects/office/pipeline.py ok|frames-ok|draft-ok <папка ролика>   (сценарий | кадры-превью | черновик)"""
import glob, json, os, re, sys, time

from staff import TEAMS, VIDEOS as V
B = os.path.join(V, 'stickmen', '_build'); DRAFTS = os.path.join(V, 'stickmen', 'drafts'); FINAL = os.path.join(V, 'stickmen', 'final')


def status(d):
    try: return json.load(open(os.path.join(d, 'office.json'), encoding='utf-8'))
    except Exception: return {}


def save_status(d, **kw):
    st = status(d); st.update(kw); json.dump(st, open(os.path.join(d, 'office.json'), 'w', encoding='utf-8'), ensure_ascii=False, indent=1)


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
    return key.replace('_', ' ')


def final_dir(d):
    key = re.sub(r'^\d+_', '', os.path.basename(d))
    for f in glob.glob(os.path.join(FINAL, '*')):
        if os.path.isdir(f) and re.sub(r'^\d+_', '', os.path.basename(f)) == key: return f
    return None


def state(d):
    """этап ролика: stage, stage_i (0–5), owner — кто ходит сейчас (desk / 'you' / ''), next — что ему сделать."""
    st = status(d); fin = final_dir(d); key = re.sub(r'^\d+_', '', os.path.basename(d))
    golosa = glob.glob(os.path.join(d, 'golosa*.wav')); sheet = os.path.exists(os.path.join(d, 'preview_sheet.png'))
    out = {'taken': bool(st.get('desk')), 'approved': bool(st.get('approved'))}
    if fin and glob.glob(os.path.join(fin, '*.mp4')):
        out.update(stage='готово', stage_i=5, owner='', next='')
    elif st.get('approved') and os.path.exists(os.path.join(d, 'draft.mp4')) and not st.get('draft_ok'):
        out.update(stage='черновик ждёт OK', stage_i=4, owner='you', next='Посмотреть черновое видео', needs_ok=True, review='draft')
    elif st.get('approved'):
        who = st.get('desk') if st.get('desk') in TEAMS['animator'] + TEAMS['editor'] else 'animator'
        out.update(stage='рендер и сборка', stage_i=4, owner=who, next='Рендер и сборка')
    elif sheet:
        out.update(stage='кадры ждут OK', stage_i=3, owner='you', next='Посмотреть кадры-превью', needs_ok=True, review='preview')
    elif golosa:
        who = st.get('desk') if st.get('desk') in TEAMS['animator'] else 'animator'     # кто из аниматоров (свободного выбирает worker)
        out.update(stage='сцена', stage_i=3, owner=who, next='Делать сцену и кадры-превью')
    else:
        sc = os.path.join(d, 'сценарий.md'); after = os.path.getmtime(sc) - 3600 if os.path.exists(sc) else 0
        vd = voice_dir(key, after) if st.get('desk') or st.get('script_ok') else None   # реплики ищем только у роликов, отданных в работу
        lines = len(glob.glob(os.path.join(vd, 'line*.wav'))) if vd else 0
        if st.get('desk') == 'voice' or st.get('script_ok') or lines:
            out.update(stage='озвучка', stage_i=2, owner='voice', next='Собрать golosa.wav' if lines else 'Сделать голоса')
            if lines: out.update(voice_dir=os.path.basename(vd), voice_lines=lines)
        elif os.path.exists(os.path.join(d, 'сценарий.md')):
            out.update(stage='сценарий', stage_i=1, owner='', next='')
        else:
            out.update(stage='идея', stage_i=0, owner='', next='')
    out['needs_ok'] = out.get('needs_ok', False)
    return out


def films_in_work():
    """ролики, отданные в работу (есть office.json) и ещё не готовые."""
    out = []
    for d in sorted(glob.glob(os.path.join(DRAFTS, '*'))):
        if os.path.isdir(d) and os.path.exists(os.path.join(d, 'office.json')):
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
    else: sys.exit('python3 pipeline.py ok|frames-ok|draft-ok <папка ролика в stickmen/drafts>')
