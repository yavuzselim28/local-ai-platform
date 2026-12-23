# Tab-Vervollständigung für ai — erzeugt von: ai completion zsh (scripts/ai.py). Nicht von Hand ändern.
# Fragt bei jedem TAB "ai __complete …", damit nichts veraltet. Alte Namen (ops, ai-memory, …) sind Aliase
# auf "ai …" und werden von zsh vor dem Vervollständigen aufgelöst.
_ai() {
  local -a items
  items=("${(@f)$(command ai __complete "${(@)words[2,CURRENT]}" 2>/dev/null)}")
  (( ${#items[@]} )) && [[ -n ${items[1]} ]] && _describe -t ai-commands 'ai' items
}
(( ${+functions[compdef]} )) || { autoload -Uz compinit && compinit; }   # sourced before compinit? start it
compdef _ai ai
