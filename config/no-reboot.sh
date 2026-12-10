# HazMapper nodes: refuse a reboot typed by habit in an interactive shell (pi or root).
# Installed by tools/install_system.py as /etc/profile.d/hazmapper-no-reboot.sh
# (login shells: ssh, sudo -i, su -) and sourced from /etc/bash.bashrc
# (non-login shells: sudo -s, sudo su, sudo bash).
#
# A reboot leaves a Witty Pi unit OFF: the Witty Pi cuts power when the Pi goes
# down and nothing turns it back on. Restart with tools/safe_restart.py instead
# (startup alarm 4 minutes ahead on the Witty Pi RTC, then a halt).
#
# Shell functions, not aliases: an alias only matches the first word, so
# `sudo reboot` would get past it. Only the reboot forms are refused; every other
# use of these commands (shutdown -h now, systemctl status, ...) runs as usual.
# Interactive shells only: services and scripts are never affected.

[ -n "${BASH_VERSION:-}" ] || return 0 2>/dev/null
case $- in
    *i*) ;;
    *) [ -n "${HM_NO_REBOOT_TEST:-}" ] || return 0 ;;
esac

# True if the words "$@" (a command and its arguments) would reboot the Pi.
_hm_is_reboot() {
    local cmd=${1##*/} a
    [ $# -gt 0 ] && shift
    case $cmd in
        reboot) return 0 ;;
        init|telinit) [ "${1:-}" = 6 ] && return 0 ;;
        systemctl)
            local verb="" skip=""
            for a in "$@"; do
                if [ -n "$skip" ]; then skip=""; continue; fi
                case $a in
                    # options whose value is the next word
                    --message|-H|--host|-M|--machine|--root|--when|-p|--property|-t|--type|-s|--signal|-n|--lines|-o|--output|--job-mode|--reboot-argument|--boot-loader-entry|--boot-loader-menu|--kill-whom|--kill-value|--what|--timestamp|--check-inhibitors|--preset-mode|--image|-P)
                        skip=1; continue ;;
                    -*) continue ;;
                esac
                if [ -z "$verb" ]; then
                    verb=$a             # the first non-option word is the verb
                    case $verb in reboot|kexec|soft-reboot) return 0 ;; esac
                    case $verb in start|isolate|restart|reload-or-restart|try-restart) ;; *) return 1 ;; esac
                else
                    case $a in reboot.target|kexec.target|soft-reboot.target|ctrl-alt-del.target) return 0 ;; esac
                fi
            done ;;
        shutdown|halt|poweroff)
            for a in "$@"; do
                case $a in
                    --reboot) return 0 ;;
                    --*) ;;
                    -*r*) [ "$cmd" = shutdown ] && return 0 ;;
                esac
            done ;;
    esac
    return 1
}

# sudo/doas: skip their own options (and the values some take), then check the
# command they would run. Only that command word counts, so `sudo grep reboot ...`
# or `sudo man reboot` run as usual.
_hm_is_reboot_via() {
    local i=1 a rest
    while [ $i -le $# ]; do
        a=${!i}
        case $a in
            --) i=$((i + 1)); break ;;
            --user|--group|--host|--prompt|--close-from|--chdir|--role|--type|--other-user|--command-timeout|--chroot|--auth-type|--login-class)
                i=$((i + 2)); continue ;;      # value in the next word
            --*) i=$((i + 1)); continue ;;     # a flag, or --opt=value
            -?*)
                # a short cluster (-n, -nu, -uroot): the first letter that takes a
                # value ends it; at the end of the cluster, the value is the next word
                rest=${a#-}
                while [ -n "$rest" ]; do
                    case ${rest:0:1} in
                        [ugpCDrtUTRhac])
                            [ ${#rest} -eq 1 ] && i=$((i + 1))
                            break ;;
                    esac
                    rest=${rest:1}
                done
                i=$((i + 1)); continue ;;
        esac
        break
    done
    [ $i -le $# ] || return 1
    # wrappers before the command: VAR=value words, env/nice/nohup/timeout/... and
    # their options (timeout's duration too); a nested sudo/doas starts over
    while [ $i -le $# ]; do
        a=${!i}
        case $a in
            *=*) i=$((i + 1)); continue ;;
        esac
        if [ "${a##*/}" = command ]; then
            # a lookup, not a run: -v or -V among command's options (-p -v, -pv)
            local j=$((i + 1))
            while [ $j -le $# ]; do
                case ${!j} in
                    -*[vV]*) return 1 ;;
                    -*) j=$((j + 1)) ;;
                    *) break ;;
                esac
            done
        fi
        local w=${a##*/} vals
        case $w in
            sudo|doas) _hm_is_reboot_via "${@:i+1}"; return ;;
            env|nice|nohup|ionice|timeout|stdbuf|setsid|command|exec|time|chrt|taskset)
                # options whose value is the next word (timeout -s KILL, env -u VAR)
                case $w in
                    env) vals='|-u|--unset|-C|--chdir|-a|--argv0|' ;;
                    nice) vals='|-n|--adjustment|' ;;
                    ionice) vals='|-c|--class|-n|--classdata|-p|--pid|-P|--pgid|-u|--uid|' ;;
                    timeout) vals='|-s|--signal|-k|--kill-after|' ;;
                    stdbuf) vals='|-i|-o|-e|--input|--output|--error|' ;;
                    time) vals='|-f|--format|-o|--output|' ;;
                    chrt) vals='|-T|--sched-runtime|-P|--sched-period|-D|--sched-deadline|' ;;
                    exec) vals='|-a|' ;;
                    *) vals='' ;;
                esac
                local pos=0 skip rest2 str
                i=$((i + 1))
                while [ $i -le $# ]; do
                    a=${!i}
                    if [ "$w" = env ]; then
                        # env -S / --split-string: the string is itself a command line
                        # (env's own quoting, \_ and ${VAR} in it are only roughly
                        # handled, and abbreviated long options not at all: this
                        # catches habit, the masked systemd targets do the rest)
                        local has=0
                        str=
                        case $a in
                            --split-string|-S) has=1; str=${@:i+1:1}; skip=2 ;;
                            --split-string=*) has=1; str=${a#--split-string=}; skip=1 ;;
                            -[!-]*)
                                # S in a short cluster: the rest of the cluster is
                                # the string, or the next word when S ends it; a
                                # value letter before S (-uS) takes the rest instead
                                rest2=${a#-}
                                while [ -n "$rest2" ]; do
                                    case ${rest2:0:1} in
                                        S) has=1; str=${rest2:1}; skip=1
                                           if [ -z "$str" ]; then str=${@:i+1:1}; skip=2; fi
                                           break ;;
                                        [uCa]) break ;;
                                    esac
                                    rest2=${rest2:1}
                                done ;;
                        esac
                        if [ $has = 1 ]; then
                            # the split words may be env's own options (-S '-i cmd'),
                            # so they go back through env; each round drops one -S
                            str=${str//[\"\']/}
                            str=${str//\\_/ }
                            local -a sw=()
                            IFS=$' \t\n' read -r -d '' -a sw <<< "$str" || :
                            _hm_is_reboot_via -- env "${sw[@]}" "${@:i+skip}"
                            return
                        fi
                    fi
                    if [ -n "$vals" ] && [[ $vals == *"|$a|"* ]]; then
                        i=$((i + 2)); continue
                    fi
                    case $a in
                        --*|-|*=*) i=$((i + 1)) ;;
                        -?*)
                            # a short cluster (-iu VAR): the first letter that takes a
                            # value ends it; at the end of the cluster, the value is
                            # the next word
                            rest2=${a#-}; skip=1
                            while [ -n "$rest2" ]; do
                                if [[ $vals == *"|-${rest2:0:1}|"* ]]; then
                                    [ ${#rest2} -eq 1 ] && skip=2
                                    break
                                fi
                                rest2=${rest2:1}
                            done
                            i=$((i + skip)) ;;
                        [0-9]*) i=$((i + 1)); pos=1 ;;
                        *) break ;;
                    esac
                done
                # taskset's mask (f, ff, 0x3) or CPU list comes before the command,
                # unless a numeric one was already skipped
                if [ "$w" = taskset ] && [ $pos = 0 ] && [ $i -lt $# ] && [[ ${!i} =~ ^[0-9a-fA-FxX,-]+$ ]]; then
                    i=$((i + 1))
                fi
                continue ;;
        esac
        break
    done
    [ $i -le $# ] || return 1
    _hm_is_reboot "${@:i}"
}

_hm_refuse() {
    {
        echo "Refused: never reboot a HazMapper node. The Witty Pi cuts power when the Pi"
        echo "goes down, so a reboot leaves the unit off until someone presses its button."
        echo "To restart: /home/pi/SU-WaterCam/venv/bin/python /home/pi/SU-WaterCam/tools/safe_restart.py"
        echo "(arms the startup alarm 4 minutes ahead, then halts)."
    } >&2
    return 1
}

sudo()      { if _hm_is_reboot_via "$@"; then _hm_refuse; else command sudo "$@"; fi; }
doas()      { if _hm_is_reboot_via "$@"; then _hm_refuse; else command doas "$@"; fi; }
reboot()    { _hm_refuse; }
systemctl() { if _hm_is_reboot systemctl "$@"; then _hm_refuse; else command systemctl "$@"; fi; }
shutdown()  { if _hm_is_reboot shutdown "$@"; then _hm_refuse; else command shutdown "$@"; fi; }
halt()      { if _hm_is_reboot halt "$@"; then _hm_refuse; else command halt "$@"; fi; }
poweroff()  { if _hm_is_reboot poweroff "$@"; then _hm_refuse; else command poweroff "$@"; fi; }
init()      { if _hm_is_reboot init "$@"; then _hm_refuse; else command init "$@"; fi; }
telinit()   { if _hm_is_reboot telinit "$@"; then _hm_refuse; else command telinit "$@"; fi; }
