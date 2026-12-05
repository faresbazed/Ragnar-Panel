#!/bin/bash
# Presentation only: never source the user's saved preference.
THEMES=(night light)
THEME_HINTS=("Graphite canvas, mint signals" "Ivory canvas, deep teal ink")

# Each role has an RGB hex value, an xterm palette index and a basic ANSI index.
theme_color() {
    local var=$1 plane=$2 hex index basic
    IFS=/ read -r hex index basic <<<"$3"
    case $COLOR_MODE in
        rgb) printf -v "$var" '\e[%d;2;%d;%d;%dm' "$plane" \
                 "$((16#${hex:0:2}))" "$((16#${hex:2:2}))" "$((16#${hex:4:2}))" ;;
        indexed) printf -v "$var" '\e[%d;5;%dm' "$plane" "$index" ;;
        ansi) printf -v "$var" '\e[%dm' "$(( (plane == 48 ? 40 : 30) + basic ))" ;;
    esac
}

# Signal Atlas comes in two modes; earlier saved palettes map to the nearest one.
theme_apply() {
    local paper ink accent muted ok warn bad
    case "$1" in
        light|parchment)
            set -- light
            paper=f4f1e6/255/7; ink=15232a/235/0; accent=1f6f5c/23/4; muted=52666d/240/0
            ok=1c6b3c/22/2; warn=8a5a00/94/5; bad=a3343b/124/1 ;;
        *)
            set -- night
            paper=111a20/234/0; ink=f3f1df/230/7; accent=94e2c8/116/6; muted=9aaeb5/109/7
            ok=9cdbb0/151/2; warn=f3c582/222/3; bad=ff9b9c/210/1 ;;
    esac
    THEME=$1
    C=''; B=''; DIM=''; G=''; Y=''; R=''; N=''; BADGE=''; CANVAS=''
    [[ $COLOR_MODE != none ]] || return 0
    B=$'\e[1m'; N=$'\e[0m'
    local bg fg
    theme_color bg 48 "$paper"; theme_color fg 38 "$ink"
    theme_color C 38 "$accent"; theme_color DIM 38 "$muted"
    theme_color G 38 "$ok"; theme_color Y 38 "$warn"; theme_color R 38 "$bad"
    CANVAS="$N$bg$fg"; N=$CANVAS
    BADGE="$C"$'\e[7m'
}

theme_load() {
    local saved='' colors config=${XDG_CONFIG_HOME:-}
    THEME_FILE=''; COLOR_MODE=none
    if [[ $config != /* && ${HOME:-} == /* ]]; then config=$HOME/.config; fi
    if [[ $config == /* ]]; then
        THEME_FILE=$config/ragnar/terminal-theme
        if [[ -f $THEME_FILE && -r $THEME_FILE ]]; then IFS= read -r saved < "$THEME_FILE" || :; fi
    fi
    if [[ -t 1 && -z ${NO_COLOR:-} && ${TERM:-dumb} != dumb ]]; then
        case "${COLORTERM:-}:$TERM" in
            truecolor:*|24bit:*|*:*-direct) COLOR_MODE=rgb ;;
            *) colors=$(tput colors 2>/dev/null) || colors=0
               if [[ $colors =~ ^[0-9]+$ ]] && (( colors >= 256 )); then COLOR_MODE=indexed
               elif [[ $colors =~ ^[0-9]+$ ]] && (( colors >= 8 )); then COLOR_MODE=ansi; fi ;;
        esac
    fi
    theme_apply "$saved"
}

theme_save() {
    local tmp
    [[ -n $THEME_FILE ]] || return 1
    mkdir -p -- "${THEME_FILE%/*}" && tmp=$(mktemp -- "${THEME_FILE}.XXXXXX") || return 1
    if printf '%s\n' "$1" > "$tmp" && mv -fT -- "$tmp" "$THEME_FILE"; then return 0; fi
    rm -f -- "$tmp"
    return 1
}

theme_reset_terminal() { [[ -z $CANVAS ]] || printf '\e[0m'; }

theme_option() (
    local outer=$N active=$THEME key=$1 slug=$2 hint=$3 label=${2^}
    theme_apply "$slug"
    [[ $slug != "$active" ]] || label+=' [current]'
    printf '  %s%s %s %s  %s' "$N" "$BADGE" "$key" "$outer" "$label"
    if (( UI_COLS >= 50 )); then printf '%*s%s' "$((22 - ${#label}))" '' "$hint"; fi
    printf '\n'
)

theme_menu() {
    local i selected message=''
    while true; do
        page_header "Appearance" "Choose Night or Light colors for Signal Atlas."
        section "COLOR MODE"
        for i in "${!THEMES[@]}"; do
            theme_option "$((i + 1))" "${THEMES[i]}" "${THEME_HINTS[i]}"
        done
        opt 0 "Back" "Return to the dashboard"
        [[ $COLOR_MODE != none ]] || paragraph "Color is off for this terminal." "$DIM"
        [[ -z $message ]] || paragraph "$message" "$Y"
        menu_choice "Select a color mode:" || return
        case "$MENU_CHOICE" in
            0) return ;;
            [1-2])
                selected=${THEMES[MENU_CHOICE-1]}
                message=''
                theme_save "$selected" 2>/dev/null || message="Applied for this session only. Could not save preference."
                theme_reset_terminal
                theme_apply "$selected" ;;
            *) invalid_choice; continue ;;
        esac
    done
}
