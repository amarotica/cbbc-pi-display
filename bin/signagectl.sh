#!/usr/bin/env bash
set -euo pipefail
cd /opt/cbbc-signage
command=(.venv/bin/python -m signage.control "$@")
if [[ ${2:-} == -h || ${2:-} == --help ]]; then
    exec "${command[@]}"
fi
case "${1:-}" in
    rotation|schedule)
        if [[ $EUID -ne 0 ]]; then
            echo 'Run changes with sudo, for example: sudo signagectl rotation left' >&2
            exit 1
        fi
        exec flock /etc/cbbc-signage/.config.lock "${command[@]}"
        ;;
    *) exec "${command[@]}" ;;
esac
