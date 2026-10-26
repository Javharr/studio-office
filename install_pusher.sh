#!/bin/bash
# Передатчик Мак → облачный офис: автозапуск при входе в систему (launchd). Повторный запуск безопасен.
cd "$(dirname "$0")"
PL=~/Library/LaunchAgents/com.studio.office-pusher.plist
cat > "$PL" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.studio.office-pusher</string>
  <key>ProgramArguments</key><array><string>$(which python3)</string><string>$PWD/pusher.py</string></array>
  <key>EnvironmentVariables</key><dict><key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string></dict>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$PWD/pusher.log</string><key>StandardErrorPath</key><string>$PWD/pusher.log</string>
</dict></plist>
PLIST
launchctl unload "$PL" 2>/dev/null; launchctl load "$PL" && echo "передатчик запущен (лог: $PWD/pusher.log)"
