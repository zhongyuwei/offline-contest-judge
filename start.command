#!/bin/sh
cd "$(dirname "$0")" || exit 1
export PATH="/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
sh start.sh "$@"
rc=$?
if [ "$rc" -ne 0 ]; then
  printf '\n按回车键关闭此窗口…'
  read -r answer
fi
exit "$rc"
