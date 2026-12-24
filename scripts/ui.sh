# Sourced by ai-start.sh and ai-qwen.sh: how the start looks in the terminal (always English).
#   banner "v1.2.3"                 logo
#   row ok "Open WebUI" "text"      one aligned line; ok | warn | fail | wait | info
#   panel ok "title" "Label|text"…  closing box; ok = green, anything else yellow
# Every call writes once, so lines stay whole although several checks and the model log write at the same time.
# Colors only in a terminal and without NO_COLOR. Always ${NAME}: macOS bash 3.2 takes the first byte of a
# following special character for a part of the name. Boxed text must be ASCII: its width is counted in bytes.
if [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; then
  C_OK=$'\033[32m' C_WARN=$'\033[33m' C_FAIL=$'\033[31m' C_LOGO=$'\033[36m' C_DIM=$'\033[2m' C_BOLD=$'\033[1m' C_OFF=$'\033[0m'
else
  C_OK="" C_WARN="" C_FAIL="" C_LOGO="" C_DIM="" C_BOLD="" C_OFF=""
fi

banner() {
  printf '\n%s\n\n' "${C_LOGO}  ╦  ╔═╗╔═╗╔═╗╦    ╔═╗╦${C_OFF}
${C_LOGO}  ║  ║ ║║  ╠═╣║    ╠═╣║${C_OFF}   ${C_BOLD}Local AI Platform${C_OFF}
${C_LOGO}  ╩═╝╚═╝╚═╝╩ ╩╩═╝  ╩ ╩╩${C_OFF}   ${C_DIM}${1:-}${C_OFF}"
}

row() {
  local mark
  case $1 in
    ok) mark="${C_OK}✓";; warn) mark="${C_WARN}!";; fail) mark="${C_FAIL}✗";; wait) mark="${C_WARN}…";; *) mark="${C_DIM}·";;
  esac
  printf '  %s%s %-20s %s\n' "${mark}" "${C_OFF}" "$2" "$3"
}

panel() {
  local color=${C_WARN} title=$2 width=60 line="" out text pad item
  [ "$1" = ok ] && color=${C_OK}
  shift 2
  for item in "$@"; do text="${item#*|}"; [ $((${#text} + 14)) -gt $width ] && width=$((${#text} + 14)); done
  [ $((${#title} + 5)) -gt $width ] && width=$((${#title} + 5))
  for ((pad = 0; pad < width; pad++)); do line+="─"; done
  printf -v pad '%*s' $((width - ${#title} - 4)) ""
  out="  ${color}╭${line}╮${C_OFF}"$'\n'"  ${color}│  ● ${C_BOLD}${title}${C_OFF}${pad}${color}│${C_OFF}"$'\n'"  ${color}├${line}┤${C_OFF}"
  for item in "$@"; do
    printf -v text '%-10s %s' "${item%%|*}" "${item#*|}"
    printf -v pad '%*s' $((width - ${#text} - 2)) ""
    out+=$'\n'"  ${color}│${C_OFF}  ${text}${pad}${color}│${C_OFF}"
  done
  printf '\n%s\n\n' "$out"$'\n'"  ${color}╰${line}╯${C_OFF}"
}
