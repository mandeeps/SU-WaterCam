# HazMapper nodes: refuse a reboot typed by habit in an interactive shell (pi or root).
# Installed by tools/install_system.py as /etc/profile.d/hazmapper-no-reboot.sh
# (login shells: ssh, sudo -i, su -) and sourced from /etc/bash.bashrc
# (non-login shells: sudo -s, sudo su, sudo bash).
#
# A reboot leaves a Witty Pi unit OFF: the Witty Pi cuts power when the Pi goes
# down and nothing turns it back on. Restart with tools/safe_restart.py instead
# (startup alarm 2 minutes ahead on the Witty Pi RTC, then a halt).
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
            for a in "$@"; do
                case $a in
                    -*) ;;
                    reboot|kexec|soft-reboot) return 0 ;;
                    *) return 1 ;;          # the first non-option word is the verb
                esac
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

# sudo/doas: find the command among their arguments (after the options).
_hm_is_reboot_via() {
    local i
    for ((i = 1; i <= $#; i++)); do
        case ${!i##*/} in
            reboot|init|telinit|systemctl|shutdown|halt|poweroff)
                _hm_is_reboot "${@:i}" && return 0 ;;
        esac
    done
    return 1
}

_hm_refuse() {
    {
        echo "Refused: never reboot a HazMapper node. The Witty Pi cuts power when the Pi"
        echo "goes down, so a reboot leaves the unit off until someone presses its button."
        echo "To restart: /home/pi/SU-WaterCam/venv/bin/python /home/pi/SU-WaterCam/tools/safe_restart.py"
        echo "(arms the startup alarm 2 minutes ahead, then halts)."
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
