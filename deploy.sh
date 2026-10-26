#!/bin/bash
# Офис → GitHub (приватный репозиторий) → Railway (автодеплой из репозитория) → передатчик на Маке.
# Запуск:  bash ~/projects/Videos/_office/deploy.sh
# Повторный запуск безопасен: что уже сделано — пропускается.
set -e
cd "$(dirname "$0")"
REPO=studio-office; SVC=office
GH_USER=$(gh api user -q .login)

echo "== 1/5 GitHub: приватный репозиторий $GH_USER/$REPO"
if gh repo view "$GH_USER/$REPO" >/dev/null 2>&1; then
  git remote get-url origin >/dev/null 2>&1 || git remote add origin "https://github.com/$GH_USER/$REPO.git"
  git push -u origin main
else
  gh repo create "$REPO" --private --source . --push
fi

echo "== 2/5 Railway: проект"
if ! railway status >/dev/null 2>&1; then railway init -n "$REPO"; fi

echo "== 3/5 Railway: сервис из репозитория + секреты"
[ -f .env ] && . ./.env
OFFICE_TOKEN=${OFFICE_TOKEN:-$(openssl rand -hex 16)}
OFFICE_KEY=${OFFICE_KEY:-$(openssl rand -hex 8)}
if ! railway service "$SVC" >/dev/null 2>&1; then
  railway add -s "$SVC" -r "$GH_USER/$REPO" -v OFFICE_MODE=cloud -v "OFFICE_TOKEN=$OFFICE_TOKEN" -v "OFFICE_KEY=$OFFICE_KEY" || {
    echo "!! Railway не видит репозиторий. Открой https://railway.com/account → Connections → GitHub, дай доступ к $REPO и запусти скрипт ещё раз."; exit 1; }
  railway service "$SVC"
else
  railway variable set -s "$SVC" OFFICE_MODE=cloud "OFFICE_TOKEN=$OFFICE_TOKEN" "OFFICE_KEY=$OFFICE_KEY" >/dev/null
fi

echo "== 4/5 Railway: адрес"
DOM=$(railway domain -s "$SVC" 2>&1 | grep -oE 'https://[a-zA-Z0-9.-]+\.up\.railway\.app' | head -1)
[ -z "$DOM" ] && DOM=$(railway domain list -s "$SVC" 2>&1 | grep -oE '[a-zA-Z0-9.-]+\.up\.railway\.app' | head -1 | sed 's|^|https://|')
[ -z "$DOM" ] && { echo "!! не удалось узнать адрес — посмотри его в railway open → Settings → Domains"; exit 1; }
printf 'OFFICE_URL=%s\nOFFICE_TOKEN=%s\nOFFICE_KEY=%s\n' "$DOM" "$OFFICE_TOKEN" "$OFFICE_KEY" > .env; chmod 600 .env

echo "== 5/5 Мак: передатчик (автозапуск при входе в систему)"
PL=~/Library/LaunchAgents/com.studio.office-pusher.plist
cat > "$PL" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.studio.office-pusher</string>
  <key>ProgramArguments</key><array><string>$(which python3)</string><string>$PWD/pusher.py</string></array>
  <key>EnvironmentVariables</key><dict><key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string></dict>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$PWD/pusher.log</string><key>StandardErrorPath</key><string>$PWD/pusher.log</string>
</dict></plist>
EOF
launchctl unload "$PL" 2>/dev/null || true; launchctl load "$PL"

echo
echo "Готово. Ссылка (открой один раз на телефоне — дальше без ключа):"
echo "  $DOM/?key=$OFFICE_KEY"
echo "Сайт поднимется через 1–2 минуты после первого деплоя."
