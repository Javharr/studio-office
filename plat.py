"""Различия Mac / Windows в одном месте (второй офис на ноутбуке, 2026-11-15): жив ли процесс, чей он, как остановить.
На Маке всё как было (os.kill, ps, pkill); на Windows — tasklist / taskkill (os.kill(pid, 0) там шлёт Ctrl-C, а не проверяет)."""
import os, subprocess, sys
WIN = os.name == 'nt'
NEWGRP = {'creationflags': 0x00000200 | 0x08000000} if WIN else {'start_new_session': True}   # процесс живёт отдельно от офиса (переживает его перезапуск)


def _row(pid):
    try: return subprocess.run(['tasklist', '/FI', 'PID eq %d' % int(pid), '/FO', 'CSV', '/NH'], capture_output=True, timeout=20).stdout.decode('ascii', 'replace').lower()   # вывод в кодировке консоли (не UTF-8)
    except Exception: return ''


def exists(pid):
    """есть ли процесс с таким PID (чей угодно)."""
    if WIN: return ('"%d"' % int(pid)) in _row(pid)
    try: os.kill(int(pid), 0); return True
    except (OSError, ValueError): return False


def cmd_of(pid):
    """командная строка процесса (на Windows — имя образа)."""
    if WIN: return _row(pid)
    try: return subprocess.run(['ps', '-o', 'command=', '-p', str(pid)], capture_output=True, text=True).stdout
    except Exception: return ''


def kill(pid, sig=15, tree=False):
    """остановить процесс; tree — вместе с дочерними."""
    if WIN:
        subprocess.run(['taskkill', '/PID', str(int(pid)), '/F'] + (['/T'] if tree else []), capture_output=True); return
    if tree: subprocess.run(['pkill', '-TERM', '-P', str(pid)])
    try: os.kill(int(pid), sig)
    except OSError: pass


def restart():
    """код офиса обновился — перезапуск: на Маке execv, на Windows выходим (обёртка run_lap.bat запустит заново)."""
    if WIN: os._exit(3)
    os.execv(sys.executable, [sys.executable] + sys.argv)
