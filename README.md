# Офис — сайт студии

Пиксельный офис: сотрудники (чаты Claude и скрипты) за столами, рендер на Mac/ПК/ноутбуке, ролики по этапам, «ждёт твоего OK».

- Запуск: `python3 _office/server.py` (или в Claude Code — конфиг `office` в `.claude/launch.json`).
- Открыть: на Маке `http://localhost:8770`; с телефона/ПК/ноутбука через Tailscale `http://100.71.44.12:8770`
  (или `http://macbook-air-javhar:8770`). На телефоне «Поделиться → На экран Домой» — открывается как приложение.
- Чаты отмечаются: `python3 _office/office.py work|wait|idle <стол> "задача" [--who "чат 1"]`.
  Столы: writer, voice, animator, farm (сам, по vrender), editor, boss (сам: ролики с кадрами-превью без финала).
- Этап ролика берётся из папок: `drafts/NN_*` (сценарий.md → голоса golosa*.wav → preview_sheet.png) и `final/NN_*/*.mp4`.
- **Облако:** https://studio-office-production.up.railway.app (Railway, автодеплой из приватного GitHub `Javharr/studio-office`, ветка main).
  Вход по логину и паролю (переменные Railway `OFFICE_USER` / `OFFICE_PASS`, сессия на год; 5 неудач → пауза 5 мин).
  Ключ передатчика — в `_office/.env` (в git не попадает). Данные шлёт Мак: `pusher.py`
  (раз в 30 с, автозапуск — `bash install_pusher.sh`, лог `pusher.log`). Мак выключен → на сайте «Мак не в сети · данные от …».
  Python на Маке без сертификатов → pusher берёт `certifi` или `/etc/ssl/cert.pem`.
- Только чтение: сайт ничего не запускает. Дальше по плану: кнопки (OK кадров → рендер), очередь задач, уведомления.
