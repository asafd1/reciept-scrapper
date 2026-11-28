#!/bin/sh
set -eu

exec bash "$(dirname "$0")/Setup-Linux.sh" "$@"
