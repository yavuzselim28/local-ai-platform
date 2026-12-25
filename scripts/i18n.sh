# Sourced by the shell scripts: t "text {name}" name=value prints the text in the language of the user (scripts/i18n.py).
# The text is English and literal (no $variables in it), its translation is in scripts/locale/de.json.
I18N_PY="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/i18n.py"
t() {
  python3 "$I18N_PY" "$@" 2>/dev/null && return
  local text="$1" name a          # without python: English, with the values filled in
  shift
  for a in "$@"; do name="{${a%%=*}}"; text=${text//"$name"/"${a#*=}"}; done
  printf '%s\n' "$text"
}
