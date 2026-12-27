__hp_docker_prompt() {
    [[ -n ${HP_LESSON_NAME:-} && -n ${HP_WORKDIR:-} ]] || return 0
    [[ $PWD == "$HP_WORKDIR" || $PWD == "$HP_WORKDIR/"* ]] || return 0

    __hp_lesson_path=$HP_LESSON_NAME${PWD#"$HP_WORKDIR"}
    if [[ $__hp_lesson_path == *[[:cntrl:]]* ]]; then
        printf -v __hp_lesson_path %q "$__hp_lesson_path"
    fi
    # Substitute a variable reference so directory names are rendered as data.
    PS1=${PS1/'\w'/'${__hp_lesson_path}'}
}
PROMPT_COMMAND+='; __hp_docker_prompt'
