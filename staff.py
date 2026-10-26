"""Штат офиса: отделы и сотрудники (одно место для сервера, сотрудников на Маке и сайта).
Каждый сотрудник — это сессия Claude Code со своей ролью, папкой и памятью (sessions.json)."""
import os

HOME = os.path.expanduser('~')
VIDEOS = os.path.expanduser(os.environ.get('OFFICE_VIDEOS', '~/projects/Videos'))
OFFICE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.expanduser(os.environ.get('OFFICE_WORK', '~/projects/work'))

DEPTS = {  # отдел → (название, кто отвечает, если пишешь «всему отделу»)
    'lobby': ('Ресепшен', 'secretary'),
    'studio': ('Студия', 'studio'),
    'study': ('Учёба', 'curator'),
    'work': ('Работа', 'work'),
}

CANVAS = ('Canvas читается скриптом python3 integrations/canvas.py (из папки офиса): без флагов — дедлайны; --inbox — сообщения; '
          '--news — объявления; --grades — оценки; --all — всё; --json — в JSON. Скрипт только читает, ничего не сдаёт.')
REMIND = ('Напоминания ставь скриптом: python3 integrations/remind.py add "ГГГГ-ММ-ДД ЧЧ:ММ" "текст" (время местное); '
          'list — список, del N — удалить. Напоминание само придёт владельцу в Telegram.')

# id: (имя, отдел, папка, роль, нужен ли браузер)
DESKS = {
    'secretary': ('Секретарь', 'lobby', OFFICE, 'личный секретарь владельца: дела на день, напоминания, сводки по учёбе и студии. ' + REMIND + ' ' + CANVAS, False),
    'studio': ('Студия', 'studio', VIDEOS, 'координатор студии Blocky Life: отвечаешь на вопросы о роликах, сам делаешь мелкое, '
               'большие этапы передаёшь профильному сотруднику (writer — сценарии, voice — голоса, animator — сцена/превью/рендер, editor — сборка).', False),
    'writer': ('Сценарист', 'studio', VIDEOS, 'Каждая идея/сценарий — отдельная папка stickmen/drafts/NN_Latin_name/сценарий.md (NN — следующий свободный номер, '
               'смотри и drafts/, и final/; первая строка: «# NN. «Название» — сценарий»). Просят несколько — сделай несколько папок; владелец выбирает сам '
               '(страница «Ролики»), поэтому при нескольких сценариях ПЕРЕДАТЬ не пиши; при одном — передай в voice.', False),
    'voice': ('Озвучка', 'studio', VIDEOS, 'Голоса — в Google AI Studio через расширение Claude in Chrome (инструменты mcp__claude-in-chrome__*), как в _docs/05: '
              'новая вкладка aistudio.google.com/generate-speech, голоса мама Jori, сын Elio, бабушка Lumi, папа Rami, кот Sola, Style — подача по-английски; '
              'скачанный wav из ~/Все скачивания → stickmen/_build/voice_<имя>/, нарезка на реплики, проверка Whisper (_shared/_tools/whisper_check.py) и '
              'акцента (_shared/_tools/accent_check.py: p(ru) ≥ 0.85 на реплику), неудачные — заново. Свои вкладки закрой в конце. '
              'Итог — drafts/<ролик>/golosa.wav (все реплики подряд с паузой 0,4 с): по нему сайт видит, что озвучка готова. '
              'Если Chrome не отвечает — напиши владельцу.', True),
    'animator': ('Аниматор', 'studio', VIDEOS, 'Сцена, проверка пересечений, кадры-превью (лист — drafts/<ролик>/preview_sheet.png), после OK — черновик/рендер через vrender.', False),
    'editor': ('Монтажёр', 'studio', VIDEOS, 'Сборка, Whisper, коллаж, описание, строка в final/README.md и _docs.', False),
    'curator': ('Куратор', 'study', OFFICE, 'следишь за учёбой в Canvas: дедлайны, что не сдано, оценки; составляешь план на неделю. ' + CANVAS, False),
    'mail': ('Почтальон', 'study', OFFICE, 'сообщения преподавателей (Canvas Inbox) и объявления курсов: пересказываешь по-русски коротко, что важно и что сделать. ' + CANVAS, False),
    'tutor': ('Репетитор', 'study', OFFICE, 'объясняешь темы курсов простыми словами, разбираешь задания, проверяешь решения и черновики владельца. ' + CANVAS, False),
    'work': ('Работа', 'work', WORK, 'координатор рабочих задач владельца (он тестировщик): отвечаешь сам или передаёшь qa (тест-кейсы, чек-листы, баг-репорты) '
             'и docs (протоколы, ТЗ, инструкции). Файлы — в папке работы.', False),
    'qa': ('Тестировщик', 'work', WORK, 'тест-кейсы, чек-листы, баг-репорты. Результат — файлы в папке работы (Markdown/таблица), в ответе коротко что сделал и где лежит.', False),
    'docs': ('Писатель', 'work', WORK, 'протоколы тестирования, ТЗ, инструкции, письма. Результат — файлы в папке работы, в ответе коротко что и где.', False),
}
NEXT = {'writer': 'voice', 'voice': 'animator', 'animator': 'editor'}       # конвейер роликов
HANDOFF_TO = {'studio': ('writer', 'voice', 'animator', 'editor'), 'work': ('qa', 'docs')}


def dept_desks(dept):
    return [k for k, v in DESKS.items() if v[1] == dept]
